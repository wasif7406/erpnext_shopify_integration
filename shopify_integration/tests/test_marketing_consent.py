"""Marketing consent normalisation (Shopify -> the four ERPNext states).

The rules that matter:
  * `PENDING` is not consent — a double opt-in nobody confirmed must never be
    listed as subscribed.
  * A payload with no consent fields returns `None`, so a thin payload cannot
    erase a state an earlier, richer one stored.
"""

import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shopify_integration.constants import (
	CONSENT_NOT_SUBSCRIBED,
	CONSENT_PENDING,
	CONSENT_SUBSCRIBED,
	CONSENT_UNSUBSCRIBED,
)
from shopify_integration.payloads import consent_from_payload


def test_modern_object_subscribed():
	consent = consent_from_payload(
		{
			"email_marketing_consent": {
				"state": "SUBSCRIBED",
				"opt_in_level": "single_opt_in",
				"consent_updated_at": "2026-09-27T16:29:59+0500",
			}
		}
	)
	assert consent["state"] == CONSENT_SUBSCRIBED
	assert consent["opt_in_level"] == "single_opt_in"
	assert consent["consent_on"] == datetime.datetime(2026, 9, 27, 16, 29, 59)


def test_pending_is_kept_distinct():
	"""The whole reason not to store only `accepts_marketing`."""
	assert (
		consent_from_payload({"email_marketing_consent": {"state": "PENDING"}})["state"]
		== CONSENT_PENDING
	)


def test_unsubscribed_and_not_subscribed():
	assert (
		consent_from_payload({"email_marketing_consent": {"state": "UNSUBSCRIBED"}})["state"]
		== CONSENT_UNSUBSCRIBED
	)
	assert (
		consent_from_payload({"email_marketing_consent": {"state": "NOT_SUBSCRIBED"}})["state"]
		== CONSENT_NOT_SUBSCRIBED
	)


def test_state_is_case_insensitive():
	assert (
		consent_from_payload({"email_marketing_consent": {"state": " subscribed "}})["state"]
		== CONSENT_SUBSCRIBED
	)


def test_legacy_boolean_true():
	consent = consent_from_payload(
		{"accepts_marketing": True, "marketing_opt_in_level": "confirmed_opt_in"}
	)
	assert consent["state"] == CONSENT_SUBSCRIBED
	assert consent["opt_in_level"] == "confirmed_opt_in"


def test_legacy_boolean_false():
	assert (
		consent_from_payload({"accepts_marketing": False})["state"] == CONSENT_NOT_SUBSCRIBED
	)


def test_legacy_string_from_a_csv_export():
	assert consent_from_payload({"accepts_marketing": "true"})["state"] == CONSENT_SUBSCRIBED
	assert consent_from_payload({"accepts_marketing": "false"})["state"] == CONSENT_NOT_SUBSCRIBED
	assert consent_from_payload({"accepts_marketing": "no"})["state"] == CONSENT_NOT_SUBSCRIBED


def test_consent_timestamp_falls_back_to_the_legacy_field():
	consent = consent_from_payload(
		{"accepts_marketing": True, "accepts_marketing_updated_at": "2026-10-01T08:00:00+0500"}
	)
	assert consent["consent_on"] == datetime.datetime(2026, 10, 1, 8, 0, 0)


def test_no_consent_information_returns_none():
	"""An order payload without consent must not touch what is stored."""
	assert consent_from_payload({}) is None
	assert consent_from_payload(None) is None
	assert consent_from_payload({"email": "a@b.c"}) is None


def test_null_consent_is_not_a_no():
	"""`accepts_marketing: null` is "unknown", not "unsubscribed"."""
	assert consent_from_payload({"accepts_marketing": None}) is None


def test_unknown_state_falls_back_to_the_boolean():
	consent = consent_from_payload(
		{"email_marketing_consent": {"state": "SOMETHING_NEW"}, "accepts_marketing": True}
	)
	assert consent["state"] == CONSENT_SUBSCRIBED


def test_unknown_state_without_boolean_returns_none():
	assert consent_from_payload({"email_marketing_consent": {"state": "SOMETHING_NEW"}}) is None


def test_opt_in_level_is_trimmed_and_capped():
	consent = consent_from_payload({"email_marketing_consent": {"state": "SUBSCRIBED", "opt_in_level": " x "}})
	assert consent["opt_in_level"] == "x"
	assert consent_from_payload({"email_marketing_consent": {"state": "SUBSCRIBED", "opt_in_level": "a" * 300}})[
		"opt_in_level"
	] == "a" * 140
