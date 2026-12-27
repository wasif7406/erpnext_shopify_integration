"""Order-flow orchestration tests that run with plain pytest (no bench).

Frappe and the surrounding app modules are mocked in an isolated, per-test
environment by ``order_flow_support``.  The production order module and the
pure order rules / order policy helpers under test are the real files, so the
checks here cover the transaction boundaries, not a reimplementation of them.
"""

from types import SimpleNamespace

import pytest

from .order_flow_support import isolated_order_environment


def test_test_shim_is_isolated():
	import sys

	names = ("frappe", "shopify_integration.order", "shopify_integration.order_policy")
	before = {name: sys.modules.get(name) for name in names}
	with isolated_order_environment():
		assert "frappe" in sys.modules
	for name, module in before.items():
		assert sys.modules.get(name) is module


@pytest.fixture
def env():
	with isolated_order_environment() as environment:
		yield environment


class FakeStore:
	last_order_sync_on = "2026-11-01 10:00:00"
	order_sync_lookback_days = 3
	pull_orders_since = None
	order_processing_policy = "Automatic"


class FakeCfg:
	name = "SHOP-TEST"
	enabled = True
	pull_enabled = True
	pull_orders = True
	dry_run = False
	pull_orders_since = None
	order_sync_lookback_days = 3
	create_sales_invoice = False
	create_delivery_note = False
	cancel_sales_order = False
	store = FakeStore()

	def is_historical(self, order):
		return True

	def resolve_company(self, order):
		return SimpleNamespace(
			company="Test Co",
			company_currency="PKR",
			default_warehouse="Stores",
			default_customer=None,
		)


class FakeRun:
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


class FakeRecord:
	def __init__(self, **values):
		self.flags = SimpleNamespace()
		self.saves = 0
		self.defaults = {
			"name": "REC-1",
			"store": "SHOP-TEST",
			"order_number": "#1001",
			"status": "Processing",
			"reason": "",
			"alert_hash": None,
			"source_updated": "",
			"source_hash": "",
			"decision_hash": "",
			"accepted_hash": "",
			"erp_hash": "",
			"address_hash": "",
			"sales_order": None,
		}
		self.defaults.update(values)
		self.__dict__.update(self.defaults)

	def get(self, key, default=None):
		return getattr(self, key, default)

	def set(self, key, value):
		setattr(self, key, value)

	def save(self, ignore_permissions=False):
		self.saves += 1


class FakeSalesOrder:
	def __init__(self, name="SO-TEST-0001", docstatus=1, values=None):
		self.name = name
		self.docstatus = docstatus
		self.flags = SimpleNamespace()
		self.values = {
			"company": "Test Co",
			"customer": "Customer",
			"currency": "PKR",
			"grand_total": 1000.0,
			"net_total": 1000.0,
			"items": [],
			"taxes": [],
		}
		self.values.update(values or {})
		self.saved = 0
		self.inserted = 0
		self.submitted = 0
		self.cancelled = 0
		self.reloaded = 0
		self.comments = []

	def get(self, key, default=None):
		return self.values.get(key, default)

	def set(self, key, value):
		self.values[key] = value

	@property
	def company(self):
		return self.values.get("company")

	@property
	def customer(self):
		return self.values.get("customer")

	@property
	def currency(self):
		return self.values.get("currency")

	@property
	def grand_total(self):
		return self.values.get("grand_total")

	def reload(self):
		self.reloaded += 1

	def insert(self, **kwargs):
		self.inserted += 1
		return self

	def submit(self):
		self.submitted += 1
		return self

	def save(self, **kwargs):
		self.saved += 1
		return self

	def cancel(self):
		self.cancelled += 1
		return self

	def add_comment(self, text=None):
		self.comments.append(text)


def make_payload(**overrides):
	payload = {
		"id": 1,
		"name": "#1001",
		"updated_at": "2026-12-01T10:00:00+00:00",
		"created_at": "2026-12-01T09:00:00+00:00",
		"currency": "PKR",
		"financial_status": "pending",
		"current_total_price": "1000.00",
		"total_price": "1000.00",
		"total_outstanding": "1000.00",
		"line_items": [
			{"id": 1, "quantity": 1, "price": "1000.00", "sku": "SKU1", "title": "Item"}
		],
		"shipping_lines": [],
		"tax_lines": [],
		"discount_codes": [],
		"discount_applications": [],
		"payment_gateway_names": ["Cash on Delivery (COD)"],
		"transactions": [],
		"shipping_address": {
			"address1": "Street 1",
			"city": "Karachi",
			"province": "Sindh",
			"country": "Pakistan",
			"zip": "00000",
			"phone": "03001234567",
			"name": "Customer",
		},
		"customer": {"id": 1, "phone": "03001234567", "email": "a@example.com"},
		"phone": "03001234567",
		"note": "",
		"tags": "",
		"fulfillments": [],
		"refunds": [],
	}
	payload.update(overrides)
	return payload


def _record(**values):
	return FakeRecord(
		status="Processing",
		sales_order=None,
		source_updated="",
		source_hash="",
		decision_hash="",
		**values,
	)


# ---------------------------------------------------------------------------
# Import orchestration
# ---------------------------------------------------------------------------
def test_existing_order_is_refreshed_even_when_it_predates_the_cutoff(env, monkeypatch):
	order = env.order
	refreshed = []
	so = FakeSalesOrder(values={"company": "Test Co"})
	monkeypatch.setattr(order, "find_sales_order", lambda *a, **k: so)
	monkeypatch.setattr(order.policy, "get_record", lambda *a, **k: None)
	monkeypatch.setattr(order.policy, "start", lambda *a, **k: _record())
	monkeypatch.setattr(order.policy, "finish", lambda *a, **k: None)
	monkeypatch.setattr(
		order,
		"refresh_existing",
		lambda cfg, existing, payload, **kwargs: refreshed.append(payload),
	)
	monkeypatch.setattr(order.retry, "resolve", lambda *a, **k: None)

	imported, result = order.import_order(FakeCfg(), make_payload())

	assert result == "exists"
	assert refreshed and refreshed[0]["id"] == 1
	assert imported is so


def test_new_order_before_the_cutoff_is_skipped(env, monkeypatch):
	order = env.order
	finished = []
	monkeypatch.setattr(order, "find_sales_order", lambda *a, **k: None)
	monkeypatch.setattr(order.policy, "get_record", lambda *a, **k: None)
	monkeypatch.setattr(order.policy, "start", lambda *a, **k: _record())
	monkeypatch.setattr(order.policy, "finish", lambda *a, **k: finished.append(a))

	so, result = order.import_order(FakeCfg(), make_payload(id=2, name="#1002"))

	assert so is None
	assert result == "before pull cutoff"
	assert finished and finished[0][2] == "Skipped"


def test_after_import_never_cancels_a_sales_order(env, monkeypatch):
	order = env.order
	calls = []
	monkeypatch.setattr(order, "cancel_sales_order", lambda *a, **k: calls.append(a))

	order._after_import(FakeCfg(), object(), make_payload(cancelled_at="yes"))

	assert calls == []


def test_poll_does_not_advance_the_cursor_when_it_crashes(env, monkeypatch):
	order = env.order

	class BrokenClient:
		def __init__(self, *args, **kwargs):
			pass

		def paginate(self, *args, **kwargs):
			raise RuntimeError("Shopify 502")

	written = []
	monkeypatch.setattr(order, "ShopifyClient", BrokenClient)
	monkeypatch.setattr(
		order,
		"set_values",
		lambda doctype, name, values, commit=False: written.append(values),
	)
	monkeypatch.setattr(order, "log_error", lambda *a, **k: None)

	with pytest.raises(RuntimeError):
		order.poll_orders(FakeCfg(), FakeRun())

	assert not any("last_order_sync_on" in values for values in written), (
		"a crashed poll must leave the cursor where it was"
	)


def test_poll_advances_the_cursor_after_a_clean_run(env, monkeypatch):
	order = env.order

	class EmptyClient:
		def __init__(self, *args, **kwargs):
			pass

		def paginate(self, *args, **kwargs):
			return iter(())

	written = []
	monkeypatch.setattr(order, "ShopifyClient", EmptyClient)
	monkeypatch.setattr(
		order,
		"set_values",
		lambda doctype, name, values, commit=False: written.append(values),
	)

	order.poll_orders(FakeCfg(), FakeRun())

	assert any("last_order_sync_on" in values for values in written)


# ---------------------------------------------------------------------------
# Refresh / note
# ---------------------------------------------------------------------------
def test_refresh_mirrors_a_note_written_after_the_import(env, monkeypatch):
	order = env.order
	written = {}
	monkeypatch.setattr(
		order,
		"set_values",
		lambda doctype, name, values, commit=False: written.update(values),
	)
	monkeypatch.setattr(order, "_sync_order_changes", lambda *a, **k: None)
	monkeypatch.setattr(order, "_sync_cancelled_fulfilments", lambda *a, **k: None)
	monkeypatch.setattr(order, "_after_import", lambda *a, **k: None)

	so = FakeSalesOrder(values={"custom_shopify_note": ""})
	order.refresh_existing(
		FakeCfg(), so, {"id": 9, "name": "VM9", "note": "Call before delivery"}
	)

	assert written["custom_shopify_note"] == "Call before delivery"
	assert any("Call before delivery" in (comment or "") for comment in so.comments)


def test_refresh_clears_the_note_when_shopify_clears_it(env, monkeypatch):
	order = env.order
	written = {}
	monkeypatch.setattr(
		order,
		"set_values",
		lambda doctype, name, values, commit=False: written.update(values),
	)

	so = FakeSalesOrder(docstatus=0, values={"custom_shopify_note": "Call before delivery"})
	order.refresh_existing(FakeCfg(), so, {"id": 9, "name": "VM9", "note": None})

	assert written["custom_shopify_note"] == ""
	assert so.comments == ["Shopify order note cleared in Shopify"]


def test_refresh_leaves_an_untouched_note_alone(env, monkeypatch):
	order = env.order
	written = {}
	monkeypatch.setattr(
		order,
		"set_values",
		lambda doctype, name, values, commit=False: written.update(values),
	)

	so = FakeSalesOrder(docstatus=0, values={"custom_shopify_note": "Call before delivery"})
	order.refresh_existing(
		FakeCfg(), so, {"id": 9, "name": "VM9", "note": "Call before delivery"}
	)

	assert "custom_shopify_note" not in written, "an unchanged note must not be re-written"
	assert so.comments == []


# ---------------------------------------------------------------------------
# Submission money checks / stale webhooks / protected paths
# ---------------------------------------------------------------------------
def test_erp_total_mismatch_blocks_submit(env, monkeypatch):
	order = env.order
	cfg = FakeCfg()
	so = FakeSalesOrder(
		name="SO-NEW-0001",
		docstatus=0,
		values={
			"company": "Test Co",
			"customer": "Customer",
			"currency": "PKR",
			"grand_total": 1000.0,
			"net_total": 1000.0,
			"items": [],
			"taxes": [],
		},
	)
	record = _record()

	monkeypatch.setattr(
		order,
		"_customer_for_order",
		lambda *a, **k: SimpleNamespace(name="Customer", customer_name="Customer"),
	)
	monkeypatch.setattr(
		order,
		"ensure_items",
		lambda *a, **k: [
			{"item_code": "SKU1", "item_name": "Item", "qty": 1, "rate": 900.0}
		],
	)
	monkeypatch.setattr(order, "get_order_taxes", lambda *a, **k: [])
	monkeypatch.setattr(order, "cost_center_for", lambda *a, **k: "Cost Center - Test")
	monkeypatch.setattr(order, "naming_series", lambda *a, **k: "SO-")
	monkeypatch.setattr(order, "get_dummy_price_list", lambda: "Standard Selling")
	monkeypatch.setattr(order, "get_dummy_tax_category", lambda: None)
	monkeypatch.setattr(order, "_apply_currency", lambda *a, **k: None)
	monkeypatch.setattr(order, "_address_name", lambda *a, **k: "")
	monkeypatch.setattr(order, "_shipping_text", lambda *a, **k: "")
	monkeypatch.setattr(order, "now", lambda: "2026-12-28 12:00:00")
	monkeypatch.setattr(order, "nowdate", lambda: "2026-12-28")

	def get_doc(doc, *args, **kwargs):
		if isinstance(doc, dict) and doc.get("doctype") == "Sales Order":
			return so
		raise AssertionError(f"unexpected get_doc({doc!r})")

	monkeypatch.setattr(env.frappe, "get_doc", get_doc)

	with pytest.raises(order.ReviewRequired, match="does not match Shopify total"):
		order._create_sales_order(
			cfg,
			make_payload(current_total_price="900.00", total_price="900.00", total_outstanding="900.00"),
			record=record,
		)

	assert so.inserted == 1
	assert so.submitted == 0, "a mismatched ERPNext total must not be submitted"
	assert ("rollback",) in env.db.events


def test_stale_webhook_payload_is_ignored_without_a_write(env, monkeypatch):
	order = env.order
	cfg = FakeCfg()
	newer = {"updated_at": "2026-12-02T10:00:00+00:00"}
	record = SimpleNamespace(
		source_updated=order.rules.revision(newer),
		source_hash="current-hash",
	)
	started = []
	fetched = []

	monkeypatch.setattr(order, "config", lambda store=None: cfg)
	monkeypatch.setattr(order.policy, "get_record", lambda *a, **k: record)
	monkeypatch.setattr(order.policy, "start", lambda *a, **k: started.append(a))
	monkeypatch.setattr(
		order,
		"ShopifyClient",
		lambda *a, **k: SimpleNamespace(order=lambda order_id: fetched.append(order_id)),
	)

	result = order.handle_webhook_order(
		make_payload(updated_at="2026-12-01T10:00:00+00:00"), store=cfg.name
	)

	assert result["result"] == "older revision ignored"
	assert started == [] and fetched == []


def test_protected_order_edit_waits_for_manual_review(env):
	order = env.order
	payload = make_payload()
	so = FakeSalesOrder(
		docstatus=1,
		values={"custom_postex_tracking_number": "TRK-1", "items": [], "taxes": []},
	)
	record = _record(accepted_hash="", erp_hash="old")

	with pytest.raises(order.ReviewRequired, match="Booked, dispatched or billed"):
		order._sync_order_changes(FakeCfg(), so, payload, record=record)
	assert so.saved == 0

	record.accepted_hash = order.rules.commercial_hash(payload)
	record.erp_hash = "different"
	with pytest.raises(order.ReviewRequired, match="Booked, dispatched or billed"):
		order._sync_order_changes(
			FakeCfg(), so, payload, record=record, decision={"action": "Apply latest edit"}
		)
	assert so.saved == 0


def test_protected_cancellation_does_not_cancel_the_sales_order(env, monkeypatch):
	order = env.order
	cfg = FakeCfg()
	cfg.cancel_sales_order = True
	so = FakeSalesOrder(
		docstatus=1,
		values={
			"custom_postex_pickup_entry": "PICKUP-1",
			"shopify_order_number": "#1001",
		},
	)
	record = _record()
	cancelled = []
	finished = []
	monkeypatch.setattr(order, "set_values", lambda *a, **k: None)
	monkeypatch.setattr(order, "cancel_sales_order", lambda *a, **k: cancelled.append(a))
	monkeypatch.setattr(order.policy, "finish", lambda *a, **k: finished.append(a))

	status = order._cancellation(
		cfg, record, so, make_payload(cancelled_at="2026-12-02T10:00:00+00:00"), None, None
	)

	assert status == "Cancellation Requested"
	assert cancelled == [], "stock/courier-protected orders must not be auto-cancelled"
	assert finished and finished[0][2] == "Cancellation Requested"
	assert "requires manual review" in finished[0][3]

	# An explicit "Cancel Sales Order" review also cannot bypass the booking lock.
	finished.clear()
	status = order._cancellation(
		cfg,
		record,
		so,
		make_payload(cancelled_at="2026-12-02T10:00:00+00:00"),
		None,
		{"action": "Cancel Sales Order"},
	)
	assert status == "Cancellation Requested"
	assert cancelled == []


def test_cancellation_notification_is_recorded_and_deduplicated(env, monkeypatch):
	policy = env.policy
	frappe = env.frappe
	notifications = []

	class Notification:
		def __init__(self, values):
			self.values = values

		def insert(self, ignore_permissions=False):
			notifications.append(self.values)
			return self

	def get_doc(value, *args, **kwargs):
		if isinstance(value, dict):
			return Notification(value)
		raise AssertionError(f"unexpected get_doc({value!r})")

	monkeypatch.setattr(frappe, "get_doc", get_doc)
	monkeypatch.setattr(
		frappe.db,
		"get_value",
		lambda doctype, name, field, *a, **k: "owner@example.com"
		if (doctype, field) == ("Shopify Store", "owner")
		else None,
	)
	monkeypatch.setattr(frappe, "has_permission", lambda *a, **k: False)
	saved = []
	monkeypatch.setattr(policy, "save", lambda rec: saved.append((rec.status, rec.reason)))

	record = _record(name="REC-1", store="SHOP-TEST", order_number="#1001")
	policy.finish(
		record,
		None,
		"Cancellation Requested",
		"Automatic Sales Order cancellation is off. Verify courier return.",
	)
	assert len(notifications) == 1
	note = notifications[0]
	assert note["doctype"] == "Notification Log"
	assert note["for_user"] == "Administrator"
	assert "Shopify #1001: Cancellation Requested" in note["subject"]
	assert note["document_name"] == "REC-1"
	assert record.alert_hash
	first_hash = record.alert_hash

	policy.finish(
		record,
		None,
		"Cancellation Requested",
		"Automatic Sales Order cancellation is off. Verify courier return.",
	)
	assert len(notifications) == 1, "the same outcome must not notify twice"
	assert record.alert_hash == first_hash

	policy.finish(
		record,
		None,
		"Cancellation Requested",
		"Stock or booking history requires manual review.",
	)
	assert len(notifications) == 2, "a different outcome must notify again"
	assert len(saved) >= 3


# ---------------------------------------------------------------------------
# Keep ERP order: closing the loop after a manual ERPNext edit
# ---------------------------------------------------------------------------
def test_keep_decision_rebaselines_when_erpnext_matches_shopify(env, monkeypatch):
	order = env.order
	payload = make_payload()
	so = FakeSalesOrder(
		name="SO-KEEP-0001",
		docstatus=1,
		values={"custom_postex_booking_cancelled": 1, "items": [], "taxes": []},
	)
	record = _record(accepted_hash="old-baseline", erp_hash="old-erp")
	record.sales_order = "SO-KEEP-0001"
	record.decision_hash = order.rules.commercial_hash(payload)
	finished = []
	monkeypatch.setattr(order, "find_sales_order", lambda *a, **k: so)
	monkeypatch.setattr(order.policy, "get_record", lambda *a, **k: None)
	monkeypatch.setattr(order.policy, "start", lambda *a, **k: record)
	monkeypatch.setattr(order.policy, "verify", lambda *a, **k: verified.append(a))
	monkeypatch.setattr(
		order.policy, "finish", lambda *a, **k: finished.append((a[2], a[3]))
	)
	monkeypatch.setattr(order.retry, "resolve", lambda *a, **k: None)
	verified = []

	imported, result = order.import_order(FakeCfg(), payload)

	assert result == "kept ERP order"
	assert imported is so
	assert verified, "an aligned ERP order must be re-verified on keep"
	assert finished and finished[0][0] == "Kept ERP Order"
	assert "baseline accepted" in finished[0][1]


def test_keep_decision_stays_a_pure_hold_when_erpnext_differs(env, monkeypatch):
	order = env.order
	payload = make_payload()
	so = FakeSalesOrder(
		name="SO-KEEP-0002",
		docstatus=1,
		values={"items": [], "taxes": []},
	)
	record = _record(accepted_hash="old-baseline", erp_hash="old-erp")
	record.sales_order = "SO-KEEP-0002"
	record.decision_hash = order.rules.commercial_hash(payload)
	finished = []
	monkeypatch.setattr(order, "find_sales_order", lambda *a, **k: so)
	monkeypatch.setattr(order.policy, "get_record", lambda *a, **k: None)
	monkeypatch.setattr(order.policy, "start", lambda *a, **k: record)

	def verify(*args, **kwargs):
		raise order.ReviewRequired("Shopify total does not match ERPNext.")

	monkeypatch.setattr(order.policy, "verify", verify)
	monkeypatch.setattr(
		order.policy, "finish", lambda *a, **k: finished.append((a[2], a[3]))
	)
	monkeypatch.setattr(order.retry, "resolve", lambda *a, **k: None)

	imported, result = order.import_order(FakeCfg(), payload)

	assert result == "kept ERP order"
	assert finished and finished[0][0] == "Kept ERP Order"
	assert "stays blocked" in finished[0][1], (
		"a keep with differing totals must say booking stays blocked"
	)
