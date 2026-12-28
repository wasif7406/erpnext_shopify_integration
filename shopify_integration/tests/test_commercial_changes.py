"""Separate commercial terms from payment and shipment lifecycle state."""

from copy import deepcopy

import pytest

from shopify_integration import order_rules as rules


def order():
	return {
		'id': 1001,
		'name': '#1001',
		'financial_status': 'pending',
		'total_outstanding': '250.00',
		'payment_gateway_names': ['Cash on Delivery (COD)'],
		'current_total_price': '250.00',
		'total_price': '250.00',
		'currency': 'PKR',
		'subtotal_price': '240.00',
		'total_discounts': '10.00',
		'total_tax': '0.00',
		'line_items': [{
			'id': 11,
			'variant_id': 101,
			'product_id': 91,
			'sku': 'BULB-1',
			'quantity': 2,
			'current_quantity': 2,
			'fulfillable_quantity': 2,
			'fulfilled_quantity': 0,
			'price': '120.00',
			'total_discount': '10.00',
			'discount_allocations': [{'amount': '10.00', 'discount_application_index': 0}],
			'tax_lines': [{'title': 'GST', 'rate': 0.16, 'price': '0.00'}],
			'taxable': False,
			'requires_shipping': True,
		}],
		'shipping_lines': [{
			'id': 21,
			'code': 'standard',
			'title': 'Standard delivery',
			'price': '10.00',
			'discount_allocations': [],
			'tax_lines': [{'title': 'GST', 'rate': 0.16, 'price': '0.00'}],
			'delivery_status': 'pending',
			'fulfillment_status': None,
			'carrier_identifier': 'carrier-a',
		}],
		'tax_lines': [{'title': 'GST', 'rate': 0.16, 'price': '0.00'}],
		'discount_codes': [{'code': 'SAVE10', 'amount': '10.00', 'type': 'fixed_amount'}],
		'discount_applications': [{
			'type': 'manual', 'value': '10.0', 'value_type': 'fixed_amount',
			'target_type': 'line_item', 'allocation_method': 'across',
		}],
		'shipping_address': {
			'name': 'Example Customer', 'address1': '1 Example Road',
			'city': 'Example City', 'province': 'Punjab',
			'zip': '54000', 'country': 'Pakistan', 'phone': '03001234567',
		},
		'phone': '03001234567',
		'customer': {'phone': '03001234567'},
	}


@pytest.mark.parametrize('change', [
	{'financial_status': 'paid'},
	{'financial_status': 'refunded'},
	{'total_outstanding': '0.00'},
	{'payment_gateway_names': ['Online gateway']},
	{'payment_gateway_names': []},
	{'fulfillment_status': 'partial'},
	{'fulfillments': [{'id': 1, 'status': 'success'}]},
	{'fulfilled_at': '2026-12-01T10:00:00+05:00'},
	{'note': 'Packed for dispatch'},
	{'tags': 'VIP, repeat'},
	{'updated_at': '2026-12-01T10:00:00+05:00'},
])
def test_payment_fulfilment_and_bookkeeping_metadata_are_not_commercial_edits(change):
	assert rules.commercial_hash(dict(order(), **change)) == rules.commercial_hash(order())


def test_fulfilment_counters_are_not_commercial_edits():
	changed = deepcopy(order())
	changed['line_items'][0].update(
		fulfillable_quantity=1,
		fulfilled_quantity=1,
		fulfillment_status='fulfilled',
		fulfillments=[{'id': 1, 'quantity': 1, 'status': 'success'}],
		refundable_quantity=1,
		updated_at='2026-12-01T10:00:00+05:00',
	)
	changed['shipping_lines'][0].update(
		delivery_status='delivered',
		fulfillment_status='fulfilled',
		carrier_identifier='carrier-b',
		requested_fulfillment_service_id='manual',
	)
	assert rules.commercial_hash(changed) == rules.commercial_hash(order())


def test_current_quantity_is_commercial_and_defaults_to_ordered_quantity():
	without_current = deepcopy(order())
	without_current['line_items'][0].pop('current_quantity')
	explicit = deepcopy(order())
	assert rules.commercial_hash(without_current) == rules.commercial_hash(explicit)

	changed = deepcopy(order())
	changed['line_items'][0]['current_quantity'] = 1
	assert rules.commercial_hash(changed) != rules.commercial_hash(order())


@pytest.mark.parametrize('change,expected', [
	(lambda value: value['line_items'][0].update(quantity=3), 'ordered quantity'),
	(lambda value: value['line_items'][0].update(price='121.00'), 'unit price'),
	(lambda value: value['line_items'][0].update(sku='BULB-2'), 'SKU'),
	(lambda value: value['line_items'][0].update(taxable=True), 'taxable flag'),
	(lambda value: value['shipping_address'].update(address1='2 Example Road'), 'address line'),
	(lambda value: value['shipping_address'].update(city='Other City'), 'city'),
	(lambda value: value.update(phone='03007654321'), 'order phone'),
	(lambda value: value['customer'].update(phone='03007654321'), 'customer phone'),
	(lambda value: value['line_items'][0]['discount_allocations'][0].update(amount='9.00'), 'line discount'),
	(lambda value: value['line_items'][0].update(total_discount='9.00'), 'line discount total'),
	(lambda value: value['line_items'][0]['tax_lines'][0].update(price='2.00'), 'line tax'),
	(lambda value: value['tax_lines'][0].update(price='2.00'), 'order tax'),
	(lambda value: value['discount_codes'][0].update(amount='9.00'), 'discount code amount'),
	(lambda value: value['discount_applications'][0].update(value='9.00'), 'discount application'),
	(lambda value: value['shipping_lines'][0].update(price='11.00'), 'shipping price'),
	(lambda value: value['shipping_lines'][0].update(title='Express delivery'), 'shipping method'),
	(lambda value: value['shipping_lines'][0]['discount_allocations'].append({'amount': '1.00'}), 'shipping discount'),
	(lambda value: value['shipping_lines'][0]['tax_lines'][0].update(price='1.00'), 'shipping tax'),
	(lambda value: value.update(current_total_price='260.00'), 'commercial total'),
	(lambda value: value.update(currency='USD'), 'currency'),
	(lambda value: value['line_items'].append(dict(value['line_items'][0], id=12, variant_id=102)), 'added line'),
])
def test_commercial_terms_remain_in_the_hash(change, expected):
	changed = deepcopy(order())
	change(changed)
	assert rules.commercial_hash(changed) != rules.commercial_hash(order()), expected


def test_legacy_hash_is_preserved_for_saved_records():
	value = order()
	old_lines = [[line.get(key) for key in (
		'id', 'variant_id', 'sku', 'quantity', 'current_quantity', 'price',
		'discount_allocations', 'tax_lines',
	)] for line in value['line_items']]
	expected = rules.digest([
		old_lines, rules.address_hash(value), value['shipping_lines'], value['tax_lines'],
		value['current_total_price'] or value['total_price'], value['currency'],
		value['total_outstanding'], value['payment_gateway_names'], value['financial_status'],
	])
	assert rules.legacy_commercial_hash(value) == expected

	collected = deepcopy(value)
	collected.update(financial_status='paid', total_outstanding='0.00')
	assert rules.legacy_commercial_hash(collected) != expected
	assert rules.commercial_hash(collected) == rules.commercial_hash(value)

	removed_unit = deepcopy(value)
	removed_unit['line_items'][0]['current_quantity'] = 1
	assert rules.commercial_hash(removed_unit) != rules.commercial_hash(value)


def test_payment_hash_detects_only_payment_classification_inputs():
	original = rules.payment_hash(order())
	for change in (
		{'financial_status': 'paid'},
		{'total_outstanding': '100.00'},
		{'payment_gateway_names': ['Online gateway']},
	):
		assert rules.payment_hash(dict(order(), **change)) != original

	for change in (
		{'note': 'Packed'},
		{'fulfillment_status': 'fulfilled'},
		{'fulfillments': [{'id': 1, 'status': 'success'}]},
		{'line_items': [dict(order()['line_items'][0], quantity=1, current_quantity=1)]},
		{'current_total_price': '100.00'},
		{'shipping_address': {'address1': 'Elsewhere'}},
	):
		assert rules.payment_hash(dict(order(), **change)) == original

	canonical = deepcopy(order())
	canonical.update(
		total_outstanding='250',
		financial_status='PENDING',
		payment_gateway_names=['cash on delivery (cod)'],
	)
	assert rules.payment_hash(canonical) == original


def test_payment_hash_normalizes_gateway_set_and_missing_balance():
	first = deepcopy(order())
	second = deepcopy(order())
	first['payment_gateway_names'] = ['manual', 'COD']
	second['payment_gateway_names'] = ['cod', 'MANUAL', 'cod']
	first['total_outstanding'] = '250.00'
	second['total_outstanding'] = '250'
	assert rules.payment_hash(first) == rules.payment_hash(second)

	first['payment_gateway_names'] = []
	first['total_outstanding'] = None
	second['payment_gateway_names'] = None
	second['total_outstanding'] = ''
	assert rules.payment_hash(first) == rules.payment_hash(second)


@pytest.mark.parametrize('policy,expected', [
	('Automatic', 'Courier'),
	('Courier', 'Courier'),
	('Shopify', 'Shopify'),
	('Manual', 'Manual'),
])
def test_collected_cod_defaults_to_courier(policy, expected):
	assert rules.owner(policy, 'Collected COD', {}) == expected


@pytest.mark.parametrize('field', [
	'custom_postex_account', 'custom_postex_tracking_number',
	'custom_courier', 'custom_postex_pickup_entry',
])
def test_existing_courier_assignment_still_forces_courier_ownership(field):
	value = 'PostEx' if field == 'custom_courier' else 'assigned'
	assert rules.owner('Shopify', 'Collected COD', {field: value}) == 'Courier'
