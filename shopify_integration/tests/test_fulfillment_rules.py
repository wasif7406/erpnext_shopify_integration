"""Safety decisions for Shopify fulfilment import and push (Frappe-free)."""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shopify_integration.fulfillment_rules import (
	FulfillmentRuleError,
	is_shipped_fulfillment,
	plan_delivery_items,
	plan_push_lines,
	resolve_location,
)


def pending(index, code, qty, line_id=""):
	return {"index": index, "item_code": code, "pending_qty": qty, "line_id": line_id}


def line(line_id, code, qty):
	return {"line_id": line_id, "item_code": code, "quantity": qty}


# ---------------------------------------------------------------------------
# Inbound fulfillment matching
# ---------------------------------------------------------------------------
def test_empty_fulfillment_never_means_all_pending_items():
	with pytest.raises(FulfillmentRuleError, match="no line items"):
		plan_delivery_items([pending(0, "ITEM-A", 3, "L1")], [])


def test_exact_line_id_wins_when_same_sku_appears_on_two_lines():
	rows = [
		pending(0, "DUMMY-BUNDLE", 2, "LINE-A"),
		pending(1, "DUMMY-BUNDLE", 5, "LINE-B"),
	]
	plan = plan_delivery_items(rows, [line("LINE-B", "DUMMY-BUNDLE", 2)])
	assert [(p["index"], p["quantity"], p["line_id"]) for p in plan] == [(1, 2, "LINE-B")]


def test_exact_line_id_works_even_when_current_map_is_missing():
	plan = plan_delivery_items([pending(0, "ERP-ITEM", 2, "L1")], [line("L1", "", 1)])
	assert plan[0]["item_code"] == "ERP-ITEM"
	assert plan[0]["quantity"] == 1


def test_exact_line_id_refuses_changed_item_mapping():
	with pytest.raises(FulfillmentRuleError, match="changed mapping|review the changed mapping"):
		plan_delivery_items([pending(0, "ERP-A", 1, "L1")], [line("L1", "ERP-B", 1)])


def test_legacy_sku_fallback_requires_exactly_one_pending_row():
	plan = plan_delivery_items([pending(0, "ERP-A", 2)], [line("L1", "ERP-A", 1)])
	assert plan == [
		{
			"index": 0,
			"item_code": "ERP-A",
			"line_id": "L1",
			"quantity": 1,
			"requested_qty": 1,
			"clamped": False,
		}
	]


def test_legacy_sku_fallback_refuses_two_pending_rows_with_same_code():
	rows = [pending(0, "ERP-A", 1), pending(1, "ERP-A", 2)]
	with pytest.raises(FulfillmentRuleError, match="cannot be matched by item code"):
		plan_delivery_items(rows, [line("L1", "ERP-A", 1)])


def test_sku_fallback_cannot_override_a_different_stored_line_id():
	with pytest.raises(FulfillmentRuleError, match="does not match the pending line's stored"):
		plan_delivery_items([pending(0, "ERP-A", 1, "L-OTHER")], [line("L1", "ERP-A", 1)])


def test_fallback_needs_a_mapped_item_code():
	with pytest.raises(FulfillmentRuleError, match="no matching line id and no mapped item code"):
		plan_delivery_items([pending(0, "ERP-A", 1)], [line("L1", "", 1)])


def test_exact_line_id_uses_the_same_pending_row_only_once():
	with pytest.raises(FulfillmentRuleError, match="same pending item|repeats line item id"):
		plan_delivery_items(
			[pending(0, "ERP-A", 2, "L1")],
			[line("L1", "ERP-A", 1), line("L1", "ERP-A", 1)],
		)


def test_two_lines_cannot_map_to_one_legacy_pending_row():
	rows = [pending(0, "ERP-A", 2)]
	with pytest.raises(FulfillmentRuleError, match="same pending item"):
		plan_delivery_items(rows, [line("L1", "ERP-A", 1), line("L2", "ERP-A", 1)])


@pytest.mark.parametrize("qty", [None, "", 0, -1, "not-a-number", float("nan")])
def test_invalid_fulfillment_quantity_is_refused_not_treated_as_all(qty):
	with pytest.raises(FulfillmentRuleError):
		plan_delivery_items([pending(0, "ERP-A", 3, "L1")], [line("L1", "ERP-A", qty)])


def test_over_request_is_clamped_and_flagged_not_over_shipped():
	plan = plan_delivery_items([pending(0, "ERP-A", 2, "L1")], [line("L1", "ERP-A", 5)])
	assert plan[0]["quantity"] == 2
	assert plan[0]["requested_qty"] == 5
	assert plan[0]["clamped"] is True


def test_nothing_pending_produces_no_delivery_items():
	assert plan_delivery_items([], [line("L1", "ERP-A", 1)]) == []
	assert plan_delivery_items([pending(0, "ERP-A", 0, "L1")], [line("L1", "ERP-A", 1)]) == []


# ---------------------------------------------------------------------------
# Outbound Delivery Note -> Shopify push
# ---------------------------------------------------------------------------
def so_item(name, code, line_id=""):
	return {"name": name, "item_code": code, "shopify_line_item_id": line_id}


def dn_item(code, qty, so_detail=""):
	return {"item_code": code, "qty": qty, "so_detail": so_detail}


def order(lines, fulfillments=None):
	return {"line_items": lines, "fulfillments": fulfillments or []}


def shop_line(line_id, sku, qty, mapped="", fulfillable=None):
	row = {"id": line_id, "sku": sku, "quantity": qty, "item_code": mapped}
	if fulfillable is not None:
		row["fulfillable_quantity"] = fulfillable
	return row


def test_push_exact_line_id_wins_over_same_sku():
	plan = plan_push_lines(
		[dn_item("ERP-BUNDLE", 1, "SOI-B")],
		[so_item("SOI-A", "ERP-BUNDLE", "L-A"), so_item("SOI-B", "ERP-BUNDLE", "L-B")],
		order([shop_line("L-A", "SKU", 1, "ERP-BUNDLE"), shop_line("L-B", "SKU", 1, "ERP-BUNDLE")]),
	)
	assert plan == [{"line_id": "L-B", "quantity": 1.0, "item_code": "ERP-BUNDLE"}]


def test_push_legacy_fallback_is_unique_only():
	plan = plan_push_lines(
		[dn_item("ERP-A", 2)],
		[so_item("SOI-A", "ERP-A")],
		order([shop_line("L1", "ERP-A", 2)]),
	)
	assert plan == [{"line_id": "L1", "quantity": 2.0, "item_code": "ERP-A"}]

	with pytest.raises(FulfillmentRuleError, match="unique match required"):
		plan_push_lines(
			[dn_item("ERP-A", 2)],
			[so_item("SOI-A", "ERP-A")],
			order([shop_line("L1", "ERP-A", 2), shop_line("L2", "ERP-A", 2)]),
		)


def test_push_stored_line_id_must_exist_in_shopify_order():
	with pytest.raises(FulfillmentRuleError, match="not in the Shopify order"):
		plan_push_lines(
			[dn_item("ERP-A", 1)],
			[so_item("SOI-A", "ERP-A", "L-MISSING")],
			order([shop_line("L1", "ERP-A", 1, "ERP-A")]),
		)


def test_push_refuses_mapping_that_points_to_another_erp_item():
	with pytest.raises(FulfillmentRuleError, match="not Delivery Note item"):
		plan_push_lines(
			[dn_item("ERP-A", 1)],
			[so_item("SOI-A", "ERP-A", "L1")],
			order([shop_line("L1", "ERP-A", 1, "ERP-OTHER")]),
		)


def test_push_aggregates_duplicate_dn_rows_for_one_so_item_only():
	plan = plan_push_lines(
		[dn_item("ERP-A", 1, "SOI-A"), dn_item("ERP-A", 2, "SOI-A")],
		[so_item("SOI-A", "ERP-A", "L1")],
		order([shop_line("L1", "ERP-A", 5)]),
	)
	assert plan == [{"line_id": "L1", "quantity": 3.0, "item_code": "ERP-A"}]

	with pytest.raises(FulfillmentRuleError, match="claimed by both Sales Order items"):
		plan_push_lines(
			[dn_item("ERP-A", 1, "SOI-A"), dn_item("ERP-A", 1, "SOI-B")],
			[so_item("SOI-A", "ERP-A", "L1"), so_item("SOI-B", "ERP-A", "L1")],
			order([shop_line("L1", "ERP-A", 2)]),
		)


def test_push_refuses_quantities_already_fulfilled_or_over_fulfillment():
	with pytest.raises(FulfillmentRuleError, match="no quantity left"):
		plan_push_lines(
			[dn_item("ERP-A", 1)],
			[so_item("SOI-A", "ERP-A", "L1")],
			order(
				[shop_line("L1", "ERP-A", 2)],
				[{"status": "success", "line_items": [{"id": "L1", "quantity": 2}]}],
			),
		)

	with pytest.raises(FulfillmentRuleError, match="over-fulfillment"):
		plan_push_lines(
			[dn_item("ERP-A", 3)],
			[so_item("SOI-A", "ERP-A", "L1")],
			order(
				[shop_line("L1", "ERP-A", 3)],
				[{"status": "success", "line_items": [{"id": "L1", "quantity": 1}]}],
			),
		)

	# A cancelled fulfilment did not consume the remaining quantity.
	plan = plan_push_lines(
		[dn_item("ERP-A", 2)],
		[so_item("SOI-A", "ERP-A", "L1")],
		order(
			[shop_line("L1", "ERP-A", 2)],
			[{"status": "cancelled", "line_items": [{"id": "L1", "quantity": 2}]}],
		),
	)
	assert plan == [{"line_id": "L1", "quantity": 2.0, "item_code": "ERP-A"}]


def test_push_honors_shopify_fulfillable_quantity_and_invalid_quantities():
	with pytest.raises(FulfillmentRuleError, match="over-fulfillment"):
		plan_push_lines(
			[dn_item("ERP-A", 2)],
			[so_item("SOI-A", "ERP-A", "L1")],
			order([shop_line("L1", "ERP-A", 3, fulfillable=1)]),
		)

	with pytest.raises(FulfillmentRuleError, match="must be greater than zero"):
		plan_push_lines(
			[dn_item("ERP-A", 0, "SOI-A")],
			[so_item("SOI-A", "ERP-A", "L1")],
			order([shop_line("L1", "ERP-A", 2)]),
		)

	with pytest.raises(FulfillmentRuleError, match="no items to push"):
		plan_push_lines([], [so_item("SOI-A", "ERP-A", "L1")], order([]))


def test_push_refuses_any_dn_when_one_line_is_unmapped():
	with pytest.raises(FulfillmentRuleError, match="no stored Shopify line id"):
		plan_push_lines(
			[dn_item("ERP-A", 1, "SOI-A"), dn_item("ERP-UNMAPPED", 1, "SOI-B")],
			[so_item("SOI-A", "ERP-A", "L1"), so_item("SOI-B", "ERP-UNMAPPED")],
			order([shop_line("L1", "ERP-A", 1), shop_line("L2", "SOMETHING-ELSE", 1)]),
		)


def test_push_pending_fulfillment_blocks_and_failed_does_not_consume_remaining():
	with pytest.raises(FulfillmentRuleError, match="pending fulfillment"):
		plan_push_lines(
			[dn_item("ERP-A", 1)],
			[so_item("SOI-A", "ERP-A", "L1")],
			order(
				[shop_line("L1", "ERP-A", 2)],
				[{"status": "pending", "line_items": [{"id": "L1", "quantity": 1}]}],
			),
		)

	plan = plan_push_lines(
		[dn_item("ERP-A", 2)],
		[so_item("SOI-A", "ERP-A", "L1")],
		order(
			[shop_line("L1", "ERP-A", 2)],
			[{"status": "failure", "line_items": [{"id": "L1", "quantity": 2}]}],
		),
	)
	assert plan == [{"line_id": "L1", "quantity": 2.0, "item_code": "ERP-A"}]


@pytest.mark.parametrize(
	"status,expected",
	[("", True), ("success", True), ("fulfilled", True), ("pending", False), ("open", False),
	 ("failure", False), ("failed", False), ("error", False), ("cancelled", False)],
)
def test_only_shipped_fulfillment_statuses_create_delivery_notes(status, expected):
	assert is_shipped_fulfillment({"status": status}) is expected


# ---------------------------------------------------------------------------
# Location resolution
# ---------------------------------------------------------------------------
def test_push_location_must_be_unambiguous_and_matched():
	mapping = [
		{"warehouse": "Store - A", "location_id": "LOC-A"},
		{"warehouse": "Store - B", "location_id": "LOC-B"},
	]
	assert resolve_location(["Store - A"], mapping) == "LOC-A"
	assert resolve_location(["Unmapped"], [mapping[0]]) == "LOC-A"

	with pytest.raises(FulfillmentRuleError, match="no unambiguous Shopify location"):
		resolve_location(["Unmapped"], mapping)
	with pytest.raises(FulfillmentRuleError, match="No Shopify location mapping"):
		resolve_location(["Store - A"], [])
	with pytest.raises(FulfillmentRuleError, match="multiple locations|more than one Shopify location"):
		resolve_location(
			["Store - A", "Store - B"],
			mapping,
		)
