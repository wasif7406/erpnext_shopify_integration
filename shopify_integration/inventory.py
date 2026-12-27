"""ERPNext stock -> Shopify inventory levels.

One row per store <-> item (`Shopify Item Map`) plus one row per ERPNext
warehouse <-> Shopify location (`Shopify Store Warehouse`). A store can be
linked to several companies, so the mapping rows carry `company` and only the
configured company's warehouses are pushed.

Synchronisation state lives in `Shopify Inventory Checkpoint`, one row per
store + item map + Shopify location. A successful push to one location never
marks another location successful. Failed or unmapped pairs are retried with
backoff; warehouses shared by two location mappings (or one location mapped to
multiple warehouses) are blocked rather than publishing duplicated stock.

The legacy `Shopify Item Map.inventory_synced_on` timestamp is no longer used
for change detection. A mapped pair is pushed when:

* it has no checkpoint yet;
* the ERPNext availability (after reservations and safety stock) changed;
* its mapping/safety configuration changed;
* its retry backoff is due; or
* an operator explicitly requests a forced push (`force=True`).

`compare_inventory` performs a read-only full comparison against Shopify's
current inventory levels and never writes a checkpoint or updates a mapping.
"""

from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import hashlib
import json

import frappe
from frappe.utils import add_to_date, cint, get_datetime, now_datetime

from .client import RequestBudget, ShopifyClient
from .config import StoreConfig
from .constants import ITEM_MAP_DOCTYPE, STORE_DOCTYPE
from .exceptions import ShopifyBudgetExhausted, ShopifyClientError
from .utils import Run, log_error, now, set_values

CHECKPOINT_DOCTYPE = "Shopify Inventory Checkpoint"
MAX_ITEMS_PER_LOCATION = 5000
COMPARE_BATCH_SIZE = 50
RETRY_BASE_MINUTES = 5
RETRY_MAX_MINUTES = 1440
UNMAPPED_RETRY_MINUTES = 1440


class InventorySyncError(ValueError):
	"""A guarded inventory pair cannot be published automatically."""


class InventoryUnmapped(InventorySyncError):
	"""The item has no usable Shopify variant/inventory item mapping."""


class InventoryBlocked(InventorySyncError):
	"""The mapping configuration is ambiguous or unsafe for automatic pushes."""


class InventoryConfigError(InventoryBlocked):
	"""A mapping value (for example safety stock) is invalid."""


# ---------------------------------------------------------------------------
# Pure-ish helpers
# ---------------------------------------------------------------------------
def _get(obj, key, default=None):
	if obj is None:
		return default
	if isinstance(obj, dict):
		return obj.get(key, default)
	try:
		return obj.get(key, default)
	except (AttributeError, TypeError):
		return getattr(obj, key, default)


def _text(value):
	return str(value or "").strip()


def _mapping_safety_stock(mapping) -> float:
	"""Optional `safety_stock` on Shopify Store Warehouse; missing means zero."""
	raw = _get(mapping, "safety_stock")
	if raw in (None, ""):
		return 0.0
	try:
		value = Decimal(str(raw).strip())
	except (InvalidOperation, ValueError):
		raise InventoryConfigError(f"safety_stock {raw!r} is not a valid number")
	if not value.is_finite():
		raise InventoryConfigError(f"safety_stock {raw!r} must be finite")
	if value < 0:
		raise InventoryConfigError(f"safety_stock {raw!r} cannot be negative")
	return float(value)


def _available_quantity(row, safety_stock=0.0):
	"""Return `(publishable_available, clamped)` using Decimal arithmetic.

	Shopify publishes whole units. Rounding down is intentional: publishing
	6.9 as 7 could oversell stock. Negative availability (reservations or
	safety stock exceeding physical stock) is clamped to zero, never sent as a
	negative number.
	"""
	try:
		actual = Decimal(str(_get(row, "actual_qty") or 0))
		reserved = Decimal(str(_get(row, "reserved_qty") or 0))
		safety = Decimal(str(safety_stock or 0))
	except (InvalidOperation, ValueError):
		raise InventoryConfigError("Stock quantities are not valid numbers")
	if not all(value.is_finite() for value in (actual, reserved, safety)):
		raise InventoryConfigError("Stock quantities must be finite")
	raw = actual - reserved - safety
	whole = int(raw.to_integral_value(rounding=ROUND_FLOOR))
	if whole < 0:
		return 0, True
	return whole, False


def _availability_for_row(row, safety_stock=0.0):
	"""Return `(available, clamped, note)` only when the stock value is proven.

	ERPNext usually keeps a `Bin` row even at zero, but an item that never had
	stock can have no `Bin` at all. Absence of `Bin` may be published as zero
	only when the mapped Item is a submitted stock item (not a template or
	service item). Missing item records, non-stock items and templates are
	unknown and must never silently zero Shopify stock.
	"""
	has_bin_metadata = any(
		key in row
		for key in ("bin_count", "item_exists", "item_is_stock", "item_has_variants")
	)
	if has_bin_metadata:
		if cint(_get(row, 'item_disabled')):
			raise InventoryUnmapped('Disabled ERPNext item. Review the variant mapping before publishing.')
		if "item_exists" in row and not cint(_get(row, "item_exists")):
			raise InventoryUnmapped(
				f"item {_get(row, 'item_code') or '(unknown)'} does not exist; missing Bin rows cannot prove zero"
			)
		if "item_is_stock" in row and not cint(_get(row, "item_is_stock")):
			raise InventoryUnmapped(
				f"item {_get(row, 'item_code') or '(unknown)'} is not a stock item; missing Bin rows cannot prove zero"
			)
		if cint(_get(row, "item_has_variants")):
			raise InventoryUnmapped(
				f"item {_get(row, 'item_code') or '(unknown)'} is a template; missing Bin rows cannot prove zero"
			)
		if "bin_count" in row and cint(_get(row, "bin_count")) == 0:
			if not cint(_get(row, "item_is_stock")):
				raise InventoryUnmapped(
					f"item {_get(row, 'item_code') or '(unknown)'} has no Bin rows and no authoritative stock-item proof"
				)
			return 0, False, "zero published for stock item with no Bin rows"
	available, clamped = _available_quantity(row, safety_stock)
	return available, clamped, _clamp_note(clamped)


def _checkpoint_key(store: str, item_map: str, location_id: str) -> str:
	raw = f"{store}\x1f{item_map}\x1f{location_id}".encode()
	return "SHOPINV-" + hashlib.sha1(raw).hexdigest()[:20]


def _config_signature(
	company,
	warehouse,
	location_id,
	safety_stock,
	variant_id,
	blocked_reason="",
) -> str:
	payload = [
		str(company or ""),
		str(warehouse or ""),
		str(location_id or ""),
		str(Decimal(str(safety_stock or 0)).normalize()),
		str(variant_id or ""),
		str(blocked_reason or ""),
	]
	return hashlib.sha1(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def _checkpoint_due(checkpoint, available, signature, at, force=False):
	"""Whether a pair should be attempted at `at`.

	Blocked pairs are not retried merely because time passed; changing the
	mapping signature (including resolving an overlap/safety error) or a manual
	force makes them eligible again. Unmapped pairs retry daily or as soon as
	the mapping changes. Failed API pushes retry with backoff or immediately
	when the stock value changed.
	"""
	if force:
		return True
	if checkpoint is None:
		return True
	if _text(_get(checkpoint, "config_signature")) != signature:
		return True
	status = _text(_get(checkpoint, "status"))
	if status == "Blocked":
		return False
	if status == "Success":
		return (
			cint(_get(checkpoint, "last_pushed_quantity")) != available
			or cint(_get(checkpoint, "last_erp_quantity")) != available
		)
	if status == "Failed" and cint(_get(checkpoint, "last_erp_quantity")) != available:
		return True
	next_retry = _get(checkpoint, "next_retry_on")
	if not next_retry:
		return True
	try:
		return get_datetime(next_retry) <= at
	except Exception:
		return True


def _failure_delay_minutes(failure_count, unmapped=False):
	if unmapped:
		return UNMAPPED_RETRY_MINUTES
	delay = RETRY_BASE_MINUTES
	attempts = max(1, cint(failure_count))
	for _ in range(min(attempts - 1, 16)):
		delay *= 2
		if delay >= RETRY_MAX_MINUTES:
			return RETRY_MAX_MINUTES
	return min(delay, RETRY_MAX_MINUTES)


# ---------------------------------------------------------------------------
# Mapping guardrails
# ---------------------------------------------------------------------------
def _leaf_warehouses(warehouse):
	"""A leaf warehouse only; group warehouses are expanded to their leaves."""
	if not warehouse:
		return []
	meta = frappe.db.get_value("Warehouse", warehouse, ["is_group"], as_dict=True)
	if not meta:
		return []
	if not meta.is_group:
		return [warehouse]
	from frappe.utils.nestedset import get_descendants_of

	return list(get_descendants_of("Warehouse", warehouse)) + [warehouse]


def _mapping_plan(cfg: StoreConfig):
	"""Resolve active mappings, detecting unsafe overlaps and bad configuration.

	Returns `(active_mappings, configuration_issues)`. Each active mapping has
	its own `blocked_reason` when it must not be used for automatic pushes.
	One Shopify location mapped more than once, or two locations of the same
	company sharing any leaf ERPNext warehouse, is ambiguous: publishing stock
	to both would duplicate availability. Safety-stock validation is also
	closed here.
	"""
	active = []
	issues = []
	for company_cfg in cfg.companies:
		if not company_cfg.enabled:
			continue
		for index, mapping in enumerate(cfg.store.warehouse_mapping or []):
			if _text(_get(mapping, "company")) != company_cfg.company:
				continue
			location_id = _text(_get(mapping, "shopify_location_id"))
			warehouse = _text(_get(mapping, "warehouse"))
			base = {
				"mapping_key": f"{company_cfg.company}|{index}|{location_id}|{warehouse}",
				"company": company_cfg.company,
				"location_id": location_id,
				"warehouse": warehouse,
				"safety_stock": 0.0,
				"blocked_reason": "",
				"leaves": [],
			}
			if not location_id or not warehouse:
				issues.append(
					{
						**base,
						"reason": "warehouse mapping needs both a Shopify location and an ERPNext warehouse",
					}
				)
				continue
			try:
				base["safety_stock"] = _mapping_safety_stock(mapping)
			except InventoryConfigError as exc:
				base["blocked_reason"] = str(exc)
			base["leaves"] = _leaf_warehouses(warehouse)
			if not base["leaves"]:
				issues.append({**base, "reason": f"warehouse {warehouse} has no leaf warehouse to publish"})
				continue
			active.append(base)

	# One Shopify location mapped to more than one warehouse.
	by_location = {}
	for mapping in active:
		by_location.setdefault(mapping["location_id"], []).append(mapping)
	for location_id, rows in by_location.items():
		if len(rows) > 1:
			reason = (
				f"Shopify location {location_id} is mapped to multiple warehouses "
				f"({', '.join(m['warehouse'] for m in rows)}); refusing duplicate stock publication"
			)
			for mapping in rows:
				_add_block(mapping, reason)

	# Two locations of one company sharing an ERPNext leaf warehouse.
	for index, left in enumerate(active):
		for right in active[index + 1 :]:
			if left["company"] != right["company"]:
				continue
			common = sorted(set(left["leaves"]) & set(right["leaves"]))
			if not common:
				continue
			reason = (
				f"warehouse overlap for locations {left['location_id']} and "
				f"{right['location_id']} ({', '.join(common)}); refusing duplicate stock publication"
			)
			_add_block(left, reason)
			_add_block(right, reason)
	return active, issues


def _add_block(mapping, reason):
	if reason in mapping["blocked_reason"]:
		return
	mapping["blocked_reason"] = (
		f"{mapping['blocked_reason']}; {reason}" if mapping["blocked_reason"] else reason
	)


# ---------------------------------------------------------------------------
# Checkpoints and mapped stock
# ---------------------------------------------------------------------------
def _load_checkpoints(store: str):
	rows = frappe.get_all(
		CHECKPOINT_DOCTYPE,
		filters={"store": store},
		fields=[
			"name",
			"checkpoint_key",
			"store",
			"company",
			"item_code",
			"item_map",
			"variant_id",
			"inventory_item_id",
			"location_id",
			"warehouse",
			"safety_stock",
			"status",
			"last_attempt_on",
			"last_success_on",
			"last_erp_quantity",
			"last_pushed_quantity",
			"last_bin_on",
			"failure_count",
			"next_retry_on",
			"last_error",
			"last_note",
			"config_signature",
		],
		limit=100000,
	)
	checkpoints = {}
	for row in rows or []:
		name = _text(_get(row, "checkpoint_key")) or _text(_get(row, "name"))
		if name:
			checkpoints[name] = dict(row) if isinstance(row, dict) else dict(row.as_dict())
	return checkpoints


def _has_due_retry(store: str, at=None):
	at = at or now()
	rows = frappe.get_all(
		CHECKPOINT_DOCTYPE,
		filters={
			"store": store,
			"status": ("in", ["Failed", "Unmapped"]),
			"next_retry_on": ("<=", at),
		},
		fields=["name"],
		limit=1,
	)
	return bool(rows)


def _checkpoint_base(cfg, row, mapping):
	return {
		"store": cfg.name,
		"company": mapping["company"],
		"item_code": _text(_get(row, "item_code")),
		"item_map": _text(_get(row, "map_name")),
		"variant_id": _text(_get(row, "variant_id")),
		"location_id": _text(mapping["location_id"]),
		"warehouse": _text(mapping["warehouse"]),
		"safety_stock": mapping.get("safety_stock") or 0.0,
	}


def _save_checkpoint(cfg, key, existing, row, mapping, values):
	"""Persist one checkpoint; `values` already contains all changing fields."""
	base = _checkpoint_base(cfg, row, mapping)
	payload = {**base, **values}
	if existing:
		frappe.db.set_value(
			CHECKPOINT_DOCTYPE,
			key,
			payload,
			update_modified=False,
		)
	else:
		doc = frappe.get_doc(
			{
				"doctype": CHECKPOINT_DOCTYPE,
				"name": key,
				"checkpoint_key": key,
				**payload,
			}
		)
		doc.insert(ignore_permissions=True)
	return key


def _success_values(row, mapping, available, clamped, signature, item_id, at, note=""):
	return {
		"status": "Success",
		"last_attempt_on": at,
		"last_success_on": at,
		"last_erp_quantity": available,
		"last_pushed_quantity": available,
		"last_bin_on": _get(row, "last_bin_on"),
		"failure_count": 0,
		"next_retry_on": None,
		"last_error": None,
		"last_note": note or _clamp_note(clamped),
		"config_signature": signature,
		"variant_id": _text(_get(row, "variant_id")),
		"inventory_item_id": _text(item_id),
	}


def _failure_values(
	existing,
	row,
	mapping,
	available,
	clamped,
	signature,
	item_id,
	error,
	at,
	blocked=False,
	note="",
):
	status = "Blocked" if blocked else ("Unmapped" if isinstance(error, InventoryUnmapped) else "Failed")
	previous_count = cint(_get(existing, "failure_count"))
	failure_count = 1 if blocked else previous_count + 1
	next_retry = None
	if not blocked:
		next_retry = add_to_date(
			at, minutes=_failure_delay_minutes(failure_count, unmapped=status == "Unmapped")
		)
	return {
		"status": status,
		"last_attempt_on": at,
		"last_success_on": _get(existing, "last_success_on"),
		"last_erp_quantity": available,
		"last_pushed_quantity": cint(_get(existing, "last_pushed_quantity")),
		"last_bin_on": _get(row, "last_bin_on"),
		"failure_count": failure_count,
		"next_retry_on": next_retry,
		"last_error": str(error)[:5000],
		"last_note": note or _clamp_note(clamped),
		"config_signature": signature,
		"variant_id": _text(_get(row, "variant_id")),
		"inventory_item_id": _text(item_id) or _text(_get(existing, "inventory_item_id")),
	}


def _clamp_note(clamped):
	return "negative availability clamped to 0" if clamped else ""


def _mapped_items(store: str, warehouses, limit: int = MAX_ITEMS_PER_LOCATION):
	"""Every mapped item with stock in these warehouses, regardless of timestamps.

	Filtering by changed quantities/checkpoints now happens in Python, so a
	manual comparison or a changed safety stock is never hidden by an old
	`Bin.modified` timestamp.
	"""
	if not warehouses:
		return []
	placeholders = ", ".join(["%s"] * len(warehouses))
	rows = frappe.db.sql(
		f"""
		select m.name as map_name, m.item_code, m.variant_id, m.inventory_item_id,
		       sum(b.actual_qty) as actual_qty,
		       sum(b.reserved_qty) as reserved_qty,
		       count(b.name) as bin_count,
		       max(b.modified) as last_bin_on,
		       case when i.name is null then 0 else 1 end as item_exists,
		       ifnull(i.is_stock_item, 0) as item_is_stock,
		       ifnull(i.has_variants, 0) as item_has_variants,
		       max(i.disabled) as item_disabled
		from `tab{ITEM_MAP_DOCTYPE}` m
		left join `tabItem` i on i.name = m.item_code
		left join `tabBin` b on b.item_code = m.item_code
		     and b.warehouse in ({placeholders})
		where m.store = %s
		  and m.item_code is not null and m.item_code != ''
		group by m.name, m.item_code, m.variant_id, m.inventory_item_id,
		         i.name, i.is_stock_item, i.has_variants
		order by m.name
		""",
		tuple(list(warehouses) + [store]),
		as_dict=True,
	)
	return list(rows or [])


def _changed_items(store: str, warehouses):
	"""Compatibility wrapper; all mapped rows are candidates now."""
	return _mapped_items(store, warehouses)


def _inventory_item_id(cfg, client, variant_id, item_code, mapping=None, cache=True):
	"""Resolve a variant's Shopify inventory_item_id, optionally caching it.

	Missing/blank variant or Shopify returning no inventory item id is an
	explicit unmapped state, never a silent "nothing to push". A network/API
	error propagates so the checkpoint records a retryable failure instead of
	being stamped successful.
	"""
	variant_id = _text(variant_id)
	if not variant_id:
		raise InventoryUnmapped(f"item {item_code or '(unknown)'} has no Shopify variant mapping")
	try:
		variant = client.variant(variant_id)
	except ShopifyBudgetExhausted:
		raise
	except ShopifyClientError as exc:
		raise ShopifyClientError(
			f"could not load Shopify variant {variant_id} for item {item_code or '(unknown)'}: {exc}"
		) from exc
	inventory_item_id = _text(_get(variant, "inventory_item_id"))
	if not inventory_item_id:
		raise InventoryUnmapped(
			f"Shopify variant {variant_id} for item {item_code or '(unknown)'} has no inventory_item_id"
		)
	if cache and item_code:
		name = frappe.db.get_value(
			ITEM_MAP_DOCTYPE,
			{"store": cfg.name, "item_code": item_code, "variant_id": str(variant_id)},
			"name",
		)
		if name:
			frappe.db.set_value(
				ITEM_MAP_DOCTYPE, name, "inventory_item_id", inventory_item_id, update_modified=False
			)
	return inventory_item_id


# ---------------------------------------------------------------------------
# Push
# ---------------------------------------------------------------------------
def push_inventory(cfg: StoreConfig, run: Run, force: bool = False):
	"""Push changed/retry-due item/location pairs for one store.

	`force=True` is the manual "push all now" path: it bypasses the frequency
	gate, retry backoff and unchanged-value skips, but never bypasses overlap,
	unmapped, negative-stock or safety-stock protections. Individual location
	failures are isolated; a request-budget exhaustion is propagated after the
	completed checkpoint updates are committed.
	"""
	if not cfg.enabled or not cfg.push_enabled or not cfg.push_inventory or cfg.dry_run:
		return 0

	if not force and not _due(cfg) and not _has_due_retry(cfg.name):
		return 0

	client = ShopifyClient(cfg, budget=run.budget if run else RequestBudget(cfg.request_budget))
	checkpoints = _load_checkpoints(cfg.name)
	active, issues = _mapping_plan(cfg)
	started = now()
	pushed = 0
	checked = 0
	failed = 0
	updates = 0

	for issue in issues:
		_report_run_failure(run, "inventory mapping", issue["reason"], "Shopify Store", cfg.name)
		log_error(
			"Shopify: inventory mapping invalid",
			f"{cfg.name} / {issue['reason']}",
		)

	try:
		for mapping in active:
			rows = _mapped_items(cfg.name, mapping["leaves"])
			if mapping["blocked_reason"]:
				blocked_reported = False
				for row in rows:
					checked += 1
					if _record_blocked(
						cfg,
						checkpoints,
						row,
						mapping,
						started,
						report=not blocked_reported,
						run=run,
					):
						updates += 1
						blocked_reported = True
				if updates and updates % 25 == 0:
					frappe.db.commit()
				continue

			for row in rows:
				checked += 1
				key = _checkpoint_key(cfg.name, _text(_get(row, "map_name")), mapping["location_id"])
				existing = checkpoints.get(key)
				signature = _config_signature(
					mapping["company"],
					mapping["warehouse"],
					mapping["location_id"],
					mapping["safety_stock"],
					_get(row, "variant_id"),
				)
				try:
					available, clamped, note = _availability_for_row(row, mapping["safety_stock"])
				except InventorySyncError as exc:
					# Missing item proof, non-stock/template mappings and corrupt
					# stock values are isolated failures, never a silent zero.
					_record_failure(
						cfg, checkpoints, key, existing, row, mapping, 0, False,
						signature, "", exc, started, run,
					)
					failed += 1
					updates += 1
					if updates % 25 == 0:
						frappe.db.commit()
					continue

				if not _checkpoint_due(existing, available, signature, started, force=force):
					continue

				item_id = _text(_get(row, "inventory_item_id"))
				try:
					if not item_id:
						item_id = _inventory_item_id(
							cfg,
							client,
							_get(row, "variant_id"),
							_get(row, "item_code"),
							mapping,
						)
					client.post(
						"inventory_levels/set.json",
						{
							"location_id": str(mapping["location_id"]),
							"inventory_item_id": str(item_id),
							"available": available,
						},
					)
				except ShopifyBudgetExhausted:
					raise
				except Exception as exc:
					_record_failure(
						cfg, checkpoints, key, existing, row, mapping, available, clamped,
						signature, item_id, exc, started, run, note=note,
					)
					failed += 1
					updates += 1
					if updates % 25 == 0:
						frappe.db.commit()
					continue

				values = _success_values(row, mapping, available, clamped, signature, item_id, started, note=note)
				if _write_checkpoint(cfg, checkpoints, key, existing, row, mapping, values):
					pushed += 1
					updates += 1
					if updates % 25 == 0:
						frappe.db.commit()

		frappe.db.commit()
	except ShopifyBudgetExhausted:
		frappe.db.commit()
		raise

	set_values(STORE_DOCTYPE, cfg.name, {"last_inventory_push_on": now()}, commit=True)
	if run:
		run.bump("inventory_pushed", pushed)
		run.note(f"inventory checked {checked}, failed {failed}, updated {updates}")
	return pushed


def _write_checkpoint(cfg, checkpoints, key, existing, row, mapping, values):
	try:
		_save_checkpoint(cfg, key, existing, row, mapping, values)
	except Exception:
		# The API accepted the level, but the checkpoint could not persist. It
		# will be re-verified/re-pushed next run; mark this pair failed for this
		# run rather than pretending progress was recorded.
		log_error(
			"Shopify: inventory checkpoint save failed",
			f"{cfg.name} / {mapping['location_id']} / {_get(row, 'item_code')}\n"
			+ str(frappe.get_traceback()),
		)
		return False
	checkpoints[key] = {**(existing or {}), **values}
	return True


def _record_failure(
	cfg,
	checkpoints,
	key,
	existing,
	row,
	mapping,
	available,
	clamped,
	signature,
	item_id,
	error,
	at,
	run,
	note="",
):
	values = _failure_values(
		existing, row, mapping, available, clamped, signature, item_id, error, at,
		note=note,
	)
	try:
		_save_checkpoint(cfg, key, existing, row, mapping, values)
		checkpoints[key] = {**(existing or {}), **values}
	except Exception:
		log_error(
			"Shopify: inventory failure checkpoint save failed",
			f"{cfg.name} / {mapping['location_id']} / {_get(row, 'item_code')}\n"
			+ str(frappe.get_traceback()),
		)
	log_error(
		"Shopify: inventory push failed",
		f"{cfg.name} / {mapping['location_id']} / {_get(row, 'item_code')}: {error}",
	)
	_report_run_failure(run, "inventory", error, "Item", _get(row, "item_code"))


def _record_blocked(cfg, checkpoints, row, mapping, at, report=False, run=None):
	key = _checkpoint_key(cfg.name, _text(_get(row, "map_name")), mapping["location_id"])
	existing = checkpoints.get(key)
	signature = _config_signature(
		mapping["company"],
		mapping["warehouse"],
		mapping["location_id"],
		mapping["safety_stock"],
		_get(row, "variant_id"),
		blocked_reason=mapping["blocked_reason"],
	)
	if (
		existing
		and _text(_get(existing, "status")) == "Blocked"
		and _text(_get(existing, "config_signature")) == signature
	):
		return False
	try:
		available, clamped, note = _availability_for_row(row, mapping["safety_stock"])
	except InventorySyncError:
		available, clamped, note = 0, False, ""
	values = _failure_values(
		existing,
		row,
		mapping,
		available,
		clamped,
		signature,
		_get(row, "inventory_item_id"),
		InventoryBlocked(mapping["blocked_reason"]),
		at,
		blocked=True,
		note=note,
	)
	_save_checkpoint(cfg, key, existing, row, mapping, values)
	checkpoints[key] = {**(existing or {}), **values}
	if report:
		message = f"location {mapping['location_id']}: {mapping['blocked_reason']}"
		log_error("Shopify: inventory mapping blocked", f"{cfg.name} / {message}")
		_report_run_failure(run, "inventory mapping", message, "Shopify Store", cfg.name)
	return True


def _report_run_failure(run, step, error, reference_doctype=None, reference_name=None):
	if not run:
		return
	try:
		if reference_doctype and reference_name:
			run.fail(step, error, reference_doctype, reference_name)
		else:
			run.fail(step, error)
	except TypeError:
		run.fail(step, error)


# ---------------------------------------------------------------------------
# Schedule / manual comparison
# ---------------------------------------------------------------------------
def _due(cfg: StoreConfig) -> bool:
	minutes = cint(cfg.store.inventory_sync_frequency) or 60
	last = get_datetime(cfg.store.last_inventory_push_on) if cfg.store.last_inventory_push_on else None
	if not last or last.year <= 1970:
		return True
	return now_datetime() >= add_to_date(last, minutes=minutes)


def compare_inventory(store, client=None, run=None):
	"""Read-only full comparison of ERPNext availability against Shopify levels.

	Returns a summary dict with `checked`, `matched`, `mismatches`, `missing`,
	`unmapped`, `blocked`, `failed`, `issues` and per-pair `rows`. It never
	writes a checkpoint or mapping. A missing inventory item id or variant is
	reported as unmapped rather than silently skipped. Request budget
	exhaustion propagates to the caller.
	"""
	cfg = store if not isinstance(store, str) else StoreConfig(store)
	if not cfg.enabled:
		return {
			"store": cfg.name,
			"checked": 0,
			"matched": 0,
			"mismatches": 0,
			"missing": 0,
			"unmapped": 0,
			"blocked": 0,
			"failed": 0,
			"issues": [],
			"rows": [],
		}
	client = client or ShopifyClient(cfg, budget=run.budget if run else RequestBudget(cfg.request_budget))
	active, issues = _mapping_plan(cfg)
	summary = {
		"store": cfg.name,
		"checked": 0,
		"matched": 0,
		"mismatches": 0,
		"missing": 0,
		"unmapped": 0,
		"blocked": 0,
		"failed": 0,
		"issues": issues,
		"rows": [],
	}

	for mapping in active:
		rows = _mapped_items(cfg.name, mapping["leaves"])
		if mapping["blocked_reason"]:
			for row in rows:
				summary["checked"] += 1
				summary["blocked"] += 1
				summary["rows"].append(
					{
						**_comparison_row(row, mapping),
						"status": "blocked",
						"reason": mapping["blocked_reason"],
					}
				)
			continue

		ready = []
		for row in rows:
			summary["checked"] += 1
			base = _comparison_row(row, mapping)
			try:
				available, clamped, note = _availability_for_row(row, mapping["safety_stock"])
			except InventoryUnmapped as exc:
				summary["unmapped"] += 1
				summary["rows"].append({**base, "status": "unmapped", "reason": str(exc)})
				continue
			except InventoryConfigError as exc:
				summary["failed"] += 1
				summary["rows"].append({**base, "status": "error", "reason": str(exc)})
				continue
			base["erp_available"] = available
			base["clamped"] = clamped
			if note:
				base["note"] = note
			item_id = _text(_get(row, "inventory_item_id"))
			try:
				if not item_id:
					item_id = _inventory_item_id(
						cfg,
						client,
						_get(row, "variant_id"),
						_get(row, "item_code"),
						mapping,
						cache=False,
					)
			except InventoryUnmapped as exc:
				summary["unmapped"] += 1
				summary["rows"].append({**base, "status": "unmapped", "reason": str(exc)})
				continue
			except ShopifyBudgetExhausted:
				raise
			except ShopifyClientError as exc:
				summary["failed"] += 1
				summary["rows"].append({**base, "status": "error", "reason": str(exc)})
				_report_run_failure(run, "inventory compare", exc, "Item", _get(row, "item_code"))
				continue
			base["inventory_item_id"] = item_id
			ready.append((base, item_id, available))

		for offset in range(0, len(ready), COMPARE_BATCH_SIZE):
			batch = ready[offset : offset + COMPARE_BATCH_SIZE]
			ids = [item_id for _, item_id, _ in batch]
			try:
				response = client.get(
					"inventory_levels.json",
					params={
						"location_ids": str(mapping["location_id"]),
						"inventory_item_ids": ",".join(ids),
					},
				) or {}
			except ShopifyBudgetExhausted:
				raise
			except ShopifyClientError as exc:
				for base, _, _ in batch:
					summary["failed"] += 1
					summary["rows"].append({**base, "status": "error", "reason": str(exc)})
				_report_run_failure(run, "inventory compare", exc, "Shopify Store", cfg.name)
				continue
			remote = {}
			for level in response.get("inventory_levels") or []:
				remote[(str(level.get("inventory_item_id")), str(level.get("location_id")))] = level.get(
					"available"
				)
			for base, item_id, available in batch:
				remote_available = remote.get((str(item_id), str(mapping["location_id"])))
				if remote_available is None:
					summary["mismatches"] += 1
					summary["missing"] += 1
					summary["rows"].append(
						{**base, "status": "missing", "reason": "Shopify returned no inventory level for this pair"}
					)
					continue
				remote_available = cint(remote_available)
				base["shopify_available"] = remote_available
				base["difference"] = available - remote_available
				if remote_available == available:
					summary["matched"] += 1
					summary["rows"].append({**base, "status": "matched"})
				else:
					summary["mismatches"] += 1
					summary["rows"].append({**base, "status": "mismatch"})
	if run:
		run.note(
			f"inventory compare checked {summary['checked']}, matched {summary['matched']}, "
			f"mismatches {summary['mismatches']}, unmapped {summary['unmapped']}, "
			f"blocked {summary['blocked']}, failed {summary['failed']}"
		)
	return summary


def _comparison_row(row, mapping):
	return {
		"item_code": _get(row, "item_code"),
		"variant_id": _text(_get(row, "variant_id")),
		"inventory_item_id": _text(_get(row, "inventory_item_id")),
		"location_id": mapping["location_id"],
		"warehouse": mapping["warehouse"],
		"safety_stock": mapping["safety_stock"],
	}


# ---------------------------------------------------------------------------
# Locations helper (used by the "Fetch Shopify Locations" button)
# ---------------------------------------------------------------------------
def fetch_locations(store: str):
	"""Read the shop's locations; does not write the mapping table."""
	cfg = StoreConfig(store)
	client = ShopifyClient(cfg)
	return [
		{
			"id": str(location.get("id")),
			"name": location.get("name"),
			"active": bool(location.get("active")),
			"city": location.get("city"),
			"country": location.get("country_name") or location.get("country_code"),
		}
		for location in client.locations()
	]


def probe_inventory(store: str):
	"""Dry check used by `api.test_connection`: how many pairs need pushing."""
	cfg = StoreConfig(store)
	active, issues = _mapping_plan(cfg)
	checkpoints = _load_checkpoints(cfg.name)
	at = now_datetime()
	result = {}
	for company_cfg in cfg.companies:
		company_mappings = [m for m in active if m["company"] == company_cfg.company]
		company_issues = [i for i in issues if i["company"] == company_cfg.company]
		due = 0
		unmapped = 0
		for mapping in company_mappings:
			if mapping["blocked_reason"]:
				continue
			for row in _mapped_items(cfg.name, mapping["leaves"]):
				try:
					available, _, _ = _availability_for_row(row, mapping["safety_stock"])
				except InventoryUnmapped:
					unmapped += 1
					due += 1
					continue
				except InventoryConfigError:
					due += 1
					continue
				item_id = _text(_get(row, "inventory_item_id"))
				if not item_id and not _text(_get(row, "variant_id")):
					unmapped += 1
				signature = _config_signature(
					mapping["company"],
					mapping["warehouse"],
					mapping["location_id"],
					mapping["safety_stock"],
					_get(row, "variant_id"),
				)
				key = _checkpoint_key(cfg.name, _text(_get(row, "map_name")), mapping["location_id"])
				if _checkpoint_due(checkpoints.get(key), available, signature, at):
					due += 1
		result[company_cfg.company] = {
			"locations": len(company_mappings) + len(company_issues),
			"changed_items": due,
			"blocked_mappings": sum(1 for m in company_mappings if m["blocked_reason"]),
			"unmapped_items": unmapped,
			"configuration_issues": [issue["reason"] for issue in company_issues],
		}
	return result
