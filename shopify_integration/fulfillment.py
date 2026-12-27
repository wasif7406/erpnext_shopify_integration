"""Shopify fulfillment -> ERPNext Delivery Note.

Only created when the store's `Create Delivery Notes` toggle is on, exactly like
the legacy connector. One Delivery Note per Shopify fulfillment, deduplicated on
`(store, shopify_fulfillment_id)`, with the warehouse resolved from the Shopify
location mapping (a store can ship from different warehouses per company).
"""

import frappe
from frappe.utils import getdate, nowdate

from .client import ShopifyClient
from .config import StoreConfig, config, naming_series, warehouse_for
from .constants import (
	FULFILLMENT_ID_FIELD,
	ORDER_ID_FIELD,
	ORDER_NOTE_FIELD,
	ORDER_NUMBER_FIELD,
	ORDER_STATUS_FIELD,
	STORE_FIELD,
)
from .exceptions import ShopifyConfigError
from .fulfillment_rules import (
	FulfillmentRuleError,
	is_shipped_fulfillment,
	plan_delivery_items,
	plan_push_lines,
	resolve_location,
)
from .order_policy import downstream_allowed
from .payloads import order_note
from .product import get_item_code
from .utils import Run, log_error, now, site_datetime


def _row_get(row, key, default=None):
	"""Read either a Frappe child document or a plain mapping."""
	if hasattr(row, "get"):
		return row.get(key, default)
	return getattr(row, key, default)


def _allowed(cfg, so, outbound=False, run=None):
	"""Ownership policy, checked immediately before inbound work or an outbound push."""
	allowed = bool(downstream_allowed(cfg, so, outbound=True) if outbound else downstream_allowed(cfg, so))
	if not allowed and run:
		action = "fulfillment push" if outbound else "Shopify document creation"
		run.note(f"{so.name}: {action} skipped by order processing policy")
	return allowed


def _so_item_rows(so):
	rows = []
	for item in getattr(so, "items", []) or []:
		rows.append(
			{
				"name": str(_row_get(item, "name") or ""),
				"item_code": str(_row_get(item, "item_code") or ""),
				"line_id": str(_row_get(item, "shopify_line_item_id") or ""),
			}
		)
	return rows


def _mapped_order(cfg, order):
	"""Shopify order lines with their ERPNext item mapping resolved for matching."""
	lines = []
	for raw in order.get("line_items") or []:
		line = dict(raw)
		line["item_code"] = get_item_code(cfg, raw) or ""
		lines.append(line)
	return {
		"line_items": lines,
		"fulfillments": order.get("fulfillments") or [],
	}


def find_delivery_note(cfg: StoreConfig, fulfillment_id):
	if not fulfillment_id:
		return None
	for store_filter in (cfg.name, ("is", "not set")):
		name = frappe.db.get_value(
			"Delivery Note",
			{FULFILLMENT_ID_FIELD: str(fulfillment_id), STORE_FIELD: store_filter, "docstatus": ("!=", 2)},
			"name",
			order_by="creation desc",
		)
		if name:
			return name
	return None


def ensure_delivery_notes(cfg: StoreConfig, so, order: dict, run: Run | None = None):
	if not cfg.enabled or not cfg.pull_enabled or not cfg.create_delivery_note or cfg.dry_run:
		return []
	if so.docstatus != 1:
		return []
	if not _allowed(cfg, so, run=run):
		return []

	created = []
	for fulfillment in order.get("fulfillments") or []:
		if not is_shipped_fulfillment(fulfillment):
			continue
		name = ensure_delivery_note(cfg, so, order, fulfillment, run=run)
		if name:
			created.append(name)
	return created


def ensure_delivery_note(cfg: StoreConfig, so, order: dict, fulfillment: dict, run=None):
	if not cfg.enabled or not cfg.pull_enabled or not cfg.create_delivery_note or cfg.dry_run:
		return None
	if so.docstatus != 1 or not is_shipped_fulfillment(fulfillment) or not _allowed(cfg, so, run=run):
		return None
	fulfillment_id = fulfillment.get("id")
	if not fulfillment_id:
		return None
	if find_delivery_note(cfg, fulfillment_id):
		return None

	from frappe.utils.synchronization import LockTimeoutError, filelock

	try:
		# Two different Shopify fulfillments for one order must not both read
		# the same pending quantity and each submit a Delivery Note for it.
		with filelock(f"shopify-dn-order-{cfg.name}-{so.name}", timeout=0):
			reload = getattr(so, "reload", None)
			if callable(reload):
				reload()
			if so.docstatus != 1 or not _allowed(cfg, so, run=run):
				return None
			if find_delivery_note(cfg, fulfillment_id):
				return None
			return _create_delivery_note(cfg, so, order, fulfillment, run=run)
	except LockTimeoutError:
		return None


def _create_delivery_note(cfg: StoreConfig, so, order, fulfillment, run=None):
	from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note

	company_cfg = cfg.company_config(so.company)
	location_id = fulfillment.get("location_id")
	warehouse = warehouse_for(cfg, company_cfg, location_id)

	try:
		dn = make_delivery_note(so.name, ignore_permissions=True)
	except Exception as exc:
		# Nothing left to deliver (already covered by another DN) is not an error.
		log_error(
			"Shopify: delivery note could not be created",
			f"{cfg.name} / {so.name} / fulfillment {fulfillment.get('id')}\n{exc}",
			"Sales Order",
			so.name,
		)
		return None

	dn.set(ORDER_ID_FIELD, str(order.get("id")))
	dn.set(ORDER_NUMBER_FIELD, str(order.get("name") or ""))
	dn.set(ORDER_STATUS_FIELD, (order.get("financial_status") or "").strip())
	dn.set(ORDER_NOTE_FIELD, order_note(order))
	dn.set(FULFILLMENT_ID_FIELD, str(fulfillment.get("id")))
	dn.set(STORE_FIELD, cfg.name)
	dn.naming_series = naming_series(company_cfg, "Delivery Note")
	dn.set_posting_time = 1
	dn.posting_date = _posting_date(fulfillment)
	dn.flags.ignore_mandatory = True
	dn.flags.ignore_permissions = True
	# This DN came *from* Shopify; never push it back as a fulfillment.
	dn.flags.from_shopify = True

	dn.items = _fulfillment_items(
		cfg,
		dn.items,
		fulfillment.get("line_items") or [],
		warehouse,
		so_items=_so_item_rows(so),
		run=run,
	)

	if not dn.items:
		return None

	try:
		dn.insert(ignore_permissions=True, ignore_mandatory=True)
		dn.submit()
	except Exception:
		frappe.db.rollback()
		raise

	frappe.db.commit()
	if run:
		run.bump("delivery_notes_created")

	return dn.name


def _posting_date(fulfillment):
	parsed = site_datetime(fulfillment.get("created_at"))
	return parsed.date() if parsed else getdate(nowdate())


def _fulfillment_items(cfg: StoreConfig, dn_items, fulfillment_items, warehouse, so_items=None, run=None):
	"""Select exactly the pending rows this fulfillment shipped, safely.

	Shopify line-item ids are authoritative. SKU/item-code matching is only a
	unique fallback for legacy Sales Order lines without a stored id. Empty
	fulfilment lines, ambiguous matches and duplicate lines are refused; a
	positive requested quantity is capped at the pending amount so Shopify can
	never over-ship what PostEx (or another DN) already delivered.
	"""
	so_meta = {str(row.get("name") or ""): row for row in (so_items or [])}
	pending = []
	for index, item in enumerate(dn_items or []):
		so_detail = str(_row_get(item, "so_detail") or "")
		line_id = str(_row_get(item, "shopify_line_item_id") or "")
		if not line_id and so_detail:
			line_id = str((so_meta.get(so_detail) or {}).get("line_id") or "")
		pending.append(
			{
				"index": index,
				"item_code": _row_get(item, "item_code"),
				"pending_qty": _row_get(item, "qty"),
				"line_id": line_id,
			}
		)

	lines = []
	for raw in fulfillment_items or []:
		lines.append(
			{
				"line_id": _row_get(raw, "id"),
				"item_code": get_item_code(cfg, raw) or "",
				"quantity": _row_get(raw, "quantity"),
			}
		)
	plan = plan_delivery_items(pending, lines)
	by_index = {row["index"]: row for row in plan}
	kept = []
	for index, item in enumerate(dn_items or []):
		planned = by_index.get(index)
		if not planned:
			continue
		item.qty = planned["quantity"]
		item.warehouse = warehouse
		kept.append(item)
		if planned["clamped"] and run:
			run.note(
				f"{_row_get(item, 'item_code', '')}: Shopify fulfillment requested {planned['requested_qty']:g}, "
				f"capped to pending {planned['quantity']:g} to prevent over-delivery"
			)
	return kept


# ---------------------------------------------------------------------------
# Push: ERPNext Delivery Note -> Shopify fulfillment (opt-in)
# ---------------------------------------------------------------------------
def enqueue_delivery_note_push(doc, method=None):
	"""Document hook: queue the Shopify push only after the DN commits.

	The hook runs inside the Delivery Note's submit transaction. It must not
	read and act on that uncommitted document, commit/rollback the caller's
	transaction or call Shopify synchronously: queue a worker that reloads the
	committed Delivery Note and rechecks every eligibility condition there.
	"""
	try:
		if (
			doc.docstatus != 1
			or getattr(doc.flags, "from_shopify", False)
			or _row_get(doc, FULFILLMENT_ID_FIELD)
			or _row_get(doc, "is_return")
		):
			return
		frappe.enqueue(
			"shopify_integration.fulfillment.run_delivery_note_push",
			queue="short",
			enqueue_after_commit=True,
			delivery_note=doc.name,
		)
	except Exception:
		# Enqueue/log failure must never abort the ERPNext stock movement.
		try:
			log_error(
				"Shopify: could not queue fulfillment push",
				f"{getattr(doc, 'name', '')}\n{frappe.get_traceback()}",
				"Delivery Note",
				getattr(doc, "name", None),
			)
		except Exception:
			pass


def run_delivery_note_push(delivery_note):
	"""Post-commit worker: reload the committed DN, then run the guarded push."""
	if not delivery_note:
		return
	try:
		doc = frappe.get_doc("Delivery Note", delivery_note)
	except Exception:
		return
	if doc.docstatus != 1 or _row_get(doc, "is_return") or getattr(doc.flags, "from_shopify", False):
		return
	if _row_get(doc, FULFILLMENT_ID_FIELD):
		return
	push_delivery_note(doc)


def push_delivery_note(doc, method=None):
	"""Mark the Shopify order fulfilled when a committed Delivery Note is pushed.

	Off by default (`Push Fulfillment from Delivery Note`). It is deliberately
	defensive: a Shopify error is logged and never blocks the Delivery Note,
	because the ERPNext stock movement is the source of truth.
	"""
	if getattr(doc.flags, "from_shopify", False) or _row_get(doc, FULFILLMENT_ID_FIELD):
		return
	if doc.docstatus != 1 or _row_get(doc, "is_return"):
		return

	from frappe.utils.synchronization import LockTimeoutError, filelock

	so = None
	try:
		sales_order = _sales_order_of(doc)
		if not sales_order:
			return
		so = frappe.get_doc("Sales Order", sales_order)
		if so.docstatus != 1:
			return

		store_name = so.get(STORE_FIELD) or _row_get(doc, STORE_FIELD)
		if not store_name:
			return

		cfg = StoreConfig(store_name)
		if not cfg.enabled or not cfg.push_enabled or not cfg.push_fulfillment or cfg.dry_run:
			return
		if not _allowed(cfg, so, outbound=True):
			return
		order_id = so.get(ORDER_ID_FIELD)
		if not order_id:
			return

		# Serialize by Shopify order, not only by Delivery Note: two DNs for
		# one order must not both read the same remaining Shopify quantity and
		# push twice. Re-check the claimed fulfillment id inside the lock.
		with filelock(f"shopify-push-order-{cfg.name}-{order_id}", timeout=0):
			if _row_get(doc, FULFILLMENT_ID_FIELD) or frappe.db.get_value(
				"Delivery Note", doc.name, FULFILLMENT_ID_FIELD
			):
				return
			reload = getattr(so, "reload", None)
			if callable(reload):
				reload()
			if so.docstatus != 1 or not _allowed(cfg, so, outbound=True):
				return
			_push_delivery_note(cfg, so, doc)
	except LockTimeoutError:
		return
	except Exception:
		frappe.db.rollback()
		log_error(
			"Shopify: could not push fulfillment",
			f"{doc.name} / {getattr(so, 'name', '')}\n{frappe.get_traceback()}",
			"Delivery Note",
			doc.name,
		)


def _push_delivery_note(cfg, so, dn):
	dn_items = [
		{
			"item_code": _row_get(item, "item_code"),
			"qty": _row_get(item, "qty"),
			"so_detail": _row_get(item, "so_detail"),
		}
		for item in dn.items
	]
	if not dn_items:
		raise FulfillmentRuleError(f"Delivery Note {dn.name} has no items to push to Shopify.")

	client = ShopifyClient(cfg)
	order = client.order(so.get(ORDER_ID_FIELD))
	if not order:
		raise ShopifyConfigError(f"Shopify order {so.get(ORDER_ID_FIELD)} not found.")
	if order.get("cancelled_at"):
		return

	# Validate every line and the Shopify remaining quantity before mutating
	# anything or making the fulfillment POST. Ambiguity or over-fulfillment
	# raises for manual review instead of silently skipping or over-shipping.
	line_items = plan_push_lines(dn_items, _so_item_rows(so), _mapped_order(cfg, order))
	location_id = _location_for(cfg, so, dn)

	fulfillment = {
		"notify_customer": False,
		"line_items": [
			{"id": line["line_id"], "quantity": line["quantity"]} for line in line_items
		],
		"location_id": str(location_id),
	}
	tracking_numbers = [
		value
		for value in (dn.get("tracking_number"), dn.get("tracking_no"), dn.get("lr_no"))
		if value
	]
	if tracking_numbers:
		fulfillment["tracking_numbers"] = [str(value) for value in tracking_numbers]

	response = client.post(f"orders/{so.get(ORDER_ID_FIELD)}/fulfillments.json", {"fulfillment": fulfillment}) or {}
	saved = response.get("fulfillment") or {}
	if not saved.get("id"):
		raise FulfillmentRuleError("Shopify did not return a fulfillment id; Delivery Note remains unordered.")

	frappe.db.set_value(
		"Delivery Note",
		dn.name,
		{
			FULFILLMENT_ID_FIELD: str(saved["id"]),
			STORE_FIELD: cfg.name,
			ORDER_ID_FIELD: str(so.get(ORDER_ID_FIELD)),
			ORDER_NUMBER_FIELD: so.get(ORDER_NUMBER_FIELD) or "",
		},
		update_modified=False,
	)
	frappe.db.commit()
	_log_push_run(cfg, dn, saved)


def _sales_order_of(dn):
	names = set()
	for item in dn.items:
		name = _row_get(item, "against_sales_order")
		if not name and _row_get(item, "so_detail"):
			name = frappe.db.get_value("Sales Order Item", _row_get(item, "so_detail"), "parent")
		if name:
			names.add(str(name))
	if len(names) > 1:
		raise FulfillmentRuleError(
			f"Delivery Note {dn.name} spans multiple Sales Orders ({', '.join(sorted(names))}); "
			"one Shopify fulfillment cannot represent them."
		)
	return next(iter(names)) if names else None


def _location_for(cfg, so, dn):
	mappings = [
		{
			"warehouse": _row_get(row, "warehouse"),
			"location_id": _row_get(row, "shopify_location_id"),
		}
		for row in cfg.store.warehouse_mapping or []
		if _row_get(row, "company") == so.company
	]
	return resolve_location([_row_get(item, "warehouse") for item in dn.items], mappings)


def _log_push_run(cfg, dn, fulfillment):
	try:
		frappe.get_doc(
			{
				"doctype": "Shopify Sync Run",
				"store": cfg.name,
				"mode": "Delivery Notes",
				"trigger": "Hook",
				"status": "Success",
				"started_on": now(),
				"finished_on": now(),
				"note": f"Pushed fulfillment {fulfillment.get('id')} for {dn.name}",
			}
		).insert(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		pass


# ---------------------------------------------------------------------------
# Webhook
# ---------------------------------------------------------------------------
def handle_webhook_fulfilled(payload, store=None, request_id=None):
	cfg = config(store)
	with Run(cfg.name, mode="Delivery Notes", trigger="Webhook") as run:
		# Import/refresh owns freshness, order policy and the downstream step.
		# Calling ensure_delivery_notes again here would act on an obsolete
		# payload after import_order has already processed the current revision.
		from .order import import_order

		so, result = import_order(cfg, payload, run=run, trigger="Webhook")
		if not so:
			return {"order": payload.get("name"), "result": "sales order not available"}
	return {"order": payload.get("name"), "sales_order": so.name, "result": result}
