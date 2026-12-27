"""Pure classification for the Shopify product-mapping workspace.

The workspace is a review surface, not an automatic importer.  Only a variant
with one exact, unambiguous SKU match to one active ERPNext item, and no
existing ownership elsewhere, is marked ``ready``.  Everything else is left
for review.  No Frappe imports here so the rules are testable without a site.
"""

import hashlib
import json

CATEGORIES = ("ready", "conflict", "disabled", "missing", "mapped")
CATEGORY_ORDER = {name: index for index, name in enumerate(CATEGORIES)}


def text(value) -> str:
	return "" if value is None else str(value).strip()


def _variant_key(product_id, variant_id) -> str:
	return f"{product_id}:{variant_id}"


def _item_view(item):
	if not item:
		return {
			"item_name": "",
			"item_disabled": False,
			"item_has_variants": False,
			"variant_of": "",
			"item_is_sales_item": True,
			"variant_of": "",
		}
	return {
		"item_name": text(item.get("item_name")),
		"item_disabled": bool(item.get("disabled")),
		"item_has_variants": bool(item.get("has_variants")),
		"item_is_sales_item": item.get("is_sales_item", 1) not in (0, False, "0"),
		"variant_of": text(item.get("variant_of")),
	}


def build_preview(products, mappings, items, truncated=False) -> dict:
	"""Classify every Shopify variant against exact SKU matches and current maps.

	``products`` use the picker's normalised shape.  ``mappings`` are all
	``Shopify Item Map`` rows for the store.  ``items`` maps exact ERPNext item
	codes to their metadata.  Callers supply items for both candidate SKUs and
	items already named by mappings.
	"""
	products = list(products or [])
	mappings = list(mappings or [])
	items = dict(items or {})

	variants = []
	seen_variant_ids = {}
	seen_skus = {}
	for product in products:
		product_id = text(product.get("product_id"))
		product_status = text(product.get("status")) or "active"
		for variant in product.get("variants") or []:
			variant_id = text(variant.get("variant_id"))
			sku = text(variant.get("sku"))
			key = _variant_key(product_id, variant_id)
			variants.append(
				{
					"product": product,
					"variant": variant,
					"key": key,
					"product_id": product_id,
					"variant_id": variant_id,
					"sku": sku,
					"product_status": product_status,
				}
			)
			seen_variant_ids[variant_id] = seen_variant_ids.get(variant_id, 0) + 1
			if sku:
				seen_skus[sku] = seen_skus.get(sku, 0) + 1

	by_variant_key = {}
	by_sku = {}
	for mapping in mappings:
		product_id = text(mapping.get("product_id"))
		variant_id = text(mapping.get("variant_id"))
		sku = text(mapping.get("sku"))
		key = _variant_key(product_id, variant_id)
		by_variant_key.setdefault(key, []).append(mapping)
		if sku:
			by_sku.setdefault(sku, []).append(mapping)

	rows = []
	for entry in variants:
		product = entry["product"]
		variant = entry["variant"]
		key = entry["key"]
		product_id = entry["product_id"]
		variant_id = entry["variant_id"]
		sku = entry["sku"]
		product_status = entry["product_status"]
		candidate = items.get(sku) if sku else None
		existing = by_variant_key.get(key) or []
		row = {
			"row_key": key,
			"product_id": product_id,
			"variant_id": variant_id,
			"product_title": text(product.get("title")),
			"product_handle": text(product.get("handle")),
			"product_status": product_status,
			"image": text(product.get("image")),
			"variant_title": text(variant.get("title")) or "Default Title",
			"options": list(variant.get("options") or []),
			"sku": sku,
			"price": variant.get("price", 0),
			"inventory_quantity": variant.get("inventory_quantity", 0),
			"inventory_item_id": text(variant.get("inventory_item_id")),
			"candidate_item_code": text(candidate.get("item_code")) if candidate else "",
			"candidate_item_name": text(candidate.get("item_name")) if candidate else "",
			"mapped_item": text(existing[0].get("item_code")) if existing else "",
			"mapping_name": text(existing[0].get("name")) if existing else "",
			"mapped_inventory_item_id": text(existing[0].get("inventory_item_id")) if existing else "",
			"item_code": text(existing[0].get("item_code"))
			if existing
			else (text(candidate.get("item_code")) if candidate else ""),
			"item_name": "",
			"item_disabled": False,
			"item_has_variants": False,
			"variant_of": "",
			"category": "",
			"selectable": False,
			"reason": "",
		}

		# An existing explicit variant mapping wins over an SKU suggestion. It
		# is still validated: a broken or disabled target must be reviewed.
		if len(existing) > 1:
			info = _item_view(items.get(row["mapped_item"]))
			row.update(item_name=info["item_name"], variant_of=info["variant_of"])
			row.update(
				category="conflict",
				reason=f"More than one Shopify Item Map exists for this variant ({len(existing)}).",
			)
		elif len(existing) == 1:
			mapped = existing[0]
			target = text(mapped.get("item_code"))
			item = items.get(target)
			info = _item_view(item)
			row.update(
				item_code=target,
				item_name=info["item_name"],
				item_disabled=info["item_disabled"],
				item_has_variants=info["item_has_variants"],
				variant_of=info["variant_of"],
				mapped_inventory_item_id=text(mapped.get("inventory_item_id")),
			)
			if not target or item is None:
				row.update(
					category="conflict",
					reason=f"Existing mapping points to missing ERPNext Item {target or '(blank)'}.",
				)
			elif info["item_disabled"]:
				row.update(category="disabled", reason="Mapped ERPNext Item is disabled.")
			elif info["item_has_variants"]:
				row.update(
					category="conflict",
					reason="Mapped ERPNext Item is a template item, not a variant.",
				)
			elif not info["item_is_sales_item"]:
				row.update(category="conflict", reason="Mapped ERPNext Item is not a sales item.")
			elif product_status != "active":
				row.update(
					category="disabled",
					reason=f"Mapped, but the Shopify product is {product_status}.",
				)
			else:
				row.update(category="mapped", reason="Mapped in Shopify Item Map.")
		else:
			info = _item_view(candidate)
			if candidate:
				row.update(
					item_name=info["item_name"],
					item_disabled=info["item_disabled"],
					item_has_variants=info["item_has_variants"],
					variant_of=info["variant_of"],
				)
			if not variant_id:
				row.update(category="conflict", reason="Shopify variant has no ID.")
			elif seen_variant_ids[variant_id] > 1:
				row.update(
					category="conflict",
					reason="This Shopify variant ID appears in more than one catalogue entry.",
				)
			elif not sku:
				row.update(category="missing", reason="Shopify variant has no SKU.")
			elif seen_skus[sku] > 1:
				row.update(
					category="conflict",
					reason=f"SKU appears on {seen_skus[sku]} Shopify variants; review before mapping.",
				)
			elif any(
				_variant_key(m.get("product_id"), m.get("variant_id")) != key
				for m in by_sku.get(sku, [])
			):
				row.update(
					category="conflict",
					reason="This SKU is already mapped on another Shopify variant.",
				)
			elif candidate is None:
				row.update(category="missing", reason="No ERPNext Item matches this SKU exactly.")
			elif info["item_disabled"]:
				row.update(category="disabled", reason="Matching ERPNext Item is disabled.")
			elif info["item_has_variants"]:
				row.update(
					category="conflict",
					reason="Matching ERPNext Item is a template item, not a variant.",
				)
			elif not info["item_is_sales_item"]:
				row.update(category="conflict", reason="Matching ERPNext Item is not a sales item.")
			elif product_status != "active":
				row.update(
					category="disabled",
					reason=f"Shopify product is {product_status}; only active products bulk-map.",
				)
			else:
				row.update(category="ready", selectable=True, reason="Unique exact SKU match.")

		rows.append(row)

	rows.sort(
		key=lambda row: (
			CATEGORY_ORDER.get(row["category"], 99),
			(row.get("product_title") or "").lower(),
			(row.get("variant_title") or "").lower(),
			row.get("variant_id") or "",
		)
	)

	summary = {category: 0 for category in CATEGORIES}
	for row in rows:
		summary[row["category"]] = summary.get(row["category"], 0) + 1
	summary["total_variants"] = len(rows)
	summary["selectable"] = sum(1 for row in rows if row["selectable"])

	return {
		"rows": rows,
		"summary": summary,
		"truncated": bool(truncated),
		"preview_token": _token(rows, truncated),
	}


def _token(rows, truncated) -> str:
	canonical = []
	for row in rows:
		canonical.append(
			[
				row.get("product_id") or "",
				row.get("variant_id") or "",
				row.get("sku") or "",
				row.get("product_status") or "",
				row.get("category") or "",
				row.get("mapping_name") or "",
				row.get("mapped_item") or "",
				row.get("item_code") or "",
				row.get("item_name") or "",
				bool(row.get("item_disabled")),
				bool(row.get("item_has_variants")),
				row.get("reason") or "",
			]
		)
	payload = json.dumps({"rows": canonical, "truncated": bool(truncated)}, sort_keys=True)
	return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def selectable_keys(rows) -> set:
	return {
		(
			text(row.get("product_id")),
			text(row.get("variant_id")),
			text(row.get("item_code")),
			text(row.get("sku")),
		)
		for row in rows or []
		if row.get("selectable")
	}


def filter_rows(rows, search="", category="all") -> list:
	search = text(search).lower()
	category = text(category).lower() or "all"
	out = []
	for row in rows or []:
		if category not in ("all", "any") and row.get("category") != category:
			continue
		if search:
			haystack = [
				row.get("product_title"),
				row.get("variant_title"),
				row.get("sku"),
				row.get("product_id"),
				row.get("variant_id"),
				row.get("item_code"),
				row.get("candidate_item_code"),
				row.get("mapped_item"),
				row.get("mapping_name"),
				row.get("product_handle"),
			]
			if not any(search in text(value).lower() for value in haystack):
				continue
		out.append(row)
	return out


def validate_bulk_selection(rows, selections) -> list:
	"""Return the selected concrete rows or raise ValueError.

	Only a ``ready`` row in the fresh preview may be confirmed. Selection is an
	explicit ``(product_id, variant_id, item_code, sku)`` tuple; the client
	cannot ask the server to replace an existing owner or bulk-map a conflict.
	"""
	if not isinstance(selections, (list, tuple)) or not selections:
		raise ValueError("Select at least one ready mapping to confirm.")
	ready = {}
	for row in rows or []:
		if row.get("selectable"):
			ready[
				(
					text(row.get("product_id")),
					text(row.get("variant_id")),
					text(row.get("item_code")),
					text(row.get("sku")),
				)
			] = row
	selected = []
	seen = set()
	for raw in selections:
		if not isinstance(raw, dict):
			raise ValueError("Each mapping selection must be an object.")
		key = (
			text(raw.get("product_id")),
			text(raw.get("variant_id")),
			text(raw.get("item_code")),
			text(raw.get("sku")),
		)
		if key in seen:
			raise ValueError("A mapping selection was repeated.")
		seen.add(key)
		row = ready.get(key)
		if not row:
			raise ValueError(
				"Selection {0} is not a ready exact-SKU mapping in the current preview. Scan again."
				.format(" / ".join(part or "(blank)" for part in key))
			)
		selected.append(row)
	return selected


def summary_as_dict(preview) -> dict:
	return dict(preview.get("summary") or {})
