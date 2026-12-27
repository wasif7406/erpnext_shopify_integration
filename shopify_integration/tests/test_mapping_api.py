"""Workspace API guards using a minimal Frappe stub (suite is frappe-free)."""

import contextlib
import importlib
import os
import sys
import types
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mapping_workspace import build_preview


class PermissionError(Exception):
	pass


class ValidationError(Exception):
	pass


def _install_frappe_stub():
	if "frappe" in sys.modules:
		return importlib.import_module("shopify_integration.mapping_api")
	fake = types.ModuleType("frappe")
	fake.whitelist = lambda fn=None: (fn if fn is not None else (lambda inner: inner))
	fake._ = lambda text, *args: text.format(*args) if args else text
	fake.PermissionError = PermissionError
	fake.ValidationError = ValidationError
	fake.throw = lambda message, exc=None: (_ for _ in ()).throw(
		(exc if isinstance(exc, type) else ValidationError)(message)
	)
	fake.utils = SimpleNamespace(now_datetime=lambda: "2026-12-28 01:00:00")
	fake.db = SimpleNamespace()
	fake.get_doc = lambda *args, **kwargs: None
	fake.get_all = lambda *args, **kwargs: []
	fake.has_permission = lambda *args, **kwargs: True
	fake.get_roles = lambda: ["System Manager"]
	sys.modules["frappe"] = fake
	try:
		return importlib.import_module("shopify_integration.mapping_api")
	finally:
		sys.modules.pop("frappe", None)


mapping_api = _install_frappe_stub()


def ready_preview():
	products = [
		{
			"product_id": "1",
			"title": "One",
			"status": "active",
			"variants": [{"variant_id": "1-1", "title": "A", "sku": "SKU-1", "inventory_item_id": "INV-1"}],
		}
	]
	preview = build_preview(
		products,
		[],
		{"SKU-1": {"item_code": "SKU-1", "item_name": "One", "disabled": 0, "has_variants": 0, "is_sales_item": 1}},
	)
	preview.update({"store": "S", "truncated": False, "cached_on": "now"})
	return preview


def run_confirm(preview, selections, token):
	with (
		patch.object(mapping_api, "_require_store", return_value="S"),
		patch.object(mapping_api, "_write_lock", return_value=contextlib.nullcontext()),
		patch.object(mapping_api, "_load_preview", return_value=preview),
		patch.object(mapping_api, "_insert_mappings", return_value=[{"name": "MAP-1", "item_code": "SKU-1"}]),
	):
		return mapping_api.confirm_exact_mappings("S", selections, token)


def test_confirm_accepts_only_selected_ready_row_with_matching_token():
	preview = ready_preview()
	selection = {"product_id": "1", "variant_id": "1-1", "item_code": "SKU-1", "sku": "SKU-1"}
	result = run_confirm(preview, [selection], preview["preview_token"])
	assert result["created"] == 1
	assert result["mappings"][0]["name"] == "MAP-1"


def test_confirm_rejects_stale_token_and_conflict_row():
	preview = ready_preview()
	selection = {"product_id": "1", "variant_id": "1-1", "item_code": "SKU-1", "sku": "SKU-1"}
	try:
		run_confirm(preview, [selection], "stale")
	except ValidationError as exc:
		assert "changed since the scan" in str(exc)
	else:
		raise AssertionError("stale preview token must be refused")
	preview["rows"][0].update(category="conflict", selectable=False, reason="Conflict")
	try:
		run_confirm(preview, [selection], preview["preview_token"])
	except ValidationError:
		pass
	else:
		raise AssertionError("conflict row must not be bulk confirmed")


def test_confirm_rejects_truncated_catalogue():
	preview = ready_preview()
	preview["truncated"] = True
	selection = {"product_id": "1", "variant_id": "1-1", "item_code": "SKU-1", "sku": "SKU-1"}
	try:
		run_confirm(preview, [selection], preview["preview_token"])
	except ValidationError as exc:
		assert "truncated" in str(exc).lower()
	else:
		raise AssertionError("truncated catalogue must not bulk confirm")


def test_manual_mapping_never_replaces_another_item():
	preview = ready_preview()
	row = preview["rows"][0]
	row.update(category="mapped", selectable=False, mapping_name="MAP-9", mapped_item="ERP-OTHER")
	with (
		patch.object(mapping_api, "_require_store", return_value="S"),
		patch.object(mapping_api, "_write_lock", return_value=contextlib.nullcontext()),
		patch.object(mapping_api, "_load_preview", return_value=preview),
	):
		try:
			mapping_api.confirm_manual_mapping("S", "1", "1-1", "SKU-1", "SKU-1")
		except ValidationError as exc:
			assert "already mapped" in str(exc).lower()
		else:
			raise AssertionError("manual mapping must not overwrite another item")
		# Re-confirming the same owner is a no-op.
		result = mapping_api.confirm_manual_mapping("S", "1", "1-1", "ERP-OTHER", "SKU-1")
		assert result["already_mapped"] is True
		assert result["created"] == 0


class FakeDoc:
	def __init__(self, payload):
		self.__dict__.update(payload)
		self.name = "MAP-NEW"
		self.flags = SimpleNamespace()

	def insert(self, ignore_permissions=False):
		return self


class FakeDb:
	def __init__(self, existing_for=None):
		self.existing_for = existing_for or set()
		self.commits = 0
		self.rollbacks = 0
		self.inserted = []

	def get_value(self, doctype, filters, fields=None, as_dict=False):
		if doctype == "Item":
			return {
				"name": filters,
				"disabled": 0,
				"has_variants": 0,
				"variant_of": "",
				"is_sales_item": 1,
			}
		if doctype == mapping_api.ITEM_MAP_DOCTYPE:
			product = filters.get("product_id")
			variant = filters.get("variant_id")
			if (product, variant) in self.existing_for:
				return "MAP-EXISTING" if fields == "name" else {"name": "MAP-EXISTING", "item_code": "WRONG"}
			return None
		return None

	def commit(self):
		self.commits += 1

	def rollback(self):
		self.rollbacks += 1


def test_batch_insert_is_single_transaction_and_rolls_back_on_conflict():
	db = FakeDb(existing_for={("2", "2-1")})
	rows = [
		{"product_id": "1", "variant_id": "1-1", "item_code": "SKU-1", "sku": "SKU-1"},
		{"product_id": "2", "variant_id": "2-1", "item_code": "SKU-2", "sku": "SKU-2"},
	]
	with (
		patch.object(mapping_api.frappe, "db", db),
		patch.object(mapping_api.frappe, "get_doc", side_effect=lambda payload: FakeDoc(payload)),
	):
		try:
			mapping_api._insert_mappings("S", rows)
		except ValueError as exc:
			assert "Mapping changed" in str(exc)
		else:
			raise AssertionError("conflicting second row must refuse the batch")
	assert db.rollbacks == 1
	assert db.commits == 0
