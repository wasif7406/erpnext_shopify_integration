"""Desk APIs for reviewing and confirming Shopify product mappings.

Preview never writes.  Bulk confirmation accepts only ready exact-SKU rows,
never overwrites an existing mapping, and commits a validated batch once.
Manual confirmation also refuses an existing owner: changing an existing
mapping stays a deliberate, explicit action in the Shopify Item Map form.
"""

import json

import frappe
from frappe import _

from . import mapping_workspace as workspace
from .constants import ITEM_MAP_DOCTYPE, STORE_DOCTYPE

MAPPING_FIELDS = (
	"name",
	"item_code",
	"product_id",
	"variant_id",
	"sku",
	"inventory_item_id",
)
ITEM_FIELDS = (
	"name",
	"item_name",
	"disabled",
	"has_variants",
	"variant_of",
	"is_sales_item",
)


def _text(value):
	return "" if value is None else str(value).strip()


def _flag(value):
	return value in (True, 1, "1", "true", "True", "yes")


def _int(value, default=0):
	try:
		return int(float(value))
	except (TypeError, ValueError):
		return default


def _require_store(store=None, write=False):
	"""Resolve the store and enforce mapping permissions, including store access."""
	if not store:
		rows = frappe.get_all(
			STORE_DOCTYPE,
			filters={"enabled": 1},
			pluck="name",
			order_by="creation asc",
			limit=1,
		)
		if not rows:
			frappe.throw(_("No enabled Shopify Store exists. Create one first."))
		store = rows[0]
	if not frappe.db.exists(STORE_DOCTYPE, store):
		frappe.throw(_("Shopify Store {0} does not exist.").format(store))
	# Match the existing catalogue picker / map_item permission model: access
	# is governed by Shopify Item Map rights (System Manager writes; Stock
	# Manager may review through the desk picker too). Do not make a mapping
	# review impossible for a role that already has Item Map read.
	if write:
		if not frappe.has_permission(ITEM_MAP_DOCTYPE, "write"):
			frappe.throw(
				_("Not permitted to change Shopify Item Map rows."), frappe.PermissionError
			)
	else:
		if not ("System Manager" in frappe.get_roles() or frappe.has_permission(ITEM_MAP_DOCTYPE, "read")):
			frappe.throw(
				_("Not permitted to read Shopify Item Map rows."), frappe.PermissionError
			)
	return store


def _mappings(store):
	return list(
		frappe.get_all(
			ITEM_MAP_DOCTYPE,
			filters={"store": store},
			fields=list(MAPPING_FIELDS),
			order_by="creation asc, name asc",
		)
		or []
	)


def _items(codes):
	"""Fetch only the Item metadata needed for the exact-SKU preview."""
	codes = sorted({_text(code) for code in codes if _text(code)})
	items = {}
	for start in range(0, len(codes), 500):
		chunk = codes[start : start + 500]
		for row in (
			frappe.get_all(
				"Item",
				filters={"name": ["in", chunk]},
				fields=list(ITEM_FIELDS),
			)
			or []
		):
			# MariaDB collations can be case-insensitive. Only an exact ERPNext
			# item code is an exact SKU match; a case variant is not auto-linked.
			items[_text(row.get("name"))] = row
	return items


def _catalogue(store, refresh=False):
	# Imported lazily so the pure preview rules and their tests do not require
	# a configured site or the Shopify HTTP client.
	from . import api
	from .config import StoreConfig

	cfg = StoreConfig(store)
	payload = api._catalogue(cfg, status=None, refresh=bool(refresh))
	return payload


def _load_preview(store, refresh=False):
	payload = _catalogue(store, refresh=refresh)
	mappings = _mappings(store)
	codes = set()
	for product in payload.get("products") or []:
		for variant in product.get("variants") or []:
			if _text(variant.get("sku")):
				codes.add(_text(variant.get("sku")))
	for mapping in mappings:
		if _text(mapping.get("item_code")):
			codes.add(_text(mapping.get("item_code")))
	items = _items(codes)
	preview = workspace.build_preview(
		payload.get("products") or [],
		mappings,
		items,
		truncated=bool(payload.get("truncated")),
	)
	preview.update(
		{
			"store": store,
			"fetched_products": len(payload.get("products") or []),
			"cached_on": payload.get("cached_on"),
		}
	)
	return preview


@frappe.whitelist()
def mapping_stores():
	"""Stores visible on the mapping workspace, including disabled stores."""
	if not ("System Manager" in frappe.get_roles() or frappe.has_permission(ITEM_MAP_DOCTYPE, "read")):
		frappe.throw(
			_("Not permitted to read Shopify Item Map rows."), frappe.PermissionError
		)
	return list(
		frappe.get_all(
			STORE_DOCTYPE,
			fields=["name", "store_name", "shop_domain", "enabled"],
			order_by="enabled desc, creation asc",
		)
		or []
	)


@frappe.whitelist()
def product_mapping_summary(store=None):
	"""Cheap local summary for a Store dashboard; no Shopify request is made."""
	store = _require_store(store, write=False)
	mappings = _mappings(store)
	variants = {
		(_text(row.get("product_id")), _text(row.get("variant_id")))
		for row in mappings
		if _text(row.get("variant_id"))
	}
	return {
		"store": store,
		"mapped_rows": len(mappings),
		"mapped_variants": len(variants),
		"mapped_templates": sum(1 for row in mappings if not _text(row.get("variant_id"))),
		"unmapped_variants": None,
		"needs_scan": True,
		"workspace_route": f"/app/shopify-product-mapping?store={store}",
	}


@frappe.whitelist()
def get_product_mapping_workspace(
	store=None,
	refresh=0,
	search="",
	category="all",
	limit=150,
	offset=0,
):
	"""Scan the cached/new catalogue and return counts plus a filtered page."""
	store = _require_store(store, write=False)
	preview = _load_preview(store, refresh=bool(_int(refresh)))
	rows = workspace.filter_rows(preview["rows"], search=search, category=category)
	limit = max(1, min(_int(limit, 150) or 150, 500))
	offset = max(0, _int(offset))
	page = rows[offset : offset + limit]
	return {
		"store": store,
		"summary": preview["summary"],
		"rows": page,
		"filtered_total": len(rows),
		"limit": limit,
		"offset": offset,
		"has_more": offset + len(page) < len(rows),
		"truncated": preview["truncated"],
		"fetched_products": preview["fetched_products"],
		"cached_on": preview["cached_on"],
		"preview_token": preview["preview_token"],
		"categories": list(workspace.CATEGORIES),
	}


def _write_lock(store):
	try:
		from frappe.utils.synchronization import filelock
	except Exception as exc:
		frappe.throw(_("Cannot open the product mapping lock: {0}").format(exc))

	try:
		return filelock(f"shopify-product-map-{store}", timeout=0)
	except Exception as exc:
		frappe.throw(_("Cannot open the product mapping lock: {0}").format(exc))


def _mapping_payload(store, row, item):
	return {
		"doctype": ITEM_MAP_DOCTYPE,
		"store": store,
		"item_code": _text(row.get("item_code")),
		"product_id": _text(row.get("product_id")),
		"variant_id": _text(row.get("variant_id")),
		"sku": _text(row.get("sku")),
		"inventory_item_id": _text(row.get("inventory_item_id")),
		"has_variants": 0,
		"variant_of": _text(item.get("variant_of")),
		"item_synced_on": frappe.utils.now_datetime(),
	}


def _insert_mappings(store, rows, conflict_message="Mapping changed while confirming. Scan again."):
	"""Validate every target, insert all in one transaction, verify every readback."""
	created = []
	try:
		for row in rows:
			product_id = _text(row.get("product_id"))
			variant_id = _text(row.get("variant_id"))
			item_code = _text(row.get("item_code"))
			sku = _text(row.get("sku"))
			if not product_id or not variant_id or not item_code:
				raise ValueError("A mapping needs product, variant and ERPNext item.")
			existing = frappe.db.get_value(
				ITEM_MAP_DOCTYPE,
				{"store": store, "product_id": product_id, "variant_id": variant_id},
				"name",
			)
			if existing:
				raise ValueError(conflict_message)
			item = frappe.db.get_value(
				"Item",
				item_code,
				["name", "disabled", "has_variants", "variant_of", "is_sales_item"],
				as_dict=True,
			)
			if not item:
				raise ValueError(f"ERPNext Item {item_code} no longer exists.")
			if _flag(item.get("disabled")) or _flag(item.get("has_variants")) or not item.get(
				"is_sales_item", 1
			):
				raise ValueError(f"ERPNext Item {item_code} is no longer eligible for mapping.")
			doc = frappe.get_doc(_mapping_payload(store, row, item))
			doc.flags.ignore_permissions = True
			doc.insert(ignore_permissions=True)
			# The unique index is the real concurrency guard. A duplicate insert
			# raises and rolls back the whole batch; never adopt someone else's row.
			if (
				doc.store != store
				or _text(doc.product_id) != product_id
				or _text(doc.variant_id) != variant_id
				or _text(doc.item_code) != item_code
				or _text(doc.sku) != sku
			):
				raise ValueError(conflict_message)
			created.append(
				{
					"name": doc.name,
					"product_id": product_id,
					"variant_id": variant_id,
					"item_code": item_code,
					"sku": sku,
				}
			)
		for row in created:
			actual = frappe.db.get_value(
				ITEM_MAP_DOCTYPE,
				{
					"store": store,
					"product_id": row["product_id"],
					"variant_id": row["variant_id"],
				},
				["name", "item_code"],
				as_dict=True,
			)
			if not actual or _text(actual.get("item_code")) != row["item_code"]:
				raise ValueError(conflict_message)
		frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		raise
	return created


@frappe.whitelist()
def confirm_exact_mappings(store, selections, preview_token=None):
	"""Confirm only explicitly selected `ready` exact-SKU rows in one batch."""
	store = _require_store(store, write=True)
	if isinstance(selections, str):
		try:
			selections = json.loads(selections)
		except ValueError as exc:
			frappe.throw(_("Invalid mapping selection payload: {0}").format(exc))
	preview_token = _text(preview_token)
	if not preview_token:
		frappe.throw(_("Scan the mapping workspace before confirming."))

	lock = _write_lock(store)
	try:
		with lock:
			# Fresh catalogue and fresh maps: a cached preview cannot authorize a
			# mapping after a SKU, item or owner changed. The file lock serialises
			# this workspace's confirmations; the unique index remains the final
			# guard against a concurrent order import creating the same key.
			preview = _load_preview(store, refresh=True)
			if preview.get("truncated"):
				frappe.throw(
					_("The Shopify catalogue is truncated. Refine the scan before confirming mappings.")
				)
			if preview_token != preview.get("preview_token"):
				frappe.throw(
					_("The catalogue, items or mappings changed since the scan. Scan again before confirming.")
				)
			try:
				rows = workspace.validate_bulk_selection(preview.get("rows") or [], selections)
			except ValueError as exc:
				frappe.throw(str(exc))
			try:
				created = _insert_mappings(store, rows)
			except Exception as exc:
				frappe.throw(_("Could not confirm mappings: {0}").format(exc))
			return {
				"store": store,
				"created": len(created),
				"mappings": created,
				"message": _("{0} exact-SKU mapping(s) created.").format(len(created)),
			}
	except Exception as exc:
		if exc.__class__.__name__ == "LockTimeoutError":
			frappe.throw(_("Another mapping confirmation is running. Try again shortly."))
		# Pass Frappe's own validation/permission messages through unchanged.
		if exc.__class__.__name__ in ("ValidationError", "PermissionError", "DoesNotExistError"):
			raise
		if isinstance(exc, ValueError):
			frappe.throw(str(exc))
		raise


@frappe.whitelist()
def confirm_manual_mapping(store, product_id, variant_id, item_code, sku=None):
	"""Map one explicitly chosen variant+item. Never replace another owner."""
	store = _require_store(store, write=True)
	product_id = _text(product_id)
	variant_id = _text(variant_id)
	item_code = _text(item_code)
	if not product_id or not variant_id or not item_code:
		frappe.throw(_("Product, variant and ERPNext item are required."))
	lock = _write_lock(store)
	try:
		with lock:
			preview = _load_preview(store, refresh=True)
			row = next(
				(
					candidate
					for candidate in preview.get("rows") or []
					if candidate.get("product_id") == product_id
					and candidate.get("variant_id") == variant_id
				),
				None,
			)
			if row is None:
				frappe.throw(_("That Shopify variant is not in the current catalogue. Scan again."))
			if sku is not None and _text(sku) != _text(row.get("sku")):
				frappe.throw(_("The SKU changed since it was selected. Scan again."))
			if row.get("mapping_name"):
				if row.get("mapped_item") == item_code:
					return {
						"store": store,
						"created": 0,
						"mapping_name": row["mapping_name"],
						"item_code": item_code,
						"already_mapped": True,
					}
				frappe.throw(
					_("This variant is already mapped to {0}. Change it deliberately on its Shopify Item Map form.").format(
						row.get("mapped_item") or "(missing item)"
					)
				)
			item = frappe.db.get_value(
				"Item",
				item_code,
				["name", "disabled", "has_variants", "variant_of", "is_sales_item"],
				as_dict=True,
			)
			if not item:
				frappe.throw(_("ERPNext Item {0} does not exist.").format(item_code))
			if _flag(item.get("disabled")) or _flag(item.get("has_variants")) or not item.get(
				"is_sales_item", 1
			):
				frappe.throw(
					_("ERPNext Item {0} is disabled, a template or not a sales item.").format(item_code)
				)
			sku_value = _text(row.get("sku"))
			for other in _mappings(store):
				other_sku = _text(other.get("sku"))
				if not sku_value or other_sku != sku_value:
					continue
				if (
					_text(other.get("product_id")) != product_id
					or _text(other.get("variant_id")) != variant_id
				) and _text(other.get("item_code")) != item_code:
					frappe.throw(
						_("SKU {0} is already mapped to {1} on another variant. Review the conflict first.").format(
							sku_value, other.get("item_code")
						)
					)
			payload = {
				"product_id": product_id,
				"variant_id": variant_id,
				"item_code": item_code,
				"sku": sku_value,
				"inventory_item_id": _text(row.get("inventory_item_id")),
			}
			try:
				created = _insert_mappings(
					store,
					[payload],
					conflict_message="A mapping was created for this variant while reviewing. Scan again.",
				)
			except Exception as exc:
				frappe.throw(_("Could not create mapping: {0}").format(exc))
			return {
				"store": store,
				"created": 1,
				"mapping_name": created[0]["name"],
				"item_code": item_code,
				"already_mapped": False,
			}
	except Exception as exc:
		if exc.__class__.__name__ == "LockTimeoutError":
			frappe.throw(_("Another mapping confirmation is running. Try again shortly."))
		if exc.__class__.__name__ in ("ValidationError", "PermissionError", "DoesNotExistError"):
			raise
		if isinstance(exc, ValueError):
			frappe.throw(str(exc))
		raise
