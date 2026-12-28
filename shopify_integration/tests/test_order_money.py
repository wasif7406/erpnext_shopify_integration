"""Pure order financial assessment: payment classification and blocking checks."""

import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shopify_integration.order_money import assess


def line(price="1000", qty=1, discount="0", tax="0", sku="SKU-1"):
	item = {
		"price": price,
		"quantity": qty,
		"discount_allocations": ([{"amount": discount}] if discount and str(discount) != "0" else []),
		"tax_lines": ([{"price": tax}] if tax and str(tax) != "0" else []),
	}
	if sku is not None:
		item["sku"] = sku
	return item


def shipping(price="0", discount="0", tax="0", title="Shipping"):
	row = {
		"title": title,
		"price": price,
		"discount_allocations": ([{"amount": discount}] if discount and str(discount) != "0" else []),
		"tax_lines": ([{"price": tax}] if tax and str(tax) != "0" else []),
	}
	return row


def tx(kind="sale", amount="1000", status="success", gateway="stripe", currency="PKR", tid=None):
	row = {
		"kind": kind,
		"status": status,
		"amount": amount,
		"gateway": gateway,
		"currency": currency,
	}
	if tid:
		row["id"] = tid
	return row


def order(**overrides):
	row = {
		"id": "1",
		"name": "#1001",
		"currency": "PKR",
		"financial_status": "pending",
		"payment_gateway_names": ["Cash on Delivery"],
		"current_total_price": "1000",
		"total_price": "1000",
		"total_outstanding": "1000",
		"current_total_discounts": "0",
		"total_discounts": "0",
		"current_total_tax": "0",
		"total_tax": "0",
		"line_items": [line()],
		"shipping_lines": [],
		"transactions": [],
		"refunds": [],
	}
	row.update(overrides)
	return row


def so(**overrides):
	row = {
		"currency": "PKR",
		"net_total": 1000,
		"total_taxes_and_charges": 0,
		"grand_total": 1000,
		"items": [SimpleNamespace(item_code="SKU-1", qty=1, rate=1000, amount=1000)],
	}
	row.update(overrides)
	return SimpleNamespace(**row)


def prepaid_order(**overrides):
	values = {
		"financial_status": "paid",
		"payment_gateway_names": ["stripe"],
		"total_outstanding": "0",
		"transactions": [tx()],
	}
	values.update(overrides)
	return order(**values)


def test_cod_order_has_full_collection_and_no_issues():
	result = assess(order(), so())
	assert result == {
		"payment_type": "COD",
		"cod_amount": 1000.0,
		"shopify_total": 1000.0,
		"erp_total": 1000.0,
		"currency": "PKR",
		"issues": [],
	}


def test_captured_prepaid_order_has_nothing_to_collect():
	result = assess(prepaid_order(), so())
	assert result["payment_type"] == "Prepaid"
	assert result["cod_amount"] == 0.0
	assert result["issues"] == []


def test_captured_cod_order_is_collected_cod_with_no_remaining_collection():
	row = order(
		financial_status="paid",
		total_outstanding="0",
		transactions=[tx(gateway="Cash on Delivery (COD)")],
	)
	result = assess(row, so())
	assert result == {
		"payment_type": "Collected COD",
		"cod_amount": 0.0,
		"shopify_total": 1000.0,
		"erp_total": 1000.0,
		"currency": "PKR",
		"issues": [],
	}


def test_collected_cod_marker_from_transaction_is_not_prepaid():
	row = order(
		financial_status="paid",
		payment_gateway_names=[],
		total_outstanding="0",
		transactions=[tx(gateway="cash_on_delivery")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Collected COD"
	assert result["cod_amount"] == 0.0
	assert result["issues"] == []


def test_collected_cod_fails_closed_when_a_pending_cod_collection_exists():
	row = order(
		financial_status="paid",
		total_outstanding="0",
		transactions=[
			tx(status="success", gateway="Cash on Delivery (COD)", tid="s1"),
			tx(status="pending", gateway="Cash on Delivery (COD)", tid="p1"),
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert result["cod_amount"] == 0.0
	assert any("double collection" in issue for issue in result["issues"])


def test_collected_cod_requires_a_full_capture_with_no_outstanding():
	row = order(
		financial_status="paid",
		total_outstanding="0",
		transactions=[tx(amount="500", gateway="Cash on Delivery (COD)")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert result["cod_amount"] == 0.0
	assert any("less than order total" in issue for issue in result["issues"])


def test_partial_payment_with_cod_confirmation_collects_only_balance():
	row = order(
		financial_status="partially_paid",
		current_total_price="1000",
		total_price="1000",
		total_outstanding="500",
		transactions=[tx(amount="500")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Partial"
	assert result["cod_amount"] == 500.0
	assert result["issues"] == []


def test_partial_payment_without_cod_confirmation_is_flagged():
	row = order(
		financial_status="partially_paid",
		payment_gateway_names=["stripe"],
		total_outstanding="500",
		transactions=[tx(amount="500")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Partial"
	assert result["cod_amount"] == 0.0
	assert any("not confirmed as Cash on Delivery" in issue for issue in result["issues"])


def test_pending_payment_without_cod_method_is_unknown_not_cod():
	row = order(payment_gateway_names=["manual"], transactions=[])
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert result["cod_amount"] == 0.0
	assert any("No captured payment" in issue for issue in result["issues"])


def test_free_order_is_allowed_with_zero_total_components():
	row = order(
		financial_status="paid",
		current_total_price="0",
		total_price="0",
		total_outstanding="0",
		current_total_discounts="1000",
		total_discounts="1000",
		line_items=[
			{
				"price": "500",
				"quantity": 2,
				"discount_allocations": [{"amount": "1000"}],
				"tax_lines": [],
				"sku": "FREE",
			}
		],
	)
	doc = so(
		net_total=0,
		total_taxes_and_charges=0,
		grand_total=0,
		items=[SimpleNamespace(item_code="FREE", qty=2, rate=0, amount=0)],
	)
	result = assess(row, doc)
	assert result["payment_type"] == "Free"
	assert result["cod_amount"] == 0.0
	assert result["issues"] == []


def test_zero_total_with_captured_money_is_rejected():
	row = order(
		financial_status="paid",
		current_total_price="0",
		total_price="0",
		total_outstanding="0",
		transactions=[tx(amount="100")],
		line_items=[line(price="0", sku="SKU-1")],
	)
	doc = so(
		net_total=0,
		total_taxes_and_charges=0,
		grand_total=0,
		items=[SimpleNamespace(item_code="SKU-1", qty=1, rate=0, amount=0)],
	)
	result = assess(row, doc)
	assert result["payment_type"] == "Unknown"
	assert any("Zero-total" in issue for issue in result["issues"])


def test_authorization_alone_is_not_captured_money():
	row = order(
		financial_status="authorized",
		payment_gateway_names=["stripe"],
		total_outstanding="1000",
		transactions=[tx(kind="authorization", status="success")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert result["cod_amount"] == 0.0
	assert any("not captured" in issue for issue in result["issues"])


def test_authorization_followed_by_capture_is_prepaid():
	row = prepaid_order(
		transactions=[
			tx(kind="authorization", tid="a1"),
			tx(kind="capture", tid="c1"),
		]
	)
	result = assess(row, so())
	assert result["payment_type"] == "Prepaid"
	assert result["issues"] == []


def test_cod_order_with_open_authorization_is_blocked():
	row = order(
		financial_status="authorized",
		total_outstanding="1000",
		transactions=[tx(kind="authorization", status="success")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert result["cod_amount"] == 0.0
	assert any("authorization" in issue.lower() for issue in result["issues"])


def test_paid_status_without_captured_money_is_not_prepaid():
	row = order(
		financial_status="paid",
		payment_gateway_names=["stripe"],
		total_outstanding="0",
		transactions=[],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("captured payments" in issue for issue in result["issues"])


def test_failed_refund_blocks_even_when_payment_was_captured():
	row = prepaid_order(
		financial_status="paid",
		refunds=[
			{
				"id": "r1",
				"transactions": [
					{"id": "rf1", "kind": "refund", "status": "failure", "amount": "100"}
				],
			}
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("only successful refunds" in issue for issue in result["issues"])


def test_failed_refund_duplicate_in_order_transactions_is_not_double_counted():
	refund_tx = {"id": "rf1", "kind": "refund", "status": "success", "amount": "100"}
	row = prepaid_order(
		financial_status="partially_refunded",
		transactions=[tx(tid="s1"), refund_tx],
		refunds=[{"id": "r1", "transactions": [refund_tx]}],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Prepaid"
	assert result["issues"] == []


def test_successful_refund_does_not_restore_courier_collection():
	row = prepaid_order(
		financial_status="partially_refunded",
		refunds=[
			{
				"id": "r1",
				"transactions": [
					{"id": "rf1", "kind": "refund", "status": "success", "amount": "200"}
				],
			}
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Prepaid"
	assert result["cod_amount"] == 0.0
	assert result["issues"] == []


def test_refund_exceeding_captured_payment_is_rejected():
	row = order(
		financial_status="pending",
		current_total_price="1000",
		total_price="1000",
		total_outstanding="500",
		transactions=[tx(amount="500", tid="s1")],
		refunds=[
			{
				"id": "r1",
				"transactions": [
					{"id": "rf1", "kind": "refund", "status": "success", "amount": "700"}
				],
			}
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("exceed captured" in issue for issue in result["issues"])


def test_currency_mismatch_blocks_submission():
	row = order(currency="USD")
	result = assess(row, so(currency="PKR"))
	assert result["payment_type"] == "COD"
	assert any("currency" in issue.lower() for issue in result["issues"])


def test_missing_currency_blocks_submission():
	row = order(currency="")
	result = assess(row, so())
	assert any("currency is missing" in issue.lower() for issue in result["issues"])


def test_transaction_currency_mismatch_is_flagged():
	row = prepaid_order(transactions=[tx(currency="USD")])
	result = assess(row, so())
	assert any("transaction 1 currency" in issue for issue in result["issues"])


def test_total_mismatch_blocks_but_reports_classification_for_review():
	result = assess(order(), so(grand_total=999, net_total=999))
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1000.0
	assert any("does not match Shopify total" in issue for issue in result["issues"])


def test_reported_outstanding_must_match_total_minus_captured():
	row = order(
		financial_status="partially_paid",
		total_outstanding="800",
		transactions=[tx(amount="500")],
	)
	result = assess(row, so(net_total=1000, grand_total=1000))
	assert result["payment_type"] == "Unknown"
	assert any("does not match total" in issue for issue in result["issues"])
	assert any("captured" in issue.lower() for issue in result["issues"])


def test_overcaptured_order_is_rejected():
	row = prepaid_order(transactions=[tx(amount="1500")])
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("exceeds order total" in issue for issue in result["issues"])


def test_pending_capture_blocks_classification():
	row = order(
		financial_status="pending",
		payment_gateway_names=["stripe"],
		total_outstanding="1000",
		transactions=[tx(kind="capture", status="pending", gateway="stripe")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("still pending" in issue for issue in result["issues"])


def test_pending_cod_sale_is_normal_manual_collection_not_a_card_capture():
	row = order(
		financial_status="pending",
		payment_gateway_names=["Cash on Delivery"],
		total_outstanding="1000",
		transactions=[
			tx(
				kind="sale",
				status="pending",
				amount="1000",
				gateway="manual",
				tid="cod1",
			)
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1000.0
	assert result["issues"] == []


def test_pending_cod_sale_with_explicit_transaction_gateway_is_accepted():
	row = order(
		financial_status="pending",
		payment_gateway_names=[],
		total_outstanding="1000",
		transactions=[
			tx(
				kind="sale",
				status="pending",
				amount="1000",
				gateway="cash_on_delivery",
				tid="cod1",
			)
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1000.0
	assert result["issues"] == []


def test_pending_card_sale_with_cod_marker_is_still_blocked():
	row = order(
		financial_status="pending",
		payment_gateway_names=["Cash on Delivery", "stripe"],
		total_outstanding="1000",
		transactions=[
			tx(kind="sale", status="pending", amount="1000", gateway="stripe", tid="card1")
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("still pending" in issue for issue in result["issues"])


def test_pending_capture_kind_with_cod_gateway_is_not_manual_cod():
	row = order(
		financial_status="pending",
		payment_gateway_names=["Cash on Delivery"],
		total_outstanding="1000",
		transactions=[
			tx(kind="capture", status="pending", amount="1000", gateway="cash on delivery", tid="c1")
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("still pending" in issue for issue in result["issues"])


def test_pending_cod_sale_alongside_captured_payment_is_blocked():
	row = order(
		financial_status="partially_paid",
		total_outstanding="500",
		transactions=[
			tx(kind="sale", status="success", amount="500", gateway="stripe", tid="s1"),
			tx(kind="sale", status="pending", amount="1000", gateway="cash on delivery", tid="c1"),
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("double collection" in issue for issue in result["issues"])


def test_pending_cod_sale_amount_must_match_outstanding():
	row = order(
		financial_status="pending",
		total_outstanding="1000",
		transactions=[
			tx(kind="sale", status="pending", amount="500", gateway="cash on delivery", tid="c1")
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("does not match outstanding" in issue for issue in result["issues"])


def test_pending_authorization_blocks_manual_cod():
	row = order(
		financial_status="pending",
		total_outstanding="1000",
		transactions=[tx(kind="authorization", status="pending", gateway="stripe", tid="a1")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("authorization" in issue.lower() and "pending" in issue for issue in result["issues"])


def test_cancelled_or_voided_order_is_flagged():
	row = order(cancelled_at="2026-12-28T00:00:00Z")
	assert any("cancelled" in issue.lower() for issue in assess(row, so())["issues"])
	row = order(financial_status="voided")
	assert any("voided" in issue.lower() for issue in assess(row, so())["issues"])


def test_negative_total_is_rejected():
	row = order(current_total_price="-10", total_price="-10")
	result = assess(row, so(net_total=-10, grand_total=-10))
	assert result["payment_type"] == "Unknown"
	assert any("negative" in issue for issue in result["issues"])


def test_shipping_and_tax_components_match_when_shipping_is_a_charge():
	row = order(
		current_total_price="2419",
		total_price="2419",
		financial_status="pending",
		total_outstanding="2419",
		current_total_discounts="250",
		total_discounts="250",
		current_total_tax="369",
		total_tax="369",
		line_items=[line(price="1000", qty=2, discount="200", tax="324")],
		shipping_lines=[shipping(price="300", discount="50", tax="45")],
	)
	row["total_shipping_price_set"] = {"shop_money": {"amount": "300", "currency_code": "PKR"}}
	doc = so(
		net_total=1800,
		total_taxes_and_charges=619,  # 250 shipping charge + 369 tax
		grand_total=2419,
		items=[SimpleNamespace(item_code="SKU-1", qty=2, rate=900, amount=1800)],
	)
	result = assess(row, doc)
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 2419.0
	assert result["issues"] == []


def test_shipping_as_item_is_accepted_with_its_extra_quantity():
	row = order(
		current_total_price="2419",
		total_price="2419",
		financial_status="pending",
		total_outstanding="2419",
		current_total_discounts="250",
		total_discounts="250",
		current_total_tax="369",
		total_tax="369",
		line_items=[line(price="1000", qty=2, discount="200", tax="324")],
		shipping_lines=[shipping(price="300", discount="50", tax="45")],
	)
	doc = so(
		net_total=2050,
		total_taxes_and_charges=369,
		grand_total=2419,
		items=[
			SimpleNamespace(item_code="SKU-1", qty=2, rate=900, amount=1800),
			SimpleNamespace(item_code="SHIP", qty=1, rate=250, amount=250),
		],
	)
	result = assess(row, doc)
	assert result["payment_type"] == "COD"
	assert result["issues"] == []


def test_tax_inclusive_prices_are_removed_before_erpnext_tax_is_added():
	row = order(
		current_total_price="1170",
		total_price="1170",
		financial_status="pending",
		total_outstanding="1170",
		current_total_tax="170",
		total_tax="170",
		taxes_included=True,
		line_items=[line(price="1170", tax="170")],
	)
	doc = so(net_total=1000, total_taxes_and_charges=170, grand_total=1170)
	result = assess(row, doc)
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1170.0
	assert result["issues"] == []


def test_tax_inclusive_discount_shipping_and_tax_across_the_charge_layout():
	row = order(
		current_total_price="1652",
		total_price="1652",
		financial_status="pending",
		total_outstanding="1652",
		current_total_discounts="118",
		total_discounts="118",
		current_total_tax="252",
		total_tax="252",
		taxes_included=True,
		line_items=[line(price="1180", qty=1, discount="118", tax="162")],
		shipping_lines=[shipping(price="590", tax="90")],
	)
	doc = so(
		net_total=900,
		total_taxes_and_charges=752,  # 500 net shipping as charge + 162 + 90 tax
		grand_total=1652,
		items=[SimpleNamespace(item_code="SKU-1", qty=1, rate=900, amount=900)],
	)
	result = assess(row, doc)
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1652.0
	assert result["issues"] == []


def test_tax_inclusive_discount_shipping_and_tax_across_the_item_layout():
	row = order(
		current_total_price="1652",
		total_price="1652",
		financial_status="pending",
		total_outstanding="1652",
		current_total_discounts="118",
		total_discounts="118",
		current_total_tax="252",
		total_tax="252",
		taxes_included=True,
		line_items=[line(price="1180", qty=1, discount="118", tax="162")],
		shipping_lines=[shipping(price="590", tax="90")],
	)
	doc = so(
		net_total=1400,
		total_taxes_and_charges=252,
		grand_total=1652,
		items=[
			SimpleNamespace(item_code="SKU-1", qty=1, rate=900, amount=900),
			SimpleNamespace(item_code="SHIP", qty=1, rate=500, amount=500),
		],
	)
	result = assess(row, doc)
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1652.0
	assert result["issues"] == []


def test_missing_shipping_in_erpnext_split_is_flagged():
	row = order(
		current_total_price="1250",
		total_price="1250",
		financial_status="pending",
		total_outstanding="1250",
		current_total_tax="0",
		total_tax="0",
		shipping_lines=[shipping(price="250")],
	)
	doc = so(net_total=1000, total_taxes_and_charges=0, grand_total=1250)
	result = assess(row, doc)
	assert any("net/tax split" in issue for issue in result["issues"])
	assert any("grand total" in issue for issue in result["issues"])


def test_erpnext_tax_mismatch_is_flagged_even_when_grand_total_matches():
	row = order(
		current_total_price="1180",
		total_price="1180",
		financial_status="pending",
		total_outstanding="1180",
		current_total_tax="180",
		total_tax="180",
		line_items=[line(price="1000", tax="180")],
	)
	doc = so(net_total=1000, total_taxes_and_charges=170, grand_total=1180)
	result = assess(row, doc)
	assert any("net/tax split" in issue for issue in result["issues"])


def test_discount_report_must_match_allocations():
	row = order(
		total_discounts="0",
		current_total_discounts="0",
		line_items=[line(price="1000", qty=1, discount="100")],
	)
	row["current_total_price"] = row["total_price"] = "900"
	row["total_outstanding"] = "900"
	doc = so(
		net_total=900,
		grand_total=900,
		items=[SimpleNamespace(item_code="SKU-1", qty=1, rate=900, amount=900)],
	)
	result = assess(row, doc)
	assert any("discounts" in issue.lower() for issue in result["issues"])


def test_shipping_report_must_match_shipping_lines():
	row = order(
		current_total_price="1250",
		total_price="1250",
		total_outstanding="1250",
		shipping_lines=[shipping(price="250")],
	)
	row["total_shipping_price_set"] = {"shop_money": {"amount": "400", "currency_code": "PKR"}}
	doc = so(net_total=1000, total_taxes_and_charges=250, grand_total=1250)
	result = assess(row, doc)
	assert any("shipping" in issue.lower() for issue in result["issues"])


def test_quantity_and_item_mismatches_are_flagged():
	row = order(
		current_total_price="2000",
		total_price="2000",
		total_outstanding="2000",
		line_items=[line(price="1000", qty=2)],
	)
	doc = so(
		net_total=1000,
		grand_total=1000,
		items=[SimpleNamespace(item_code="SKU-1", qty=1, rate=1000, amount=1000)],
	)
	result = assess(row, doc)
	assert any("quantity" in issue.lower() for issue in result["issues"])
	assert any("total 1000" in issue for issue in result["issues"])


def test_item_amounts_must_add_up_to_erpnext_net_total():
	row = order()
	doc = so(
		net_total=1000,
		grand_total=1000,
		items=[SimpleNamespace(item_code="SKU-1", qty=1, rate=1000, amount=900)],
	)
	result = assess(row, doc)
	assert any("item amounts total" in issue for issue in result["issues"])


def test_invalid_quantity_and_overdiscount_are_flagged():
	row = order(
		line_items=[line(price="1000", qty=0, discount="1200")]
	)
	result = assess(row, so())
	assert any("quantity" in issue.lower() for issue in result["issues"])
	assert any("discount" in issue.lower() for issue in result["issues"])


def test_cod_marker_comes_from_transaction_gateway_when_order_list_is_empty():
	row = order(
		payment_gateway_names=[],
		transactions=[tx(kind="sale", status="failure", amount="1000", gateway="cash_on_delivery")],
	)
	result = assess(row, so())
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1000.0
	assert result["issues"] == []


def test_code_in_gateway_name_is_not_mistaken_for_cod():
	row = order(payment_gateway_names=["promo_code_gateway"], transactions=[])
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("No captured payment" in issue for issue in result["issues"])


def test_voided_authorization_can_still_be_a_cod_order():
	row = order(
		financial_status="pending",
		payment_gateway_names=["stripe", "Cash on Delivery"],
		total_outstanding="1000",
		transactions=[
			tx(kind="authorization", status="success", gateway="stripe", tid="a1"),
			tx(kind="void", status="success", gateway="stripe", tid="v1"),
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1000.0
	assert result["issues"] == []


def test_missing_outstanding_is_derived_from_total_and_captured_without_refunds():
	row = order(total_outstanding=None, transactions=[])
	result = assess(row, so())
	assert result["payment_type"] == "COD"
	assert result["cod_amount"] == 1000.0
	assert result["issues"] == []

	row = prepaid_order(total_outstanding=None)
	result = assess(row, so())
	assert result["payment_type"] == "Prepaid"
	assert result["issues"] == []


def test_missing_outstanding_after_successful_refund_is_blocked():
	row = prepaid_order(
		financial_status="partially_refunded",
		total_outstanding=None,
		refunds=[
			{
				"id": "r1",
				"transactions": [
					{"id": "rf1", "kind": "refund", "status": "success", "amount": "100"}
				],
			}
		],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("cannot be derived after refunds" in issue for issue in result["issues"])


def test_reported_tax_must_match_line_and_shipping_tax():
	row = order(
		current_total_price="1180",
		total_price="1180",
		total_outstanding="1180",
		current_total_tax="180",
		total_tax="180",
		line_items=[line(price="1000", tax="0")],
	)
	doc = so(net_total=1000, total_taxes_and_charges=180, grand_total=1180)
	result = assess(row, doc)
	assert any("Shopify tax 180.00 does not match" in issue for issue in result["issues"])


def test_total_price_and_current_total_price_must_agree():
	row = order(
		current_total_price="900",
		total_price="1000",
		total_outstanding="900",
		line_items=[line(price="1000", discount="100")],
		current_total_discounts="100",
		total_discounts="100",
	)
	doc = so(
		net_total=900,
		grand_total=900,
		items=[SimpleNamespace(item_code="SKU-1", qty=1, rate=900, amount=900)],
	)
	result = assess(row, doc)
	assert any("differs from current total" in issue for issue in result["issues"])


def test_refund_record_without_transaction_status_is_blocked():
	row = prepaid_order(
		financial_status="partially_refunded",
		refunds=[{"id": "r1", "transactions": []}],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert any("no transaction status" in issue for issue in result["issues"])


def test_erpnext_dict_input_is_supported():
	doc = {
		"currency": "PKR",
		"net_total": 1000,
		"total_taxes_and_charges": 0,
		"grand_total": 1000,
		"items": [{"item_code": "SKU-1", "qty": 1, "rate": 1000, "amount": 1000}],
	}
	result = assess(order(), doc)
	assert result["payment_type"] == "COD"
	assert result["issues"] == []


def test_edited_line_current_quantity_must_match_quantity():
	row = order(
		line_items=[
			{
				"price": "1000",
				"quantity": 2,
				"current_quantity": 1,
				"discount_allocations": [],
				"tax_lines": [],
				"sku": "SKU-1",
			}
		]
	)
	result = assess(row, so())
	assert any("differs from current quantity" in issue for issue in result["issues"])
	assert any("Shopify total 1000.00 does not match" in issue for issue in result["issues"])


def test_missing_financial_status_is_a_blocking_issue():
	row = order(financial_status="")
	result = assess(row, so())
	assert result["payment_type"] == "COD"
	assert any("financial_status is missing" in issue for issue in result["issues"])


def test_invalid_and_nonfinite_totals_are_rejected():
	result = assess(order(current_total_price="nan"), so())
	assert result["payment_type"] == "Unknown"
	assert any("finite" in issue for issue in result["issues"])
	result = assess(order(current_total_price="abc"), so())
	assert result["payment_type"] == "Unknown"
	assert any("valid amount" in issue for issue in result["issues"])


@pytest.mark.parametrize(
	"status",
	["paid", "partially_paid", "partially_refunded", "refunded", "authorized", "bogus"],
)
def test_unsupported_or_inconsistent_status_never_hides_payment_evidence(status):
	row = order(
		financial_status=status,
		payment_gateway_names=["stripe"],
		total_outstanding="0",
		transactions=[],
	)
	result = assess(row, so())
	assert result["payment_type"] == "Unknown"
	assert result["cod_amount"] == 0.0
	assert result["issues"]
