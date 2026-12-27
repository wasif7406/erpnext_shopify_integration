"""Product mapping workspace rules: exact unique SKUs only, no blind overwrite."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mapping_workspace import (
	build_preview,
	filter_rows,
	selectable_keys,
	validate_bulk_selection,
)


def product(pid, title, status="active", variants=None):
	return {
		"product_id": str(pid),
		"title": title,
		"handle": title.lower().replace(" ", "-"),
		"status": status,
		"image": "",
		"variants": variants
		or [
			{
				"variant_id": f"{pid}-1",
				"title": "Default",
				"sku": f"SKU-{pid}",
				"price": 100,
				"inventory_item_id": f"INV-{pid}",
				"inventory_quantity": 1,
			}
		],
	}


def item(code, **extra):
	return {"item_code": code, "item_name": code, "disabled": 0, "has_variants": 0, "is_sales_item": 1, **extra}


def test_unique_exact_sku_is_ready_and_has_all_identifiers():
	preview = build_preview([product(1, "One")], [], {"SKU-1": item("SKU-1")})
	assert preview["summary"]["ready"] == 1
	assert preview["summary"]["selectable"] == 1
	row = preview["rows"][0]
	assert row["category"] == "ready"
	assert row["selectable"] is True
	assert row["item_code"] == "SKU-1"
	assert row["candidate_item_code"] == "SKU-1"
	assert row["product_id"] == "1"
	assert row["variant_id"] == "1-1"
	assert row["reason"] == "Unique exact SKU match."


def test_missing_item_is_never_ready():
	preview = build_preview([product(1, "One")], [], {})
	assert preview["summary"]["missing"] == 1
	assert preview["rows"][0]["category"] == "missing"
	assert preview["rows"][0]["selectable"] is False
	assert "exactly" in preview["rows"][0]["reason"]


def test_case_different_item_code_is_not_an_exact_match():
	preview = build_preview([product(1, "One")], [], {"sku-1": item("sku-1")})
	assert preview["rows"][0]["category"] == "missing"


def test_duplicate_catalogue_sku_marks_all_variants_conflict():
	products = [
		product(1, "One"),
		product(
			2,
			"Two",
			variants=[{"variant_id": "2-1", "title": "A", "sku": "SKU-1", "inventory_item_id": "INV-2"}],
		),
	]
	preview = build_preview(products, [], {"SKU-1": item("SKU-1")})
	assert preview["summary"]["conflict"] == 2
	assert preview["summary"]["ready"] == 0
	assert all("2 Shopify variants" in row["reason"] for row in preview["rows"])


def test_existing_explicit_mapping_wins_and_is_not_ready():
	mappings = [
		{"name": "MAP-1", "item_code": "ERP-1", "product_id": "1", "variant_id": "1-1", "sku": "SKU-1"},
	]
	preview = build_preview([product(1, "One")], mappings, {"ERP-1": item("ERP-1"), "SKU-1": item("SKU-1")})
	row = preview["rows"][0]
	assert row["category"] == "mapped"
	assert row["mapped_item"] == "ERP-1"
	assert row["mapping_name"] == "MAP-1"
	assert row["selectable"] is False


def test_mapping_to_disabled_item_is_disabled_not_mapped():
	mappings = [{"name": "MAP-1", "item_code": "ERP-1", "product_id": "1", "variant_id": "1-1", "sku": "SKU-1"}]
	items = {"ERP-1": item("ERP-1", disabled=1)}
	row = build_preview([product(1, "One")], mappings, items)["rows"][0]
	assert row["category"] == "disabled"
	assert row["item_disabled"] is True
	assert "disabled" in row["reason"].lower()


def test_disabled_item_candidate_is_not_ready():
	preview = build_preview([product(1, "One")], [], {"SKU-1": item("SKU-1", disabled=1)})
	assert preview["rows"][0]["category"] == "disabled"
	assert preview["rows"][0]["selectable"] is False


def test_template_item_candidate_is_conflict_not_ready():
	preview = build_preview([product(1, "One")], [], {"SKU-1": item("SKU-1", has_variants=1)})
	assert preview["rows"][0]["category"] == "conflict"
	assert "template" in preview["rows"][0]["reason"].lower()


def test_non_sales_item_candidate_is_conflict():
	preview = build_preview([product(1, "One")], [], {"SKU-1": item("SKU-1", is_sales_item=0)})
	assert preview["rows"][0]["category"] == "conflict"
	assert "sales item" in preview["rows"][0]["reason"].lower()


def test_inactive_shopify_product_is_disabled_even_with_exact_item():
	preview = build_preview([product(1, "One", status="draft")], [], {"SKU-1": item("SKU-1")})
	assert preview["rows"][0]["category"] == "disabled"
	assert preview["rows"][0]["selectable"] is False


def test_sku_mapped_on_another_variant_is_conflict():
	mappings = [
		{"name": "MAP-OTHER", "item_code": "SKU-1", "product_id": "9", "variant_id": "9-1", "sku": "SKU-1"},
	]
	preview = build_preview([product(1, "One")], mappings, {"SKU-1": item("SKU-1")})
	assert preview["rows"][0]["category"] == "conflict"
	assert "another Shopify variant" in preview["rows"][0]["reason"]


def test_duplicate_variant_id_is_conflict():
	products = [
		product(1, "One", variants=[{"variant_id": "V1", "title": "A", "sku": "SKU-A"}]),
		product(2, "Two", variants=[{"variant_id": "V1", "title": "B", "sku": "SKU-B"}]),
	]
	preview = build_preview(products, [], {})
	assert preview["summary"]["conflict"] == 2
	assert all("variant ID" in row["reason"] for row in preview["rows"])


def test_no_sku_is_missing():
	preview = build_preview([product(1, "One", variants=[{"variant_id": "1-1", "title": "A", "sku": ""}])], [], {})
	assert preview["rows"][0]["category"] == "missing"
	assert "no SKU" in preview["rows"][0]["reason"]


def test_duplicate_existing_variant_maps_is_conflict():
	mappings = [
		{"name": "MAP-1", "item_code": "ERP-1", "product_id": "1", "variant_id": "1-1", "sku": "SKU-1"},
		{"name": "MAP-2", "item_code": "ERP-2", "product_id": "1", "variant_id": "1-1", "sku": "SKU-1"},
	]
	items = {"ERP-1": item("ERP-1"), "ERP-2": item("ERP-2")}
	row = build_preview([product(1, "One")], mappings, items)["rows"][0]
	assert row["category"] == "conflict"
	assert "More than one" in row["reason"]


def test_selection_must_be_exact_ready_rows():
	preview = build_preview([product(1, "One"), product(2, "Two")], [], {"SKU-1": item("SKU-1"), "SKU-2": item("SKU-2")})
	rows = preview["rows"]
	valid = {"product_id": "1", "variant_id": "1-1", "item_code": "SKU-1", "sku": "SKU-1"}
	selected = validate_bulk_selection(rows, [valid])
	assert [row["product_id"] for row in selected] == ["1"]
	for bad in (
		[],
		[valid, valid],
		[{**valid, "item_code": "OTHER"}],
		[{**valid, "variant_id": "1-2"}],
		[{"product_id": "1"}],
	):
		try:
			validate_bulk_selection(rows, bad)
		except ValueError:
			pass
		else:
			raise AssertionError(f"selection should be refused: {bad}")


def test_selection_cannot_use_conflict_or_mapped():
	mappings = [{"name": "MAP-1", "item_code": "SKU-1", "product_id": "1", "variant_id": "1-1", "sku": "SKU-1"}]
	preview = build_preview([product(1, "One")], mappings, {"SKU-1": item("SKU-1")})
	row = preview["rows"][0]
	assert selectable_keys(preview["rows"]) == set()
	try:
		validate_bulk_selection(
			preview["rows"],
			[{"product_id": "1", "variant_id": "1-1", "item_code": "SKU-1", "sku": "SKU-1"}],
		)
	except ValueError:
		pass
	else:
		raise AssertionError("mapped row must not be selectable")


def test_token_changes_when_mapping_or_item_changes_but_not_price():
	products = [product(1, "One")]
	items = {"SKU-1": item("SKU-1")}
	first = build_preview(products, [], items)
	again = build_preview(products, [], items)
	assert first["preview_token"] == again["preview_token"]
	cheaper = [product(1, "One")]
	cheaper[0]["variants"][0]["price"] = 1
	assert build_preview(cheaper, [], items)["preview_token"] == first["preview_token"]
	mapped = [{"name": "MAP-1", "item_code": "SKU-1", "product_id": "1", "variant_id": "1-1", "sku": "SKU-1"}]
	assert build_preview(products, mapped, items)["preview_token"] != first["preview_token"]
	assert build_preview(products, [], {"SKU-1": item("SKU-1", disabled=1)})["preview_token"] != first["preview_token"]


def test_filters_and_summary_counts():
	products = [product(1, "Alpha"), product(2, "Beta", status="draft"), product(3, "Gamma")]
	preview = build_preview(products, [], {"SKU-1": item("SKU-1"), "SKU-2": item("SKU-2")})
	assert preview["summary"] == {
		"ready": 1,
		"conflict": 0,
		"disabled": 1,
		"missing": 1,
		"mapped": 0,
		"total_variants": 3,
		"selectable": 1,
	}
	assert [row["product_title"] for row in filter_rows(preview["rows"], category="disabled")] == ["Beta"]
	assert [row["product_title"] for row in filter_rows(preview["rows"], search="gamma")] == ["Gamma"]
	assert len(filter_rows(preview["rows"])) == 3
