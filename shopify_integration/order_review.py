"""Explicit store-manager actions. No override of courier locks or money checks."""

import frappe
from frappe.utils.synchronization import filelock

from .client import ShopifyClient
from .config import config
from .order import _locked_import
from .order_policy import DT
from .order_rules import key
from .payloads import is_cancelled


@frappe.whitelist(methods=['POST'])
def review(name, modified, action, reason=''):
	frappe.only_for('System Manager')
	record = frappe.get_doc(DT, name)
	record.check_permission('read')
	store = frappe.get_doc('Shopify Store', record.store)
	store.check_permission('write')
	cfg = config(record.store)
	if not (cfg.enabled and cfg.pull_enabled and cfg.pull_orders) or cfg.dry_run:
		frappe.throw('Enable live order pull first.')
	if action not in ('Refresh from Shopify', 'Keep ERP order', 'Apply latest edit', 'Cancel Sales Order'):
		frappe.throw('Unknown review action.')
	if str(record.modified) != modified:
		frappe.throw('Order changed. Reload this record.')
	if record.sales_order:
		so = frappe.get_doc('Sales Order', record.sales_order)
		so.check_permission('cancel' if action == 'Cancel Sales Order' else 'write')
	decision = None
	if action != 'Refresh from Shopify':
		if not record.sales_order or not (reason or '').strip():
			frappe.throw('A linked Sales Order and reason are required.')
		decision = dict(action=action, reason=reason.strip()[:500], modified=modified)
	with filelock(key(record.store, record.shopify_order_id), timeout=10):
		order = ShopifyClient(cfg).order(record.shopify_order_id)
		if not order or str(order.get('id')) != record.shopify_order_id:
			frappe.throw('Shopify did not return this order.')
		if decision and (action == 'Cancel Sales Order') != bool(is_cancelled(order)):
			frappe.throw('Action does not match the live Shopify cancellation state.')
		_, result = _locked_import(cfg, order, None, False, decision=decision)
		return result
