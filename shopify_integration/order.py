"""Orders: Shopify -> Sales Order, plus status/cancellation handling.

One Shopify store may serve one or several ERPNext companies (N:M). The
company is resolved per order by `config.resolve_company` (routing rules, then
the store's default company), so a shared store never posts one company's
revenue into another's ledger.

Import is idempotent on `(store, shopify_order_id)`. The `custom_shopify_store`
link records ownership; a legacy row (created by the old connector or by the
historical CSV import) is adopted by the first store that sees it instead of
being imported twice.

Two rules matter for reliability:

* The "pull cutoff" only stops *new* orders. An order that already exists is
  always refreshed, even if it was created before the cutoff, otherwise its
  status would freeze forever.
* A failure is never swallowed: the order is written to `Shopify Import Retry`
  and replayed by a cron job with backoff (see `retry.py`).
"""

import datetime

import frappe
from frappe.utils import flt, get_datetime, get_system_timezone, now_datetime, nowdate

from . import retry, order_rules as rules, order_policy as policy
from .order_policy import ReviewRequired
from .client import ShopifyClient
from .config import StoreConfig, config, cost_center_for, naming_series
from .constants import (
	ORDER_ID_FIELD,
	ORDER_NOTE_FIELD,
	ORDER_NUMBER_FIELD,
	ORDER_STATUS_FIELD,
	POLL_OVERLAP_MINUTES,
	STORE_FIELD,
	STORE_DOCTYPE,
)
from .customer import ensure_customer, find_customer
from .exceptions import (
	ShopifyBudgetExhausted,
	ShopifyConfigError,
	ShopifyUnmappedProduct,
)
from .payloads import is_cancelled, is_paid, order_items_changed, order_note, shopify_time
from .product import ensure_items
from .taxes import get_dummy_price_list, get_dummy_tax_category, get_order_taxes
from .utils import Run, log_error, money, now, set_values, site_datetime


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------
def find_sales_order(cfg: StoreConfig, order_id, order_number=None):
	order_id = str(order_id)
	names = frappe.get_all('Sales Order', filters={ORDER_ID_FIELD: order_id, STORE_FIELD: cfg.name}, pluck='name', limit=2)
	if len(names) > 1:
		raise ReviewRequired('Duplicate ERPNext orders for this Shopify store and order ID.')
	if names:
		return frappe.get_doc('Sales Order', names[0])

	# Legacy / pre-app row: adopt it for this store instead of importing twice.
	names = frappe.get_all('Sales Order', filters={ORDER_ID_FIELD: order_id, STORE_FIELD: ('is','not set')}, pluck='name', limit=2)
	if len(names) > 1:
		raise ReviewRequired('Multiple unassigned Sales Orders match this Shopify ID.')
	if names:
		if _adopt_legacy_row(names[0], cfg, order_id, order_number):
			return frappe.get_doc('Sales Order', names[0])
		raise ReviewRequired('Legacy order ownership could not be established.')

	# Rows created by the historical CSV import carry only `po_no` (the Shopify
	# order name) and no Shopify id. Matching them here is what stops a
	# backfill from duplicating ~1,600 orders.
	number = str(order_number or "").strip()
	if number:
		rows = frappe.get_all(
			"Sales Order",
			filters={
				"po_no": number,
				ORDER_ID_FIELD: ("is", "not set"),
				STORE_FIELD: ("is", "not set"),
			},
			fields=["name", "shopify_order_number"],
			order_by="creation desc",
			limit=2,
		)
		if len(rows) == 1:
			row_number = (rows[0].get("shopify_order_number") or "").strip()
			if not row_number or row_number == number:
				if _adopt_legacy_row(rows[0].name, cfg, order_id, number):
					return frappe.get_doc("Sales Order", rows[0].name)
		if rows:
			raise ReviewRequired('Ambiguous historical order number. Confirm store ownership manually.')
	return None


def _adopt_legacy_row(name, cfg: StoreConfig, order_id, order_number=None) -> bool:
	"""Claim an unowned row once (conditional UPDATE, never overwrite a store)."""
	from .utils import claim_field

	legacy = frappe.get_doc('Sales Order', name)
	if legacy.get('custom_shopify_state') or legacy.company not in [c.company for c in cfg.companies if c.enabled]:
		raise ReviewRequired('Frozen historical order or different company; confirm the legacy mapping manually.')
	if frappe.db.count(STORE_DOCTYPE, {'enabled': 1}) > 1:
		raise ReviewRequired('Multiple stores enabled. Assign the legacy order to the correct store first.')
	if not claim_field("Sales Order", name, STORE_FIELD, cfg.name):
		return False
	values = {ORDER_ID_FIELD: str(order_id)}
	if order_number and not frappe.db.get_value("Sales Order", name, ORDER_NUMBER_FIELD):
		values[ORDER_NUMBER_FIELD] = str(order_number)
	frappe.db.set_value("Sales Order", name, values, update_modified=False)
	frappe.db.commit()
	return True


def find_invoice(cfg: StoreConfig, order_id, exclude_returns: bool = True):
	for store_filter in (cfg.name, ("is", "not set")):
		rows = frappe.get_all(
			"Sales Invoice",
			filters={ORDER_ID_FIELD: str(order_id), STORE_FIELD: store_filter, "docstatus": ("!=", 2)},
			fields=["name", "is_return"],
			order_by="creation desc",
		)
		for row in rows:
			if exclude_returns and row.is_return:
				continue
			if not frappe.db.get_value("Sales Invoice", row.name, STORE_FIELD):
				frappe.db.set_value("Sales Invoice", row.name, STORE_FIELD, cfg.name, update_modified=False)
			return row.name
	return None


def find_delivery_notes(cfg: StoreConfig, order_id):
	"""Delivery Notes for one order, scoped to this store (or legacy rows)."""
	names = []
	for store_filter in (cfg.name, ("is", "not set")):
		names.extend(
			frappe.get_all(
				"Delivery Note",
				filters={
					ORDER_ID_FIELD: str(order_id),
					STORE_FIELD: store_filter,
					"docstatus": ("!=", 2),
				},
				pluck="name",
				order_by="creation asc",
			)
		)
	return names


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------
def import_order(cfg: StoreConfig, order: dict, run: Run | None = None, trigger: str = "Pull", force: bool = False):
	"""Create (or refresh) the Sales Order for one Shopify order payload.

	`force` bypasses the pull cutoff, so a missed order can be imported from the
	retry queue or from `api.import_order`.
	"""
	if not order or not order.get("id"):
		return None, "no order id"
	if not cfg.enabled or not cfg.pull_enabled:
		return None, "store pull disabled"
	if not cfg.pull_orders:
		return None, "order pull disabled"

	if cfg.dry_run:
		if run:
			run.bump('orders_skipped')
		return None, 'dry run'
	from frappe.utils.synchronization import filelock
	with filelock(rules.key(cfg.name, order['id']), timeout=10):
		return _locked_import(cfg, order, run, force)


def _locked_import(cfg, order, run, force, decision=None):
	from contextlib import nullcontext
	from frappe.utils.synchronization import filelock
	from .refund import sync_refunds

	order_id = str(order['id'])
	# Workers may have read settings in an older repeatable-read transaction.
	frappe.db.commit()
	record = policy.get_record(cfg.name, order_id)
	stamp = rules.revision(order)
	if record and record.source_updated and stamp and stamp < record.source_updated:
		return None, 'older revision ignored'
	if not stamp or (record and stamp == record.source_updated and rules.source_hash(order) != record.source_hash):
		order = ShopifyClient(cfg, budget=_budget(run)).order(order_id)
		if not order or str(order.get('id')) != order_id or not rules.revision(order):
			raise ShopifyConfigError('Cannot establish current Shopify order revision.')
		if record and record.source_updated and rules.revision(order) < record.source_updated:
			return None, 'older revision ignored'
	if decision and (not record or str(record.modified) != decision['modified'] or rules.source_hash(order) != record.source_hash):
		frappe.throw('The order changed. Refresh from Shopify and review again.')
	was_cancelled = record and record.status in ('Cancelled','Cancellation Requested')
	record = policy.start(cfg, order, record)
	so = None
	try:
		if was_cancelled and not is_cancelled(order):
			raise ReviewRequired('Shopify cancellation conflict. Verify the order before processing.')
		if decision:
			record.review_note = decision['action'] + ': ' + decision['reason']
			record.reviewed_by = frappe.session.user
			record.reviewed_at = now()
			record.decision_hash = rules.commercial_hash(order) if decision['action'] == 'Keep ERP order' else ''
			policy.save(record)
			frappe.db.commit()
		so = find_sales_order(cfg, order_id, order.get('name'))
		if record.sales_order and (not so or record.sales_order != so.name):
			raise ReviewRequired('Linked Sales Order changed or is missing. Check duplicate orders.')
		if not so and not force and cfg.is_historical(order):
			policy.finish(record, None, 'Skipped', 'Before import cutoff', run)
			frappe.db.commit()
			return None, 'before pull cutoff'
		if so and cfg.resolve_company(order).company != so.company:
			raise ReviewRequired('Order routing differs from the original company.')
		with (filelock(f'postex-book-{so.name}', timeout=10) if so else nullcontext()):
			if so:
				frappe.db.commit()
				so.reload()
				if so.get('custom_shopify_state'):
					raise ReviewRequired('Frozen historical order. No automatic changes are permitted.')
			if order.get('refunds'):
				refunds = sync_refunds(cfg, so, order, run=run)
				if refunds['failures'] or refunds['skipped_locked'] or not refunds['seen']:
					raise ShopifyConfigError('Refund history is incomplete. Retry before posting.')
				frappe.db.commit()
			if is_cancelled(order):
				result = _cancellation(cfg, record, so, order, run, decision)
			elif record.decision_hash and record.decision_hash in (rules.commercial_hash(order), rules.legacy_commercial_hash(order)):
				rebaseline = False
				if so and so.docstatus == 1:
					# A manager may have aligned ERPNext by hand (for example after
					# cancelling a courier booking). When the ERP order now matches
					# Shopify, accept this revision as the new baseline so a later
					# refresh can re-verify and re-enable processing. A deliberate
					# keep with differing totals stays a pure hold.
					try:
						policy.verify(cfg, record, so, order)
						rebaseline = True
					except ReviewRequired:
						pass
				policy.finish(
					record,
					so,
					'Kept ERP Order',
					'ERPNext matches Shopify; baseline accepted. Refresh from Shopify re-verifies and re-enables processing.'
					if rebaseline else
					'Manual decision: ERPNext is kept as-is and differs from Shopify. Courier booking stays blocked until they match.',
					run,
				)
				result = 'kept ERP order'
			else:
				if order.get('refunds'):
					raise ReviewRequired('Shopify refund recorded. Reconcile manually in Shopify Refund Record; no automatic posting.')
				if decision and decision['action'] == 'Apply latest edit':
					order = rules.edited_quantities(order)
				elif so and record.accepted_hash and any(
					line.get('current_quantity', line.get('quantity')) != line.get('quantity')
					for line in order.get('line_items') or []
				):
					# Replay only the exact normalized revision a manager approved.
					edited = rules.edited_quantities(order)
					if record.accepted_hash not in (rules.commercial_hash(edited), rules.legacy_commercial_hash(edited)):
						raise ReviewRequired('Shopify quantities changed. Review before applying the latest edit.')
					order = edited
				# REST order responses normally omit transactions, including pending COD.
				if 'transactions' not in order or order.get('financial_status') != 'pending':
					data = ShopifyClient(cfg, budget=_budget(run)).get(f'orders/{order_id}/transactions.json')
					if not isinstance((data or {}).get('transactions'), list):
						raise ReviewRequired('Shopify payment transactions unavailable.')
					order = dict(order, transactions=data['transactions'])
				if so:
					if run:
						run.bump('orders_updated')
					refresh_existing(cfg, so, order, run=run, record=record, decision=decision)
					result = 'exists'
				else:
					so, result = _create_sales_order(cfg, order, run=run, record=record)
			frappe.db.commit()
		if not so or not getattr(so.flags, 'shopify_downstream_failed', False):
			retry.resolve(cfg.name, order_id, getattr(so, 'name', None))
		return so, result
	except ShopifyBudgetExhausted:
		frappe.db.rollback()
		raise
	except Exception as exc:
		frappe.db.rollback()
		record = policy.get_record(cfg.name, order_id)
		if so and record.sales_order and record.sales_order != so.name:
			so = None
		policy.finish(record, so, 'Needs Review', str(exc), run, getattr(exc, 'assessment', None))
		frappe.db.commit()
		if isinstance(exc, ReviewRequired):
			# Human review replaces transient retries; the review record remains open.
			retry.resolve(cfg.name, order_id, getattr(so, 'name', None))
		else:
			retry.remember(cfg.name, order, exc, skipped=isinstance(exc, ShopifyUnmappedProduct), sales_order=getattr(so,'name',None))
			log_error('Shopify: order import failed', f'{cfg.name} / {order_id}\n{frappe.get_traceback()}')
		if run:
			run.fail('order', exc)
		return so, f'needs review: {exc}'


def _cancellation(cfg, record, so, order, run, decision):
	status, reason = 'Cancelled', 'Cancelled before import; no Sales Order created.'
	if so:
		set_values('Sales Order', so.name, {ORDER_STATUS_FIELD: 'cancelled'})
		status, reason = 'Cancellation Requested', 'Automatic Sales Order cancellation is off. Review cancellation.'
		if so.docstatus == 2:
			status, reason = 'Cancelled', 'ERPNext Sales Order is already cancelled.'
		elif rules.moved(so) or so.get('custom_postex_booking_doubt'):
			reason = 'Stock, billing, history or uncertain booking requires manual review. Verify courier return.'
		elif cfg.cancel_sales_order or (decision and decision['action'] == 'Cancel Sales Order'):
			if cancel_sales_order(cfg, so, order, run=run):
				status, reason = 'Cancelled', 'ERPNext Sales Order cancelled.'
			else:
				reason = 'ERPNext cancellation blocked. Check linked documents.'
		if so.get('custom_postex_tracking_number') and not so.get('custom_postex_booking_cancelled'):
			reason += ' Verify PostEx cancellation separately. Auto-cancel runs only if enabled on the account.'
			status = 'Cancellation Requested'
	policy.finish(record, so, status, reason, run)
	return status


def _create_sales_order(cfg: StoreConfig, order: dict, run=None, record=None):
	company_cfg = cfg.resolve_company(order)
	order_id = str(order["id"])

	customer = _customer_for_order(cfg, company_cfg, order, run=run)
	items = ensure_items(cfg, order, budget=_budget(run), run=run)
	taxes = get_order_taxes(
		cfg,
		company_cfg,
		order,
		items,
		cost_center=cost_center_for(cfg, company_cfg),
	)
	cost_center = cost_center_for(cfg, company_cfg)
	for item in items:
		item["cost_center"] = cost_center

	created = site_datetime(order.get("created_at"))
	transaction_date = created.date() if created else nowdate()

	so = frappe.get_doc(
		{
			"doctype": "Sales Order",
			"naming_series": naming_series(company_cfg, "Sales Order"),
			"customer": customer.name,
			"customer_name": customer.customer_name,
			"company": company_cfg.company,
			"transaction_date": transaction_date,
			"delivery_date": transaction_date,
			"selling_price_list": get_dummy_price_list(),
			"ignore_pricing_rule": 1,
			"tax_category": get_dummy_tax_category(),
			"items": items,
			"taxes": taxes,
			ORDER_ID_FIELD: order_id,
			ORDER_NUMBER_FIELD: str(order.get("name") or ""),
			ORDER_STATUS_FIELD: _status_text(order),
			ORDER_NOTE_FIELD: order_note(order),
			STORE_FIELD: cfg.name,
			"custom_shopify_synced_on": now(),
			"contact_email": (order.get("customer") or {}).get("email") or order.get("email"),
			"contact_phone": (order.get("shipping_address") or {}).get("phone") or order.get("phone") or (order.get("customer") or {}).get("phone"),
			"customer_address": _address_name(customer, order, "Billing"),
			"shipping_address_name": _address_name(customer, order, "Shipping"),
			"shipping_address": _shipping_text(order),
		}
	)
	_apply_currency(so, order, company_cfg)
	so.flags.ignore_mandatory = True
	so.flags.ignore_permissions = True

	try:
		so.insert(ignore_permissions=True, ignore_mandatory=True)
		policy.verify(cfg, record, so, order)
		so.submit()
		policy.verify(cfg, record, so, order)
	except Exception:
		frappe.db.rollback()
		raise

	frappe.db.commit()


	if run:
		run.bump("orders_created")

	if not record.get('cod_collected'):
		_after_import(cfg, so, order, run=run)
	return so, "created"


def _after_import(cfg: StoreConfig, so, order, run=None):
	"""Run the opt-in downstream steps; each one is individually idempotent."""
	if cfg.create_sales_invoice and _should_invoice(order):
		try:
			from .invoice import ensure_invoice

			ensure_invoice(cfg, so, order, run=run)
		except Exception as exc:
			_fail(run, "invoice", exc, so, cfg, order)

	if cfg.create_delivery_note and order.get("fulfillments"):
		try:
			from .fulfillment import ensure_delivery_notes

			ensure_delivery_notes(cfg, so, order, run=run)
		except Exception as exc:
			_fail(run, "delivery note", exc, so, cfg, order)


def _should_invoice(order) -> bool:
	return is_paid(order)


def refresh_existing(cfg: StoreConfig, so, order, run=None, record=None, decision=None):
	"""Refresh status, note, edited lines, refunds and cancelled fulfilments."""
	note = order_note(order)
	note_changed = (so.get(ORDER_NOTE_FIELD) or "") != note
	values = {
		ORDER_STATUS_FIELD: _status_text(order),
		ORDER_NUMBER_FIELD: str(order.get("name") or ""),
		"custom_shopify_synced_on": now(),
	}
	if note_changed:
		# The note is usually written *after* the order is placed ("Call before
		# delivery"), so a create-only copy would always be empty. Shopify owns
		# the text; a cleared note clears the mirror.
		values[ORDER_NOTE_FIELD] = note
	if not so.get(STORE_FIELD):
		values[STORE_FIELD] = cfg.name
	set_values("Sales Order", so.name, values)
	so.reload()
	if note_changed:
		so.add_comment(
			text=f"Shopify order note: {note}" if note else "Shopify order note cleared in Shopify"
		)

	if so.docstatus != 1:
		if record:
			raise ReviewRequired('ERPNext order is not submitted. Check its current state.')
		return
	_sync_order_changes(cfg, so, order, run=run, record=record, decision=decision)
	if record:
		policy.verify(cfg, record, so, order)
		frappe.db.commit()
		if record.get('cod_collected') or not policy.downstream_allowed(cfg, so):
			return
	_sync_cancelled_fulfilments(cfg, so, order, run=run)
	_after_import(cfg, so, order, run=run)


def _matches_legacy_terms(record, order):
	if not record.accepted_hash:
		return False
	if record.accepted_hash == rules.legacy_commercial_hash(order):
		return True
	# Older fingerprints included the balance. Recover only a provable
	# pending → paid COD transition, never guess the old commercial terms.
	if record.get('payment_type') == 'COD' and order.get('financial_status') == 'paid':
		for balance in (order.get('current_total_price'), order.get('total_price'), None):
			prior = dict(order, financial_status='pending', total_outstanding=balance)
			if record.accepted_hash == rules.legacy_commercial_hash(prior):
				return True
	return False


def _sync_order_changes(cfg, so, order, run=None, record=None, decision=None):
	if _matches_legacy_terms(record, order):
		record.accepted_hash = rules.commercial_hash(order)
	if rules.protected(so):
		if not record.accepted_hash or record.accepted_hash != rules.commercial_hash(order) or record.erp_hash != rules.erp_hash(so):
			raise ReviewRequired('Booked, dispatched or billed order changed or has no baseline. Keep ERP order or cancel booking and reopen before applying an edit.')
		return
	manual = decision and decision['action'] == 'Apply latest edit'
	if record.accepted_hash and record.erp_hash != rules.erp_hash(so) and not manual:
		raise ReviewRequired('ERPNext order changed locally. Review before applying Shopify edits.')
	if record.address_hash and record.address_hash != rules.address_hash(order) and not manual:
		raise ReviewRequired('Shipping address or phone changed. Review before applying the latest edit.')
	if not manual and record.accepted_hash == rules.commercial_hash(order):
		# No remapping, tax recalculation or SO save for a lifecycle-only update.
		return
	company_cfg = cfg.company_config(so.company)
	items = ensure_items(cfg, order, budget=_budget(run), run=run)
	cost_center = cost_center_for(cfg, company_cfg)
	for item in items:
		item['cost_center'] = cost_center
	taxes = get_order_taxes(cfg, company_cfg, order, items, cost_center=cost_center)
	current = [(row.item_code, row.qty, row.rate) for row in so.items]
	incoming = [(row['item_code'], row['qty'], row['rate']) for row in items]
	changed = order_items_changed(current, incoming)
	if not manual and not changed and (not record.accepted_hash or record.accepted_hash == rules.commercial_hash(order)):
		return
	if manual:
		customer = _customer_for_order(cfg, company_cfg, order, run=run)
		if customer.name != so.customer:
			raise ReviewRequired('The Shopify customer no longer matches the ERPNext customer.')
		so.shipping_address_name = _address_name(customer, order, 'Shipping')
		so.shipping_address = _shipping_text(order)
		so.contact_phone = (order.get('shipping_address') or {}).get('phone') or order.get('phone') or (order.get('customer') or {}).get('phone')
	if changed or manual:
		so.set('items', items)
	so.set('taxes', taxes)
	so.flags.ignore_validate_update_after_submit = True
	so.flags.ignore_permissions = True
	so.save(ignore_permissions=True)
	if run:
		run.note(f'Updated {so.name} from Shopify')


def _sync_cancelled_fulfilments(cfg: StoreConfig, so, order, run=None):
	"""Cancel the Delivery Note of a fulfillment Shopify has cancelled."""
	from .fulfillment import find_delivery_note

	for fulfillment in order.get("fulfillments") or []:
		if (fulfillment.get("status") or "").lower() != "cancelled":
			continue
		name = find_delivery_note(cfg, fulfillment.get("id"))
		if not name:
			continue
		dn = frappe.get_doc("Delivery Note", name)
		if dn.docstatus != 1:
			continue
		if (not cfg.create_delivery_note or dn.get(STORE_FIELD) != cfg.name
			or str(dn.get(ORDER_ID_FIELD)) != str(order.get('id')) or dn.company != so.company
			or dn.get('is_return') or not dn.items or any(row.against_sales_order != so.name for row in dn.items)):
			raise ReviewRequired('Cancelled fulfilment is not an exclusively owned Shopify delivery. Review manually.')
		try:
			dn.flags.ignore_permissions = True
			dn.cancel()
			frappe.db.commit()
			if run:
				run.note(f"cancelled {dn.name}: Shopify fulfilment was cancelled")
		except Exception:
			frappe.db.rollback()
			log_error(
				"Shopify: could not cancel Delivery Note",
				f"{cfg.name} / {dn.name} / fulfilment {fulfillment.get('id')}\n"
				f"{frappe.get_traceback()}",
				"Delivery Note",
				dn.name,
			)


# Webhook handlers / poll
# ---------------------------------------------------------------------------
def handle_webhook_order(payload, store=None, request_id=None):
	cfg = config(store)
	with Run(cfg.name, mode="Orders", trigger="Webhook") as run:
		so, result = import_order(cfg, payload, run=run, trigger="Webhook")
	return {"order": payload.get("name"), "sales_order": getattr(so, "name", None), "result": result}


def handle_webhook_cancelled(payload, store=None, request_id=None):
	if not is_cancelled(payload):
		raise ShopifyConfigError('Cancellation webhook lacks cancellation evidence.')
	return handle_webhook_order(payload, store, request_id)


def poll_orders(cfg: StoreConfig, run: Run, lookback_days: int | None = None):
	"""Catch missed webhook changes in a bounded, resumable updated_at window."""
	from . import paging
	from .utils import has_any_field

	dry_run = bool(getattr(cfg, "dry_run", False))
	resumable = not dry_run and has_any_field(STORE_DOCTYPE, *paging.POLL_FIELDS)
	checkpoint = None
	if resumable:
		try:
			checkpoint = paging.read_checkpoint(cfg.store, paging.POLL_FIELDS)
		except ValueError:
			# Incomplete/corrupt resume metadata must not block polling. The
			# initial checkpoint below overwrites all three fields atomically.
			checkpoint = None
		last_raw = paging.store_value(cfg.store, "last_order_sync_on")
		if checkpoint and last_raw:
			try:
				if paging.comparable_datetime(checkpoint.end) <= paging.comparable_datetime(last_raw):
					checkpoint = None
			except ValueError:
				checkpoint = None

	if checkpoint:
		start, end, cursor = checkpoint.start, checkpoint.end, checkpoint.cursor
		if run:
			run.note(f"resuming saved order poll window through {end}")
	else:
		since = get_datetime(cfg.store.last_order_sync_on) if cfg.store.last_order_sync_on else None
		if since:
			since = since - datetime.timedelta(minutes=POLL_OVERLAP_MINUTES)
			start = since
		else:
			days = lookback_days if lookback_days is not None else int(cfg.store.order_sync_lookback_days or 3)
			start = now_datetime() - datetime.timedelta(days=max(1, days))
		end = now_datetime()
		cursor = ""
		if resumable:
			# Capture the window before the first request. If the budget stops
			# before page one, the next tick continues this exact query range.
			set_values(
				STORE_DOCTYPE,
				cfg.name,
				paging.checkpoint_values(paging.Checkpoint(start, end, ""), paging.POLL_FIELDS),
				commit=True,
			)

	client = ShopifyClient(cfg, budget=_budget(run))
	count = 0
	# Only a poll that ran to completion may move the high-water mark. Any
	# other exit leaves the durable cursor/page checkpoint untouched so the
	# next tick resumes at the last fully processed page (imports are idempotent).
	completed = False
	poll_params = {
		"status": "any",
		"updated_at_min": _shopify_time(start),
		"updated_at_max": _shopify_time(end),
	}
	if cfg.pull_orders_since:
		# Let Shopify do the filtering: no new historical order is returned.
		poll_params["created_at_min"] = _shopify_time(get_datetime(cfg.pull_orders_since))
	try:
		for orders, next_cursor in paging.pages(
			client,
			"orders.json",
			"orders",
			params=poll_params,
			page_limit=paging.order_page_limit(
				_budget(run) if _budget(run) is not None else getattr(cfg, "request_budget", None)
			),
			cursor=cursor,
		):
			for order in orders:
				count += 1
				if run:
					run.bump("orders_seen")
				try:
					import_order(cfg, order, run=run, trigger="Scheduler")
				except ShopifyBudgetExhausted:
					raise
				except Exception as exc:
					if run:
						run.fail("order", exc)
					retry.remember(cfg.name, order, exc)
			if resumable and next_cursor:
				# Save only after the entire page has been handled. A budget
				# stop mid-page replays that page rather than skipping orders.
				set_values(
					STORE_DOCTYPE,
					cfg.name,
					paging.checkpoint_values(
						paging.Checkpoint(start, end, next_cursor), paging.POLL_FIELDS
					),
					commit=True,
				)
		completed = True
	except ShopifyBudgetExhausted:
		if run:
			run.budget_exhausted = 1
			run.note(
				"request budget exhausted; order poll will resume from its checkpoint"
				if resumable
				else "request budget exhausted; preview stopped without changing saved progress"
			)
	except Exception as exc:
		if run:
			run.fail("poll", exc)
		log_error("Shopify: poll failed", f"{cfg.name}\n{frappe.get_traceback()}")
		raise
	finally:
		if completed and not dry_run:
			values = {"last_order_sync_on": end}
			if resumable:
				values.update(paging.clear_values(paging.POLL_FIELDS))
			set_values(STORE_DOCTYPE, cfg.name, values, commit=True)
	return count


def sync_old_orders(cfg: StoreConfig, from_datetime, to_datetime, run: Run):
	"""Backfill a created_at range, resuming from the last completed page."""
	from . import paging
	from .utils import has_any_field

	start = get_datetime(from_datetime)
	end = get_datetime(to_datetime)
	if not start or not end or end < start:
		raise ShopifyConfigError("Old-order backfill requires a valid From/To range (To must not be before From).")

	dry_run = bool(getattr(cfg, "dry_run", False))
	resumable = not dry_run and has_any_field(STORE_DOCTYPE, *paging.OLD_ORDER_FIELDS)
	checkpoint = None
	if resumable:
		try:
			checkpoint = paging.read_checkpoint(cfg.store, paging.OLD_ORDER_FIELDS)
		except ValueError:
			checkpoint = None
		if checkpoint and not paging.same_range(checkpoint, start, end):
			# A deliberate range change starts the new range. Old checkpoint
			# metadata is overwritten atomically before the first request.
			if run:
				run.note("backfill range changed; resetting saved page checkpoint")
			checkpoint = None

	if checkpoint:
		start, end, cursor = checkpoint.start, checkpoint.end, checkpoint.cursor
		if run:
			run.note(f"resuming saved old-order backfill {start} .. {end}")
	else:
		cursor = ""
		if resumable:
			set_values(
				STORE_DOCTYPE,
				cfg.name,
				paging.checkpoint_values(paging.Checkpoint(start, end, ""), paging.OLD_ORDER_FIELDS),
				commit=True,
			)

	client = ShopifyClient(cfg, budget=_budget(run))
	count = 0
	created = 0
	completed = False
	try:
		for orders, next_cursor in paging.pages(
			client,
			"orders.json",
			"orders",
			params={
				"status": "any",
				"created_at_min": _shopify_time(start),
				"created_at_max": _shopify_time(end),
			},
			page_limit=paging.order_page_limit(
				_budget(run) if _budget(run) is not None else getattr(cfg, "request_budget", None)
			),
			cursor=cursor,
		):
			for order in orders:
				count += 1
				if run:
					run.bump("orders_seen")
				try:
					so, result = import_order(cfg, order, run=run, trigger="Old Orders")
					if result == "created":
						created += 1
						frappe.db.commit()
				except ShopifyBudgetExhausted:
					raise
				except Exception as exc:
					if run:
						run.fail("order", exc)
					retry.remember(cfg.name, order, exc)
			if resumable and next_cursor:
				set_values(
					STORE_DOCTYPE,
					cfg.name,
					paging.checkpoint_values(
						paging.Checkpoint(start, end, next_cursor), paging.OLD_ORDER_FIELDS
					),
					commit=True,
				)
		completed = True
	except ShopifyBudgetExhausted:
		# Keep the request flag and page checkpoint: the next run resumes the
		# exact remaining pages instead of replaying the beginning of the range.
		if run:
			run.budget_exhausted = 1
			run.note(
				"request budget exhausted; backfill will resume from its checkpoint"
				if resumable
				else "request budget exhausted; preview stopped without changing saved progress"
			)
	except Exception as exc:
		if run:
			run.fail("backfill", exc)
		log_error("Shopify: old-order backfill failed", f"{cfg.name}\n{frappe.get_traceback()}")
		raise
	finally:
		# Never move the poll cursor from a backfill. Only a completed, live
		# run clears the request flag and the saved page checkpoint; dry-run
		# previews must leave every live checkpoint untouched.
		if completed and not dry_run:
			values = {"sync_old_orders": 0}
			if resumable:
				values.update(paging.clear_values(paging.OLD_ORDER_FIELDS))
			set_values(STORE_DOCTYPE, cfg.name, values, commit=True)
	return {"orders": count, "created": created, "completed": completed}


def import_order_by_id(cfg: StoreConfig, order_id, run: Run | None = None, force: bool = False):
	client = ShopifyClient(cfg, budget=_budget(run))
	order = client.order(order_id)
	if not order:
		raise ShopifyConfigError(f"Shopify order {order_id} not found in {cfg.name}.")
	return import_order(cfg, order, run=run, trigger="Manual" if not force else "Retry", force=force)


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------
def cancel_sales_order(cfg: StoreConfig, so, order, run=None):
	"""Cancel the Sales Order when no invoice or delivery note exists yet."""
	invoice = find_invoice(cfg, order.get("id"))
	delivery_notes = find_delivery_notes(cfg, order.get("id"))
	if invoice or delivery_notes:
		set_values("Sales Order", so.name, {ORDER_STATUS_FIELD: _status_text(order, cancelled=True)})
		if run:
			run.note(f"{so.name} kept: invoice/delivery note already exists")
		return False

	if so.docstatus == 2:
		return True

	so.reload()
	if so.docstatus != 1 or rules.moved(so):
		return False
	if so.docstatus == 1:
		try:
			so.flags.ignore_permissions = True
			so.cancel()
		except Exception:
			# A Closed order or a linked document can block the cancel; the
			# Shopify status is still recorded so the merchant sees it.
			frappe.db.rollback()
			log_error(
				"Shopify: could not cancel Sales Order",
				f"{so.name}\n{frappe.get_traceback()}",
				"Sales Order",
				so.name,
			)
			set_values("Sales Order", so.name, {ORDER_STATUS_FIELD: _status_text(order, cancelled=True)})
			return False
		frappe.db.set_value(
			"Sales Order",
			so.name,
			{ORDER_STATUS_FIELD: _status_text(order, cancelled=True), STORE_FIELD: cfg.name},
			update_modified=False,
		)
		frappe.db.commit()
		if run:
			run.bump("cancelled")
		return True
	return False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _customer_for_order(cfg: StoreConfig, company_cfg, order, run=None):
	if cfg.pull_customers:
		return ensure_customer(cfg, company_cfg, order, run=run)

	payload = order.get("customer") or {}
	customer = find_customer(cfg, payload.get("id"), payload=payload)
	if customer:
		return customer
	if company_cfg.default_customer:
		return frappe.get_doc("Customer", company_cfg.default_customer)
	raise ShopifyConfigError(
		f"Shopify Store {cfg.name}: order {order.get('name')} needs a customer, "
		"'Pull Customers' is off and no Default Customer is configured for "
		f"company {company_cfg.company}."
	)


def _status_text(order, cancelled: bool = False) -> str:
	if cancelled or order.get("cancelled_at"):
		return "cancelled"
	return (order.get("financial_status") or "").strip() or (order.get("fulfillment_status") or "").strip()


def _address_name(customer, order, address_type):
	from .customer import address_for_order
	return address_for_order(customer, order, address_type)


def _shipping_text(order):
	address = order.get("shipping_address") or {}
	if not address:
		return None
	parts = [
		address.get("address1"),
		address.get("address2"),
		address.get("city"),
		address.get("province"),
		address.get("zip"),
		address.get("country"),
	]
	return ", ".join(part for part in parts if part)


def _apply_currency(so, order, company_cfg):
	order_currency = (order.get("currency") or company_cfg.company_currency or "").upper()
	company_currency = (company_cfg.company_currency or "").upper()
	if not order_currency or order_currency == company_currency:
		return

	from erpnext.setup.utils import get_exchange_rate

	date = (order.get("created_at") or "")[:10] or None
	try:
		rate = get_exchange_rate(order_currency, company_currency, date)
	except Exception as exc:
		raise ShopifyConfigError(
			f"No exchange rate {order_currency} -> {company_currency} for {date}: {exc}"
		) from exc
	if not flt(rate):
		raise ShopifyConfigError(
			f"No usable exchange rate {order_currency} -> {company_currency} for {date}."
		)
	so.currency = order_currency
	so.conversion_rate = flt(rate)
	so.price_list_currency = order_currency
	so.plc_conversion_rate = so.conversion_rate


def _shopify_time(value) -> str:
	"""ERPNext (site-local) datetime -> UTC ISO-8601 with a `Z` suffix."""
	return shopify_time(value, get_system_timezone())


def _budget(run):
	return run.budget if run and getattr(run, "budget", None) else None


def _fail(run, step, exc, so, cfg, order):
	frappe.db.rollback()
	so.flags.shopify_downstream_failed = True
	log_error(f"Shopify: {step} failed", f"{so.name}\n{frappe.get_traceback()}", "Sales Order", so.name)
	# The Sales Order exists; a retry only needs to re-run the downstream step,
	# which `refresh_existing` does. Queue it instead of waiting for the poll.
	retry.remember(cfg.name, order, f"{step}: {exc}", sales_order=so.name)
	if run:
		run.fail(step, exc, "Sales Order", so.name)
