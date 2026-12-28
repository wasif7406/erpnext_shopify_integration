"""Server-owned Shopify order checkpoints. The order worker owns commit/rollback."""

from decimal import Decimal
from html import escape

import frappe
from frappe.utils import now

from . import order_rules as rules
from .shopify_integration.doctype.shopify_order_sync_record.shopify_order_sync_record import _WRITE

DT = 'Shopify Order Sync Record'


class ReviewRequired(ValueError):
	def __init__(self, message, assessment=None):
		super().__init__(message)
		self.assessment = assessment or {}


def get_record(store, order_id):
	name = rules.key(store, order_id)
	if frappe.db.exists(DT, name):
		return frappe.get_doc(DT, name)
	return None


def save(record):
	record.flags.sync_writer = _WRITE
	record.save(ignore_permissions=True)


def start(cfg, order, record):
	if not record:
		record = frappe.new_doc(DT)
		record.store = cfg.name
		record.shopify_order_id = str(order['id'])
		record.order_key = rules.key(cfg.name, order['id'])
	record.order_number = str(order.get('name') or order['id'])
	record.source_updated = rules.revision(order) or record.source_updated
	record.source_hash = rules.source_hash(order)
	record.attempts = (record.attempts or 0) + 1
	record.last_attempt = now()
	record.status = 'Processing'
	record.reason = ''
	save(record)
	# A crash or intermediate customer commit must never release the old booking.
	frappe.db.commit()
	return record


def link(record, so):
	if not so:
		return
	if record.sales_order and record.sales_order != so.name:
		raise ReviewRequired('Shopify order already linked to a different Sales Order.')
	record.sales_order = so.name
	record.company = so.company
	record.customer = so.customer
	record.courier = so.get('custom_courier')
	record.tracking_number = so.get('custom_postex_tracking_number')


def payment_lifecycle(record, so, order, values):
	"""Preserve verified collection terms independently of Shopify's receipt flag."""
	kind = values['payment_type']
	previous = record.get('payment_type') if record.get('accepted_hash') else None
	tracked = so.get('custom_postex_tracking_number')
	delivered = tracked and so.get('custom_postex_status') == 'Delivered'
	collected = kind == 'Collected COD'
	if collected:
		if previous not in (None, 'COD', 'Collected COD') or not delivered:
			raise ReviewRequired('Shopify reports paid COD. Confirm courier delivery and original collection before processing.')
		if previous != 'COD' or Decimal(str(record.cod_amount)) != Decimal(str(values['erp_total'])):
			raise ReviewRequired('Paid COD has no verified full-COD baseline. Reconcile courier evidence manually.')
		# Preserve the original courier receivable for PostEx settlement checks.
		values = dict(values, payment_type='COD', cod_amount=record.cod_amount)
	elif record.get('cod_collected'):
		raise ReviewRequired('Previously collected COD changed. Reconcile payment history manually.')
	if previous and rules.protected(so) and (values['payment_type'] != previous or
			Decimal(str(record.cod_amount)) != Decimal(str(values['cod_amount']))):
		raise ReviewRequired('Payment terms changed after booking. Verify the courier amount before proceeding.')
	if previous == 'COD' and kind == 'Prepaid':
		raise ReviewRequired('COD changed to an online payment. Confirm payment origin manually.')
	if not record.get('original_payment_type'):
		record.original_payment_type = previous or values['payment_type']
		record.original_cod_amount = record.cod_amount if previous else values['cod_amount']
		record.original_gateways = ', '.join(order.get('payment_gateway_names') or []) or 'Not supplied'
	record.financial_status = order.get('financial_status')
	record.payment_hash = rules.payment_hash(order)
	record.cod_collected = int(collected)
	record.payment_stage = {'Partial':'Partial advance', 'Free':'No collection', 'Prepaid':'Prepaid'}.get(kind, 'COD pending')
	if values['payment_type'] == 'COD' and delivered:
		record.payment_stage = 'COD collected'
		if so.get('custom_postex_settled_on') and so.get('custom_postex_payout_entry'):
			record.payment_stage = 'COD settled'
	return values


def verify(cfg, record, so, order):
	from .order_money import assess
	from .customer_quality import order_warnings

	values = assess(order, so)
	if values['issues']:
		raise ReviewRequired('; '.join(values['issues']), values)
	if not rules.revision(order):
		raise ReviewRequired('Shopify did not supply an update timestamp.', values)
	values = payment_lifecycle(record, so, order, values)
	link(record, so)
	for field in ('payment_type','cod_amount','currency','shopify_total','erp_total'):
		record.set(field, values[field])
	record.processing_owner = rules.owner(cfg.store.get('order_processing_policy'), record.payment_type, so)
	record.warnings = '\n'.join(order_warnings(order))
	record.accepted_hash = rules.commercial_hash(order)
	record.address_hash = rules.address_hash(order)
	record.erp_hash = rules.erp_hash(so)
	record.status = 'Verified'
	record.last_verified = now()
	record.reason = ''
	save(record)


def finish(record, so, status, reason, run=None, assessment=None):
	link(record, so)
	record.status = status
	record.reason = str(reason)[:1800]
	for field in ('payment_type','cod_amount','currency','shopify_total','erp_total'):
		if not record.get('accepted_hash') and assessment and assessment.get(field) is not None:
			record.set(field, assessment[field])
	if run:
		run.note(f'{record.order_number}: {status} — {record.reason}')
	alert = rules.digest([status, record.reason])
	if status in ('Cancellation Requested','Cancelled','Needs Review') and record.alert_hash != alert:
		for user in set(['Administrator', frappe.db.get_value('Shopify Store', record.store, 'owner')]) - {None,''}:
			if user != 'Administrator' and not frappe.has_permission(DT, 'read', doc=record, user=user):
				continue
			frappe.get_doc({'doctype':'Notification Log', 'type':'Alert', 'for_user':user,
				'subject':escape(f'Shopify {record.order_number}: {status}')[:140],
				'document_type':DT,'document_name':record.name,'email_content':escape(record.reason)}).insert(ignore_permissions=True)
		record.alert_hash = alert
	save(record)


def current(record, so):
	return bool(record and record.status == 'Verified' and record.sales_order == so.name
		and record.company == so.company and record.erp_hash == rules.erp_hash(so)
		and so.docstatus == 1 and not so.get('custom_shopify_state')
		and so.get('shopify_order_status') != 'cancelled')


def downstream_allowed(cfg, so, outbound=False):
	if cfg.name != so.get('custom_shopify_store') or not so.get('shopify_order_id'):
		return False
	record = get_record(cfg.name, so.get('shopify_order_id'))
	if not current(record, so) or (not outbound and record.get('cod_collected')):
		return False
	owner = rules.owner(cfg.store.get('order_processing_policy'), record.payment_type, so)
	return owner == record.processing_owner and (owner == 'Shopify' or (outbound and owner == 'Courier'))


def booking_amount(so):
	"""Required by PostEx for Shopify-owned orders, including manual booking."""
	from .config import config

	store = so.get('custom_shopify_store')
	order_id = so.get('shopify_order_id')
	if not order_id:
		raise ReviewRequired('Missing Shopify order ID.')
	# Use a current locking read, not the pre-lock repeatable-read snapshot.
	record = frappe.get_doc(DT, rules.key(store, order_id), for_update=True)
	if not current(record, so):
		raise ReviewRequired('Shopify order is missing verification, changed or on hold. Recheck in Shopify Order Sync Record.')
	cfg = config(store)
	if not (cfg.enabled and cfg.pull_enabled and cfg.pull_orders) or cfg.dry_run:
		raise ReviewRequired('Shopify pull is disabled or in dry run.')
	if record.processing_owner != 'Courier' or rules.owner(cfg.store.get('order_processing_policy'), record.payment_type, so) != 'Courier':
		raise ReviewRequired('Shopify or manual processing owns this order, not PostEx.')
	if record.get('cod_collected') or record.get('payment_stage') in ('COD collected', 'COD settled') or so.get('custom_postex_status') == 'Delivered':
		raise ReviewRequired('COD already collected or settled; do not rebook.')
	if record.currency != 'PKR' or record.payment_type not in ('COD','Partial','Prepaid') or rules.moved(so):
		raise ReviewRequired('Order currency, payment type or stock/billing state does not permit booking.')
	if not so.get('shipping_address_name'):
		raise ReviewRequired('A verified shipping address is required for PostEx.')
	amount = Decimal(str(record.cod_amount))
	total = Decimal(str(so.grand_total))
	valid = {'COD':amount == total and amount > 0, 'Prepaid':amount == 0, 'Partial':0 < amount < total}
	if not valid[record.payment_type] or Decimal(str(record.erp_total)) != total:
		raise ReviewRequired('Invalid verified courier collection. Recheck Shopify payment.')
	return float(amount)
