"""Pure order revision and processing decisions. No customer data in saved hashes."""

import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal


def digest(value):
	return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode()).hexdigest()


def key(store, order_id):
	return 'SHOP-' + digest([store, str(order_id)])


_OFFSET_WITHOUT_COLON = re.compile(r"([+-]\d{2})(\d{2})$")


def _parse_iso(value):
	"""Parse a Shopify ISO timestamp, including the `+0500` no-colon offset.

	Python 3.10's ``fromisoformat`` (the bench's minimum) rejects an offset
	without a colon, and Shopify sends exactly that form.
	"""
	text = str(value).strip()
	if text.endswith("Z"):
		text = text[:-1] + "+00:00"
	text = _OFFSET_WITHOUT_COLON.sub(r"\1:\2", text)
	return datetime.fromisoformat(text)


def revision(order):
	value = order.get('updated_at')
	if not value:
		return ''
	dt = _parse_iso(value)
	if dt.tzinfo is None:
		raise ValueError('Shopify update has no timezone')
	return dt.astimezone(timezone.utc).isoformat(timespec='microseconds')


def source_hash(order):
	return digest({k: order.get(k) for k in (
		'id', 'name', 'cancelled_at', 'financial_status', 'fulfillment_status', 'note',
		'line_items', 'shipping_lines', 'tax_lines', 'discount_codes', 'discount_applications',
		'current_total_price', 'total_price', 'currency', 'total_outstanding', 'payment_gateway_names',
		'shipping_address', 'phone', 'fulfillments', 'refunds', 'tags', 'customer', 'transactions',
	)})


def address_hash(order):
	a = order.get('shipping_address') or {}
	return digest([*(a.get(k) for k in ('address1','address2','city','province','zip','country','phone','name')),
		order.get('phone'), (order.get('customer') or {}).get('phone')])


def edited_quantities(order):
	"""Respect removed units on manager-confirmed, non-refunded edits only."""
	if order.get('refunds'):
		raise ValueError('Refunded quantities require separate reconciliation.')
	lines = []
	for line in order.get('line_items') or []:
		qty = Decimal(str(line.get('current_quantity', line.get('quantity'))))
		if qty < 0 or qty != qty.to_integral_value() or qty > Decimal(str(line.get('quantity'))):
			raise ValueError('Invalid edited Shopify quantity.')
		if qty:
			lines.append(dict(line, quantity=int(qty)))
	if not lines:
		raise ValueError('No items left. Verify Shopify cancellation instead.')
	return dict(order, line_items=lines)


def commercial_hash(order):
	# Fulfilment status, item counters and timestamps are not commercial edits.
	lines = [[line.get(k) for k in ('id','variant_id','sku','quantity','current_quantity','price','discount_allocations','tax_lines')]
		for line in order.get('line_items') or []]
	return digest([lines, address_hash(order), order.get('shipping_lines'), order.get('tax_lines'),
		order.get('current_total_price') or order.get('total_price'), order.get('currency'),
		order.get('total_outstanding'), order.get('payment_gateway_names'), order.get('financial_status')])


def erp_hash(so):
	def amount(n):
		return str(Decimal(str(n or 0)).normalize())
	return digest([so.get(k) or '' for k in ('company','customer','currency','contact_phone','contact_mobile','shipping_address_name',
		'customer_address','shipping_address','shopify_order_number','po_no')] + [amount(so.get('grand_total')),
		[[r.get('item_code'), str(r.get('shopify_line_item_id') or ''), amount(r.get('qty')), amount(r.get('rate')),
		  r.get('warehouse')] for r in so.get('items') or []]])


def moved(so):
	return any(so.get(f) for f in ('custom_shopify_state','custom_postex_pickup_entry','custom_postex_return_entry',
		'custom_postex_sales_invoice','custom_postex_delivery_note','custom_postex_terminal_entry','custom_postex_loss_entry')) or any(
		float(so.get(k) or 0) > 0 for k in ('per_delivered','per_billed'))


def protected(so):
	return bool(moved(so) or so.get('custom_postex_tracking_number') or so.get('custom_postex_booking_doubt')
		or so.get('custom_postex_booking_cancelled'))


def owner(policy, payment, so):
	if policy == 'Manual':
		return 'Manual'
	if (so.get('custom_postex_account') or so.get('custom_postex_tracking_number') or
		so.get('custom_courier') == 'PostEx' or so.get('custom_postex_pickup_entry')):
		return 'Courier'
	if policy in ('Shopify','Courier'):
		return policy
	if policy not in (None, '', 'Automatic'):
		return 'Manual'
	return {'COD':'Courier','Partial':'Courier','Prepaid':'Shopify'}.get(payment,'Manual')
