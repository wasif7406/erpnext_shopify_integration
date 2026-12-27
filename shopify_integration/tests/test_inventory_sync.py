"""Focused tests for per-location Shopify inventory checkpoints and guards."""

from __future__ import annotations

import datetime as dt
import importlib
import sys
import types
from decimal import Decimal

import pytest


class _FakeDB:
	def __init__(self):
		self.commits = 0

	def commit(self):
		self.commits += 1


@pytest.fixture
def inv(monkeypatch):
	"""Load inventory.py with a tiny frappe surface so these tests run without a bench."""
	clock = {"now": dt.datetime(2026, 12, 28, 12, 0, 0)}

	fake_frappe = types.ModuleType("frappe")
	fake_utils = types.ModuleType("frappe.utils")
	fake_db = _FakeDB()

	def add_to_date(value, years=0, months=0, days=0, hours=0, minutes=0, seconds=0, **_kwargs):
		return value + dt.timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)

	fake_utils.cint = lambda value: int(Decimal(str(value or 0)))
	fake_utils.get_datetime = lambda value: (
		dt.datetime.fromisoformat(str(value)) if not isinstance(value, dt.datetime) else value
	)
	fake_utils.now_datetime = lambda: clock["now"]
	fake_utils.add_to_date = add_to_date
	fake_frappe.utils = fake_utils
	fake_frappe.db = fake_db
	fake_frappe.get_traceback = lambda: "fake traceback"

	monkeypatch.setitem(sys.modules, "frappe", fake_frappe)
	monkeypatch.setitem(sys.modules, "frappe.utils", fake_utils)

	# Keep the real constants/exceptions and isolate only the Frappe-aware modules
	# that inventory.py imports at module import time.
	client_mod = types.ModuleType("shopify_integration.client")

	class RequestBudget:
		def __init__(self, limit=800):
			self.limit = limit

	class ShopifyClient:
		def __init__(self, *args, **kwargs):
			raise AssertionError("tests replace ShopifyClient")

	client_mod.RequestBudget = RequestBudget
	client_mod.ShopifyClient = ShopifyClient
	monkeypatch.setitem(sys.modules, "shopify_integration.client", client_mod)

	config_mod = types.ModuleType("shopify_integration.config")

	class StoreConfig:
		def __init__(self, store):
			raise AssertionError("tests pass a StoreConfig-like object")

	config_mod.StoreConfig = StoreConfig
	monkeypatch.setitem(sys.modules, "shopify_integration.config", config_mod)

	utils_mod = types.ModuleType("shopify_integration.utils")
	utils_mod.Run = object
	utils_mod.log_error = lambda *args, **kwargs: None
	utils_mod.now = lambda: clock["now"]
	utils_mod.set_values = lambda *args, **kwargs: None
	monkeypatch.setitem(sys.modules, "shopify_integration.utils", utils_mod)

	original = sys.modules.pop("shopify_integration.inventory", None)
	module = importlib.import_module("shopify_integration.inventory")
	module._test_clock = clock
	module._test_db = fake_db
	try:
		yield module
	finally:
		sys.modules.pop("shopify_integration.inventory", None)
		if original is not None:
			sys.modules["shopify_integration.inventory"] = original


class _StoreCfg:
	def __init__(self, mappings):
		self.name = "Store1"
		self.enabled = True
		self.push_enabled = True
		self.push_inventory = True
		self.dry_run = False
		self.request_budget = 100
		self.store = types.SimpleNamespace(
			warehouse_mapping=mappings,
			inventory_sync_frequency=60,
			last_inventory_push_on=None,
		)
		self.companies = [types.SimpleNamespace(company="Co", enabled=True)]


class _Run:
	def __init__(self):
		self.budget = None
		self.failures = []
		self.notes = []
		self.counters = {}

	def fail(self, step, error, reference_doctype=None, reference_name=None):
		self.failures.append((step, str(error), reference_doctype, reference_name))

	def note(self, message):
		self.notes.append(message)

	def bump(self, key, value=1):
		self.counters[key] = self.counters.get(key, 0) + value


def _item(**overrides):
	row = {
		"map_name": "MAP1",
		"item_code": "ITEM1",
		"variant_id": "V1",
		"inventory_item_id": "INV1",
		"actual_qty": 10,
		"reserved_qty": 0,
		"bin_count": 1,
		"item_exists": 1,
		"item_is_stock": 1,
		"item_has_variants": 0,
		"last_bin_on": dt.datetime(2026, 12, 28, 11, 0, 0),
	}
	row.update(overrides)
	return row


def _mapping(location="1", warehouse="WH1", safety=0, **extra):
	row = {
		"company": "Co",
		"shopify_location_id": location,
		"warehouse": warehouse,
		"safety_stock": safety,
	}
	row.update(extra)
	return row


def _setup(monkeypatch, inv, cfg, rows_by_warehouse, client_factory):
	monkeypatch.setattr(inv, "_leaf_warehouses", lambda warehouse: [warehouse])
	monkeypatch.setattr(
		inv,
		"_mapped_items",
		lambda store, warehouses, limit=inv.MAX_ITEMS_PER_LOCATION: [
			dict(row) for warehouse in warehouses for row in rows_by_warehouse.get(warehouse, [])
		],
	)
	monkeypatch.setattr(inv, "ShopifyClient", client_factory)
	monkeypatch.setattr(inv, "log_error", lambda *args, **kwargs: None)
	monkeypatch.setattr(inv, "set_values", lambda *args, **kwargs: None)
	monkeypatch.setattr(inv, "now", lambda: inv._test_clock["now"])
	monkeypatch.setattr(inv, "_due", lambda config: True)
	return inv


def test_available_quantity_clamps_negative_and_applies_safety_stock(inv):
	assert inv._available_quantity({"actual_qty": 10, "reserved_qty": 3}, 2) == (5, False)
	assert inv._available_quantity({"actual_qty": 2, "reserved_qty": 5}, 0) == (0, True)
	# 5.9 cannot be rounded up to 6: publishing 6 would oversell.
	assert inv._available_quantity({"actual_qty": 5.9, "reserved_qty": 0}, 0) == (5, False)
	assert inv._mapping_safety_stock({}) == 0.0
	with pytest.raises(inv.InventoryConfigError):
		inv._mapping_safety_stock({"safety_stock": -1})
	with pytest.raises(inv.InventoryConfigError):
		inv._mapping_safety_stock({"safety_stock": "not-a-number"})


def test_missing_bin_without_authoritative_stock_proof_is_unmapped(inv):
	row = _item(actual_qty=None, reserved_qty=None, bin_count=0)
	row.pop("item_is_stock")
	with pytest.raises(inv.InventoryUnmapped, match="no authoritative stock-item proof"):
		inv._availability_for_row(row)


def test_overlap_duplicate_location_and_negative_safety_block_mappings(inv, monkeypatch):
	monkeypatch.setattr(inv, "_leaf_warehouses", lambda warehouse: [warehouse])

	overlap = _StoreCfg(
		[
			_mapping(location="1", warehouse="WH1"),
			_mapping(location="2", warehouse="WH1"),
		]
	)
	active, issues = inv._mapping_plan(overlap)
	assert not issues
	assert {m["location_id"] for m in active} == {"1", "2"}
	assert all("warehouse overlap" in m["blocked_reason"] for m in active)

	duplicate_location = _StoreCfg(
		[
			_mapping(location="1", warehouse="WH1"),
			_mapping(location="1", warehouse="WH2"),
		]
	)
	active, issues = inv._mapping_plan(duplicate_location)
	assert not issues
	assert all("multiple warehouses" in m["blocked_reason"] for m in active)

	negative = _StoreCfg([_mapping(location="1", warehouse="WH1", safety=-5)])
	active, issues = inv._mapping_plan(negative)
	assert not issues
	assert "cannot be negative" in active[0]["blocked_reason"]

	missing = _StoreCfg([_mapping(location="", warehouse="WH1")])
	active, issues = inv._mapping_plan(missing)
	assert not active
	assert len(issues) == 1
	assert "location" in issues[0]["reason"]


def test_per_location_success_failure_and_retry(inv, monkeypatch):
	cfg = _StoreCfg(
		[
			_mapping(location="1", warehouse="WH1"),
			_mapping(location="2", warehouse="WH2"),
		]
	)
	_rows = {"WH1": [_item()], "WH2": [_item()]}
	checkpoints = {}

	def load(store):
		return checkpoints

	def save(cfg, key, existing, row, mapping, values):
		checkpoints[key] = {**(existing or {}), **values}
		return key

	class Client:
		def __init__(self, cfg, budget=None):
			self.posts = []

		def post(self, path, payload):
			self.posts.append(payload)
			if payload["location_id"] == "2" and not allow_location_2["allow"]:
				raise inv.ShopifyClientError("location 2 boom")
			return {}

	allow_location_2 = {"allow": False}
	clients = []

	def factory(cfg, budget=None):
		client = Client(cfg, budget)
		clients.append(client)
		return client

	_setup(monkeypatch, inv, cfg, _rows, factory)
	monkeypatch.setattr(inv, "_load_checkpoints", load)
	monkeypatch.setattr(inv, "_save_checkpoint", save)

	run = _Run()
	assert inv.push_inventory(cfg, run) == 1
	key1 = inv._checkpoint_key("Store1", "MAP1", "1")
	key2 = inv._checkpoint_key("Store1", "MAP1", "2")
	assert checkpoints[key1]["status"] == "Success"
	assert checkpoints[key1]["last_pushed_quantity"] == 10
	assert checkpoints[key2]["status"] == "Failed"
	assert checkpoints[key2]["failure_count"] == 1
	assert checkpoints[key2]["last_pushed_quantity"] == 0
	assert checkpoints[key2]["next_retry_on"] == inv._test_clock["now"] + dt.timedelta(minutes=5)
	assert len(clients[0].posts) == 2
	assert len(run.failures) == 1

	# Immediate rerun: location 1 is unchanged, location 2 is in backoff and unchanged.
	assert inv.push_inventory(cfg, run) == 0
	assert len(clients[0].posts) == 2

	# Backoff elapsed: only location 2 is retried.
	inv._test_clock["now"] += dt.timedelta(minutes=6)
	allow_location_2["allow"] = True
	assert inv.push_inventory(cfg, run) == 1
	assert len(clients[-1].posts) == 1
	assert clients[-1].posts[0]["location_id"] == "2"
	assert checkpoints[key2]["status"] == "Success"
	assert checkpoints[key2]["failure_count"] == 0
	assert checkpoints[key2]["next_retry_on"] is None
	assert checkpoints[key2]["last_pushed_quantity"] == 10


def test_manual_force_pushes_unchanged_but_never_bypasses_overlap(inv, monkeypatch):
	cfg = _StoreCfg([_mapping(location="1", warehouse="WH1")])
	rows = {"WH1": [_item()]}
	checkpoints = {}
	post_calls = []

	def load(store):
		return checkpoints

	def save(cfg, key, existing, row, mapping, values):
		checkpoints[key] = {**(existing or {}), **values}
		return key

	class Client:
		def __init__(self, cfg, budget=None):
			pass

		def post(self, path, payload):
			post_calls.append(payload)
			return {}

	_setup(monkeypatch, inv, cfg, rows, lambda cfg, budget=None: Client(cfg, budget))
	monkeypatch.setattr(inv, "_load_checkpoints", load)
	monkeypatch.setattr(inv, "_save_checkpoint", save)

	run = _Run()
	assert inv.push_inventory(cfg, run) == 1
	assert inv.push_inventory(cfg, run) == 0
	assert len(post_calls) == 1
	assert inv.push_inventory(cfg, run, force=True) == 1
	assert len(post_calls) == 2

	# Adding a second location for the same ERPNext warehouse makes both unsafe.
	cfg.store.warehouse_mapping.append(_mapping(location="2", warehouse="WH1"))
	before = len(post_calls)
	assert inv.push_inventory(cfg, run, force=True) == 0
	assert len(post_calls) == before
	key1 = inv._checkpoint_key("Store1", "MAP1", "1")
	assert checkpoints[key1]["status"] == "Blocked"
	assert "warehouse overlap" in checkpoints[key1]["last_error"]


def test_unmapped_variant_is_recorded_not_posted(inv, monkeypatch):
	cfg = _StoreCfg([_mapping(location="1", warehouse="WH1")])
	rows = {"WH1": [_item(variant_id="", inventory_item_id="")]}
	checkpoints = {}
	post_calls = []

	def save(cfg, key, existing, row, mapping, values):
		checkpoints[key] = {**(existing or {}), **values}
		return key

	class Client:
		def __init__(self, cfg, budget=None):
			pass

		def post(self, path, payload):
			post_calls.append(payload)
			return {}

	_setup(monkeypatch, inv, cfg, rows, lambda cfg, budget=None: Client(cfg, budget))
	monkeypatch.setattr(inv, "_load_checkpoints", lambda store: checkpoints)
	monkeypatch.setattr(inv, "_save_checkpoint", save)

	run = _Run()
	assert inv.push_inventory(cfg, run, force=True) == 0
	assert post_calls == []
	key = inv._checkpoint_key("Store1", "MAP1", "1")
	cp = checkpoints[key]
	assert cp["status"] == "Unmapped"
	assert cp["failure_count"] == 1
	assert cp["next_retry_on"] == inv._test_clock["now"] + dt.timedelta(minutes=1440)
	assert "no Shopify variant mapping" in cp["last_error"]
	assert len(run.failures) == 1


def test_budget_exhaustion_propagates_after_committing_completed_progress(inv, monkeypatch):
	cfg = _StoreCfg(
		[
			_mapping(location="1", warehouse="WH1"),
			_mapping(location="2", warehouse="WH2"),
		]
	)
	rows = {"WH1": [_item()], "WH2": [_item()]}
	checkpoints = {}

	def load(store):
		return checkpoints

	def save(cfg, key, existing, row, mapping, values):
		checkpoints[key] = {**(existing or {}), **values}
		return key

	class Client:
		def __init__(self, cfg, budget=None):
			self.calls = 0

		def post(self, path, payload):
			self.calls += 1
			if self.calls == 2:
				raise inv.ShopifyBudgetExhausted("budget exhausted")
			return {}

	_setup(monkeypatch, inv, cfg, rows, lambda cfg, budget=None: Client(cfg, budget))
	monkeypatch.setattr(inv, "_load_checkpoints", load)
	monkeypatch.setattr(inv, "_save_checkpoint", save)
	inv._test_db.commits = 0

	with pytest.raises(inv.ShopifyBudgetExhausted):
		inv.push_inventory(cfg, _Run())

	key1 = inv._checkpoint_key("Store1", "MAP1", "1")
	key2 = inv._checkpoint_key("Store1", "MAP1", "2")
	assert checkpoints[key1]["status"] == "Success"
	assert key2 not in checkpoints
	assert inv._test_db.commits >= 1


def test_compare_inventory_reports_mismatch_without_writes(inv, monkeypatch):
	cfg = _StoreCfg([_mapping(location="1", warehouse="WH1")])
	rows = {"WH1": [_item(actual_qty=5, reserved_qty=1)]}

	class Client:
		def __init__(self, cfg, budget=None):
			self.gets = []

		def get(self, path, params=None):
			self.gets.append((path, params))
			return {
				"inventory_levels": [
					{"inventory_item_id": "INV1", "location_id": "1", "available": 3}
				]
			}

	client = Client(cfg)
	_setup(monkeypatch, inv, cfg, rows, lambda cfg, budget=None: client)
	monkeypatch.setattr(
		inv,
		"_save_checkpoint",
		lambda *args, **kwargs: pytest.fail("compare must not write checkpoints"),
	)
	result = inv.compare_inventory(cfg, client=client)
	assert result["checked"] == 1
	assert result["mismatches"] == 1
	assert result["matched"] == 0
	assert result["rows"][0]["status"] == "mismatch"
	assert result["rows"][0]["erp_available"] == 4
	assert result["rows"][0]["shopify_available"] == 3
	assert result["rows"][0]["difference"] == 1
	assert client.gets[0][0] == "inventory_levels.json"
	assert client.gets[0][1] == {"location_ids": "1", "inventory_item_ids": "INV1"}


def test_compare_inventory_reports_missing_and_unmapped_pairs(inv, monkeypatch):
	cfg = _StoreCfg([_mapping(location="1", warehouse="WH1")])
	rows = {
		"WH1": [
			_item(item_code="ITEM-MISSING", map_name="MAP-MISSING", inventory_item_id="INV-MISSING"),
			_item(item_code="ITEM-UNMAPPED", map_name="MAP-UNMAPPED", variant_id="", inventory_item_id=""),
		]
	}

	class Client:
		def __init__(self, cfg, budget=None):
			self.gets = []

		def get(self, path, params=None):
			self.gets.append((path, params))
			return {"inventory_levels": []}

	client = Client(cfg)
	_setup(monkeypatch, inv, cfg, rows, lambda cfg, budget=None: client)
	result = inv.compare_inventory(cfg, client=client)
	assert result["checked"] == 2
	assert result["unmapped"] == 1
	assert result["missing"] == 1
	assert result["mismatches"] == 1
	assert {r["status"] for r in result["rows"]} == {"missing", "unmapped"}
	assert client.gets[0][1]["inventory_item_ids"] == "INV-MISSING"


def test_missing_bins_publish_zero_only_for_authoritative_stock_item(inv, monkeypatch):
	cfg = _StoreCfg([_mapping(location="1", warehouse="WH1")])
	rows = {
		"WH1": [
			_item(
				actual_qty=None,
				reserved_qty=None,
				bin_count=0,
				item_exists=1,
				item_is_stock=1,
				item_has_variants=0,
			)
		]
	}
	checkpoints = {}
	post_calls = []

	def save(cfg, key, existing, row, mapping, values):
		checkpoints[key] = {**(existing or {}), **values}
		return key

	class Client:
		def __init__(self, cfg, budget=None):
			pass

		def post(self, path, payload):
			post_calls.append(payload)
			return {}

	_setup(monkeypatch, inv, cfg, rows, lambda cfg, budget=None: Client(cfg, budget))
	monkeypatch.setattr(inv, "_load_checkpoints", lambda store: checkpoints)
	monkeypatch.setattr(inv, "_save_checkpoint", save)

	assert inv.push_inventory(cfg, _Run(), force=True) == 1
	assert post_calls == [
		{"location_id": "1", "inventory_item_id": "INV1", "available": 0}
	]
	cp = checkpoints[inv._checkpoint_key("Store1", "MAP1", "1")]
	assert cp["status"] == "Success"
	assert cp["last_erp_quantity"] == 0
	assert cp["last_pushed_quantity"] == 0
	assert "no Bin rows" in cp["last_note"]


@pytest.mark.parametrize(
	"metadata,needle",
	[
		({"item_is_stock": 0}, "not a stock item"),
		({"item_has_variants": 1}, "template"),
		({"item_exists": 0}, "does not exist"),
		({"item_is_stock": None}, "not a stock item"),
	],
)
def test_missing_bins_unknown_never_publishes_zero(inv, monkeypatch, metadata, needle):
	cfg = _StoreCfg([_mapping(location="1", warehouse="WH1")])
	rows = {
		"WH1": [
			_item(
				actual_qty=None,
				reserved_qty=None,
				bin_count=0,
				**metadata,
			)
		]
	}
	checkpoints = {}
	post_calls = []

	def save(cfg, key, existing, row, mapping, values):
		checkpoints[key] = {**(existing or {}), **values}
		return key

	class Client:
		def __init__(self, cfg, budget=None):
			pass

		def post(self, path, payload):
			post_calls.append(payload)
			return {}

	_setup(monkeypatch, inv, cfg, rows, lambda cfg, budget=None: Client(cfg, budget))
	monkeypatch.setattr(inv, "_load_checkpoints", lambda store: checkpoints)
	monkeypatch.setattr(inv, "_save_checkpoint", save)

	run = _Run()
	assert inv.push_inventory(cfg, run, force=True) == 0
	assert post_calls == []
	cp = checkpoints[inv._checkpoint_key("Store1", "MAP1", "1")]
	assert cp["status"] == "Unmapped"
	assert cp["last_pushed_quantity"] == 0
	assert needle in cp["last_error"]
	assert len(run.failures) == 1


def test_checkpoint_due_retry_and_signature_rules(inv):
	now = dt.datetime(2026, 12, 28, 12, 0, 0)
	base = {
		"status": "Failed",
		"config_signature": "sig",
		"last_erp_quantity": 10,
		"last_pushed_quantity": 5,
		"next_retry_on": now + dt.timedelta(minutes=5),
	}
	assert inv._checkpoint_due(base, 10, "sig", now) is False
	assert inv._checkpoint_due(base, 11, "sig", now) is True
	assert inv._checkpoint_due(base, 10, "sig", now + dt.timedelta(minutes=6)) is True
	assert inv._checkpoint_due(base, 10, "other", now) is True
	assert inv._checkpoint_due(base, 10, "sig", now, force=True) is True
	unmapped = {**base, "status": "Unmapped", "next_retry_on": now + dt.timedelta(days=1)}
	assert inv._checkpoint_due(unmapped, 99, "sig", now) is False
	blocked = {**base, "status": "Blocked", "next_retry_on": None}
	assert inv._checkpoint_due(blocked, 10, "sig", now) is False
	assert inv._checkpoint_due(blocked, 10, "sig", now, force=True) is True
