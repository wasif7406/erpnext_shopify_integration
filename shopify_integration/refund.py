"""Shopify refunds as a manual reconciliation workflow.

Each Shopify refund is recorded once per store/refund ID with its verified
transactions, amounts and currency.  This module **never creates or changes
accounting documents**.  An operator must explicitly link an existing ERPNext
credit note / return note (or ignore the refund with a reason).  Re-growth of
an ignored record is deliberate and auditable: reopening restores review with
the reason retained in the action history.

PostEx handles physical returns and COD settlements for many orders.  The
record therefore exposes PostEx-managed orders and warns before an operator
links a document, and a credit note / return note may belong to only one
Shopify refund record.  Nothing here posts ledgers, stock or payments.
"""

from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation

try:  # Keep the payload/evaluation helpers importable in the frappe-free tests.
	import frappe
except ImportError:  # pragma: no cover - exercised only outside a bench
	frappe = None

from .payloads import normalize_datetime

DOCTYPE = "Shopify Refund Record"
TRANSACTION_DOCTYPE = "Shopify Refund Transaction"
LINE_DOCTYPE = "Shopify Refund Line"
ACTION_DOCTYPE = "Shopify Refund Action"

STORE_DOCTYPE = "Shopify Store"
STORE_FIELD = "custom_shopify_store"
ORDER_ID_FIELD = "shopify_order_id"
ORDER_NUMBER_FIELD = "shopify_order_number"

NEEDS_REVIEW = "Needs Review"
READY = "Ready"
LINKED = "Linked"
IGNORED = "Ignored"

VERIFIED = "Verified"
PENDING = "Pending"
FAILED = "Failed"
TRANSACTION_NEEDS_REVIEW = "Needs Review"

STATUSES = (NEEDS_REVIEW, READY, LINKED, IGNORED)
TRANSACTION_STATUSES = (VERIFIED, PENDING, FAILED, TRANSACTION_NEEDS_REVIEW)

WRITE_TOKEN = object()


def _post_action(fn):
	"""Whitelisted action that changes state; GET must never perform it."""
	if frappe is not None and hasattr(frappe, "whitelist"):
		return frappe.whitelist(methods=["POST"])(fn)
	return fn


MONEY_TOLERANCE = Decimal("0.05")
NULL_DATE = None


class RefundError(ValueError):
	"""A refund record cannot be accepted or changed safely."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _value(obj, key, default=None):
	if obj is None:
		return default
	try:
		return obj.get(key, default)
	except (AttributeError, TypeError):
		return getattr(obj, key, default)


def _text(value):
	return str(value or "").strip()


def _now():
	if frappe is not None:
		try:
			return frappe.utils.now_datetime()
		except Exception:
			pass
	return datetime.now()


def _site_tz():
	try:
		return frappe.utils.get_system_timezone() if frappe is not None else None
	except Exception:
		return None


def _current_user():
	try:
		return getattr(frappe.session, "user", None) or "Administrator"
	except Exception:
		return "Administrator"


def _user_error(message):
	"""Raise the Frappe validation error when inside a site, else a plain error."""
	if frappe is not None and hasattr(frappe, "throw"):
		frappe.throw(message)
	raise RefundError(message)


def _log_error(title, message):
	if frappe is None:
		return
	try:
		frappe.log_error(title=title[:140], message=str(message)[:8000])
	except Exception:
		pass


def _bump(run, key, amount=1):
	if run is not None and hasattr(run, "bump"):
		try:
			run.bump(key, amount)
		except Exception:
			pass


def _note(run, text):
	if run is not None and hasattr(run, "note"):
		try:
			run.note(text)
		except Exception:
			pass


def _run_fail(run, step, error, so=None):
	if run is not None and hasattr(run, "fail"):
		try:
			run.fail(step, error, "Sales Order", _value(so, "name"))
		except Exception:
			pass


def _money_decimal(value, *, label, issues, positive=False, nonnegative=True):
	"""Parse a Shopify decimal amount without silently rounding/guessing.

	Shopify refunds are represented to two decimal places in this connector.
	A value with fractions of a paisa cannot be verified exactly and goes to
	manual review instead of being rounded into a different amount.
	"""
	if value in (None, ""):
		issues.append(f"{label} is missing.")
		return None
	if isinstance(value, bool):
		issues.append(f"{label} is not a number.")
		return None
	text = str(value).strip().replace(",", "")
	if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text):
		issues.append(f"{label} is not a valid amount ({value!r}).")
		return None
	try:
		number = Decimal(text)
	except (InvalidOperation, ValueError):
		issues.append(f"{label} is not a valid amount ({value!r}).")
		return None
	if not number.is_finite():
		issues.append(f"{label} must be finite.")
		return None
	cents = number.quantize(Decimal("0.01"))
	if number != cents:
		issues.append(f"{label} has more than two decimal places.")
		return None
	if positive and cents <= 0:
		issues.append(f"{label} must be greater than zero.")
		return None
	if nonnegative and cents < 0:
		issues.append(f"{label} cannot be negative.")
		return None
	return cents


def _quantity(value, *, label, issues):
	if value in (None, ""):
		issues.append(f"{label} is missing.")
		return 0
	if isinstance(value, bool):
		issues.append(f"{label} is not a quantity.")
		return 0
	try:
		number = Decimal(str(value).strip())
	except (InvalidOperation, ValueError):
		issues.append(f"{label} is not a valid quantity ({value!r}).")
		return 0
	if not number.is_finite() or number < 0 or number != number.quantize(Decimal("1")):
		issues.append(f"{label} must be a non-negative whole number.")
		return 0
	return int(number)


def _round_money(value):
	try:
		return float(Decimal(str(value)).quantize(Decimal("0.01")))
	except (InvalidOperation, ValueError, TypeError):
		return 0.0


def _get_tz_datetime(value):
	try:
		return normalize_datetime(value, tz=_site_tz()) if value else None
	except Exception:
		return None


def refund_key(store, refund_id):
	identity = f"{_text(store)}\x1f{_text(refund_id)}"
	return "SHOPREF-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]


def _source_hash(parts):
	blob = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
	return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Pure evaluation: no database writes, no accounting
# ---------------------------------------------------------------------------
def parse_refund(store, refund, order=None, so=None):
	"""Turn one Shopify refund payload into verified record fields.

	``order`` is the Shopify order payload and ``so`` may be None when the order
	is not imported (the record still exists so the refund is not lost).
	"""
	store = _text(store)
	order = order if isinstance(order, dict) else {}
	if not isinstance(refund, dict):
		raise RefundError("Shopify refund payload is not an object.")

	refund_id = _text(refund.get("id"))
	if not refund_id:
		raise RefundError("Shopify refund has no id; it cannot be recorded with per-refund identity.")

	issues = []
	refund_currency = _text(refund.get("currency")).upper()
	order_id = _text(order.get("id") or _value(so, ORDER_ID_FIELD) or refund.get("order_id"))
	order_number = _text(order.get("name") or _value(so, ORDER_NUMBER_FIELD))
	refund_order_id = _text(refund.get("order_id"))

	# Identity/ownership checks. A refund must never attach to a different Store's
	# order or a different Shopify order number.
	if not refund_order_id:
		issues.append("Refund has no order_id; its Shopify order cannot be verified.")
	elif order_id and refund_order_id != order_id:
		issues.append(
			f"Refund order_id {refund_order_id} does not match order {order_id}."
		)
	if so is not None:
		so_store = _text(_value(so, STORE_FIELD))
		if so_store and so_store != store:
			issues.append(f"Sales Order belongs to store {so_store}, not {store}.")
		so_order_id = _text(_value(so, ORDER_ID_FIELD))
		if order_id and so_order_id and so_order_id != order_id:
			issues.append(
				f"Sales Order Shopify order id {so_order_id} does not match order {order_id}."
			)
		so_number = _text(_value(so, ORDER_NUMBER_FIELD))
		if order_number and so_number and so_number != order_number:
			issues.append(
				f"Sales Order Shopify order number {so_number} does not match order {order_number}."
			)
	elif order_id and not refund_order_id:
		issues.append("Refund order_id is missing.")

	if not refund_currency:
		issues.append("Refund currency is missing.")

	order_currencies = {
		_text(v).upper()
		for v in (
			order.get("currency"),
			order.get("presentment_currency"),
			_value(so, "currency"),
		)
		if _text(v)
	}
	if refund_currency and order_currencies and refund_currency not in order_currencies:
		issues.append(
			f"Refund currency {refund_currency} does not match order currency "
			f"{', '.join(sorted(order_currencies))}."
		)

	# Transactions: every financial refund transaction must be understood and
	# successful before the refund can be called verified.
	transactions = []
	txn_ids = set()
	refund_amount = Decimal("0.00")
	has_failure = False
	has_pending = False
	refund_txn_count = 0
	raw_txns = refund.get("transactions")
	if raw_txns is None:
		raw_txns = []
	if not isinstance(raw_txns, list):
		issues.append("Refund transactions is not a list.")
		raw_txns = []

	for index, raw in enumerate(raw_txns, 1):
		label = f"Refund transaction {index}"
		if not isinstance(raw, dict):
			issues.append(f"{label} is not an object.")
			continue
		txn_id = _text(raw.get("id"))
		if not txn_id:
			issues.append(f"{label} has no id.")
		elif txn_id in txn_ids:
			issues.append(f"Transaction {txn_id} appears more than once in the refund.")
		else:
			txn_ids.add(txn_id)
		kind = _text(raw.get("kind")).lower()
		status = _text(raw.get("status")).lower()
		currency = _text(raw.get("currency")).upper()
		amount = _money_decimal(
			raw.get("amount"), label=f"{label} amount", issues=issues, positive=True
		)
		if kind != "refund":
			issues.append(f"{label} has kind {kind or '(missing)'} instead of refund.")
		if status not in ("success", "pending", "failure", "error"):
			issues.append(f"{label} has unrecognised status {status or '(missing)'}.")
		if not currency:
			issues.append(f"{label} currency is missing.")
		elif refund_currency and currency != refund_currency:
			issues.append(
				f"{label} currency {currency} does not match refund currency {refund_currency}."
			)
		if raw.get("order_id") not in (None, "") and order_id and _text(raw.get("order_id")) != order_id:
			issues.append(f"{label} refers to another order.")
		if status in ("failure", "error"):
			has_failure = True
		elif status == "pending":
			has_pending = True
		if raw.get("kind") and kind == "refund":
			refund_txn_count += 1
			if amount is not None:
				refund_amount += amount
		transactions.append(
			{
				"transaction_id": txn_id,
				"kind": kind,
				"status": status,
				"amount": _round_money(amount) if amount is not None else 0.0,
				"currency": currency,
				"gateway": _text(raw.get("gateway")),
				"created_at": _get_tz_datetime(raw.get("created_at")),
				"processed_at": _get_tz_datetime(raw.get("processed_at")),
				"error_message": _text(raw.get("error_code") or raw.get("message"))[:500],
			}
		)

	refund_amount = _round_money(refund_amount)
	refund_currency_effective = refund_currency
	if not refund_currency_effective and transactions:
		refund_currency_effective = transactions[0].get("currency") or ""

	# Lines are informational for the operator; malformed line data still blocks
	# verification because it is part of the refund evidence presented to them.
	refund_lines = []
	raw_lines = refund.get("refund_line_items")
	if raw_lines is None:
		raw_lines = []
	if not isinstance(raw_lines, list):
		issues.append("Refund line items is not a list.")
		raw_lines = []
	for index, raw in enumerate(raw_lines, 1):
		label = f"Refund line {index}"
		if not isinstance(raw, dict):
			issues.append(f"{label} is not an object.")
			continue
		line_item = raw.get("line_item") if isinstance(raw.get("line_item"), dict) else {}
		line_id = _text(raw.get("line_item_id") or line_item.get("id"))
		if not line_id:
			issues.append(f"{label} has no line_item_id.")
		quantity = _quantity(raw.get("quantity"), label=f"{label} quantity", issues=issues)
		subtotal = raw.get("subtotal_set", raw.get("subtotal"))
		total_tax = raw.get("total_tax_set", raw.get("total_tax"))
		total = raw.get("total_set", raw.get("total"))
		subtotal_amt = _money_decimal(
			subtotal if subtotal is not None else "0", label=f"{label} subtotal", issues=issues
		)
		tax_amt = _money_decimal(
			total_tax if total_tax is not None else "0", label=f"{label} total tax", issues=issues
		)
		total_amt = _money_decimal(
			total if total is not None else "0", label=f"{label} total", issues=issues
		)
		refund_lines.append(
			{
				"shopify_line_item_id": line_id,
				"sku": _text(line_item.get("sku") or raw.get("sku")),
				"title": _text(line_item.get("title") or raw.get("title"))[:500],
				"variant_id": _text(line_item.get("variant_id") or raw.get("variant_id")),
				"quantity": quantity,
				"line_subtotal": _round_money(subtotal_amt),
				"line_tax": _round_money(tax_amt),
				"line_total": _round_money(total_amt),
				"currency": _text(raw.get("currency") or refund_currency).upper(),
				"restock_type": _text(raw.get("restock_type")),
				"location_id": _text(raw.get("location_id")),
			}
		)

	# A refund cannot be verified without a real financial refund transaction.
	if not refund_txn_count:
		issues.append("Refund has no refund transaction to verify.")

	order_total = None
	raw_order_total = order.get("current_total_price") or order.get("total_price")
	if raw_order_total not in (None, ""):
		order_total = _money_decimal(
			raw_order_total, label="Order total", issues=issues
		)
	if order_total is not None and Decimal(str(refund_amount)) > order_total + MONEY_TOLERANCE:
		issues.append(
			f"Refund amount {refund_amount:.2f} exceeds Shopify order total {float(order_total):.2f}."
		)

	if issues:
		transaction_status = TRANSACTION_NEEDS_REVIEW
		verification_message = "; ".join(dict.fromkeys(issues))
	elif has_failure:
		transaction_status = FAILED
		verification_message = "One or more refund transactions failed or errored."
	elif has_pending:
		transaction_status = PENDING
		verification_message = "One or more refund transactions are still pending."
	elif refund_txn_count and all(item["status"] == "success" for item in transactions):
		transaction_status = VERIFIED
		verification_message = ""
	else:
		transaction_status = TRANSACTION_NEEDS_REVIEW
		verification_message = "Refund transactions are not all successfully completed."

	postex_managed, postex_reference, postex_warning = _postex_info(so)
	hash_parts = {
		"store": store,
		"refund_id": refund_id,
		"order_id": order_id,
		"currency": refund_currency_effective,
		"amount": refund_amount,
		"transactions": transactions,
		"lines": refund_lines,
	}
	return {
		"store": store,
		"shopify_refund_id": refund_id,
		"refund_key": refund_key(store, refund_id),
		"shopify_order_id": order_id,
		"order_number": order_number,
		"refund_created_at": _get_tz_datetime(refund.get("created_at")),
		"refund_processed_at": _get_tz_datetime(refund.get("processed_at")),
		"refund_currency": refund_currency_effective,
		"order_currency": _text(order.get("currency") or order.get("presentment_currency") or _value(so, "currency")).upper(),
		"refund_amount": refund_amount,
		"transaction_status": transaction_status,
		"verification_message": verification_message,
		"issues": issues,
		"transactions": transactions,
		"refund_lines": refund_lines,
		"shopify_note": _text(refund.get("note"))[:1000],
		"postex_managed": 1 if postex_managed else 0,
		"postex_reference": postex_reference,
		"postex_warning": postex_warning,
		"source_hash": _source_hash(hash_parts),
	}


# ---------------------------------------------------------------------------
# PostEx duplication awareness (read-only)
# ---------------------------------------------------------------------------
def _postex_info(so):
	"""Return (managed, reference, warning) for a PostEx-handled Sales Order."""
	if so is None:
		return False, "", ""
	courier = _text(_value(so, "custom_courier"))
	tracking = _text(_value(so, "custom_postex_tracking_number"))
	return_entry = _text(_value(so, "custom_postex_return_entry"))
	delivery_note = _text(_value(so, "custom_postex_delivery_note"))
	invoice = _text(_value(so, "custom_postex_sales_invoice"))
	status = _text(_value(so, "custom_postex_status"))
	managed = (
		"postex" in courier.lower()
		or any((tracking, return_entry, delivery_note, invoice, status))
	)
	if not managed:
		return False, "", ""
	refs = []
	if tracking:
		refs.append(f"tracking {tracking}")
	if return_entry:
		refs.append(f"return {return_entry}")
	if delivery_note:
		refs.append(f"delivery {delivery_note}")
	if invoice:
		refs.append(f"invoice {invoice}")
	if status:
		refs.append(f"status {status}")
	if not refs:
		refs.append(f"courier {courier}")
	reference = "; ".join(refs)[:500]
	warning = (
		"PostEx manages this order. Link the existing PostEx return / credit documents or "
		"explicitly Ignore this refund; do not create a duplicate return or stock reversal."
	)
	if return_entry:
		warning += f" Sales Order records PostEx return document {return_entry}."
	return True, reference, warning


# ---------------------------------------------------------------------------
# Synchronization: record only; never posts accounting
# ---------------------------------------------------------------------------
def _find_existing(store, refund_id, key):
	if frappe is None:
		return None
	try:
		name = frappe.db.get_value(
			DOCTYPE,
			{"store": store, "shopify_refund_id": refund_id},
			"name",
		)
	except Exception:
		name = None
	if name:
		return name
	try:
		return name if frappe.db.exists(DOCTYPE, key) else None
	except Exception:
		return None


def _load_doc(name):
	try:
		return frappe.get_doc(DOCTYPE, name)
	except Exception as exc:
		raise RefundError(f"Shopify Refund Record {name} could not be loaded: {exc}") from exc


def _flags(doc):
	value = _value(doc, "flags")
	if value is None:
		try:
			doc.flags = {}
		except Exception:
			pass
		value = _value(doc, "flags")
	return value


def _save_new(doc):
	if frappe is None:
		raise RefundError("Frappe is not available.")
	flags = _flags(doc)
	try:
		if isinstance(flags, dict):
			flags["shopify_refund_write"] = WRITE_TOKEN
		else:
			flags.shopify_refund_write = WRITE_TOKEN
		doc.insert(ignore_permissions=True)
	finally:
		if flags is not None:
			if isinstance(flags, dict):
				flags["shopify_refund_write"] = None
			else:
				flags.shopify_refund_write = None


def _save_existing(doc):
	if frappe is None:
		raise RefundError("Frappe is not available.")
	flags = _flags(doc)
	try:
		if isinstance(flags, dict):
			flags["shopify_refund_write"] = WRITE_TOKEN
		else:
			flags.shopify_refund_write = WRITE_TOKEN
		doc.save(ignore_permissions=True)
	finally:
		if flags is not None:
			if isinstance(flags, dict):
				flags["shopify_refund_write"] = None
			else:
				flags.shopify_refund_write = None


def _notify_refund(doc, kind):
	if frappe is None:
		return
	name = _value(doc, "name") or _value(doc, "refund_key") or "(new)"
	order = _value(doc, "order_number") or _value(doc, "shopify_order_id") or "(unknown order)"
	amount = _value(doc, "refund_amount") or 0
	currency = _value(doc, "refund_currency") or ""
	status = _value(doc, "status") or ""
	if kind == "ready":
		subject = f"Shopify refund ready for review — {order}"
	else:
		subject = f"Shopify refund needs review — {order}"
	lines = [
		f"Refund: {_value(doc, 'shopify_refund_id') or '(missing)'}",
		f"Store: {_value(doc, 'store') or '(missing)'} / order {order}",
		f"Sales Order: {_value(doc, 'sales_order') or '(not linked)'}",
		f"Status: {status} (transactions {_value(doc, 'transaction_status') or '(unknown)'})",
		f"Amount: {amount} {currency}".strip(),
	]
	reason = _value(doc, "review_reason") or _value(doc, "verification_message") or _value(doc, "postex_warning")
	if reason:
		lines.append(f"Review: {reason}")
	lines.append(f"Record: {name}")
	lines.append("No accounting documents were created. Link existing ERPNext documents or Ignore with a reason.")
	try:
		frappe.get_doc(
			{
				"doctype": "Notification Log",
				"subject": subject[:140],
				"email_content": "\n".join(lines)[:2000],
				"for_user": "Administrator",
				"type": "Alert",
			}
		).insert(ignore_permissions=True)
	except Exception as exc:
		_log_error("Shopify: refund notification failed", f"{name}: {exc}")


def _sync_parsed(cfg, so, order, parsed, run=None, extra_hold=""):
	"""Persist one parsed refund. Caller owns the transaction; no commit here."""
	store = cfg.name
	refund_id = parsed["shopify_refund_id"]
	key = parsed["refund_key"]
	existing_name = _find_existing(store, refund_id, key)
	now = _now()
	new = existing_name is None
	if new:
		doc = frappe.get_doc(
			{
				"doctype": DOCTYPE,
				"store": store,
				"shopify_refund_id": refund_id,
				"refund_key": key,
				"shopify_order_id": parsed["shopify_order_id"],
				"source_hash": parsed["source_hash"],
				"status": NEEDS_REVIEW,
				"transaction_status": parsed["transaction_status"],
			}
		)
		before_status = None
		existing_hold = ""
	else:
		doc = _load_doc(existing_name)
		before_status = _text(doc.get("status")) or NEEDS_REVIEW
		if _text(doc.get("store")) and _text(doc.get("store")) != store:
			raise RefundError(f"Refund {refund_id} belongs to another store.")
		if _text(doc.get("shopify_refund_id")) and _text(doc.get("shopify_refund_id")) != refund_id:
			raise RefundError("Refund identity changed; review manually.")
		stored_order_id = _text(doc.get("shopify_order_id"))
		if stored_order_id and parsed["shopify_order_id"] and stored_order_id != parsed["shopify_order_id"]:
			raise RefundError(
				f"Refund {refund_id} was recorded for order {stored_order_id}, not {parsed['shopify_order_id']}."
			)
		existing_hold = _text(doc.get("review_hold"))

	# Preserve known ownership; never silently re-point a refund to another order.
	extra_review = []
	sales_order = _text(_value(doc, "sales_order")) if not new else ""
	company = _text(_value(doc, "company")) if not new else ""
	customer = _text(_value(doc, "customer")) if not new else ""
	if so is not None:
		incoming_sales_order = _text(_value(so, "name"))
		if sales_order and incoming_sales_order and sales_order != incoming_sales_order:
			extra_review.append(
				f"Sales Order match changed from {sales_order} to {incoming_sales_order}; review manually."
			)
		elif incoming_sales_order:
			sales_order = incoming_sales_order
		incoming_company = _text(_value(so, "company"))
		incoming_customer = _text(_value(so, "customer"))
		if company and incoming_company and company != incoming_company:
			extra_review.append(
				f"Company changed from {company} to {incoming_company}; review manually."
			)
		elif incoming_company:
			company = incoming_company
		if customer and incoming_customer and customer != incoming_customer:
			extra_review.append(
				f"Customer changed from {customer} to {incoming_customer}; review manually."
			)
		elif incoming_customer:
			customer = incoming_customer

	hold_parts = []
	if existing_hold:
		hold_parts.append(existing_hold)
	if extra_hold:
		hold_parts.append(extra_hold)
	if not new:
		old_currency = _text(doc.get("refund_currency")).upper()
		new_currency = _text(parsed.get("refund_currency")).upper()
		old_amount = doc.get("refund_amount")
		new_amount = parsed.get("refund_amount")
		if old_currency and old_currency != new_currency:
			hold_parts.append(
				f"Refund currency changed from {old_currency} to {new_currency}; verify before linking."
			)
		elif old_amount is not None and abs(float(old_amount or 0) - float(new_amount or 0)) > 0.005:
			hold_parts.append(
				f"Refund amount changed from {_round_money(old_amount):.2f} to "
				f"{_round_money(new_amount):.2f}; verify before linking."
			)
		linked_hash = _text(doc.get("linked_source_hash"))
		has_links = bool(_text(doc.get("credit_note")) or _text(doc.get("return_note")))
		if has_links and linked_hash and linked_hash != parsed["source_hash"]:
			hold_parts.append(
				"Refund details changed after manual linking; verify the linked documents and relink."
			)
	# A duplicate/conflicting refund payload must never silently replace evidence.
	hold_parts.extend(extra_review)
	review_hold = "; ".join(dict.fromkeys(part for part in hold_parts if part))[:1000]

	postex_managed = parsed.get("postex_managed") or 0
	postex_reference = parsed.get("postex_reference") or ""
	postex_warning = parsed.get("postex_warning") or ""
	if so is None and not new:
		# Keep the last known PostEx context until a Sales Order is available again.
		postex_managed = doc.get("postex_managed") or 0
		postex_reference = doc.get("postex_reference") or ""
		postex_warning = doc.get("postex_warning") or ""

	has_links = bool(_text(_value(doc, "credit_note")) or _text(_value(doc, "return_note")))
	linked_hash = _text(_value(doc, "linked_source_hash")) if not new else ""
	verification_message = _text(parsed.get("verification_message"))
	transaction_status = _text(parsed.get("transaction_status")) or TRANSACTION_NEEDS_REVIEW

	review_parts = []
	if not sales_order:
		review_parts.append("Sales Order is not linked yet; import or match the order before linking documents.")
	if review_hold:
		review_parts.append(review_hold)
	if has_links and linked_hash and linked_hash != parsed["source_hash"]:
		review_parts.append(
			"Refund details changed after manual linking; verify the linked credit/return documents and relink."
		)
	review_reason = "; ".join(dict.fromkeys(part for part in review_parts if part))[:1000]

	base_ok = (
		transaction_status == VERIFIED
		and not parsed.get("issues")
		and not verification_message
		and bool(sales_order)
		and not review_hold
	)
	if new:
		status = READY if base_ok and not has_links else NEEDS_REVIEW
	elif before_status == IGNORED:
		status = IGNORED
	elif has_links:
		status = LINKED if base_ok and linked_hash == parsed["source_hash"] else NEEDS_REVIEW
	else:
		status = READY if base_ok else NEEDS_REVIEW
	# Never let a non-ignored record become Ready while a review hold is present.
	if status == READY and review_hold:
		status = NEEDS_REVIEW
	if status == NEEDS_REVIEW and not review_reason and not verification_message and transaction_status == VERIFIED:
		review_reason = "Manual review is required before this refund can be linked."
	if status in (NEEDS_REVIEW, READY) and not verification_message and transaction_status == VERIFIED:
		verification_message = ""

	# Capture the stored values before updating so an unchanged poll does not
	# rewrite the record or emit another notification.
	previous = {}
	if not new:
		for field in (
			"shopify_order_id", "order_number", "sales_order", "company", "customer",
			"status", "transaction_status", "refund_amount", "refund_currency",
			"order_currency", "refund_created_at", "refund_processed_at", "shopify_note",
			"verification_message", "review_reason", "review_hold", "postex_managed",
			"postex_reference", "postex_warning", "source_hash",
		):
			previous[field] = _value(doc, field)

	# Populate fields. Manual fields are intentionally not touched on sync.
	doc.set("store", store)
	doc.set("shopify_refund_id", refund_id)
	doc.set("refund_key", key)
	doc.set("shopify_order_id", parsed["shopify_order_id"] or (_value(doc, "shopify_order_id") if not new else ""))
	doc.set("order_number", parsed["order_number"] or (_value(doc, "order_number") if not new else ""))
	doc.set("sales_order", sales_order)
	doc.set("company", company)
	doc.set("customer", customer)
	doc.set("status", status)
	doc.set("transaction_status", transaction_status)
	doc.set("refund_amount", parsed["refund_amount"])
	doc.set("refund_currency", parsed["refund_currency"])
	doc.set("order_currency", parsed["order_currency"])
	doc.set("refund_created_at", parsed["refund_created_at"])
	doc.set("refund_processed_at", parsed["refund_processed_at"])
	doc.set("shopify_note", parsed["shopify_note"])
	doc.set("verification_message", verification_message)
	doc.set("review_reason", review_reason if status != IGNORED else (_value(doc, "review_reason") if not new else ""))
	doc.set("review_hold", review_hold)
	doc.set("postex_managed", 1 if postex_managed else 0)
	doc.set("postex_reference", postex_reference)
	doc.set("postex_warning", postex_warning)
	doc.set("source_hash", parsed["source_hash"])
	doc.set("transactions", parsed["transactions"])
	doc.set("refund_lines", parsed["refund_lines"])
	doc.set("last_synced_on", now)

	notify = False
	if new:
		notify = status in (NEEDS_REVIEW, READY)
	else:
		# Notify on transitions that require attention, not on every poll of the
		# same unresolved refund. Ignored is a human decision and is not noisy.
		if before_status != status and status in (NEEDS_REVIEW, READY):
			notify = True
	if notify:
		doc.set("last_notified_on", now)

	# Avoid rewriting unchanged records on every poll. Child arrays are rewritten
	# only with a changed payload; manual fields are preserved on all saves.
	should_save = new or bool(notify)
	if not new and not should_save:
		for field, old in previous.items():
			new_value = _value(doc, field)
			if _text(old) != _text(new_value):
				should_save = True
				break
		if _text(previous.get("refund_amount")) != _text(parsed.get("refund_amount")):
			should_save = True

	if should_save:
		if new:
			_save_new(doc)
		else:
			_save_existing(doc)
		if notify:
			_notify_refund(doc, "ready" if status == READY else "review")
		outcome = "created" if new else "updated"
	else:
		outcome = "unchanged"

	_name = _value(doc, "name") or key
	_bump(run, "refunds_recorded" if new else "refunds_updated")
	if status == NEEDS_REVIEW:
		_bump(run, "refunds_need_review")
	return {
		"name": _name,
		"status": status,
		"transaction_status": transaction_status,
		"outcome": outcome,
		"sales_order": sales_order,
	}


@contextmanager
def _refund_lock(store, refund_id):
	"""Per-refund lock when the Frappe filelock helper is available."""
	try:
		from frappe.utils.synchronization import LockTimeoutError, filelock
	except Exception:
		yield True
		return
	try:
		with filelock(f"shopify-refund-{store}-{refund_id}", timeout=0):
			yield True
	except LockTimeoutError:
		yield False


def sync_refunds(cfg, so, order, run=None):
	"""Record all refunds embedded in a Shopify order payload.

	``so`` may be ``None`` when the order is not imported yet; the refund is
	still recorded under its store/refund identity and marked Needs Review.
	No accounting document is created or changed and no commit is performed.
	"""
	summary = {
		"seen": 0,
		"recorded": 0,
		"updated": 0,
		"unchanged": 0,
		"needs_review": 0,
		"failures": 0,
		"skipped_locked": 0,
		"records": [],
	}
	if cfg is None:
		return summary
	if not getattr(cfg, "enabled", True) or not getattr(cfg, "pull_enabled", True):
		summary["skipped"] = "store pull is disabled"
		return summary
	order = order if isinstance(order, dict) else {}
	refunds = order.get("refunds") or []
	if not isinstance(refunds, list):
		refunds = []

	# Dry-run: evaluate only, never write records, notifications or logs.
	if getattr(cfg, "dry_run", False):
		for raw in refunds:
			try:
				parsed = parse_refund(cfg.name, raw, order, so)
				summary["seen"] += 1
				summary["records"].append(
					{
						"name": parsed["refund_key"],
						"status": READY if parsed["transaction_status"] == VERIFIED and so else NEEDS_REVIEW,
						"transaction_status": parsed["transaction_status"],
						"outcome": "dry_run",
					}
				)
				if parsed["transaction_status"] != VERIFIED or so is None:
					summary["needs_review"] += 1
			except RefundError as exc:
				summary["failures"] += 1
				_note(run, f"dry run refund rejected: {exc}")
		summary["dry_run"] = True
		_note(run, f"dry run: would evaluate {summary['seen']} refund(s)")
		return summary

	seen_ids = {}
	for raw in refunds:
		refund_id = _text(_value(raw, "id")) if isinstance(raw, dict) else ""
		if not refund_id:
			summary["failures"] += 1
			message = "Shopify refund has no id; it cannot be recorded with per-refund identity."
			_note(run, message)
			_run_fail(run, "refund", message, so)
			_log_error("Shopify: refund rejected", message)
			continue
		summary["seen"] += 1
		_bump(run, "refunds_seen")
		try:
			parsed = parse_refund(cfg.name, raw, order, so)
		except Exception as exc:
			summary["failures"] += 1
			message = f"Refund {refund_id}: {exc}"
			_note(run, message)
			_run_fail(run, "refund", message, so)
			_log_error("Shopify: refund parse failed", message)
			continue
		extra_hold = ""
		previous_same = seen_ids.get(refund_id)
		if previous_same is not None:
			if previous_same == parsed["source_hash"]:
				summary["unchanged"] += 1
				_note(run, f"duplicate refund payload {refund_id} ignored")
				continue
			extra_hold = (
				f"Duplicate Shopify refund ID {refund_id} appears with conflicting details in this payload; "
				"review manually."
			)
		else:
			seen_ids[refund_id] = parsed["source_hash"]

		try:
			with _refund_lock(cfg.name, refund_id) as acquired:
				if not acquired:
					summary["skipped_locked"] += 1
					_note(run, f"skipped refund {refund_id}: another worker is recording it")
					continue
				record = _sync_parsed(cfg, so, order, parsed, run=run, extra_hold=extra_hold)
		except Exception as exc:
			summary["failures"] += 1
			message = f"Refund {refund_id}: {exc}"
			_note(run, message)
			_run_fail(run, "refund", message, so)
			_log_error("Shopify: refund record failed", message)
			continue

		summary["records"].append(record)
		count_key = {"created": "recorded", "updated": "updated", "unchanged": "unchanged"}.get(
			record["outcome"], record["outcome"]
		)
		summary[count_key] = summary.get(count_key, 0) + 1
		if record["status"] == NEEDS_REVIEW:
			summary["needs_review"] += 1
	return summary


# ---------------------------------------------------------------------------
# Manual workflow actions
# ---------------------------------------------------------------------------
def _document_permission_read(doc):
	try:
		if hasattr(doc, "check_permission"):
			doc.check_permission("read")
	except Exception as exc:
		raise RefundError(f"Not permitted to read the linked ERPNext document: {exc}") from exc


def _assert_record_permission(doc):
	try:
		if hasattr(doc, "check_permission"):
			doc.check_permission("write")
	except Exception as exc:
		raise RefundError(f"Not permitted to change this Shopify Refund Record: {exc}") from exc


def _require_reason(reason, label="reason"):
	text = _text(reason)
	if not text:
		_user_error(f"A {label} is required for this refund action.")
	return text[:1000]


def _load_so_for_record(doc):
	name = _text(_value(doc, "sales_order"))
	if not name:
		_user_error("Link the Shopify Refund Record to a Sales Order before linking ERPNext documents.")
	try:
		so = frappe.get_doc("Sales Order", name)
	except Exception as exc:
		_user_error(f"Sales Order {name} could not be loaded: {exc}")
	return name, so


def _so_matches_record(so, doc):
	store = _text(_value(so, STORE_FIELD))
	if store and store != _text(_value(doc, "store")):
		_user_error(f"Sales Order {_value(so, 'name')} belongs to store {store}.")
	order_id = _text(_value(so, ORDER_ID_FIELD))
	refund_order_id = _text(_value(doc, "shopify_order_id"))
	if order_id and refund_order_id and order_id != refund_order_id:
		_user_error(
			f"Sales Order {_value(so, 'name')} belongs to Shopify order {order_id}, not {refund_order_id}."
		)
	if not order_id and not store:
		# Legacy rows might carry only the human order number or po_no.
		number = _text(_value(doc, "order_number"))
		candidates = {_text(_value(so, ORDER_NUMBER_FIELD)), _text(_value(so, "po_no"))}
		if not number or number not in candidates:
			_user_error(
				f"Sales Order {_value(so, 'name')} has no Shopify order/store match for this refund."
			)
	if _text(_value(doc, "company")) and _text(_value(so, "company")) and _text(_value(doc, "company")) != _text(_value(so, "company")):
		_user_error("Sales Order company does not match the refund record.")
	if _text(_value(doc, "customer")) and _text(_value(so, "customer")) and _text(_value(doc, "customer")) != _text(_value(so, "customer")):
		_user_error("Sales Order customer does not match the refund record.")
	return so


def _doc_links_to_order(doc, doctype, so, record):
	"""Check that a credit note / return note belongs to the refund's order.

	Only reads the supplied document (and its return_against source/returned
	delivery note). It rejects documents linked to another store/order rather
	than accepting a matching amount alone.
	"""
	so_items = {_text(_value(row, "name")) for row in (_value(so, "items") or [])}
	order_id = _text(_value(record, "shopify_order_id"))
	store = _text(_value(record, "store"))
	linked_store = _text(_value(doc, STORE_FIELD))
	if linked_store and linked_store != store:
		return False, f"{doctype} {_value(doc, 'name')} belongs to another Shopify store."
	linked_order = _text(_value(doc, ORDER_ID_FIELD))
	if linked_order and order_id and linked_order != order_id:
		return False, f"{doctype} {_value(doc, 'name')} belongs to another Shopify order."
	items = _value(doc, "items") or []
	for row in items:
		if _text(_value(row, "sales_order")) == _text(_value(so, "name")):
			return True, ""
		if _text(_value(row, "so_detail")) in so_items:
			return True, ""
		if doctype == "Delivery Note" and _text(_value(row, "against_sales_order")) == _text(_value(so, "name")):
			return True, ""
	if linked_order and linked_order == order_id:
		return True, ""
	# A return document created by ERPNext from the original document may not
	# copy the custom order link onto every child row. Follow return_against one
	# level and verify the original document as well.
	returning = _text(_value(doc, "return_against"))
	if returning:
		try:
			original = frappe.get_doc(doctype, returning)
		except Exception:
			return False, f"{doctype} {_value(doc, 'name')} return_against {returning} could not be verified."
		_document_permission_read(original)
		if doctype == "Sales Invoice":
			for row in _value(original, "items") or []:
				if _text(_value(row, "sales_order")) == _text(_value(so, "name")):
					return True, ""
		if doctype == "Delivery Note":
			for row in _value(original, "items") or []:
				if _text(_value(row, "against_sales_order")) == _text(_value(so, "name")):
					return True, ""
		orig_order = _text(_value(original, ORDER_ID_FIELD))
		orig_store = _text(_value(original, STORE_FIELD))
		if orig_store and orig_store != store:
			return False, f"{doctype} {_value(doc, 'name')} is a return of another store's document."
		if orig_order and order_id and orig_order == order_id:
			return True, ""
	return False, f"{doctype} {_value(doc, 'name')} is not linked to Sales Order {_value(so, 'name')}."


def _validate_credit_note(record, so, name):
	try:
		doc = frappe.get_doc("Sales Invoice", name)
	except Exception as exc:
		_user_error(f"Credit note {name} could not be loaded: {exc}")
	_document_permission_read(doc)
	if _text(_value(doc, "docstatus")) not in ("1", "1.0") and int(_value(doc, "docstatus") or 0) != 1:
		_user_error(f"Credit note {name} must be submitted.")
	if not _value(doc, "is_return"):
		_user_error(f"Sales Invoice {name} is not a credit note (is_return is not set).")
	if _text(_value(doc, "company")) != _text(_value(so, "company")):
		_user_error(f"Credit note {name} belongs to another company.")
	if _text(_value(doc, "customer")) != _text(_value(so, "customer")):
		_user_error(f"Credit note {name} belongs to another customer.")
	belongs, why = _doc_links_to_order(doc, "Sales Invoice", so, record)
	if not belongs:
		_user_error(why)
	try:
		amount = abs(Decimal(str(_value(doc, "grand_total") or "0")))
	except (InvalidOperation, ValueError, TypeError):
		_user_error(f"Credit note {name} has no verifiable grand total.")
	currency = _text(_value(doc, "currency")).upper()
	refund_currency = _text(_value(record, "refund_currency")).upper()
	if currency and refund_currency and currency != refund_currency:
		_user_error(f"Credit note {name} currency {currency} does not match refund currency {refund_currency}.")
	amount = abs(amount).quantize(Decimal("0.01"))
	return doc, amount


def _validate_return_note(record, so, name):
	try:
		doc = frappe.get_doc("Delivery Note", name)
	except Exception as exc:
		_user_error(f"Return note {name} could not be loaded: {exc}")
	_document_permission_read(doc)
	if int(_value(doc, "docstatus") or 0) != 1:
		_user_error(f"Return note {name} must be submitted.")
	if not _value(doc, "is_return"):
		_user_error(f"Delivery Note {name} is not a return note (is_return is not set).")
	if _text(_value(doc, "company")) != _text(_value(so, "company")):
		_user_error(f"Return note {name} belongs to another company.")
	if _text(_value(doc, "customer")) != _text(_value(so, "customer")):
		_user_error(f"Return note {name} belongs to another customer.")
	belongs, why = _doc_links_to_order(doc, "Delivery Note", so, record)
	if not belongs:
		_user_error(why)
	return doc


def _linked_to_other_refund(field, document_name, current_name):
	if not document_name:
		return None
	try:
		rows = frappe.get_all(
			DOCTYPE,
			filters={field: document_name},
			fields=["name"],
			limit=10,
		)
	except Exception:
		rows = []
	for row in rows or []:
		name = _text(_value(row, "name")) if not isinstance(row, str) else _text(row)
		if name and name != current_name:
			return name
	return None


def _append_action(doc, action, reason="", credit_note="", return_note="", details=""):
	row = {
		"action": action,
		"reason": _text(reason)[:1000],
		"credit_note": _text(credit_note),
		"return_note": _text(return_note),
		"performed_by": _current_user(),
		"performed_on": _now(),
		"details": _text(details)[:1000],
	}
	try:
		doc.append("actions", row)
	except Exception:
		rows = list(_value(doc, "actions") or [])
		rows.append(row)
		doc.set("actions", rows)


def _remaining_review(doc):
	"""Why an unlinked record is not ready, based on its current fields."""
	reasons = []
	if _text(_value(doc, "transaction_status")) != VERIFIED or _text(_value(doc, "verification_message")):
		reasons.append(_text(_value(doc, "verification_message")) or "Refund transactions are not verified.")
	if not _text(_value(doc, "sales_order")):
		reasons.append("Sales Order is not linked yet; import or match the order before linking documents.")
	hold = _text(_value(doc, "review_hold"))
	if hold:
		reasons.append(hold)
	links = bool(_text(_value(doc, "credit_note")) or _text(_value(doc, "return_note")))
	if links:
		linked_hash = _text(_value(doc, "linked_source_hash"))
		if not linked_hash or linked_hash != _text(_value(doc, "source_hash")):
			reasons.append("Refund details changed after manual linking; verify the linked documents and relink.")
	return "; ".join(dict.fromkeys(reasons))[:1000]


def _status_from_doc(doc):
	so_name = _text(_value(doc, "sales_order"))
	verified = _text(_value(doc, "transaction_status")) == VERIFIED and not _text(_value(doc, "verification_message"))
	hold = _text(_value(doc, "review_hold"))
	links = bool(_text(_value(doc, "credit_note")) or _text(_value(doc, "return_note")))
	if not so_name or not verified or hold:
		return NEEDS_REVIEW
	if links:
		linked_hash = _text(_value(doc, "linked_source_hash"))
		source_hash = _text(_value(doc, "source_hash"))
		return LINKED if linked_hash and linked_hash == source_hash else NEEDS_REVIEW
	return READY


def _assert_modified(doc, modified):
	if not _text(modified) or _text(modified) != _text(_value(doc, "modified")):
		_user_error("This refund changed after the screen was loaded. Reload it and try again.")


def _save_linked(doc):
	try:
		_save_existing(doc)
	except Exception as exc:
		message = str(exc).lower()
		if (
			exc.__class__.__name__ in ("DuplicateEntryError", "IntegrityError")
			or "duplicate" in message
			or "unique" in message
		):
			_user_error(
				"That credit note or return note is already linked to another Shopify Refund Record; "
				"unlink it there first."
			)
		raise


@_post_action
def link_documents(name, credit_note=None, return_note=None, note=None, modified=None):
	"""Manually link an existing submitted ERPNext credit/return document.

	The action only updates the refund record and its action history. It never
	creates, submits or cancels accounting or stock documents.
	"""
	if frappe is None:
		raise RefundError("Frappe is not available.")
	doc = _load_doc(name)
	_assert_record_permission(doc)
	_assert_modified(doc, modified)
	if _text(_value(doc, "status")) == IGNORED:
		_user_error("Reopen the refund before linking ERPNext documents.")
	credit_note = _text(credit_note)
	return_note = _text(return_note)
	if not credit_note and not return_note:
		_user_error("Select an ERPNext credit note and/or return note to link.")
	if _text(_value(doc, "transaction_status")) != VERIFIED or _text(_value(doc, "verification_message")):
		_user_error("Only a verified refund can be linked to ERPNext documents.")
	if _text(_value(doc, "status")) not in (READY, NEEDS_REVIEW, LINKED):
		_user_error("This refund cannot be linked in its current status.")
	so_name, so = _load_so_for_record(doc)
	_so_matches_record(so, doc)
	note = _text(note)[:1000]
	credit_doc = credit_amount = None
	warnings = []
	if credit_note:
		other = _linked_to_other_refund("credit_note", credit_note, doc.name)
		if other:
			_user_error(f"Credit note {credit_note} is already linked to refund record {other}; unlink it there first.")
		credit_doc, credit_amount = _validate_credit_note(doc, so, credit_note)
		refund_amount = Decimal(str(_value(doc, "refund_amount") or "0")).quantize(Decimal("0.01"))
		difference = abs(credit_amount - refund_amount)
		if difference > MONEY_TOLERANCE:
			warnings.append(
				f"Credit note amount {float(credit_amount):.2f} differs from refund amount "
				f"{float(refund_amount):.2f} by {float(difference):.2f}."
			)
	return_doc = None
	if return_note:
		other = _linked_to_other_refund("return_note", return_note, doc.name)
		if other:
			_user_error(f"Return note {return_note} is already linked to refund record {other}; unlink it there first.")
		return_doc = _validate_return_note(doc, so, return_note)
	postex_managed, postex_reference, postex_warning = _postex_info(so)
	requires_note = False
	if warnings:
		requires_note = True
	if postex_managed:
		warnings.append(postex_warning)
		existing_return = _text(_value(so, "custom_postex_return_entry"))
		if existing_return and return_note and existing_return != return_note:
			warnings.append(
				f"Sales Order records PostEx return {existing_return}, not {return_note}; verify this is not a duplicate."
			)
			requires_note = True
		elif existing_return and not return_note:
			warnings.append(
				f"Sales Order records PostEx return {existing_return}; link that document or explain why not."
			)
			requires_note = True
	if (requires_note or _text(_value(doc, "review_hold"))) and not note:
		_user_error("A link note is required to acknowledge the change or amount/PostEx warning.")
	difference_value = None
	if credit_doc is not None:
		refund_amount = Decimal(str(_value(doc, "refund_amount") or "0")).quantize(Decimal("0.01"))
		difference_value = float(abs(credit_amount - refund_amount))
	doc.set("credit_note", credit_note or None)
	doc.set("return_note", return_note or None)
	doc.set("link_note", note)
	doc.set("link_amount_difference", difference_value)
	doc.set("link_warning", "; ".join(dict.fromkeys(warnings))[:1000])
	doc.set("linked_by", _current_user())
	doc.set("linked_on", _now())
	doc.set("linked_source_hash", _text(_value(doc, "source_hash")))
	doc.set("review_hold", "")
	doc.set("review_reason", "")
	doc.set("status", LINKED)
	doc.set("company", _text(_value(so, "company")) or _text(_value(doc, "company")))
	doc.set("customer", _text(_value(so, "customer")) or _text(_value(doc, "customer")))
	_append_action(
		doc,
		"Link",
		reason=note,
		credit_note=credit_note,
		return_note=return_note,
		details="; ".join(warnings)[:1000],
	)
	_save_linked(doc)
	return {
		"name": _value(doc, "name"),
		"status": LINKED,
		"credit_note": credit_note,
		"return_note": return_note,
		"warning": "; ".join(warnings),
	}


@_post_action
def unlink_documents(name, reason=None, modified=None):
	"""Remove manual ERPNext links and put the refund back in review/ready."""
	if frappe is None:
		raise RefundError("Frappe is not available.")
	doc = _load_doc(name)
	_assert_record_permission(doc)
	_assert_modified(doc, modified)
	reason = _require_reason(reason, "reason")
	if not (_text(_value(doc, "credit_note")) or _text(_value(doc, "return_note"))):
		_user_error("This refund has no linked ERPNext documents.")
	credit_note = _text(_value(doc, "credit_note"))
	return_note = _text(_value(doc, "return_note"))
	doc.set("credit_note", None)
	doc.set("return_note", None)
	doc.set("link_note", "")
	doc.set("link_amount_difference", None)
	doc.set("link_warning", "")
	doc.set("linked_by", None)
	doc.set("linked_on", None)
	doc.set("linked_source_hash", "")
	doc.set("status", _status_from_doc(doc))
	doc.set("review_reason", _remaining_review(doc) if _text(_value(doc, "status")) != LINKED else "")
	_append_action(doc, "Unlink", reason=reason, credit_note=credit_note, return_note=return_note)
	_save_existing(doc)
	return {"name": _value(doc, "name"), "status": _text(_value(doc, "status"))}


@_post_action
def ignore_refund(name, reason=None, modified=None):
	"""Ignore this refund without posting anything; reason is mandatory."""
	if frappe is None:
		raise RefundError("Frappe is not available.")
	doc = _load_doc(name)
	_assert_record_permission(doc)
	_assert_modified(doc, modified)
	reason = _require_reason(reason, "reason")
	if _text(_value(doc, "credit_note")) or _text(_value(doc, "return_note")):
		_user_error("Unlink ERPNext documents before ignoring this refund.")
	doc.set("status", IGNORED)
	doc.set("ignore_reason", reason)
	doc.set("ignored_by", _current_user())
	doc.set("ignored_on", _now())
	_append_action(doc, "Ignore", reason=reason)
	_save_existing(doc)
	return {"name": _value(doc, "name"), "status": IGNORED}


@_post_action
def reopen_refund(name, reason=None, modified=None):
	"""Reopen an ignored refund with an audit reason; re-evaluate verification."""
	if frappe is None:
		raise RefundError("Frappe is not available.")
	doc = _load_doc(name)
	_assert_record_permission(doc)
	_assert_modified(doc, modified)
	reason = _require_reason(reason, "reason")
	if _text(_value(doc, "status")) != IGNORED:
		_user_error("Only an ignored refund can be reopened.")
	doc.set("reopen_reason", reason)
	doc.set("reopened_by", _current_user())
	doc.set("reopened_on", _now())
	doc.set("status", _status_from_doc(doc))
	doc.set("review_reason", _remaining_review(doc) if _text(_value(doc, "status")) == NEEDS_REVIEW else "")
	_append_action(doc, "Reopen", reason=reason)
	_save_existing(doc)
	return {"name": _value(doc, "name"), "status": _text(_value(doc, "status"))}
