from types import SimpleNamespace

import pytest
from shopify_integration import order_rules as rules
from .order_flow_support import isolated_order_environment


class Doc(dict):
	__getattr__ = dict.get


@pytest.mark.parametrize('policy,payment,expected', [
	('Automatic','COD','Courier'), ('Automatic','Prepaid','Shopify'), ('Automatic','Partial','Courier'),
	('Automatic','Free','Manual'), ('Manual','COD','Manual'), ('Courier','Prepaid','Courier'),
	('Shopify','COD','Shopify'), ('Automatic','Unknown','Manual')])
def test_ownership(policy, payment, expected):
	assert rules.owner(policy,payment,{}) == expected


@pytest.mark.parametrize('field', ['custom_postex_pickup_entry','custom_postex_tracking_number','custom_postex_account'])
def test_courier_assignment_prevents_double_processing(field):
	assert rules.owner('Shopify','Prepaid',{field:'assigned'}) == 'Courier'


def test_identity_and_source_time():
	assert rules.key('A',1) == rules.key('A','1') != rules.key('B',1)
	assert rules.revision({'updated_at':'2026-12-01T10:00:00+05:00'}) == rules.revision({'updated_at':'2026-12-01T05:00:00Z'})
	with pytest.raises(ValueError):
		rules.revision({'updated_at':'2026-12-01'})


def test_commercial_identity():
	order = {'line_items':[{'id':123,'price':'100','quantity':1}], 'current_total_price':'100'}
	assert rules.commercial_hash(order) == rules.commercial_hash(dict(order, note='x',fulfillment_status='success'))
	for change in ({'phone':'123'},{'current_total_price':'0'},{'shipping_lines':[{'price':1}]}, {'financial_status':'paid'}):
		assert rules.commercial_hash(order) != rules.commercial_hash(dict(order, **change))


@pytest.mark.parametrize('payment,amount,allowed', [('COD',100,True),('Prepaid',0,True),('Partial',35,True),
	('Partial',100,False),('Partial',0,False),('COD',0,False),('Unknown',0,False),('Free',0,False)])
def test_booking_rechecks_collection(payment, amount, allowed):
	with isolated_order_environment() as env:
		so = Doc(name='SO',company='C', docstatus=1, custom_shopify_store='S',shopify_order_id='1',
			shipping_address_name='ADDR',grand_total=100,items=[Doc(item_code='a',qty=1,rate=100)])
		record = Doc(status='Verified',sales_order='SO',company='C',erp_hash=rules.erp_hash(so),erp_total=100,
			processing_owner='Courier',payment_type=payment,cod_amount=amount,currency='PKR')
		env.frappe.get_doc=lambda *a,**kw: record
		env.config.config=lambda name:SimpleNamespace(store={'order_processing_policy':'Courier'},enabled=True,pull_orders=True,pull_enabled=True,dry_run=False)
		if allowed:
			assert env.policy.booking_amount(so) == amount
			so['items'][0]['qty']=2
		with pytest.raises(env.policy.ReviewRequired):
			env.policy.booking_amount(so)
