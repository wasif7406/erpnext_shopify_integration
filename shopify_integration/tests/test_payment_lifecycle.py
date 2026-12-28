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


def test_cod_paid_preserves_settlement_principal_and_does_not_edit():
	so, record, paid = sample()
	with isolated_order_environment() as env:
		env.order._sync_order_changes(None, so, paid, record=record)
		assert not so.saved
		values = assess(paid, so.values)
		assert not values['issues'] and values['payment_type'] == 'Collected COD'
		for stage in ('COD collected', 'COD settled', 'COD settled'):
			result = env.policy.payment_lifecycle(record, so, paid, values)
			assert result['payment_type'] == 'COD' and result['cod_amount'] == 1000
			assert record.original_cod_amount == 1000 and record.cod_collected
			assert record.payment_stage == stage
			so.values.update(custom_postex_settled_on='2026-12-28', custom_postex_payout_entry='PE-1')
		with pytest.raises(env.policy.ReviewRequired):
			env.policy.payment_lifecycle(record, so, order(), assess(order(),so.values))


@pytest.mark.parametrize('change', ['untracked', 'in transit', 'split', 'no baseline', 'commercial edit'])
def test_paid_cod_requires_verified_delivery_and_unchanged_terms(change):
	so, record, paid = sample()
	if change == 'untracked': so.values.pop('custom_postex_tracking_number')
	if change == 'in transit': so.values['custom_postex_status']='Booked'
	if change == 'split': record.payment_type='Partial'
	if change == 'no baseline': record.accepted_hash=''
	if change == 'commercial edit': paid['line_items'][0]['quantity']=2
	with isolated_order_environment() as env, pytest.raises(env.policy.ReviewRequired):
		env.order._sync_order_changes(None, so, paid, record=record)
		env.policy.payment_lifecycle(record, so, paid, assess(paid,so.values))
