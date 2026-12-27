"""Checkpoint windows and page boundaries for resumable Shopify imports."""

import os
import sys
from datetime import datetime

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shopify_integration import paging


START = datetime(2026, 12, 1, 10, 0)
END = datetime(2026, 12, 1, 11, 0)


def test_checkpoint_round_trip_and_clear_values():
	fields = paging.POLL_FIELDS
	store = {"poll_checkpoint_from": START, "poll_checkpoint_to": END, "poll_checkpoint_cursor": "C2"}
	checkpoint = paging.read_checkpoint(store, fields)
	assert checkpoint == paging.Checkpoint(START, END, "C2")

	values = paging.checkpoint_values(paging.Checkpoint(START, END, "C3"), fields)
	store.update(values)
	assert paging.read_checkpoint(store, fields).cursor == "C3"

	store.update(paging.clear_values(fields))
	assert paging.read_checkpoint(store, fields) is None


def test_missing_or_inverted_window_is_not_resumed():
	assert paging.read_checkpoint({}, paging.OLD_ORDER_FIELDS) is None
	with pytest.raises(ValueError, match="end is before start"):
		paging.read_checkpoint(
			{
				"old_orders_checkpoint_from": END,
				"old_orders_checkpoint_to": START,
				"old_orders_checkpoint_cursor": "",
			},
			paging.OLD_ORDER_FIELDS,
		)


def test_same_range_compares_stored_and_requested_datetimes():
	checkpoint = paging.Checkpoint(START, END, "C2")
	assert paging.same_range(checkpoint, START, END)
	assert paging.same_range(checkpoint, START.isoformat(), END.isoformat())
	assert not paging.same_range(checkpoint, START, END.replace(second=1))


def test_pages_pass_saved_cursor_and_yield_complete_pages():
	class Client:
		def __init__(self):
			self.calls = []

		def iter_pages(self, path, key, params=None, page_limit=250, cursor=None):
			self.calls.append((path, key, params, cursor))
			yield [{"id": 1}], "C2"
			yield [{"id": 2}], ""

	client = Client()
	params = {"status": "any", "updated_at_min": "2026-12-01T00:00:00Z"}
	assert list(paging.pages(client, "orders.json", "orders", params=params, cursor="C1")) == [
		([{"id": 1}], "C2"),
		([{"id": 2}], ""),
	]
	assert client.calls == [("orders.json", "orders", params, "C1")]


def test_simple_client_is_supported_only_for_a_fresh_run():
	class Client:
		def paginate(self, path, key, params=None, page_limit=250):
			yield {"id": 1}
			yield {"id": 2}

	params = {"status": "any"}
	assert list(paging.pages(Client(), "orders.json", "orders", params=params)) == [
		([{"id": 1}, {"id": 2}], "")
	]
	with pytest.raises(RuntimeError, match="cannot resume"):
		list(paging.pages(Client(), "orders.json", "orders", params=params, cursor="C1"))


def test_order_page_limit_leaves_budget_for_per_order_reads():
	class Budget:
		def __init__(self, limit, spent=0):
			self.limit = limit
			self.spent = spent

	assert paging.order_page_limit(None) == 10
	assert paging.order_page_limit(800) == 10
	assert paging.order_page_limit(10) == 4
	assert paging.order_page_limit(Budget(800)) == 10
	assert paging.order_page_limit(Budget(10)) == 4
	assert paging.order_page_limit(Budget(10, spent=8)) == 1
	assert paging.order_page_limit(Budget(2)) == 1
	assert paging.order_page_limit(Budget(1)) == 1


def test_repeated_page_cursor_is_rejected():
	class Client:
		def iter_pages(self, *args, **kwargs):
			yield [{"id": 1}], "C1"
			yield [{"id": 2}], "C1"

	with pytest.raises(ValueError, match="repeated page cursor"):
		list(paging.pages(Client(), "orders.json", "orders", cursor="C1"))


def test_saved_cursor_cannot_supply_a_url_or_header():
	class Client:
		def iter_pages(self, *args, **kwargs):
			yield [], ""

	for bad in ("https://evil.example/orders.json", "C1\r\nX-Test: 1"):
		with pytest.raises(ValueError, match="invalid saved Shopify page cursor"):
			list(paging.pages(Client(), "orders.json", "orders", cursor=bad))


def test_store_value_supports_mapping_and_attribute_objects():
	class Store:
		poll_checkpoint_cursor = "C4"

	assert paging.store_value({"poll_checkpoint_cursor": "C3"}, "poll_checkpoint_cursor") == "C3"
	assert paging.store_value(Store(), "poll_checkpoint_cursor") == "C4"
