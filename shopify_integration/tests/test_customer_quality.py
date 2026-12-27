"""Customer/address quality rules: pure, deterministic and warning-only."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shopify_integration.customer_quality import (
	address_matches_payload,
	address_warnings,
	duplicate_contact_warnings,
	normalize_pakistan_phone,
	order_warnings,
	phone_quality,
	same_phone,
)


def test_pakistan_mobile_formats_normalize_to_e164():
	expected = "+923001234567"
	for value in (
		"03001234567",
		"+923001234567",
		"923001234567",
		"00923001234567",
		"0300-1234567",
		"3001234567",
		"+92 300 1234567",
		"0300 123 4567",
	):
		assert normalize_pakistan_phone(value) == expected, value


def test_pakistan_landline_formats_normalize_to_e164():
	assert normalize_pakistan_phone("021-12345678") == "+922112345678"
	assert normalize_pakistan_phone("+92 21 12345678") == "+922112345678"


def test_invalid_or_foreign_numbers_are_not_guessed():
	for value in ("", None, "abc", "1234567", "030012345", "+12025550123", "03001234567 ext 2"):
		assert normalize_pakistan_phone(value) == "", value


def test_original_phone_is_preserved_in_quality_evidence():
	raw = " 0300-1234567 "
	quality = phone_quality(raw)
	assert quality["original"] == raw
	assert quality["normalized"] == "+923001234567"
	assert quality["valid"] is True
	assert quality["changed"] is True
	assert same_phone("03001234567", "+92 300 1234567")
	assert not same_phone("03001234567", "03111234567")


def test_invalid_phone_keeps_original_and_reports_reason():
	raw = "0300-CALL-ME"
	quality = phone_quality(raw)
	assert quality["valid"] is False
	assert quality["normalized"] == ""
	assert quality["original"] == raw
	assert quality["reason"]


def test_address_warnings_require_real_city_and_address():
	warnings = address_warnings(
		{
			"address1": "Address",
			"city": "Unknown",
			"country_code": "PK",
			"zip": "12",
			"phone": "not-a-number",
		},
		"Shipping address",
	)
	text = "\n".join(warnings)
	assert "placeholder" in text
	assert "city is missing" in text
	assert "postal code" in text
	assert "phone" in text


def test_city_province_mismatch_is_warned_not_corrected():
	address = {
		"address1": "House 1, Street 2",
		"city": "Karachi",
		"province": "Punjab",
		"country_code": "PK",
		"zip": "75500",
	}
	warnings = address_warnings(address)
	assert any("Karachi" in w and "Sindh" in w for w in warnings)
	assert address["province"] == "Punjab"  # helpers never mutate source data


def test_a_complete_order_has_no_quality_warnings():
	order = {
		"customer": {"first_name": "Ali", "last_name": "Khan", "phone": "03001234567"},
		"shipping_address": {
			"id": "addr-1",
			"address1": "House 1, Street 2",
			"city": "Karachi",
			"province": "Sindh",
			"country_code": "PK",
			"zip": "75500",
			"phone": "+92 300 1234567",
		},
	}
	assert order_warnings(order) == []


def test_order_warnings_flag_missing_address_and_phone():
	warnings = order_warnings({"customer": {"first_name": "Ali"}})
	text = "\n".join(warnings)
	assert "Shipping address is missing" in text
	assert "phone number is missing" in text


def test_order_warnings_flag_conflicting_phones_without_merging():
	order = {
		"customer": {"first_name": "Ali", "phone": "03001234567"},
		"shipping_address": {
			"address1": "House 1",
			"city": "Lahore",
			"province": "Punjab",
			"country_code": "PK",
			"zip": "54000",
			"phone": "03111234567",
		},
	}
	warnings = order_warnings(order)
	assert any("differ" in w and "merge" in w for w in warnings)


def test_existing_or_legacy_phone_formats_are_compared_by_normalized_value():
	order = {
		"customer": {"first_name": "Ali", "phone": "+923001234567"},
		"shipping_address": {
			"address1": "House 1",
			"city": "Karachi",
			"province": "Sindh",
			"country_code": "PK",
			"zip": "75500",
			"phone": "0300-1234567",
		},
	}
	assert not any("differ" in w for w in order_warnings(order))


def test_idless_shipping_address_matches_by_pure_content_and_customer_scope():
	stored = {
		"name": "ADDR-1",
		"address_line1": "House 1, Street 2",
		"city": "Karachi",
		"pincode": "75500",
		"phone": "+923001234567",
	}
	payload = {
		"address1": "house 1, street 2",
		"city": "karachi",
		"zip": "75500",
		"phone": "0300-1234567",
	}
	assert address_matches_payload(stored, payload)
	# No id is required in the payload; matching is content-based.
	assert "id" not in payload
	assert not address_matches_payload(stored, {**payload, "city": "Lahore"})
	assert not address_matches_payload(stored, {**payload, "address1": "House 9"})
	assert not address_matches_payload(stored, {**payload, "zip": "54000"})


def test_address_match_tolerates_missing_optional_zip_or_phone():
	stored = {
		"address_line1": "House 1",
		"city": "Karachi",
		"pincode": "75500",
		"phone": "+923001234567",
	}
	payload = {"address1": "House 1", "city": "Karachi"}
	assert address_matches_payload(stored, payload)


def test_address_match_rejects_different_valid_phone_format():
	stored = {
		"address_line1": "House 1",
		"city": "Karachi",
		"pincode": "75500",
		"phone": "03001234567",
	}
	assert not address_matches_payload(
		stored, {"address1": "House 1", "city": "Karachi", "zip": "75500", "phone": "03111234567"}
	)


def test_duplicate_contact_warnings_never_merge_people():
	warnings = duplicate_contact_warnings(
		[
			{"name": "Customer A", "phone": "03001234567"},
			{"name": "Customer B", "phone": "+923001234567"},
		]
	)
	assert len(warnings) == 1
	assert "duplicate" in warnings[0].lower()
	assert "do not merge" in warnings[0].lower()
