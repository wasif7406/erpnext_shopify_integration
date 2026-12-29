import pytest
from .order_flow_support import isolated_order_environment
from .test_order_flow import FakeSalesOrder, _record
from .test_order_money import order, tx
from shopify_integration.order_money import assess
from shopify_integration import order_rules as rules


def test_cod_with_card_capture_is_not_a_courier_receipt():
	so, _, paid = sample()
	paid['transactions'] = [tx(gateway='stripe')]
	result = assess(paid, so.values)
	assert result['payment_type'] == 'Unknown' and result['issues']


def sample():
	pending = order(updated_at='2026-12-28T10:00:00Z')
	paid = dict(pending, financial_status='paid', total_outstanding='0',
		transactions=[tx(gateway='Cash on Delivery')], fulfillment_status='fulfilled')
	so = FakeSalesOrder(values={'custom_postex_tracking_number':'T1', 'custom_postex_status':'Delivered',
		'items':[{'item_code':'SKU-1','qty':1,'rate':1000,'amount':1000}], 'total_taxes_and_charges':0})
	record = _record(payment_type='COD', cod_amount=1000, accepted_hash=rules.commercial_hash(pending), erp_hash=rules.erp_hash(so))
	return so, record, paid


def test_legacy_paid_transition_requires_exact_prior_terms():
	so, record, paid = sample()
	record.accepted_hash = rules.legacy_commercial_hash(order())
	with isolated_order_environment() as env:
		assert not env.order._matches_legacy_terms(record, dict(paid, phone='changed'))
		env.order._sync_order_changes(None, so, paid, record=record)
		assert record.accepted_hash == rules.commercial_hash(paid) and not so.saved


@pytest.mark.parametrize('status', ['paid', 'pending', 'partially_paid', 'voided', None])
@pytest.mark.parametrize('shipment', [None, 'Booked', 'Delivered', 'Returned'])
def test_shopify_does_not_track_postex_receipts(status, shipment):
	so, record, paid = sample()
	so.values.update(custom_postex_status=shipment, custom_postex_payout_entry='PE' if shipment=='Returned' else None)
	paid.update(financial_status=status, total_outstanding='unreliable')
	paid.pop('transactions')
	with isolated_order_environment() as env:
		assert not env.order.is_cancelled(paid)
		env.order._sync_order_changes(None, so, paid, record=record)
		values = assess(paid, so.values, courier_only=True)
		assert not values['issues'] and values['payment_type']=='COD' and values['cod_amount']==1000
		env.policy.courier_baseline(record, so, paid, values)
		assert not so.saved and not record.payment_stage and not record.financial_status
		assert not record.cod_collected and record.original_cod_amount==1000


@pytest.mark.parametrize('methods', [[], ['stripe'], ['COD', 'stripe'], ['manual + COD'], ['not COD']])
def test_other_methods_require_review(methods):
	so, _, paid = sample()
	paid['payment_gateway_names'] = methods
	assert assess(paid, so.values, courier_only=True)['issues']


def test_collection_cannot_change_after_booking():
	so, record, paid = sample()
	record.cod_amount=900
	with isolated_order_environment() as env, pytest.raises(env.policy.ReviewRequired):
		env.policy.courier_baseline(record, so, paid, assess(paid, so.values, courier_only=True))
