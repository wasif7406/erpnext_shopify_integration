"""Local regression tests for the manual Shopify refund workload.

They use a small in-memory Frappe stand-in so the suite stays runnable without
a bench. The real Frappe DocType/controller is checked by schema tests and the
production test run; the important points here are identity, verification,
manual state changes and the absence of accounting writes.
"""

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from shopify_integration import refund
from shopify_integration.payloads import normalize_datetime


class FakeFlags(dict):
	__getattr__ = dict.get
	__setattr__ = dict.__setitem__


class FakeDoc(dict):
	def __init__(self, data, db):
		super().__init__(data)
		self._db = db
		if "flags" not in self:
			self["flags"] = FakeFlags()

	def __getattr__(self, key):
		if key == "_db":
			return object.__getattribute__(self, "_db")
		try:
			return self[key]
		except KeyError as exc:
			raise AttributeError(key) from exc

	def __setattr__(self, key, value):
		if key == "_db":
			object.__setattr__(self, key, value)
		else:
			self[key] = value

	def get_doc_before_save(self):
		return None

	def set(self, key, value):
		self[key] = value

	def append(self, fieldname, row):
		rows = list(self.get(fieldname) or [])
		rows.append(row)
		self[fieldname] = rows

	def check_permission(self, ptype):
		if self.get(f"_{ptype}_denied"):
			raise PermissionError(f"denied {ptype}")

	def insert(self, ignore_permissions=False, **kwargs):
		doctype = self.get("doctype")
		if doctype == refund.DOCTYPE:
			if self.get("flags", {}).get("shopify_refund_write") is not refund.WRITE_TOKEN:
				raise PermissionError("direct refund insert blocked")
			name = self.get("name") or self.get("refund_key")
			self["name"] = name
			if name in self._db.records[refund.DOCTYPE]:
				raise ValueError(f"duplicate refund key {name}")
			self._db.mod_seq += 1
			self["modified"] = f"2026-12-28 01:00:{self._db.mod_seq:02d}.000000"
			self._db.records[refund.DOCTYPE][name] = self
		elif doctype == "Notification Log":
			self["name"] = self.get("name") or f"NOTIF-{len(self._db.notifications) + 1}"
			self._db.notifications.append(deepcopy(self))
		else:
			self._db.other_inserts.append((doctype, deepcopy(self)))
		return self

	def save(self, ignore_permissions=False, **kwargs):
		if self.get("doctype") == refund.DOCTYPE:
			if self.get("flags", {}).get("shopify_refund_write") is not refund.WRITE_TOKEN:
				raise PermissionError("direct refund save blocked")
			self._db.mod_seq += 1
			self["modified"] = f"2026-12-28 01:00:{self._db.mod_seq:02d}.000000"
			self._db.records[refund.DOCTYPE][self.name] = self
		else:
			self._db.other_saves.append((self.get("doctype"), deepcopy(self)))
		return self


class FakeDB:
	def __init__(self):
		self.records = {refund.DOCTYPE: {}}
		self.notifications = []
		self.other_inserts = []
		self.mod_seq = 0
		self.other_saves = []

	def get_value(self, doctype, filters, field):
		for doc in self.records.get(doctype, {}).values():
			if all(doc.get(key) == value for key, value in (filters or {}).items()):
				return doc.get(field)
		return None

	def exists(self, doctype, name):
		return name in self.records.get(doctype, {})


class FakeFrappe:
	def __init__(self):
		self.db = FakeDB()
		self.docs = {}
		self.errors = []
		self.session = SimpleNamespace(user="accounts@example.test")
		self.utils = SimpleNamespace(
			now_datetime=lambda: datetime(2026, 12, 28, 1, 0, 0),
			get_system_timezone=lambda: "Asia/Karachi",
		)

	def add_document(self, doctype, name, values):
		doc = FakeDoc({"doctype": doctype, "name": name, **values}, self.db)
		self.docs.setdefault(doctype, {})[name] = doc
		return doc

	def get_doc(self, doctype, name=None):
		if isinstance(doctype, dict):
			data = deepcopy(doctype)
			data.setdefault("flags", FakeFlags())
			doc = FakeDoc(data, self.db)
			if data.get("doctype") == refund.DOCTYPE and not doc.get("name"):
				doc["name"] = doc.get("refund_key")
			return doc
		if doctype == refund.DOCTYPE:
			record = self.db.records[refund.DOCTYPE].get(name)
			if record is None:
				raise ValueError(f"refund {name} not found")
			return record
		doc = self.docs.get(doctype, {}).get(name)
		if doc is None:
			raise ValueError(f"{doctype} {name} not found")
		return doc

	def get_all(self, doctype, filters=None, fields=None, limit=None):
		rows = []
		for doc in self.db.records.get(doctype, {}).values():
			if all(doc.get(key) == value for key, value in (filters or {}).items()):
				rows.append({field: doc.get(field) for field in (fields or ["name"])})
		return rows[:limit] if limit else rows

	def throw(self, message):
		raise refund.RefundError(message)

	def log_error(self, title=None, message=None, **kwargs):
		self.errors.append((title, message))


@pytest.fixture
def fake(monkeypatch):
	values = FakeFrappe()
	monkeypatch.setattr(refund, "frappe", values)
	return values


def config(**overrides):
	data = {
		"name": "SHOP-PK",
		"enabled": True,
		"pull_enabled": True,
		"dry_run": False,
	}
	data.update(overrides)
	return SimpleNamespace(**data)


def sales_order(fake, name="SO-1001", order_id="101", store="SHOP-PK", **overrides):
	values = {
		"company": "AQ",
		"customer": "CUST-1",
		"currency": "PKR",
		"items": [{"name": "SOI-1", "item_code": "ITEM-1"}],
		"custom_shopify_store": store,
		"shopify_order_id": order_id,
		"shopify_order_number": "#1001",
		"po_no": "#1001",
		"custom_courier": "PostEx",
		"custom_postex_tracking_number": "TRK-101",
		"custom_postex_status": "Delivered",
	}
	values.update(overrides)
	return fake.add_document("Sales Order", name, values)


def credit_note(fake, name="CN-1", so="SO-1001", **overrides):
	values = {
		"docstatus": 1,
		"is_return": 1,
		"company": "AQ",
		"customer": "CUST-1",
		"currency": "PKR",
		"grand_total": -500,
		"items": [{"sales_order": so, "so_detail": "SOI-1"}],
	}
	values.update(overrides)
	return fake.add_document("Sales Invoice", name, values)


def return_note(fake, name="RDN-1", so="SO-1001", **overrides):
	values = {
		"docstatus": 1,
		"is_return": 1,
		"company": "AQ",
		"customer": "CUST-1",
		"items": [{"against_sales_order": so, "so_detail": "SOI-1"}],
	}
	values.update(overrides)
	return fake.add_document("Delivery Note", name, values)


def refund_payload(refund_id="11", amount="500.00", status="success", currency="PKR", order_id="101", **overrides):
	data = {
		"id": refund_id,
		"order_id": order_id,
		"created_at": "2026-12-27T10:00:00+0500",
		"processed_at": "2026-12-27T10:00:00+0500",
		"currency": currency,
		"note": "Customer return",
		"refund_line_items": [
			{
				"line_item_id": "LINE-1",
				"quantity": 1,
				"subtotal": "500.00",
				"total_tax": "0.00",
				"total": "500.00",
				"restock_type": "return",
				"line_item": {"id": "LINE-1", "sku": "ITEM-1", "title": "Item 1", "variant_id": "V-1"},
			}
		],
		"transactions": [
			{
				"id": "TXN-1",
				"kind": "refund",
				"status": status,
				"amount": amount,
				"currency": currency,
				"gateway": "manual",
				"order_id": order_id,
			}
		],
	}
	data.update(overrides)
	return data


def order_payload(refunds, **overrides):
	data = {
		"id": "101",
		"name": "#1001",
		"currency": "PKR",
		"current_total_price": "500.00",
		"refunds": refunds,
	}
	data.update(overrides)
	return data


def sync(fake, refunds, *, so=None, cfg=None, run=None, order=None):
	return refund.sync_refunds(cfg or config(), so, order or order_payload(refunds), run=run)


def first_record(fake):
	records = list(fake.db.records[refund.DOCTYPE].values())
	assert len(records) == 1
	return records[0]


def link(doc, *args, **kwargs):
	return refund.link_documents(doc.name, *args, modified=doc.get("modified"), **kwargs)


def unlink(doc, *args, **kwargs):
	return refund.unlink_documents(doc.name, *args, modified=doc.get("modified"), **kwargs)


def ignore(doc, *args, **kwargs):
	return refund.ignore_refund(doc.name, *args, modified=doc.get("modified"), **kwargs)


def reopen(doc, *args, **kwargs):
	return refund.reopen_refund(doc.name, *args, modified=doc.get("modified"), **kwargs)


def test_verified_refund_record_waits_for_sales_order_and_is_idempotent(fake):
	so = sales_order(fake)
	ref = refund_payload()
	first = sync(fake, [ref], so=None)
	assert first["recorded"] == 1
	doc = first_record(fake)
	assert doc["status"] == refund.NEEDS_REVIEW
	assert doc["transaction_status"] == refund.VERIFIED
	assert doc["refund_amount"] == 500.0
	assert doc["refund_currency"] == "PKR"
	assert doc["shopify_refund_id"] == "11"
	assert len(doc["transactions"]) == 1
	assert doc["transactions"][0]["status"] == "success"
	assert doc["refund_lines"][0]["sku"] == "ITEM-1"
	assert len(fake.db.notifications) == 1
	assert fake.db.other_inserts == []

	second = sync(fake, [ref], so=so)
	assert second["updated"] == 1
	assert doc["status"] == refund.READY
	assert doc["sales_order"] == "SO-1001"
	assert doc["postex_managed"] == 1
	assert "PostEx" in doc["postex_warning"]
	before = deepcopy(dict(doc))
	notifications = len(fake.db.notifications)
	third = sync(fake, [ref], so=so)
	assert third["unchanged"] == 1
	assert doc["source_hash"] == before["source_hash"]
	assert len(fake.db.notifications) == notifications
	assert len(fake.db.records[refund.DOCTYPE]) == 1


def test_transaction_status_and_currency_verification():
	base_order = order_payload([])
	assert refund.parse_refund("SHOP-PK", refund_payload(status="pending"), base_order)["transaction_status"] == refund.PENDING
	assert refund.parse_refund("SHOP-PK", refund_payload(status="failure"), base_order)["transaction_status"] == refund.FAILED
	bad_currency = refund.parse_refund(
		"SHOP-PK", refund_payload(currency="USD"), order_payload([])
	)
	assert bad_currency["transaction_status"] == refund.TRANSACTION_NEEDS_REVIEW
	assert "currency" in bad_currency["verification_message"].lower()
	negative = refund.parse_refund(
		"SHOP-PK", refund_payload(amount="-5.00"), base_order
	)
	assert negative["transaction_status"] == refund.TRANSACTION_NEEDS_REVIEW
	assert "greater than zero" in negative["verification_message"]
	no_transaction = refund_payload()
	no_transaction["transactions"] = []
	assert refund.parse_refund("SHOP-PK", no_transaction, base_order)["transaction_status"] == refund.TRANSACTION_NEEDS_REVIEW
	wrong_order = refund_payload(order_id="999")
	assert "does not match order" in refund.parse_refund("SHOP-PK", wrong_order, base_order)["verification_message"]


def test_multiple_refunds_and_conflicting_duplicate_payload(fake):
	so = sales_order(fake)
	one = refund_payload("11", "500.00")
	two = refund_payload("12", "250.00")
	result = sync(fake, [one, two, one], so=so)
	assert len(fake.db.records[refund.DOCTYPE]) == 2
	assert result["recorded"] == 2
	assert result["unchanged"] == 1
	conflict = refund_payload("11", "600.00")
	result = sync(fake, [conflict], so=so, order=order_payload([conflict], current_total_price="600.00"))
	assert result["updated"] == 1
	doc = fake.db.records[refund.DOCTYPE][refund.refund_key("SHOP-PK", "11")]
	assert doc["status"] == refund.NEEDS_REVIEW
	assert "changed" in doc["review_hold"].lower()


def test_dry_run_does_not_write_records_or_notifications(fake):
	result = sync(fake, [refund_payload()], cfg=config(dry_run=True))
	assert result["dry_run"] is True
	assert result["seen"] == 1
	assert fake.db.records[refund.DOCTYPE] == {}
	assert fake.db.notifications == []
	assert fake.db.other_inserts == []


def test_manual_link_validates_documents_and_records_action(fake):
	so = sales_order(fake)
	credit_note(fake)
	return_note(fake)
	sync(fake, [refund_payload()], so=so)
	doc = first_record(fake)
	assert doc["status"] == refund.READY
	result = link(doc, credit_note="CN-1", return_note="RDN-1", note="")
	assert result["status"] == refund.LINKED
	assert doc["status"] == refund.LINKED
	assert doc["credit_note"] == "CN-1"
	assert doc["return_note"] == "RDN-1"
	assert doc["linked_source_hash"] == doc["source_hash"]
	assert doc["actions"][-1]["action"] == "Link"
	assert fake.db.other_inserts == []
	assert fake.db.other_saves == []

	# An additional refund cannot reuse an already linked ERPNext document.
	sync(fake, [refund_payload("12")], so=so)
	second = fake.db.records[refund.DOCTYPE][refund.refund_key("SHOP-PK", "12")]
	with pytest.raises(refund.RefundError, match="already linked"):
		link(second, credit_note="CN-1", note="duplicate")


def test_invalid_links_are_rejected_and_amount_difference_needs_note(fake):
	so = sales_order(fake)
	credit_note(fake)
	return_note(fake)
	credit_note(fake, "CN-DRAFT", docstatus=0)
	credit_note(fake, "CN-NORMAL", is_return=0)
	credit_note(fake, "CN-OTHER", items=[{"sales_order": "SO-OTHER", "so_detail": "SOI-X"}])
	credit_note(fake, "CN-OTHER-CUST", customer="CUST-2")
	sync(fake, [refund_payload()], so=so)
	doc = first_record(fake)
	for bad in ("CN-DRAFT", "CN-NORMAL", "CN-OTHER", "CN-OTHER-CUST"):
		with pytest.raises(refund.RefundError):
			link(doc, credit_note=bad, note="x")
	assert doc["status"] == refund.READY

	credit_note(fake, "CN-SHORT", grand_total=-400)
	with pytest.raises(refund.RefundError, match="link note"):
		link(doc, credit_note="CN-SHORT", note="")
	result = link(doc, credit_note="CN-SHORT", note="Shipping difference reviewed")
	assert result["status"] == refund.LINKED
	assert doc["link_amount_difference"] == 100.0
	assert "differs" in doc["link_warning"]


def test_postex_return_existing_document_warns_requires_ack_when_mismatched(fake):
	so = sales_order(fake, custom_postex_return_entry="RDN-9")
	credit_note(fake)
	return_note(fake)
	sync(fake, [refund_payload()], so=so)
	doc = first_record(fake)
	assert doc["postex_managed"] == 1
	assert "RDN-9" in doc["postex_warning"]
	with pytest.raises(refund.RefundError, match="link note"):
		link(doc, credit_note="CN-1", return_note="RDN-1", note="")
	result = link(
		doc, credit_note="CN-1", return_note="RDN-1", note="Existing PostEx return was different"
	)
	assert result["status"] == refund.LINKED
	assert "RDN-9" in result["warning"]


def test_ignore_reopen_unlink_require_reasons_and_keep_history(fake):
	so = sales_order(fake)
	credit_note(fake)
	sync(fake, [refund_payload()], so=so)
	doc = first_record(fake)
	with pytest.raises(refund.RefundError, match="reason"):
		ignore(doc, "")
	ignore(doc, "Duplicate of another refund")
	assert doc["status"] == refund.IGNORED
	assert doc["ignore_reason"] == "Duplicate of another refund"
	assert doc["actions"][-1]["action"] == "Ignore"
	with pytest.raises(refund.RefundError, match="reason"):
		reopen(doc, " ")
	reopen(doc, "Customer query reopened")
	assert doc["status"] == refund.READY
	assert doc["reopen_reason"] == "Customer query reopened"
	assert [row["action"] for row in doc["actions"]] == ["Ignore", "Reopen"]

	link(doc, credit_note="CN-1")
	assert doc["status"] == refund.LINKED
	with pytest.raises(refund.RefundError, match="Unlink"):
		ignore(doc, "not allowed while linked")
	with pytest.raises(refund.RefundError, match="reason"):
		unlink(doc, "")
	unlink(doc, "Wrong credit note")
	assert doc["status"] == refund.READY
	assert not doc["credit_note"] and not doc["return_note"]
	assert [row["action"] for row in doc["actions"]] == ["Ignore", "Reopen", "Link", "Unlink"]


def test_linked_refund_change_goes_back_to_review_and_relink_requires_note(fake):
	so = sales_order(fake)
	credit_note(fake)
	sync(fake, [refund_payload()], so=so)
	doc = first_record(fake)
	link(doc, credit_note="CN-1")
	assert doc["status"] == refund.LINKED
	notifications = len(fake.db.notifications)
	sync(fake, [refund_payload(amount="600.00")], so=so, order=order_payload([refund_payload(amount="600.00")], current_total_price="600.00"))
	assert doc["status"] == refund.NEEDS_REVIEW
	assert doc["credit_note"] == "CN-1"  # links retained for the operator to inspect
	assert "changed after manual linking" in doc["review_reason"]
	assert len(fake.db.notifications) == notifications + 1
	with pytest.raises(refund.RefundError, match="link note"):
		link(doc, credit_note="CN-1")
	link(doc, credit_note="CN-1", note="Amount increase verified")
	assert doc["status"] == refund.LINKED
	assert not doc["review_hold"]


def test_changed_unlinked_amount_stays_on_hold_until_manually_reviewed(fake):
	so = sales_order(fake)
	sync(fake, [refund_payload()], so=so)
	doc = first_record(fake)
	assert doc["status"] == refund.READY
	sync(fake, [refund_payload(amount="600.00")], so=so, order=order_payload([refund_payload(amount="600.00")], current_total_price="600.00"))
	assert doc["status"] == refund.NEEDS_REVIEW
	assert "changed" in doc["review_hold"].lower()
	sync(fake, [refund_payload(amount="600.00")], so=so, order=order_payload([refund_payload(amount="600.00")], current_total_price="600.00"))
	assert doc["status"] == refund.NEEDS_REVIEW
	credit_note(fake, "CN-600", grand_total=-600)
	with pytest.raises(refund.RefundError, match="link note"):
		link(doc, credit_note="CN-600")
	link(doc, credit_note="CN-600", note="Increase reviewed")
	assert doc["status"] == refund.LINKED


def test_stale_revision_is_refused(fake):
	so = sales_order(fake)
	sync(fake, [refund_payload()], so=so)
	doc = first_record(fake)
	old_modified = doc["modified"]
	ignore(doc, "First decision")
	with pytest.raises(refund.RefundError, match="changed after the screen"):
		refund.reopen_refund(doc.name, "Stale tab", modified=old_modified)
	assert doc["status"] == refund.IGNORED


def test_actions_require_post_and_unique_links():
	source = (Path(refund.__file__)).read_text()
	assert 'frappe.whitelist(methods=["POST"])' in source
	for action in ("link_documents", "unlink_documents", "ignore_refund", "reopen_refund"):
		assert f"@_post_action\ndef {action}(" in source
	root = Path(__file__).resolve().parents[1] / "shopify_integration" / "doctype"
	parent = __import__("json").loads((root / "shopify_refund_record" / "shopify_refund_record.json").read_text())
	fields = {field["fieldname"]: field for field in parent["fields"]}
	assert fields["credit_note"]["unique"] == 1
	assert fields["return_note"]["unique"] == 1


def test_schema_keeps_history_references_as_data_and_restricts_creation():
	root = Path(__file__).resolve().parents[1] / "shopify_integration" / "doctype"
	parent = __import__("json").loads((root / "shopify_refund_record" / "shopify_refund_record.json").read_text())
	fields = {field["fieldname"]: field for field in parent["fields"]}
	for name in ("sales_order", "credit_note", "return_note"):
		assert fields[name]["fieldtype"] == "Data"
	assert fields["refund_key"]["unique"] == 1
	assert parent["autoname"] == "field:refund_key"
	permissions = {row["role"]: row for row in parent["permissions"]}
	assert permissions["Accounts Manager"]["write"] == 1
	assert permissions["Sales Manager"]["write"] == 0
	assert all(not row.get("delete") for row in parent["permissions"])
