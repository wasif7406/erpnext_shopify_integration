"""Bounded, resumable polling/backfill checkpoints."""

import datetime

import pytest

from .order_flow_support import isolated_order_environment


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
	global order_module, ShopifyBudgetExhausted
	with isolated_order_environment() as env:
		order_module = env.order
		ShopifyBudgetExhausted = order_module.ShopifyBudgetExhausted
		monkeypatch.setattr(env.utils, 'has_any_field', lambda *args: True)
		yield


class Run:
	def __init__(self):
		self.counters = {}
		self.budget = None
		self.budget_exhausted = 0
		self.notes = []
		self.failures = []

	def bump(self, key, amount=1):
		self.counters[key] = self.counters.get(key, 0) + amount

	def fail(self, *args, **kwargs):
		self.failures.append(args)

	def note(self, text):
		self.notes.append(text)


class Store:
	last_order_sync_on = datetime.datetime(2026, 12, 1, 9, 0)
	order_sync_lookback_days = 3
	pull_orders_since = None
	sync_old_orders = 1
	poll_checkpoint_from = None
	poll_checkpoint_to = None
	poll_checkpoint_cursor = None
	old_orders_checkpoint_from = None
	old_orders_checkpoint_to = None
	old_orders_checkpoint_cursor = None


class Cfg:
	name = "SHOP-TEST"
	store = Store()
	pull_orders_since = None
	order_sync_lookback_days = 3
	dry_run = False


def _persist(store):
	def write(doctype, name, values, commit=False):
		for key, value in values.items():
			setattr(store, key, value)
	return write


def _patch_order(monkeypatch, store, pages, created=None):
	imports = []

	class Client:
		def __init__(self, *args, **kwargs):
			self.calls = []

		def iter_pages(self, path, key, params=None, page_limit=250, cursor=None):
			self.calls.append((params, cursor))
			for index, (items, next_cursor) in enumerate(pages):
				if index == len(pages) - 1 and next_cursor == "BUDGET":
					raise ShopifyBudgetExhausted("budget")
				yield items, next_cursor

	client = Client()
	monkeypatch.setattr(order_module, "ShopifyClient", lambda *a, **k: client)
	monkeypatch.setattr(order_module, "set_values", _persist(store))
	monkeypatch.setattr(order_module, "import_order", lambda *a, **k: (imports.append(k["trigger"]), (None, "exists"))[1])
	monkeypatch.setattr(order_module.retry, "remember", lambda *a, **k: None)
	monkeypatch.setattr(order_module, "log_error", lambda *a, **k: None)
	return client, imports


def test_poll_resumes_from_last_completed_page_and_keeps_high_water(monkeypatch):
	store = Store()
	cfg = Cfg()
	cfg.store = store
	monkeypatch.setattr(order_module, "now_datetime", lambda: datetime.datetime(2026, 12, 1, 12, 0))
	client, imports = _patch_order(
		monkeypatch,
		store,
		[([{"id": 1}], "C2"), ([{"id": 2}], "BUDGET")],
	)

	first = order_module.poll_orders(cfg, Run())

	assert first == 1
	assert store.poll_checkpoint_cursor == "C2"
	assert store.last_order_sync_on == datetime.datetime(2026, 12, 1, 9, 0)
	assert store.poll_checkpoint_from is not None and store.poll_checkpoint_to is not None

	client2, imports2 = _patch_order(monkeypatch, store, [([{"id": 2}], "")])
	second = order_module.poll_orders(cfg, Run())

	assert second == 1
	assert client2.calls[0][1] == "C2"
	assert store.last_order_sync_on == datetime.datetime(2026, 12, 1, 12, 0)
	assert store.poll_checkpoint_cursor is None
	assert store.poll_checkpoint_from is None and store.poll_checkpoint_to is None


def test_backfill_resumes_and_clears_only_on_completion(monkeypatch):
	store = Store()
	cfg = Cfg()
	cfg.store = store
	start = datetime.datetime(2026, 11, 1, 0, 0)
	end = datetime.datetime(2026, 11, 2, 0, 0)
	client, _ = _patch_order(
		monkeypatch,
		store,
		[([{"id": 1}], "C2"), ([{"id": 2}], "BUDGET")],
	)

	first = order_module.sync_old_orders(cfg, start, end, Run())

	assert first["orders"] == 1 and first["completed"] is False
	assert store.sync_old_orders == 1
	assert store.old_orders_checkpoint_cursor == "C2"

	client2, _ = _patch_order(monkeypatch, store, [([{"id": 2}], "")])
	second = order_module.sync_old_orders(cfg, start, end, Run())

	assert second["orders"] == 1 and second["completed"] is True
	assert client2.calls[0][1] == "C2"
	assert store.sync_old_orders == 0
	assert store.old_orders_checkpoint_cursor is None


def test_dry_run_poll_leaves_live_checkpoint_and_high_water_untouched(monkeypatch):
	store = Store()
	store.poll_checkpoint_from = datetime.datetime(2026, 11, 1, 9, 0)
	store.poll_checkpoint_to = datetime.datetime(2026, 11, 1, 12, 0)
	store.poll_checkpoint_cursor = "LIVE-CURSOR"
	cfg = Cfg()
	cfg.store = store
	cfg.dry_run = True
	client, _ = _patch_order(monkeypatch, store, [([{"id": 1}], "")])
	writes = []
	monkeypatch.setattr(order_module, "set_values", lambda *a, **k: writes.append(k))

	order_module.poll_orders(cfg, Run())

	assert writes == []
	assert store.last_order_sync_on == datetime.datetime(2026, 12, 1, 9, 0)
	assert store.poll_checkpoint_cursor == "LIVE-CURSOR"
	assert client.calls[0][1] is None


def test_dry_run_backfill_leaves_flag_and_checkpoint_untouched(monkeypatch):
	store = Store()
	start = datetime.datetime(2026, 11, 1, 0, 0)
	end = datetime.datetime(2026, 11, 2, 0, 0)
	store.old_orders_checkpoint_from = start
	store.old_orders_checkpoint_to = end
	store.old_orders_checkpoint_cursor = "LIVE-CURSOR"
	cfg = Cfg()
	cfg.store = store
	cfg.dry_run = True
	client, _ = _patch_order(monkeypatch, store, [([{"id": 1}], "")])
	writes = []
	monkeypatch.setattr(order_module, "set_values", lambda *a, **k: writes.append(k))

	result = order_module.sync_old_orders(cfg, start, end, Run())

	assert result["completed"] is True
	assert writes == []
	assert store.sync_old_orders == 1
	assert store.old_orders_checkpoint_cursor == "LIVE-CURSOR"
	assert client.calls[0][1] is None


def test_backfill_range_change_resets_checkpoint_before_first_request(monkeypatch):
	store = Store()
	cfg = Cfg()
	cfg.store = store
	old_start = datetime.datetime(2026, 11, 1, 0, 0)
	old_end = datetime.datetime(2026, 11, 2, 0, 0)
	store.old_orders_checkpoint_from = old_start
	store.old_orders_checkpoint_to = old_end
	store.old_orders_checkpoint_cursor = "OLD-CURSOR"
	new_start = datetime.datetime(2026, 11, 3, 0, 0)
	new_end = datetime.datetime(2026, 11, 4, 0, 0)
	client, _ = _patch_order(monkeypatch, store, [([{"id": 9}], "")])

	result = order_module.sync_old_orders(cfg, new_start, new_end, Run())

	assert result["completed"] is True
	assert client.calls[0][1] is None
	assert client.calls[0][0]["created_at_min"] == order_module._shopify_time(new_start)
	assert client.calls[0][0]["created_at_max"] == order_module._shopify_time(new_end)
	assert store.old_orders_checkpoint_cursor is None
