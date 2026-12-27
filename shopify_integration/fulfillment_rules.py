"""Frappe-free decisions for Shopify fulfillment synchronization.

A wrong match here moves stock twice or ships more than Shopify says.  Line
item identity is therefore exact first; SKU matching is only a unique fallback
for legacy orders whose Sales Order rows predate line id capture.  Quantities,
mapping ambiguity and outbound over-fulfillment fail closed.
"""

from decimal import Decimal, InvalidOperation


class FulfillmentRuleError(ValueError):
	"""A fulfillment cannot be matched or pushed without guessing."""


# Shopify keeps pending/failed fulfillments in the order too. Only a successful
# fulfillment (or legacy payload without a status) represents shipped goods.
SHIPPED_FULFILLMENT_STATUSES = ("", "success", "fulfilled")
PENDING_FULFILLMENT_STATUSES = ("pending", "open")
VOID_FULFILLMENT_STATUSES = ("cancelled", "canceled", "failure", "failed", "error", "restocked")


def is_shipped_fulfillment(fulfillment):
	"""True only when the Shopify fulfillment represents completed shipping."""
	return _text((fulfillment or {}).get("status")).lower() in SHIPPED_FULFILLMENT_STATUSES


def _text(value):
	return str(value or "").strip()


def _number(value, label, allow_zero=False):
	"""A finite non-negative/positive quantity as a float, or a clear refusal."""
	if value is None or (isinstance(value, str) and not value.strip()):
		raise FulfillmentRuleError(f"{label} is missing.")
	try:
		number = Decimal(str(value).strip())
	except (InvalidOperation, ValueError) as exc:
		raise FulfillmentRuleError(f"{label} is not a valid quantity ({value!r}).") from exc
	if not number.is_finite():
		raise FulfillmentRuleError(f"{label} must be finite.")
	if allow_zero:
		if number < 0:
			raise FulfillmentRuleError(f"{label} cannot be negative.")
	else:
		if number <= 0:
			raise FulfillmentRuleError(f"{label} must be greater than zero.")
	return float(number)


def _pending_items(dn_items):
	"""Normalize pending Delivery Note rows, ignoring nothing to deliver."""
	pending = []
	for position, raw in enumerate(dn_items or []):
		index = raw.get("index", position)
		item_code = _text(raw.get("item_code"))
		if not item_code:
			raise FulfillmentRuleError(f"Pending row {position + 1} has no item code.")
		qty = _number(raw.get("pending_qty", raw.get("qty")), f"Pending quantity for {item_code}", allow_zero=True)
		if qty <= 0:
			continue
		pending.append(
			{
				"index": index,
				"item_code": item_code,
				"line_id": _text(raw.get("line_id") or raw.get("shopify_line_item_id")),
				"pending_qty": qty,
			}
		)
	return pending


def plan_delivery_items(pending_items, fulfillment_lines):
	"""Choose the pending rows a Shopify fulfillment ships and their quantities.

	``pending_items`` are normalized rows from ``make_delivery_note``:
	``{index, item_code, pending_qty, line_id}``. ``fulfillment_lines``
	come from Shopify: ``{line_id, item_code, quantity}`` where item_code is
	the mapped ERPNext code when available.

	Returns ``[{index, item_code, line_id, quantity, requested_qty, clamped}]``
	in Delivery Note row order.  Empty fulfillment lines are refused rather
	than interpreted as "everything shipped".  Exact line ids win over SKU
	fallback; fallback needs one pending line and one incoming match.  A
	positive over-request is clamped to the pending amount (never over-ships)
	and flagged; generated pending rows are not modified here.
	"""
	pending = _pending_items(pending_items)
	if not pending:
		return []
	if not fulfillment_lines:
		raise FulfillmentRuleError(
			"Shopify fulfillment has no line items; refusing to treat that as every pending item shipped."
		)

	lines = []
	seen_line_ids = set()
	for position, raw in enumerate(fulfillment_lines):
		line_id = _text(raw.get("line_id") or raw.get("id"))
		item_code = _text(raw.get("item_code"))
		qty = _number(raw.get("quantity"), f"Shopify fulfillment line {position + 1} quantity")
		if line_id:
			if line_id in seen_line_ids:
				raise FulfillmentRuleError(
					f"Shopify fulfillment repeats line item id {line_id}; refuse to ship it twice."
				)
			seen_line_ids.add(line_id)
		lines.append({"line_id": line_id, "item_code": item_code, "quantity": qty, "position": position})

	used = {}
	plans = []
	for line in lines:
		label = line["line_id"] or f"line {line['position'] + 1}"
		exact = [
			row for row in pending
			if line["line_id"] and row["line_id"] == line["line_id"]
		]
		if len(exact) > 1:
			raise FulfillmentRuleError(
				f"Shopify line {label} matches {len(exact)} pending Sales Order lines; refusing ambiguous match."
			)
		if exact:
			candidate = exact[0]
			if line["item_code"] and candidate["item_code"] != line["item_code"]:
				raise FulfillmentRuleError(
					f"Shopify line {label} maps to {line['item_code']}, but its stored Sales Order line is "
					f"{candidate['item_code']}; review the changed mapping."
				)
		else:
			if not line["item_code"]:
				raise FulfillmentRuleError(
					f"Shopify line {label} has no matching line id and no mapped item code."
				)
			candidates = [row for row in pending if row["item_code"] == line["item_code"]]
			if len(candidates) != 1:
				raise FulfillmentRuleError(
					f"Shopify line {label} ({line['item_code']}) cannot be matched by item code: "
					f"{len(candidates)} pending lines use it; exact Shopify line id is required."
				)
			candidate = candidates[0]
			if line["line_id"] and candidate["line_id"] and candidate["line_id"] != line["line_id"]:
				raise FulfillmentRuleError(
					f"Shopify line {label} does not match the pending line's stored Shopify line id "
					f"{candidate['line_id']}; SKU fallback cannot override a different line id."
				)
		if candidate["index"] in used:
			raise FulfillmentRuleError(
				f"Shopify line {label} maps to the same pending item as line {used[candidate['index']]}; "
				"refusing to ship one row twice."
			)
		used[candidate["index"]] = label
		qty = min(line["quantity"], candidate["pending_qty"])
		plans.append(
			{
				"index": candidate["index"],
				"item_code": candidate["item_code"],
				"line_id": line["line_id"],
				"quantity": qty,
				"requested_qty": line["quantity"],
				"clamped": line["quantity"] > candidate["pending_qty"],
			}
		)
	return sorted(plans, key=lambda row: pending_index(pending, row["index"]))


def pending_index(pending, index):
	"""Position of a pending index in the Delivery Note order."""
	for position, row in enumerate(pending):
		if row["index"] == index:
			return position
	return len(pending)


def _so_items(so_items):
	out = {}
	for raw in so_items or []:
		name = _text(raw.get("name"))
		if not name:
			raise FulfillmentRuleError("Sales Order item metadata has no name.")
		if name in out:
			raise FulfillmentRuleError(f"Sales Order item {name} appears twice in metadata.")
		out[name] = {
			"name": name,
			"item_code": _text(raw.get("item_code")),
			"line_id": _text(raw.get("line_id") or raw.get("shopify_line_item_id")),
		}
	return out


def _order_lines(order_lines):
	out = []
	seen = set()
	for position, raw in enumerate(order_lines or []):
		line_id = _text(raw.get("line_id") or raw.get("id"))
		if not line_id:
			raise FulfillmentRuleError(f"Shopify order line {position + 1} has no id.")
		if line_id in seen:
			raise FulfillmentRuleError(f"Shopify order repeats line item id {line_id}.")
		seen.add(line_id)
		out.append(
			{
				"line_id": line_id,
				"item_code": _text(raw.get("item_code")),
				"sku": _text(raw.get("sku")),
				"quantity": raw.get("quantity"),
				"fulfillable_quantity": raw.get("fulfillable_quantity"),
				"raw": raw,
			}
		)
	return out


def _line_candidates(lines, item_code):
	"""Prefer explicit item maps; use SKU only when no mapped code is available."""
	mapped = [line for line in lines if line["item_code"] and line["item_code"] == item_code]
	if mapped:
		return mapped
	return [line for line in lines if not line["item_code"] and line["sku"] == item_code]


def _resolve_so_item(dn_item, so_items):
	so_detail = _text(dn_item.get("so_detail"))
	item_code = _text(dn_item.get("item_code"))
	if so_detail:
		row = so_items.get(so_detail)
		if not row:
			raise FulfillmentRuleError(
				f"Delivery Note item {item_code or '(blank)'} refers to missing Sales Order item {so_detail}."
			)
		if item_code and row["item_code"] != item_code:
			raise FulfillmentRuleError(
				f"Delivery Note item {item_code} does not match Sales Order item {so_detail} ({row['item_code']})."
			)
		return row
	candidates = [row for row in so_items.values() if row["item_code"] == item_code]
	if len(candidates) != 1:
		raise FulfillmentRuleError(
			f"Delivery Note item {item_code or '(blank)'} cannot be linked to one Sales Order line "
			f"without an unambiguous so_detail; matched {len(candidates)}."
		)
	return candidates[0]


def _ordered_remaining(line, order):
	ordered = _number(line["quantity"], f"Shopify order line {line['line_id']} quantity")
	fulfilled = Decimal("0")
	for fulfillment in order.get("fulfillments") or []:
		if not isinstance(fulfillment, dict):
			raise FulfillmentRuleError("Shopify order has malformed fulfillment data.")
		status = _text(fulfillment.get("status")).lower()
		matching = [
			item for item in (fulfillment.get("line_items") or [])
			if _text(item.get("id")) == line["line_id"]
		]
		if not matching:
			continue
		if status in PENDING_FULFILLMENT_STATUSES:
			raise FulfillmentRuleError(
				f"Shopify has a pending fulfillment for line {line['line_id']}; review it before pushing another."
			)
		if status in VOID_FULFILLMENT_STATUSES:
			continue
		if status not in SHIPPED_FULFILLMENT_STATUSES:
			raise FulfillmentRuleError(
				f"Shopify fulfillment status {status!r} cannot be treated as shipped; review the order."
			)
		for item in matching:
			fulfilled += Decimal(
				str(_number(item.get("quantity"), f"Existing fulfillment quantity for line {line['line_id']}"))
			)
	remaining = Decimal(str(ordered)) - fulfilled
	fulfillable = line.get("fulfillable_quantity")
	if fulfillable not in (None, ""):
		remaining = min(
			remaining,
			Decimal(str(_number(fulfillable, f"Shopify fulfillable quantity for line {line['line_id']}", allow_zero=True))),
		)
	if remaining <= 0:
		raise FulfillmentRuleError(
			f"Shopify line {line['line_id']} has no quantity left to fulfill (remaining {remaining})."
		)
	return remaining


def plan_push_lines(dn_items, so_items, order):
	"""Match ERPNext Delivery Note rows to Shopify order lines before a push.

	``dn_items``: ``{item_code, qty, so_detail}``.
	``so_items``: ``{name, item_code, shopify_line_item_id}``.
	``order``: Shopify order payload with ``line_items`` (each with a mapped
	``item_code`` added by the caller where available) and optionally
	``fulfillments``.

	Returns the unique Shopify line ids and quantities to send.  Refuses an
	empty or ambiguous DN, a mapping that conflicts with a stored line id, and
	any push that would exceed the quantity still available in Shopify.
	"""
	if not dn_items:
		raise FulfillmentRuleError("Delivery Note has no items to push to Shopify.")
	so_by_name = _so_items(so_items)
	order_lines = _order_lines((order or {}).get("line_items") or [])
	by_id = {line["line_id"]: line for line in order_lines}

	planned = {}
	order_of_ids = []
	for position, raw in enumerate(dn_items):
		item_code = _text(raw.get("item_code"))
		if not item_code:
			raise FulfillmentRuleError(f"Delivery Note item {position + 1} has no item code.")
		qty = _number(raw.get("qty"), f"Delivery Note quantity for {item_code}")
		so_item = _resolve_so_item(raw, so_by_name)
		line = None
		if so_item["line_id"]:
			line = by_id.get(so_item["line_id"])
			if not line:
				raise FulfillmentRuleError(
					f"Sales Order item {so_item['name']} carries Shopify line id {so_item['line_id']}, "
					"which is not in the Shopify order; refusing to fall back to SKU."
				)
			if line["item_code"] and line["item_code"] != item_code:
				raise FulfillmentRuleError(
					f"Shopify line {line['line_id']} maps to {line['item_code']}, not Delivery Note item {item_code}."
				)
		else:
			candidates = _line_candidates(order_lines, item_code)
			if len(candidates) != 1:
				raise FulfillmentRuleError(
					f"Delivery Note item {item_code} has no stored Shopify line id and "
					f"{len(candidates)} order lines match by SKU/item map; unique match required."
				)
			line = candidates[0]
		line_id = line["line_id"]
		if line_id in planned and planned[line_id]["so_item"] != so_item["name"]:
			raise FulfillmentRuleError(
				f"Shopify line {line_id} is claimed by both Sales Order items "
				f"{planned[line_id]['so_item']} and {so_item['name']}."
			)
		if line_id not in planned:
			order_of_ids.append(line_id)
		previous = planned.get(line_id, {"quantity": Decimal("0")})
		planned[line_id] = {
			"line_id": line_id,
			"item_code": item_code,
			"so_item": so_item["name"],
			"quantity": previous["quantity"] + Decimal(str(qty)),
			"line": line,
		}

	result = []
	for line_id in order_of_ids:
		entry = planned[line_id]
		remaining = _ordered_remaining(entry["line"], order or {})
		if entry["quantity"] > remaining:
			raise FulfillmentRuleError(
				f"Delivery Note wants to fulfill {float(entry['quantity']):g} of Shopify line {line_id}, "
				f"but only {float(remaining):g} remains; refusing over-fulfillment."
			)
		result.append(
			{
				"line_id": line_id,
				"quantity": float(entry["quantity"]),
				"item_code": entry["item_code"],
			}
		)
	return result


def resolve_location(warehouses, mappings):
	"""Resolve exactly one Shopify location for the warehouses in a DN.

	``mappings``: ``{warehouse, location_id}`` for this store and company.
	Multiple mapped locations for one DN cannot be represented by one Shopify
	fulfillment; an unmapped warehouse is not guessed when several mappings
	exist.  A single store mapping remains the legacy fallback.
	"""
	wanted = {_text(warehouse) for warehouse in warehouses if _text(warehouse)}
	if not wanted:
		raise FulfillmentRuleError("Delivery Note has no warehouse to resolve a Shopify location.")
	rows = [
		{"warehouse": _text(row.get("warehouse")), "location_id": _text(row.get("location_id"))}
		for row in mappings or []
		if _text(row.get("location_id"))
	]
	if not rows:
		raise FulfillmentRuleError(
			"No Shopify location mapping is configured for this company; refusing to guess a location."
		)
	locations = set()
	unmapped = []
	for warehouse in wanted:
		matches = {row["location_id"] for row in rows if row["warehouse"] == warehouse}
		if len(matches) > 1:
			raise FulfillmentRuleError(
				f"Warehouse {warehouse} maps to more than one Shopify location; refusing ambiguous push."
			)
		if not matches:
			unmapped.append(warehouse)
			continue
		locations |= matches
	if unmapped:
		if not locations and len({row["location_id"] for row in rows}) == 1:
			return rows[0]["location_id"]
		raise FulfillmentRuleError(
			"Delivery Note warehouse(s) have no unambiguous Shopify location: " + ", ".join(sorted(unmapped))
		)
	if len(locations) != 1:
		raise FulfillmentRuleError(
			"One Shopify fulfillment cannot use multiple locations: " + ", ".join(sorted(locations))
		)
	return next(iter(locations))
