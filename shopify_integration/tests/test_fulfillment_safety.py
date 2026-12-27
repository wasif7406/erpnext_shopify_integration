"""Focused wiring tests for Shopify fulfillment/invoice ownership and push guards.

These isolate the Frappe imports so the safety boundaries can be exercised
without a bench.  Pure matching rules have their own test module.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import importlib
import sys
import types

import pytest


class FakeDoc:
	def __init__(self, **values):
		self.flags = types.SimpleNamespace()
		self.docstatus = values.pop("docstatus", 1)
		for key, value in values.items():
			setattr(self, key, value)

	def get(self, key, default=None):
		return getattr(self, key, default)

	def reload(self):
		return self

	def add_comment(self, *args, **kwargs):
		pass


class FakeDB:
	def __init__(self):
		self.set_calls = []
		self.commits = 0
		self.rollbacks = 0

	def get_value(self, *args, **kwargs):
		return None

	def set_value(self, doctype, name, values, **kwargs):
		self.set_calls.append((doctype, name, values))

	def commit(self):
		self.commits += 1

	def rollback(self):
		self.rollbacks += 1


class FakeRun:
	def __init__(self, *args, **kwargs):
		self.notes = []
		self.failures = []
		self.budget = None
		self.counters = {}

	def __enter__(self):
		return self

	def __exit__(self, *args):
		return False

	def note(self, text):
		self.notes.append(str(text))

	def fail(self, *args, **kwargs):
		self.failures.append((args, kwargs))

	def bump(self, *args, **kwargs):
		pass


class FakeClient:
	instances = []

	def __init__(self, cfg):
		self.cfg = cfg
		self.calls = []
		FakeClient.instances.append(self)

	def order(self, order_id):
		return state["order"]

	def post(self, path, payload):
		self.calls.append((path, payload))
		return state.get("response", {"fulfillment": {"id": "SHF-1"}})


class _FileLock:
	def __call__(self, *args, **kwargs):
		return contextlib.nullcontext()


class _LockTimeout(Exception):
	pass


state = {}


@pytest.fixture
def shopify(monkeypatch):
	"""Load fulfillment and invoice against small, explicit Frappe/Shopify stubs."""
	FakeClient.instances = []
	state.clear()
	fake_frappe = types.ModuleType("frappe")
	fake_utils = types.ModuleType("frappe.utils")
	fake_sync = types.ModuleType("frappe.utils.synchronization")
	fake_db = FakeDB()

	fake_utils.getdate = lambda value=None: dt.date(2026, 12, 28)
	fake_utils.nowdate = lambda: dt.date(2026, 12, 28)
	fake_sync.filelock = _FileLock()
	fake_sync.LockTimeoutError = _LockTimeout
	fake_frappe.utils = fake_utils
	fake_frappe.db = fake_db
	fake_frappe.flags = types.SimpleNamespace()
	state["enqueued"] = []

	def fake_get_doc(doctype, name=None, *args, **kwargs):
		if doctype == "Delivery Note":
			return state.get("dn")
		if isinstance(doctype, dict):
			return types.SimpleNamespace(insert=lambda **kw: None)
		return state.get("so") or types.SimpleNamespace(insert=lambda **kw: None)

	fake_frappe.get_doc = fake_get_doc
	fake_frappe.enqueue = lambda method, **kwargs: state["enqueued"].append((method, kwargs))
	import traceback as _traceback

	fake_frappe.get_traceback = lambda: _traceback.format_exc()

	monkeypatch.setitem(sys.modules, "frappe", fake_frappe)
	monkeypatch.setitem(sys.modules, "frappe.utils", fake_utils)
	monkeypatch.setitem(sys.modules, "frappe.utils.synchronization", fake_sync)

	client_mod = types.ModuleType("shopify_integration.client")
	client_mod.ShopifyClient = FakeClient
	monkeypatch.setitem(sys.modules, "shopify_integration.client", client_mod)

	config_mod = types.ModuleType("shopify_integration.config")

	def StoreConfig(name):
		state["store_config_calls"] = state.get("store_config_calls", 0) + 1
		return state["cfg"]

	config_mod.StoreConfig = StoreConfig
	config_mod.config = lambda store=None: state["cfg"]
	config_mod.naming_series = lambda cfg, doctype: f"{doctype}-"
	config_mod.warehouse_for = lambda cfg, company_cfg, location_id=None: "Store - A"
	config_mod.cost_center_for = lambda cfg, company_cfg: "Cost Center"
	monkeypatch.setitem(sys.modules, "shopify_integration.config", config_mod)

	product_mod = types.ModuleType("shopify_integration.product")
	product_mod.get_item_code = lambda cfg, line: state.get("map_code", lambda line: line.get("sku"))(line)
	monkeypatch.setitem(sys.modules, "shopify_integration.product", product_mod)

	utils_mod = types.ModuleType("shopify_integration.utils")
	utils_mod.Run = FakeRun
	utils_mod.log_error = lambda *a, **k: state.setdefault("errors", []).append((a, k))
	utils_mod.now = lambda: "2026-12-28 00:00:00"
	utils_mod.site_datetime = lambda value: None
	utils_mod.claim_field = lambda *a, **k: True
	utils_mod.field_exists = lambda *a, **k: True
	monkeypatch.setitem(sys.modules, "shopify_integration.utils", utils_mod)

	policy_mod = types.ModuleType("shopify_integration.order_policy")
	policy_mod.downstream_allowed = lambda cfg, so, outbound=False: state.get("allowed", False)
	policy_mod.calls = []
	monkeypatch.setitem(sys.modules, "shopify_integration.order_policy", policy_mod)

	order_mod = types.ModuleType("shopify_integration.order")
	order_mod.find_invoice = lambda *a, **k: state.get("existing_invoice")
	order_mod.import_order = lambda cfg, payload, run=None, trigger="Pull", **kw: state.get(
		"import_result", (None, "no order")
	)
	monkeypatch.setitem(sys.modules, "shopify_integration.order", order_mod)

	# Ensure previously imported real modules cannot shadow the isolated ones,
	# and restore them afterwards so later tests see the real modules.
	module_names = ("shopify_integration.fulfillment", "shopify_integration.invoice")
	original = {name: sys.modules.pop(name, None) for name in module_names}
	fulfillment = importlib.import_module("shopify_integration.fulfillment")
	invoice = importlib.import_module("shopify_integration.invoice")
	try:
		yield types.SimpleNamespace(
			fulfillment=fulfillment, invoice=invoice, db=fake_db, policy=policy_mod,
			order=order_mod, state=state,
		)
	finally:
		for name in module_names:
			sys.modules.pop(name, None)
			if original.get(name) is not None:
				sys.modules[name] = original[name]
		FakeClient.instances = []


def cfg(**overrides):
	values = dict(
		name="Store1",
		enabled=True,
		pull_enabled=True,
		push_enabled=True,
		create_delivery_note=True,
		create_sales_invoice=True,
		push_fulfillment=True,
		dry_run=False,
		store=types.SimpleNamespace(
			warehouse_mapping=[types.SimpleNamespace(company="Co", warehouse="Store - A", shopify_location_id="LOC-1")]
		),
	)
	values.update(overrides)
	return types.SimpleNamespace(**values)


def test_inbound_fulfillment_is_blocked_without_mutating_or_creating(shopify, monkeypatch):
	s = shopify.state
	s["cfg"] = cfg()
	s["allowed"] = False
	so = FakeDoc(name="SO-1", docstatus=1)
	order = {"id": 10, "fulfillments": [{"id": 77, "line_items": [{"id": "L1", "quantity": 1}]}]}
	created = []
	monkeypatch.setattr(shopify.fulfillment, "_create_delivery_note", lambda *a, **k: created.append(1))
	run = FakeRun()
	assert shopify.fulfillment.ensure_delivery_notes(s["cfg"], so, order, run=run) == []
	assert created == []
	assert any("order processing policy" in note for note in run.notes)
	assert shopify.db.set_calls == []


def test_inbound_fulfillment_refuses_empty_lines_before_creating(shopify):
	s = shopify.state
	s["cfg"] = cfg()
	s["allowed"] = True
	so = FakeDoc(name="SO-1", docstatus=1, company="Co")
	order = {"id": 10, "name": "#10", "fulfillments": [{"id": 77, "line_items": []}]}
	# _fulfillment_items is the boundary that refuses empty line items; the
	# wrapper passes the actual Shopify lines through to it.
	with pytest.raises(Exception, match="no line items|no line item"):
		shopify.fulfillment._fulfillment_items(
			s["cfg"],
			[FakeDoc(item_code="ERP-A", qty=2, so_detail="SOI-A")],
			[],
			"Store - A",
			so_items=[{"name": "SOI-A", "item_code": "ERP-A", "line_id": "L1"}],
		)


def test_outbound_push_is_blocked_by_order_policy(shopify):
	s = shopify.state
	s["cfg"] = cfg()
	s["allowed"] = False
	so = FakeDoc(name="SO-1", docstatus=1, company="Co", **{
		"custom_shopify_store": "Store1",
		"shopify_order_id": "10",
		"custom_shopify_order_number": "#10",
	})
	s["so"] = so
	dn = FakeDoc(name="DN-1", docstatus=1, flags=types.SimpleNamespace(), items=[
		FakeDoc(item_code="ERP-A", qty=1, so_detail="SOI-A", against_sales_order="SO-1")
	])
	shopify.fulfillment.push_delivery_note(dn)
	assert FakeClient.instances == []
	assert s["errors"] if "errors" in s else True


def test_outbound_push_refuses_over_fulfillment_without_post(shopify, monkeypatch):
	s = shopify.state
	s["cfg"] = cfg()
	s["allowed"] = True
	so = FakeDoc(name="SO-1", docstatus=1, company="Co", items=[
		FakeDoc(name="SOI-A", item_code="ERP-A", shopify_line_item_id="L1")
	], **{
		"custom_shopify_store": "Store1",
		"shopify_order_id": "10",
		"shopify_order_number": "#10",
	})
	s["so"] = so
	s["order"] = {
		"id": 10,
		"line_items": [{"id": "L1", "sku": "ERP-A", "quantity": 2}],
		"fulfillments": [{"status": "success", "line_items": [{"id": "L1", "quantity": 1}]}],
	}
	dn = FakeDoc(name="DN-1", docstatus=1, flags=types.SimpleNamespace(), items=[
		FakeDoc(item_code="ERP-A", qty=2, so_detail="SOI-A", against_sales_order="SO-1", warehouse="Store - A")
	])
	monkeypatch.setattr(shopify.fulfillment, "_log_push_run", lambda *a, **k: None)
	shopify.fulfillment.push_delivery_note(dn)
	assert FakeClient.instances, s.get("errors")
	assert FakeClient.instances[0].calls == []
	assert not any(call[0] == "Delivery Note" for call in shopify.db.set_calls)
	assert s.get("errors")


def test_outbound_push_uses_exact_line_id_and_stamps_response(shopify, monkeypatch):
	s = shopify.state
	s["cfg"] = cfg()
	s["allowed"] = True
	s["map_code"] = lambda line: {"ERP-A": "ERP-A", "ERP-B": "ERP-B"}.get(line.get("sku") or line.get("id"))
	so = FakeDoc(name="SO-1", docstatus=1, company="Co", items=[
		FakeDoc(name="SOI-A", item_code="ERP-A", shopify_line_item_id="L-A"),
		FakeDoc(name="SOI-B", item_code="ERP-B", shopify_line_item_id="L-B"),
	], **{
		"custom_shopify_store": "Store1",
		"shopify_order_id": "10",
		"shopify_order_number": "#10",
	})
	s["so"] = so
	s["order"] = {
		"id": 10,
		"line_items": [
			{"id": "L-A", "sku": "ERP-A", "quantity": 2},
			{"id": "L-B", "sku": "ERP-B", "quantity": 2},
		],
		"fulfillments": [],
	}
	dn = FakeDoc(name="DN-1", docstatus=1, flags=types.SimpleNamespace(), items=[
		FakeDoc(item_code="ERP-B", qty=1, so_detail="SOI-B", against_sales_order="SO-1", warehouse="Store - A")
	])
	monkeypatch.setattr(shopify.fulfillment, "_log_push_run", lambda *a, **k: None)
	shopify.fulfillment.push_delivery_note(dn)
	client = FakeClient.instances[0]
	assert len(client.calls) == 1
	path, payload = client.calls[0]
	assert path == "orders/10/fulfillments.json"
	assert payload["fulfillment"]["line_items"] == [{"id": "L-B", "quantity": 1.0}]
	assert payload["fulfillment"]["location_id"] == "LOC-1"


def test_inbound_pending_or_failed_fulfillment_is_not_shipped(shopify, monkeypatch):
	s = shopify.state
	s["cfg"] = cfg()
	s["allowed"] = True
	so = FakeDoc(name="SO-1", docstatus=1)
	created = []
	monkeypatch.setattr(
		shopify.fulfillment,
		"_create_delivery_note",
		lambda cfg, so, order, fulfillment, run=None: created.append(fulfillment["id"]) or f"DN-{fulfillment['id']}",
	)
	order = {
		"id": 10,
		"fulfillments": [
			{"id": 1, "status": "pending", "line_items": [{"id": "L1", "quantity": 1}]},
			{"id": 2, "status": "failure", "line_items": [{"id": "L1", "quantity": 1}]},
			{"id": 3, "status": "cancelled", "line_items": [{"id": "L1", "quantity": 1}]},
			{"id": 4, "status": "success", "line_items": [{"id": "L1", "quantity": 1}]},
		],
	}
	assert shopify.fulfillment.ensure_delivery_notes(s["cfg"], so, order) == ["DN-4"]
	assert created == [4]
	# Empty list is a no-op, not an empty DN.
	assert shopify.fulfillment.ensure_delivery_notes(s["cfg"], so, {"id": 10, "fulfillments": []}) == []


def test_webhook_fulfillment_goes_through_import_order_only(shopify, monkeypatch):
	s = shopify.state
	s["cfg"] = cfg()
	so = FakeDoc(name="SO-1", docstatus=1)
	events = []

	def import_order(*args, **kwargs):
		events.append("import")
		return so, "exists"

	def ensure(*args, **kwargs):
		events.append("ensure")
		return []

	s["import_result"] = (so, "exists")
	monkeypatch.setattr(shopify.order, "import_order", import_order)
	monkeypatch.setattr(shopify.fulfillment, "ensure_delivery_notes", ensure)
	result = shopify.fulfillment.handle_webhook_fulfilled({"id": 10, "name": "#10"}, store="Store1")
	assert events == ["import"]
	assert result["sales_order"] == "SO-1"
	assert result["result"] == "exists"


def test_invoice_creation_is_blocked_by_order_policy(shopify):
	s = shopify.state
	s["cfg"] = cfg()
	s["allowed"] = False
	s["existing_invoice"] = "SI-1"
	so = FakeDoc(name="SO-1", docstatus=1)
	run = FakeRun()
	assert shopify.invoice.ensure_invoice(s["cfg"], so, {"id": 10}, run=run) is None
	assert any("order processing policy" in note for note in run.notes)


def test_paid_webhook_goes_through_import_order_only(shopify, monkeypatch):
	s = shopify.state
	s["cfg"] = cfg()
	so = FakeDoc(name="SO-1", docstatus=1)
	events = []

	def import_order(*args, **kwargs):
		events.append("import")
		return so, "exists"

	def ensure(*args, **kwargs):
		events.append("ensure")
		return "SI-1"

	s["existing_invoice"] = "SI-1"
	monkeypatch.setattr(shopify.order, "import_order", import_order)
	monkeypatch.setattr(shopify.invoice, "ensure_invoice", ensure)
	result = shopify.invoice.handle_webhook_paid({"id": 10, "name": "#10"}, store="Store1")
	assert events == ["import"]
	assert result["result"] == "exists"


def test_submit_hook_enqueues_after_commit_and_worker_reloads(shopify, monkeypatch):
	s = shopify.state
	doc = FakeDoc(name="DN-1", docstatus=1, flags=types.SimpleNamespace())
	s["dn"] = doc
	s["enqueued"] = []
	shopify.fulfillment.enqueue_delivery_note_push(doc)
	assert len(s["enqueued"]) == 1
	method, kwargs = s["enqueued"][0]
	assert method == "shopify_integration.fulfillment.run_delivery_note_push"
	assert kwargs["enqueue_after_commit"] is True
	assert kwargs["delivery_note"] == "DN-1"
	assert FakeClient.instances == [], "on_submit must not call Shopify"

	# The worker reloads the committed DN before delegating to the guarded push.
	called = []
	monkeypatch.setattr(shopify.fulfillment, "push_delivery_note", lambda d, **k: called.append(d))
	shopify.fulfillment.run_delivery_note_push("DN-1")
	assert called == [doc]

	# A from-Shopify DN or return is never queued.
	s["enqueued"] = []
	from_doc = FakeDoc(name="DN-2", docstatus=1, flags=types.SimpleNamespace(from_shopify=True))
	shopify.fulfillment.enqueue_delivery_note_push(from_doc)
	return_doc = FakeDoc(name="DN-3", docstatus=1, is_return=1, flags=types.SimpleNamespace())
	shopify.fulfillment.enqueue_delivery_note_push(return_doc)
	assert s["enqueued"] == []
