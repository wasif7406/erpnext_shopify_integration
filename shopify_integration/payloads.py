"""Pure Shopify payload helpers (no `frappe` import, unit-testable).

They turn a raw Shopify order line into the numbers ERPNext must store. The
important rule — learned the hard way on the historical import — is that
ERPNext recomputes `amount = qty x rate`, so a discounted or free line has to
be passed as its **net** rate; `discount_amount` is ignored by the mapper.
"""

import base64
import datetime
import hashlib
import hmac
import re
from zoneinfo import ZoneInfo

from .constants import (
	CONSENT_NOT_SUBSCRIBED,
	CONSENT_SUBSCRIBED,
	RETRY_BASE_MINUTES,
	RETRY_MAX_MINUTES,
	SHOPIFY_CONSENT_STATES,
	SKIPPED_RETRY_MINUTES,
)

# Shopify timestamps look like `2026-09-27T16:29:59+0500` (no colon in the
# offset). Frappe's Datetime column wants `2026-09-27 16:29:59`.
_OFFSET_WITHOUT_COLON = re.compile(r"([+-]\d{2})(\d{2})$")


def to_float(value, default=0.0) -> float:
	try:
		if value in (None, ""):
			return default
		return float(value)
	except (TypeError, ValueError):
		return default


def money(value) -> float:
	"""Two decimals, matching the Currency field precision ERPNext stores."""
	return round(to_float(value), 2)


def normalize_datetime(value, tz=None):
	"""Shopify ISO timestamp -> naive `datetime` in `tz` (or None).

	Shopify sends the offset; ERPNext stores a naive datetime in the site's
	timezone. When `tz` is given, an aware timestamp is converted to it before
	the tzinfo is dropped — `17:31Z` becomes `22:31` in Asia/Karachi instead of
	being mistaken for 17:31 local time. Without `tz`, the wall-clock part is
	kept (the original behaviour).
	"""
	if not value:
		return None
	text = str(value).strip().replace("T", " ")
	text = _OFFSET_WITHOUT_COLON.sub(r"\1:\2", text)

	parsed = None
	for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
		try:
			parsed = datetime.datetime.strptime(text, fmt)
			break
		except ValueError:
			continue
	if parsed is None:
		try:
			# Last resort: dateutil is a Frappe dependency.
			from dateutil import parser as dateutil_parser

			parsed = dateutil_parser.parse(text)
		except Exception:
			return None

	if parsed.tzinfo is not None:
		if tz:
			try:
				parsed = parsed.astimezone(ZoneInfo(tz))
			except Exception:
				pass
		return parsed.replace(tzinfo=None)
	return parsed


def iso_date(value):
	"""Shopify ISO timestamp -> `date` (or None)."""
	parsed = normalize_datetime(value)
	return parsed.date() if parsed else None


def shopify_time(value, tz):
	"""Site-local datetime -> the UTC `Z` form Shopify's list filters expect.

	Shopify compares `created_at_min` / `updated_at_min` in UTC. Sending a
	site-local time with a `Z` suffix silently shifts the window by the site's
	offset (Asia/Karachi = +5), which would make the poll miss every order
	created in those five hours.
	"""
	local = normalize_datetime(value, tz=tz)
	if not local:
		return None
	try:
		zone = ZoneInfo(tz)
	except Exception:
		zone = datetime.timezone.utc
	return (
		local.replace(tzinfo=zone)
		.astimezone(datetime.timezone.utc)
		.strftime("%Y-%m-%dT%H:%M:%SZ")
	)


def total_discount(line_item) -> float:
	"""Sum of the line's discount allocations."""
	return sum(money(item.get("amount")) for item in (line_item.get("discount_allocations") or []))


def line_net_rate(line_item, taxes_inclusive: bool = False) -> float:
	"""Per-unit rate that reproduces Shopify's net line total.

	`price` is the pre-discount, tax-exclusive (or tax-inclusive) unit price;
	`discount_allocations` is the money actually taken off the line. When
	Shopify prices include tax, the tax portion is removed too, because ERPNext
	adds the mapped tax rows on top.
	"""
	price = money(line_item.get("price"))
	quantity = to_float(line_item.get("quantity"))
	if quantity <= 0:
		return 0.0

	discount_per_unit = total_discount(line_item) / quantity
	rate = price - discount_per_unit

	if taxes_inclusive:
		tax_total = sum(money(tax.get("price")) for tax in (line_item.get("tax_lines") or []))
		rate -= tax_total / quantity

	return money(rate)


def shipping_net_amount(shipping_line, taxes_inclusive: bool = False) -> float:
	"""The shipping charge without discounts (and without tax when included)."""
	amount = money(shipping_line.get("price"))
	amount -= sum(money(item.get("amount")) for item in (shipping_line.get("discount_allocations") or []))
	if taxes_inclusive:
		amount -= sum(money(tax.get("price")) for tax in (shipping_line.get("tax_lines") or []))
	return money(amount)


def tax_rate_percent(tax_line) -> float:
	"""Shopify stores the rate as a fraction (0.17) -> ERPNext wants 17.0."""
	return round(to_float(tax_line.get("rate")) * 100, 4)


def order_tag_list(order) -> list[str]:
	tags = order.get("tags") or ""
	if isinstance(tags, str):
		return [tag.strip() for tag in tags.split(",") if tag.strip()]
	return [str(tag).strip() for tag in tags if str(tag).strip()]


def is_paid(order) -> bool:
	return (order.get("financial_status") or "").lower() == "paid"


def is_cancelled(order) -> bool:
	return bool(order.get("cancelled_at")) or (order.get("financial_status") or "").lower() == "voided"


# ---------------------------------------------------------------------------
# Sync decisions (pure, unit-tested)
# ---------------------------------------------------------------------------
def clamp_fulfillment_qty(pending_qty, fulfillment_qty) -> float:
	"""Quantity one fulfillment may deliver, never more than still pending.

	`make_delivery_note` already puts the pending quantity on the row; Shopify
	sends what *it* considers shipped. If another system (PostEx) already
	delivered part of the order, the smaller of the two wins, so a Shopify
	fulfillment can never over-ship.
	"""
	pending = to_float(pending_qty)
	shipped = to_float(fulfillment_qty)
	if pending <= 0:
		return 0.0
	if shipped <= 0:
		return pending
	return round(min(pending, shipped), 6)


def retry_delay_minutes(attempts, skipped: bool = False) -> int:
	"""Backoff for the retry queue: 5, 10, 20, 40, 80 ... capped at a day.

	An order skipped for an unmapped product is retried once a day (the
	merchant decides when a product becomes sellable), not every few minutes.
	"""
	attempt = max(1, int(attempts or 1))
	if skipped:
		return SKIPPED_RETRY_MINUTES
	return min(RETRY_MAX_MINUTES, RETRY_BASE_MINUTES * (2 ** (attempt - 1)))


def invoice_may_be_created(per_billed, has_other_invoice: bool) -> bool:
	"""False when the Sales Order is already invoiced by anyone else.

	PostEx (or a manual invoice) may already have billed the order. Creating a
	Shopify invoice on top of that would double the revenue and the receivable,
	so an existing billing wins and the Shopify invoice is skipped.
	"""
	if has_other_invoice:
		return False
	return to_float(per_billed) <= 0


def order_items_changed(current, incoming) -> bool:
	"""Whether a Shopify edit changed quantities, rates or the item set.

	`current` / `incoming` are iterables of `(item_code, qty, rate)` tuples.
	Rates are compared at currency precision.
	"""
	def normalise(rows):
		return sorted(
			(str(code or ""), round(to_float(qty), 6), money(rate))
			for code, qty, rate in rows
		)

	return normalise(current) != normalise(incoming)


def order_note(order) -> str:
	"""The merchant's order note as stored, or "" when Shopify has none.

	Shopify sends `note` as the free text edited in the admin's Notes panel
	("Call before delivery"); it can be `null`, empty, or padded with the
	newlines the admin keeps. This is *not* `note_attributes`, which are the
	key/value pairs a storefront or app put on the cart.
	"""
	if not order:
		return ""
	note = order.get("note") if isinstance(order, dict) else None
	if not note:
		return ""
	text = str(note).replace("\r\n", "\n").replace("\r", "\n").strip()
	# A Shopify note is capped at 5000 characters; keep the mirror inside the
	# column as well rather than letting a pathological payload trim silently.
	return text[:5000]


def valid_shopify_signature(body: bytes, signature: str, secret: str) -> bool:
	"""Verify Shopify's `X-Shopify-Hmac-Sha256` over the raw request body."""
	if not body or not signature or not secret:
		return False
	digest = base64.b64encode(hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest())
	try:
		return hmac.compare_digest(digest, signature.encode("utf-8"))
	except Exception:
		return False


def _truthy(value) -> bool:
	"""`true` from the API, `"true"` from a CSV export."""
	if isinstance(value, str):
		return value.strip().lower() in ("1", "true", "yes", "y")
	return bool(value)


def consent_from_payload(payload: dict):
	"""Normalise Shopify's marketing consent into the four ERPNext states.

	Prefers the modern `email_marketing_consent` object, which carries `state`,
	`opt_in_level` and `consent_updated_at`. Falls back to the legacy
	`accepts_marketing` boolean plus `marketing_opt_in_level`, which is what the
	customer embedded in an order payload usually provides. The boolean cannot
	express `PENDING`, so under the fallback an unconfirmed double opt-in is
	recorded as `Not Subscribed` — never as subscribed.

	Returns `None` when the payload carries no consent information at all. That
	distinction is the safety rail: an order without consent fields must never
	erase a state stored by an earlier, richer payload.
	"""
	payload = payload or {}
	consent = payload.get("email_marketing_consent") or {}

	state = str(consent.get("state") or "").strip().upper()
	opt_in_level = consent.get("opt_in_level") or payload.get("marketing_opt_in_level")
	consent_on = consent.get("consent_updated_at") or payload.get("accepts_marketing_updated_at")

	if state in SHOPIFY_CONSENT_STATES:
		return {
			"state": SHOPIFY_CONSENT_STATES[state],
			"consent_on": normalize_datetime(consent_on),
			"opt_in_level": str(opt_in_level or "").strip()[:140] or None,
		}

	if payload.get("accepts_marketing") is None:
		# Missing *or* null: no evidence either way, so store nothing rather
		# than overwriting a state with a guess.
		return None

	return {
		"state": CONSENT_SUBSCRIBED if _truthy(payload.get("accepts_marketing")) else CONSENT_NOT_SUBSCRIBED,
		"consent_on": normalize_datetime(consent_on),
		"opt_in_level": str(opt_in_level or "").strip()[:140] or None,
	}
