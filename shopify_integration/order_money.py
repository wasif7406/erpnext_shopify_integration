"""Pure financial assessment of a Shopify order before its Sales Order is submitted.

The caller supplies the Shopify order payload and the ERPNext Sales Order after
`insert()` (so ERPNext has calculated its totals) but **before** `submit()`.
No Frappe/ERPNext import is needed.  The caller must hold the order lock and
refuse submission when `issues` is non-empty.

Money is checked against the raw Shopify components, not only against the
Shopify total: a matching total can still hide a missing item, discount,
shipping charge or tax that would change what the courier collects.  A payment
status label is never proof of money.  Only successful `sale`/`capture`
transactions count as captured; authorizations and pending transactions do not.
"""

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

TOLERANCE = Decimal("0.05")
CENT = Decimal("0.01")
ZERO = Decimal("0.00")
QTY_EPSILON = Decimal("0.000001")

PAYMENT_TYPES = ("COD", "Collected COD", "Prepaid", "Partial", "Free", "Unknown")
SUPPORTED_STATUSES = {
	"pending",
	"authorized",
	"partially_paid",
	"paid",
	"partially_refunded",
	"refunded",
	"voided",
}
PAYMENT_KINDS = {"sale", "capture", "authorization"}
REFUND_KINDS = {"refund"}
VOID_KINDS = {"void"}
# Non-cash bookkeeping transaction kinds seen in Shopify order payloads.
IGNORED_KINDS = {"change", "payout", "adjustment"}


def courier_terms(order):
	"""Use gateway identity only, never a Shopify receipt or balance."""
	methods = _payment_texts(order, [], [])
	allowed = {'cod', 'cash on delivery', 'cash on delivery (cod)', 'collect on delivery', 'collect on delivery (cod)'}
	return bool(methods) and all(
		' '.join(method.lower().replace('-', ' ').replace('_', ' ').split()) in allowed
		for method in methods
	)


def assess(order, so, *, courier_only=False) -> dict:
	"""Return the payment classification and every blocking financial issue.

	Keys: ``payment_type`` (COD/Collected COD/Prepaid/Partial/Free/Unknown),
	``cod_amount`` (remaining amount to collect at delivery), ``shopify_total``, ``erp_total``,
	``currency`` and ``issues`` (empty when submission can proceed).
	"""
	order = order if isinstance(order, dict) else {}
	issues = []
	currency = _currency(order, so, issues)

	# ------------------------------------------------------------------
	# Shopify total and ERPNext total
	# ------------------------------------------------------------------
	shopify_total = _shopify_total(order, issues)
	erp_total = _required_money(_get(so, "grand_total"), "ERPNext grand total", issues)
	if shopify_total is not None and erp_total is not None:
		if not _close(shopify_total, erp_total):
			_add(
				issues,
				f"ERPNext total {_fmt(erp_total)} does not match Shopify total "
				f"{_fmt(shopify_total)}.",
			)
	if shopify_total is not None and shopify_total < ZERO:
		_add(issues, f"Shopify total {_fmt(shopify_total)} is negative.")

	# ------------------------------------------------------------------
	# Components: items, discounts, shipping and tax
	# ------------------------------------------------------------------
	components = _components(order, issues)
	_compare_shopify_total(shopify_total, components, issues)
	_compare_erp_components(so, components, issues)

	# ------------------------------------------------------------------
	if courier_only:
		if order.get('cancelled_at') or order.get('refunds'):
			_add(issues, 'Cancellation or refund requires separate reconciliation.')
		if not courier_terms(order):
			_add(issues, 'Expected a COD gateway. Review unknown, mixed or prepaid methods manually.')
		if not shopify_total:
			_add(issues, 'No positive collection amount. Review the zero-value order manually.')
		return dict(payment_type='Unknown' if issues else 'COD',
			cod_amount=0 if issues else _float(shopify_total), currency=currency,
			shopify_total=_float(shopify_total), erp_total=_float(erp_total), issues=issues)

	# Payments, authorizations and refunds
	# ------------------------------------------------------------------
	payment = _payment_state(order, currency, issues)
	status = _financial_status(order, issues)
	if order.get("cancelled_at"):
		_add(issues, "Order is cancelled in Shopify.")
	if status == "voided":
		_add(issues, "Shopify financial_status is voided; the order is cancelled.")

	reported_outstanding = _outstanding(order, issues)
	outstanding, outstanding_ambiguous = _resolve_outstanding(
		reported_outstanding, shopify_total, payment, issues
	)

	payment_type, cod_amount, classification_blocked = _classify(
		order=order,
		status=status,
		total=shopify_total,
		outstanding=outstanding,
		payment=payment,
		issues=issues,
	)
	classification_blocked = classification_blocked or outstanding_ambiguous
	if payment_type in ("COD", "Partial") and not cod_amount:
		# Keep the numeric contract even when an inconsistent amount is rejected.
		cod_amount = ZERO
	if classification_blocked:
		payment_type = "Unknown"
		cod_amount = ZERO

	return {
		"payment_type": payment_type,
		"cod_amount": _float(cod_amount),
		"shopify_total": _float(shopify_total),
		"erp_total": _float(erp_total),
		"currency": currency,
		"issues": issues,
	}


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _get(obj, key, default=None):
	if obj is None:
		return default
	if isinstance(obj, dict):
		return obj.get(key, default)
	# Frappe Document exposes `.get(field, default)`; prefer it because child
	# rows and unset fields are not reliably present as Python attributes.
	getter = getattr(obj, "get", None)
	if callable(getter):
		try:
			value = getter(key, default)
		except TypeError:
			value = getter(key)
		return default if value is None else value
	try:
		value = getattr(obj, key)
	except Exception:
		return default
	return default if value is None else value


def _add(issues, text):
	if text and text not in issues:
		issues.append(text)


def _raw_known(value):
	return value is not None and not (isinstance(value, str) and not value.strip())


def _dec(value, label, issues, *, required=True, allow_negative=False, absolute=False):
	"""Parse money to cents; append a blocking issue and return None on failure."""
	if not _raw_known(value):
		if required:
			_add(issues, f"{label} is missing.")
		return None
	if isinstance(value, bool):
		_add(issues, f"{label} is not a valid amount ({value!r}).")
		return None
	try:
		number = Decimal(str(value).strip().replace(",", ""))
	except (InvalidOperation, ValueError):
		_add(issues, f"{label} is not a valid amount ({value!r}).")
		return None
	if not number.is_finite():
		_add(issues, f"{label} must be finite.")
		return None
	if absolute:
		number = abs(number)
	if number < ZERO and not allow_negative:
		_add(issues, f"{label} cannot be negative ({value!r}).")
		return None
	return number.quantize(CENT, rounding=ROUND_HALF_UP)


def _required_money(value, label, issues):
	return _dec(value, label, issues)


def _optional_money(value, label, issues):
	if not _raw_known(value):
		return None
	return _dec(value, label, issues)


def _quantity(value, label, issues):
	if not _raw_known(value):
		_add(issues, f"{label} is missing.")
		return None
	if isinstance(value, bool):
		_add(issues, f"{label} is not a valid quantity ({value!r}).")
		return None
	try:
		number = Decimal(str(value).strip())
	except (InvalidOperation, ValueError):
		_add(issues, f"{label} is not a valid quantity ({value!r}).")
		return None
	if not number.is_finite() or number <= 0:
		_add(issues, f"{label} must be greater than zero ({value!r}).")
		return None
	return number


def _q(value):
	return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _close(left, right, tolerance=TOLERANCE):
	return left is not None and right is not None and abs(left - right) <= tolerance


def _fmt(value):
	if value is None:
		return "(unknown)"
	return f"{value:.2f}"


def _float(value):
	return float(value) if value is not None else None


def _currency(order, so, issues):
	shopify_currency = str(order.get("currency") or "").strip().upper()
	erp_currency = str(_get(so, "currency") or "").strip().upper()
	if not shopify_currency:
		_add(issues, "Shopify order currency is missing.")
	if not erp_currency:
		_add(issues, "ERPNext Sales Order currency is missing.")
	if shopify_currency and erp_currency and shopify_currency != erp_currency:
		_add(
			issues,
			f"ERPNext currency {erp_currency} does not match Shopify currency "
			f"{shopify_currency}.",
		)
	return shopify_currency or erp_currency


def _as_bool(value):
	if isinstance(value, bool):
		return value
	if isinstance(value, (int, float, Decimal)):
		return bool(value)
	return str(value or "").strip().lower() in ("1", "true", "yes", "y")


# ---------------------------------------------------------------------------
# Totals and components
# ---------------------------------------------------------------------------
def _shopify_total(order, issues):
	current_known = _raw_known(order.get("current_total_price"))
	original_known = _raw_known(order.get("total_price"))
	current = None
	original = None
	if current_known:
		current = _dec(order.get("current_total_price"), "Shopify current total", issues)
	if original_known:
		original = _dec(order.get("total_price"), "Shopify total", issues)
	# Any supplied total that is unreadable makes the total unknown; never fall
	# back to the other field and classify a broken payload as collectible COD.
	if (current_known and current is None) or (original_known and original is None):
		return None
	if current is not None and original is not None and not _close(current, original):
		_add(
			issues,
			f"Shopify total {_fmt(original)} differs from current total {_fmt(current)}; "
			"review the order edits before import.",
		)
	if current is not None:
		return current
	if original is not None:
		return original
	_add(issues, "Shopify order total is missing.")
	return None


def _raw_items(order, issues):
	raw = order.get("line_items")
	if raw is None:
		return []
	if not isinstance(raw, (list, tuple)):
		_add(issues, "Shopify line_items must be a list.")
		return []
	return raw


def _raw_shipping(order, issues):
	raw = order.get("shipping_lines")
	if raw is None:
		return []
	if not isinstance(raw, (list, tuple)):
		_add(issues, "Shopify shipping_lines must be a list.")
		return []
	return raw


def _children(o, key, label, issues):
	raw = o.get(key)
	if raw is None:
		return []
	if not isinstance(raw, (list, tuple)):
		_add(issues, f"{label} must be a list.")
		return []
	return raw


def _sum_taxes(o, label, issues):
	total = ZERO
	taxes = _children(o, "tax_lines", f"{label} tax_lines", issues)
	for index, tax in enumerate(taxes, 1):
		if not isinstance(tax, dict):
			_add(issues, f"{label} tax line {index} is not an object.")
			continue
		amount = _dec(tax.get("price"), f"{label} tax line {index} amount", issues)
		if amount is not None:
			total += amount
	return _q(total)


def _sum_discounts(o, label, issues):
	total = ZERO
	discounts = _children(o, "discount_allocations", f"{label} discount_allocations", issues)
	for index, discount in enumerate(discounts, 1):
		if not isinstance(discount, dict):
			_add(issues, f"{label} discount allocation {index} is not an object.")
			continue
		amount = _dec(
			discount.get("amount"), f"{label} discount allocation {index} amount", issues
		)
		if amount is not None:
			total += amount
	return _q(total)


def _components(order, issues):
	taxes_inclusive = _as_bool(order.get("taxes_included"))
	merch_gross = ZERO
	merch_net = ZERO
	merch_discount = ZERO
	merch_tax = ZERO
	merch_qty = ZERO
	sku_qty = {}

	for index, line in enumerate(_raw_items(order, issues), 1):
		label = f"Shopify line item {index}"
		if not isinstance(line, dict):
			_add(issues, f"{label} is not an object.")
			continue
		price = _dec(line.get("price"), f"{label} price", issues)
		qty = _quantity(line.get("quantity"), f"{label} quantity", issues)
		discount = _sum_discounts(line, label, issues)
		tax = _sum_taxes(line, label, issues)
		if qty is None:
			continue
		if _raw_known(line.get("current_quantity")):
			current_qty = _quantity(
				line.get("current_quantity"), f"{label} current quantity", issues
			)
			if current_qty is not None and abs(current_qty - qty) > QTY_EPSILON:
				_add(
					issues,
					f"{label} ordered quantity {qty.normalize()} differs from current quantity "
					f"{current_qty.normalize()}; review the order edit or return before import.",
				)
		merch_qty += qty
		sku = str(line.get("sku") or "").strip()
		if sku:
			sku_qty[sku] = sku_qty.get(sku, ZERO) + qty
		if price is None:
			continue
		gross = _q(price * qty)
		merch_gross += gross
		merch_discount += discount
		merch_tax += tax
		if discount > gross + TOLERANCE:
			_add(
				issues,
				f"{label} discount {_fmt(discount)} exceeds its gross amount {_fmt(gross)}.",
			)
		net = gross - discount - (tax if taxes_inclusive else ZERO)
		if net < ZERO - TOLERANCE:
			_add(issues, f"{label} net amount is negative ({_fmt(net)}).")
		merch_net += net

	shipping_gross = ZERO
	shipping_net = ZERO
	shipping_discount = ZERO
	shipping_tax = ZERO
	shipping_row_count = 0
	for index, shipping in enumerate(_raw_shipping(order, issues), 1):
		label = f"Shopify shipping line {index}"
		if not isinstance(shipping, dict):
			_add(issues, f"{label} is not an object.")
			continue
		price = _dec(shipping.get("price"), f"{label} price", issues)
		discount = _sum_discounts(shipping, label, issues)
		tax = _sum_taxes(shipping, label, issues)
		if price is None:
			continue
		gross = _q(price)
		shipping_gross += gross
		shipping_discount += discount
		shipping_tax += tax
		if discount > gross + TOLERANCE:
			_add(
				issues,
				f"{label} discount {_fmt(discount)} exceeds its gross amount {_fmt(gross)}.",
			)
		net = gross - discount - (tax if taxes_inclusive else ZERO)
		if net < ZERO - TOLERANCE:
			_add(issues, f"{label} net amount is negative ({_fmt(net)}).")
		shipping_net += net
		if _q(net) != ZERO:
			# taxes.py adds one ERPNext shipping item (qty 1) per non-zero line.
			shipping_row_count += 1

	merch_net = _q(merch_net)
	merch_gross = _q(merch_gross)
	merch_discount = _q(merch_discount)
	merch_tax = _q(merch_tax)
	shipping_net = _q(shipping_net)
	shipping_gross = _q(shipping_gross)
	shipping_discount = _q(shipping_discount)
	shipping_tax = _q(shipping_tax)
	computed_tax = _q(merch_tax + shipping_tax)
	computed_net = _q(merch_net + shipping_net)
	computed_total = _q(computed_net + computed_tax)
	computed_discounts = _q(merch_discount + shipping_discount)

	reported_discounts = _reported_money(
		order,
		(("current_total_discounts", "Shopify current discounts"),
		 ("total_discounts", "Shopify discounts")),
		issues,
	)
	if reported_discounts is not None and not _close(reported_discounts, computed_discounts):
		_add(
			issues,
			f"Shopify discounts {_fmt(reported_discounts)} do not match allocated "
			f"line/shipping discounts {_fmt(computed_discounts)}.",
		)

	reported_tax = _reported_money(
		order,
		(("current_total_tax", "Shopify current tax"), ("total_tax", "Shopify tax")),
		issues,
	)
	if reported_tax is not None and not _close(reported_tax, computed_tax):
		_add(
			issues,
			f"Shopify tax {_fmt(reported_tax)} does not match line and shipping taxes "
			f"{_fmt(computed_tax)}.",
		)

	reported_shipping = _reported_money_set(
		order,
		(
			("current_total_shipping_price_set", "Shopify current shipping"),
			("total_shipping_price_set", "Shopify shipping"),
		),
		issues,
	)
	if reported_shipping is not None:
		# `total_shipping_price_set` is normally before discounts and taxes;
		# newer "current" price sets are after discounts/refunds and may include
		# tax.  Accept any of those documented forms but reject an unrelated
		# shipping report that does not reconcile to the shipping lines.
		shipping_forms = (
			shipping_gross,
			shipping_net,
			_q(shipping_gross - shipping_discount),
			_q(shipping_gross - shipping_discount + shipping_tax),
		)
		if not any(_close(reported_shipping, form) for form in shipping_forms):
			_add(
				issues,
				f"Shopify shipping {_fmt(reported_shipping)} does not match shipping lines "
				f"(gross {_fmt(shipping_gross)}, net {_fmt(shipping_net)}).",
			)

	return {
		"taxes_inclusive": taxes_inclusive,
		"merch_gross": merch_gross,
		"merch_net": merch_net,
		"merch_discount": merch_discount,
		"merch_tax": merch_tax,
		"merch_qty": merch_qty,
		"shipping_gross": shipping_gross,
		"shipping_net": shipping_net,
		"shipping_discount": shipping_discount,
		"shipping_tax": shipping_tax,
		"shipping_row_count": shipping_row_count,
		"tax": computed_tax,
		"net": computed_net,
		"total": computed_total,
		"discounts": computed_discounts,
		"sku_qty": sku_qty,
	}


def _reported_money(order, fields, issues):
	current = None
	original = None
	for key, label in fields:
		if not _raw_known(order.get(key)):
			continue
		value = _dec(order.get(key), label, issues)
		if key.startswith("current_"):
			current = value
		else:
			original = value
	if current is not None and original is not None and not _close(current, original):
		_add(
			issues,
			f"{fields[0][1]} {_fmt(current)} differs from {fields[1][1]} {_fmt(original)}.",
		)
	return current if current is not None else original


def _money_set_amount(value, label, issues):
	if isinstance(value, dict):
		shop = value.get("shop_money") or value.get("presentment_money")
		if isinstance(shop, dict):
			return _dec(shop.get("amount"), f"{label} amount", issues)
		if "amount" in value:
			return _dec(value.get("amount"), f"{label} amount", issues)
		_add(issues, f"{label} has no shop_money amount.")
		return None
	return _dec(value, label, issues)


def _reported_money_set(order, fields, issues):
	current = None
	original = None
	for key, label in fields:
		if not _raw_known(order.get(key)):
			continue
		value = _money_set_amount(order.get(key), label, issues)
		if key.startswith("current_"):
			current = value
		else:
			original = value
	if current is not None and original is not None and not _close(current, original):
		_add(
			issues,
			f"{fields[0][1]} {_fmt(current)} differs from {fields[1][1]} {_fmt(original)}.",
		)
	return current if current is not None else original


def _compare_shopify_total(shopify_total, components, issues):
	if shopify_total is None:
		return
	if not _close(shopify_total, components["total"]):
		_add(
			issues,
			f"Shopify total {_fmt(shopify_total)} does not match its item, discount, "
			f"shipping and tax components {_fmt(components['total'])}.",
		)


def _so_items(so, issues):
	raw = _get(so, "items")
	if raw is None:
		return []
	if not isinstance(raw, (list, tuple)):
		_add(issues, "ERPNext Sales Order items must be a list.")
		return []
	return raw


def _compare_erp_components(so, components, issues):
	erp_net = _required_money(_get(so, "net_total"), "ERPNext net total", issues)
	erp_tax = _required_money(
		_get(so, "total_taxes_and_charges"), "ERPNext tax and charges total", issues
	)
	erp_total = _required_money(_get(so, "grand_total"), "ERPNext grand total", issues)

	# taxes.py puts shipping either on an item row (qty 1 per line) or in the
	# tax/charges table.  Accept only those two exact layouts.
	charge_net = components["merch_net"]
	charge_tax = _q(components["tax"] + components["shipping_net"])
	item_net = _q(components["merch_net"] + components["shipping_net"])
	item_tax = components["tax"]

	layout = None
	if _close(erp_net, charge_net) and _close(erp_tax, charge_tax):
		layout = "charges"
	elif _close(erp_net, item_net) and _close(erp_tax, item_tax):
		layout = "items"
	else:
		_add(
			issues,
			f"ERPNext net/tax split ({_fmt(erp_net)} + {_fmt(erp_tax)}) does not match "
			f"Shopify merchandise {_fmt(components['merch_net'])}, shipping "
			f"{_fmt(components['shipping_net'])} and tax {_fmt(components['tax'])} "
			"(shipping as charge or item).",
		)

	if erp_net is not None and erp_tax is not None and erp_total is not None:
		if not _close(_q(erp_net + erp_tax), erp_total):
			_add(
				issues,
				f"ERPNext net {_fmt(erp_net)} plus tax/charges {_fmt(erp_tax)} does not "
				f"equal its grand total {_fmt(erp_total)}.",
			)

	so_items = _so_items(so, issues)
	so_qty = ZERO
	so_amount = ZERO
	so_code_qty = {}
	amount_fields_missing = False
	for index, item in enumerate(so_items, 1):
		label = f"ERPNext item {index}"
		qty = _quantity(_get(item, "qty"), f"{label} quantity", issues)
		if qty is not None:
			so_qty += qty
		code = str(_get(item, "item_code") or "").strip()
		if code and qty is not None:
			so_code_qty[code] = so_code_qty.get(code, ZERO) + qty

		amount = _optional_money(_get(item, "amount"), f"{label} amount", issues)
		if amount is None:
			amount = _optional_money(_get(item, "net_amount"), f"{label} net amount", issues)
		if amount is None:
			rate = _optional_money(_get(item, "rate"), f"{label} rate", issues)
			if rate is not None and qty is not None:
				amount = _q(rate * qty)
			else:
				amount_fields_missing = True
				continue
		if amount < ZERO:
			_add(issues, f"{label} amount cannot be negative ({_fmt(amount)}).")
		so_amount += amount
	if not amount_fields_missing and so_items and erp_net is not None:
		if not _close(_q(so_amount), erp_net):
			_add(
				issues,
				f"ERPNext item amounts total {_fmt(_q(so_amount))}, not its net total "
				f"{_fmt(erp_net)}.",
			)

	valid_qtys = [components["merch_qty"], components["merch_qty"] + Decimal(components["shipping_row_count"])]
	if so_qty not in valid_qtys and not any(abs(so_qty - candidate) <= QTY_EPSILON for candidate in valid_qtys):
		_add(
			issues,
			f"ERPNext item quantity {so_qty.normalize()} does not match Shopify quantity "
			f"{components['merch_qty'].normalize()} "
			f"(or {valid_qtys[1].normalize()} with shipping item rows).",
		)
	elif layout == "charges" and not any(
		abs(so_qty - candidate) <= QTY_EPSILON for candidate in (components["merch_qty"],)
	):
		_add(
			issues,
			f"ERPNext item quantity {so_qty.normalize()} includes a shipping row, but shipping "
			"was booked as a charge.",
		)
	elif layout == "items" and any(
		abs(so_qty - candidate) <= QTY_EPSILON for candidate in valid_qtys
	):
		# With shipping as item, the total must include its row quantities.
		if abs(so_qty - valid_qtys[1]) > QTY_EPSILON:
			_add(
				issues,
				f"ERPNext item quantity {so_qty.normalize()} is missing shipping item rows "
				f"({valid_qtys[1].normalize()} expected).",
			)

	# When Shopify SKUs coincide with ERPNext item codes, check those lines
	# individually too.  A mapped SKU that differs from the ERPNext code is
	# covered by the aggregate checks above.
	for sku, shop_qty in sorted(components["sku_qty"].items()):
		if sku not in so_code_qty:
			continue
		if abs(so_code_qty[sku] - shop_qty) > QTY_EPSILON:
			_add(
				issues,
				f"ERPNext quantity for item {sku} ({so_code_qty[sku].normalize()}) does not "
				f"match Shopify ({shop_qty.normalize()}).",
			)


# ---------------------------------------------------------------------------
# Payments, authorizations and refunds
# ---------------------------------------------------------------------------
def _financial_status(order, issues):
	raw = str(order.get("financial_status") or "").strip().lower().replace(" ", "_").replace("-", "_")
	if not raw:
		_add(issues, "Shopify financial_status is missing.")
		return ""
	if raw not in SUPPORTED_STATUSES:
		_add(issues, f"Shopify financial_status {raw!r} is unsupported.")
		return ""
	return raw


def _list_transactions(order, issues):
	raw = order.get("transactions")
	if raw is None:
		return []
	if not isinstance(raw, (list, tuple)):
		_add(issues, "Shopify transactions must be a list.")
		return []
	out = []
	for index, tx in enumerate(raw, 1):
		if not isinstance(tx, dict):
			_add(issues, f"Shopify transaction {index} is not an object.")
			continue
		out.append(tx)
	return out


def _refund_transactions(order, order_txs, issues):
	raw = order.get("refunds")
	if raw is None:
		return []
	if not isinstance(raw, (list, tuple)):
		_add(issues, "Shopify refunds must be a list.")
		raw = []
	from_refunds = []
	seen_ids = set()
	for index, refund in enumerate(raw, 1):
		if not isinstance(refund, dict):
			_add(issues, f"Shopify refund {index} is not an object.")
			continue
		refund_id = str(refund.get("id") or index)
		txs = refund.get("transactions")
		if txs is None:
			txs = []
		if not isinstance(txs, (list, tuple)):
			_add(issues, f"Shopify refund {refund_id} transactions must be a list.")
			txs = []
		if not txs:
			_add(issues, f"Refund {refund_id} has no transaction status.")
			continue
		for tx_index, tx in enumerate(txs, 1):
			if not isinstance(tx, dict):
				_add(issues, f"Refund {refund_id} transaction {tx_index} is not an object.")
				continue
			tid = str(tx.get("id") or "")
			if tid:
				if tid in seen_ids:
					continue
				seen_ids.add(tid)
			from_refunds.append(tx)

	if from_refunds:
		# Order.transactions may repeat the same refunds.  Only add one with an
		# id that the refund records did not already name; never add untagged
		# duplicates when the refunds list is present and carries the detail.
		for tx in order_txs:
			if str(tx.get("kind") or "").strip().lower() not in REFUND_KINDS:
				continue
			tid = str(tx.get("id") or "")
			if tid and tid not in seen_ids:
				seen_ids.add(tid)
				from_refunds.append(tx)
		return from_refunds
	return [tx for tx in order_txs if str(tx.get("kind") or "").strip().lower() in REFUND_KINDS]


def _tx_label(tx, index=0):
	ident = tx.get("id") if isinstance(tx, dict) else None
	return f"Shopify transaction {ident}" if ident else f"Shopify transaction {index}"


def _tx_currency_issue(tx, label, currency, issues):
	tx_currency = str(tx.get("currency") or tx.get("currency_code") or "").strip().upper()
	if tx_currency and currency and tx_currency != currency:
		_add(
			issues,
			f"{label} currency {tx_currency} does not match order currency {currency}.",
		)


def _payment_state(order, currency, issues):
	order_txs = _list_transactions(order, issues)
	refund_txs = _refund_transactions(order, order_txs, issues)

	captured = ZERO
	authorized = ZERO
	voided = ZERO
	pending_capture = ZERO
	pending_authorization = ZERO
	pending_cod = ZERO
	refunded = ZERO
	refund_error = False
	malformed = False
	order_cod = _is_cod(_payment_texts(order, [], []))

	for index, tx in enumerate(order_txs, 1):
		kind = str(tx.get("kind") or "").strip().lower()
		status = str(tx.get("status") or "").strip().lower()
		label = _tx_label(tx, index)
		if kind in IGNORED_KINDS:
			continue
		if kind in REFUND_KINDS:
			# Refund records are authoritative when present; this list may repeat
			# them.  Still inspect for a malformed duplicate without summing it.
			continue
		if kind in VOID_KINDS:
			amount = _dec(tx.get("amount"), f"{label} amount", issues)
			if amount is None:
				malformed = True
				continue
			if status not in ("success", "pending", "failure", "error"):
				_add(issues, f"{label} has unsupported status {status or 'missing'!r}.")
				malformed = True
				continue
			if status == "success":
				voided += amount
				_tx_currency_issue(tx, label, currency, issues)
			continue
		if kind not in PAYMENT_KINDS:
			if kind:
				_add(issues, f"{label} has unsupported payment kind {kind!r}.")
				malformed = True
			continue

		amount = _dec(tx.get("amount"), f"{label} amount", issues)
		if amount is None:
			malformed = True
			continue
		if status not in ("success", "pending", "failure", "error", "voided"):
			_add(issues, f"{label} has unsupported status {status or 'missing'!r}.")
			malformed = True
			continue
		_tx_currency_issue(tx, label, currency, issues)

		if status == "success":
			if kind in ("sale", "capture"):
				captured += amount
			elif kind == "authorization":
				authorized += amount
		elif status == "pending" and kind in ("sale", "capture"):
			gateway = str(tx.get("gateway") or "").strip().lower()
			# A COD app commonly records the manual collection as a pending
			# `sale`.  It is not a card capture waiting to happen.  Accept that
			# only with an explicit COD marker; a pending card/online sale must
			# still hold the order.
			tx_cod = _is_cod(_payment_texts({}, [], [tx]))
			manual_collection = order_cod and gateway in ("", "manual")
			if kind == "sale" and (tx_cod or manual_collection):
				pending_cod += amount
			else:
				# A pending capture, even with a COD-looking gateway, is an
				# online capture waiting to happen; do not treat it as manual COD.
				pending_capture += amount
		elif status == "pending" and kind == "authorization":
			pending_authorization += amount

	for index, tx in enumerate(refund_txs, 1):
		label = _tx_label(tx, index)
		kind = str(tx.get("kind") or "").strip().lower()
		if kind and kind not in REFUND_KINDS:
			_add(issues, f"{label} kind {kind!r} is not a refund.")
			malformed = True
		status = str(tx.get("status") or "").strip().lower()
		amount = _dec(
			tx.get("amount"), f"{label} amount", issues, allow_negative=True, absolute=True
		)
		if amount is None:
			malformed = True
			refund_error = True
			continue
		if status != "success":
			refund_error = True
			_add(
				issues,
				f"{label} is {status or 'missing status'}; only successful refunds can be accepted.",
			)
		else:
			refunded += amount
		_tx_currency_issue(tx, label, currency, issues)

	captured = _q(captured)
	authorized = _q(authorized)
	voided = _q(voided)
	pending_capture = _q(pending_capture)
	pending_authorization = _q(pending_authorization)
	pending_cod = _q(pending_cod)
	refunded = _q(refunded)
	open_authorized = max(_q(authorized - captured - voided), ZERO)

	if open_authorized > TOLERANCE:
		_add(
			issues,
			f"Payment authorization {_fmt(open_authorized)} is not captured; wait for capture "
			"or cancel the authorization before importing.",
		)
	if pending_capture > TOLERANCE:
		_add(
			issues,
			f"Payment capture {_fmt(pending_capture)} is still pending; wait for a successful capture.",
		)
	if pending_authorization > TOLERANCE:
		_add(
			issues,
			f"Payment authorization {_fmt(pending_authorization)} is still pending; wait for it to "
			"complete or be cancelled/voided.",
		)
	if pending_cod > TOLERANCE and captured > TOLERANCE:
		_add(
			issues,
			f"Pending COD collection {_fmt(pending_cod)} exists alongside captured payments "
			f"{_fmt(captured)}; verify there is no double collection.",
		)
	if refunded > captured + TOLERANCE:
		_add(
			issues,
			f"Refunds {_fmt(refunded)} exceed captured payments {_fmt(captured)}.",
		)

	return {
		"captured": captured,
		"authorized": authorized,
		"voided": voided,
		"open_authorized": open_authorized,
		"pending_capture": pending_capture,
		"pending_authorization": pending_authorization,
		"pending_cod": pending_cod,
		"refunded": refunded,
		"refund_error": refund_error,
		"malformed": malformed,
		"order_txs": order_txs,
		"refund_txs": refund_txs,
	}


def _outstanding(order, issues):
	value = order.get("total_outstanding")
	if not _raw_known(value):
		return None
	return _dec(value, "Shopify total outstanding", issues)


def _resolve_outstanding(reported, total, payment, issues):
	ambiguous = False
	if reported is not None and total is not None and reported > total + TOLERANCE:
		_add(
			issues,
			f"Shopify outstanding {_fmt(reported)} exceeds order total {_fmt(total)}.",
		)
		ambiguous = True

	# Refunds do not make an already-paid balance collectible again.  Without
	# refunds, total - captured is the expected outstanding and lets a missing
	# field be derived from proven capture amounts.
	derived = None
	if total is not None and not payment["refunded"] and not payment["refund_error"]:
		derived = max(_q(total - payment["captured"]), ZERO)
		if reported is not None and not _close(reported, derived):
			_add(
				issues,
				f"Shopify outstanding {_fmt(reported)} does not match total "
				f"{_fmt(total)} minus captured {_fmt(payment['captured'])} ({_fmt(derived)}).",
			)
			ambiguous = True
	elif reported is None:
		_add(
			issues,
			"Shopify total_outstanding is missing and cannot be derived after refunds.",
		)
		ambiguous = True

	if reported is not None:
		return reported, ambiguous
	if derived is not None:
		return derived, ambiguous
	return None, True


# ---------------------------------------------------------------------------
# Payment classification
# ---------------------------------------------------------------------------
COD_PHRASES = ("cash on delivery", "cash-on-delivery", "collect on delivery")


def _payment_texts(order, order_txs, refund_txs):
	texts = []
	for key in (
		"payment_gateway_names",
		"payment_method",
		"payment_method_name",
		"payment_gateway",
		"gateway",
	):
		value = order.get(key)
		if isinstance(value, (list, tuple)):
			texts.extend(str(item) for item in value if item not in (None, ""))
		elif value not in (None, ""):
			texts.append(str(value))
	for tx in list(order_txs) + list(refund_txs):
		if not isinstance(tx, dict):
			continue
		for key in ("gateway", "payment_method", "payment_method_name"):
			value = tx.get(key)
			if value not in (None, ""):
				texts.append(str(value))
	return texts


def _is_cod(texts):
	for text in texts:
		clean = str(text or "").lower().replace("_", " ").replace("-", " ")
		clean = " ".join(clean.split())
		if any(phrase in clean for phrase in COD_PHRASES):
			return True
		if "cod" in clean.split():
			return True
	return False


def _classify(*, order, status, total, outstanding, payment, issues):
	"""Return (payment_type, cod_amount, payment_is_ambiguous).

	`issues` is shared; classification-specific anomalies are added here so a
	legitimate COD order with an ERP total mismatch still reports COD while the
	caller blocks on the mismatch.
	"""
	if total is None or total < ZERO:
		return "Unknown", ZERO, True

	captured = payment["captured"]
	refunded = payment["refunded"]
	cod_marker = _is_cod(_payment_texts(order, payment["order_txs"], payment["refund_txs"]))

	ambiguous = False
	if (
		payment["malformed"]
		or payment["open_authorized"] > TOLERANCE
		or payment["pending_capture"] > TOLERANCE
		or payment["pending_authorization"] > TOLERANCE
	):
		ambiguous = True
	if payment["pending_cod"] > TOLERANCE and captured > TOLERANCE:
		# A captured advance plus a pending COD sale cannot be assigned safely
		# without knowing whether the COD app will also collect the old total.
		ambiguous = True
	if payment["refund_error"]:
		ambiguous = True  # The specific refund issue was recorded while parsing it.
	if refunded > captured + TOLERANCE:
		ambiguous = True
	if outstanding is not None and outstanding < ZERO:
		ambiguous = True

	# --------------------------------------------------------------
	# Status consistency checks (the status never substitutes for money)
	# --------------------------------------------------------------
	if status == "paid":
		if captured + TOLERANCE < total or (outstanding is not None and outstanding > TOLERANCE):
			_add(
				issues,
				"Shopify financial_status is paid, but captured payments do not cover the order "
				"and clear its outstanding balance.",
			)
			ambiguous = True
	elif status == "authorized":
		if payment["authorized"] <= ZERO:
			_add(
				issues,
				"Shopify financial_status is authorized, but no successful authorization "
				"transaction was found.",
			)
			ambiguous = True
		if captured > ZERO and captured + TOLERANCE >= total:
			_add(
				issues,
				"Shopify financial_status is authorized although the payment is already captured.",
			)
			ambiguous = True
	elif status == "partially_paid":
		if captured <= ZERO:
			_add(
				issues,
				"Shopify financial_status is partially_paid, but no captured payment was found.",
			)
			ambiguous = True
		if outstanding is not None and outstanding <= TOLERANCE:
			_add(
				issues,
				"Shopify financial_status is partially_paid, but no outstanding balance remains.",
			)
			ambiguous = True
	elif status in ("partially_refunded", "refunded"):
		if refunded <= ZERO:
			_add(
				issues,
				f"Shopify financial_status is {status}, but no successful refund transaction was found.",
			)
			ambiguous = True
		if status == "refunded" and captured > ZERO and refunded + TOLERANCE < captured:
			_add(
				issues,
				f"Shopify financial_status is refunded, but refunds {_fmt(refunded)} do not cover "
				f"captured payments {_fmt(captured)}.",
			)
			ambiguous = True
	elif status == "pending" and captured > ZERO:
		_add(
			issues,
			"Shopify financial_status is pending although a payment has been captured.",
		)
		ambiguous = True

	if total == ZERO:
		if captured != ZERO or refunded != ZERO or (outstanding is not None and outstanding != ZERO):
			_add(
				issues,
				"Zero-total order has a captured payment, refund or outstanding balance.",
			)
			return "Unknown", ZERO, True
		if (
			payment["open_authorized"] > TOLERANCE
			or payment["pending_capture"] > TOLERANCE
			or payment["pending_authorization"] > TOLERANCE
		):
			return "Unknown", ZERO, True
		if payment["pending_cod"] > TOLERANCE:
			_add(
				issues,
				f"Zero-total order has a pending COD collection of {_fmt(payment['pending_cod'])}.",
			)
			return "Unknown", ZERO, True
		return ("Unknown", ZERO, True) if ambiguous else ("Free", ZERO, False)

	if outstanding is None:
		_add(issues, "Outstanding amount is unknown; cannot determine courier collection.")
		return "Unknown", ZERO, True

	if payment["pending_cod"] > TOLERANCE:
		if abs(payment["pending_cod"] - outstanding) > TOLERANCE:
			_add(
				issues,
				f"Pending COD collection {_fmt(payment['pending_cod'])} does not match outstanding "
				f"{_fmt(outstanding)}.",
			)
			ambiguous = True

	# A captured payment must be consistent with total and outstanding, except
	# that refunds alter what was kept, not the amount still collectible.
	if captured > total + TOLERANCE:
		_add(
			issues,
			f"Captured payment {_fmt(captured)} exceeds order total {_fmt(total)}.",
		)
		ambiguous = True

	if captured > ZERO:
		if payment["refunded"] and outstanding > TOLERANCE:
			_add(
				issues,
				"An outstanding balance remains after a refund; collection requires manual review.",
			)
			ambiguous = True
		if outstanding > TOLERANCE:
			if captured + outstanding > total + TOLERANCE or captured + outstanding < total - TOLERANCE:
				_add(
					issues,
					f"Captured {_fmt(captured)} plus outstanding {_fmt(outstanding)} does not "
					f"equal order total {_fmt(total)}.",
				)
				ambiguous = True
			if cod_marker:
				if ambiguous:
					return "Unknown", ZERO, True
				return "Partial", outstanding, False
			_add(
				issues,
				"Outstanding amount remains, but the order is not confirmed as Cash on Delivery.",
			)
			if ambiguous:
				return "Unknown", ZERO, True
			return "Partial", ZERO, False

		# Nothing outstanding. A captured amount short of the total cannot be
		# explained by an outstanding balance. A full capture through a COD
		# gateway records money already collected, not an online prepayment;
		# the courier must collect nothing further.
		if captured + TOLERANCE < total:
			_add(
				issues,
				f"Captured payment {_fmt(captured)} is less than order total {_fmt(total)} "
				"while no outstanding balance remains.",
			)
			ambiguous = True
		if ambiguous:
			return "Unknown", ZERO, True
		if cod_marker:
			for tx in payment['order_txs']:
				if (str(tx.get('kind')).lower() in ('sale', 'capture')
						and str(tx.get('status')).lower() == 'success'
						and not _is_cod(_payment_texts({}, [tx], []))):
					_add(issues, 'Paid COD includes a non-COD or unidentified capture. Verify collection manually.')
					return 'Unknown', ZERO, True
			return "Collected COD", ZERO, False
		return "Prepaid", ZERO, False

	# No captured payment.
	if refunded > ZERO:
		_add(issues, "Refund recorded without a captured payment.")
		ambiguous = True

	if cod_marker:
		if outstanding == total:
			if ambiguous:
				return "Unknown", ZERO, True
			return "COD", outstanding, False
		if outstanding < total:
			_add(
				issues,
				f"COD order has outstanding {_fmt(outstanding)} but no captured payment and a "
				f"total of {_fmt(total)}.",
			)
		else:
			_add(
				issues,
				f"COD order outstanding {_fmt(outstanding)} does not equal total {_fmt(total)}.",
			)
		return "Unknown", ZERO, True

	_add(
		issues,
		"No captured payment and no confirmed Cash on Delivery payment method; "
		"cannot determine what the courier should collect.",
	)
	return "Unknown", ZERO, True
