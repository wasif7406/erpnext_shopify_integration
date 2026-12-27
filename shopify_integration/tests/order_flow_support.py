"""An isolated, frappe-free environment for the order-flow orchestration tests.

The production modules import Frappe at module scope.  These tests install a
small shim and mock the surrounding modules *only while a test runs*; the
original ``sys.modules`` entries are restored afterwards so other Shopify tests
never observe the shim.
"""

from contextlib import contextmanager, nullcontext
import datetime as _dt
import importlib
from pathlib import Path
import sys
import types
from types import SimpleNamespace


def _module(name, **attrs):
	module = types.ModuleType(name)
	module.__dict__.update(attrs)
	return module


class RecordingDB:
	def __init__(self):
		self.events = []
		self.values = {}

	def commit(self):
		self.events.append(("commit",))

	def rollback(self):
		self.events.append(("rollback",))

	def exists(self, *args, **kwargs):
		return False

	def get_value(self, *args, **kwargs):
		key = (args[0], args[1], args[2] if len(args) > 2 else None)
		return self.values.get(key)

	def set_value(self, *args, **kwargs):
		self.events.append(("set_value", args, kwargs))

	def count(self, *args, **kwargs):
		return 0


@contextmanager
def _filelock(*args, **kwargs):
	yield


def _fake_now():
	return _dt.datetime(2026, 12, 28, 12, 0, 0)


def _site_datetime(value):
	if not value:
		return None
	parsed = _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
	return parsed.replace(tzinfo=None)


def _install():
	root = Path(__file__).resolve().parents[2]
	if str(root) not in sys.path:
		sys.path.insert(0, str(root))

	frappe = _module("frappe")
	frappe.__path__ = []
	frappe._dict = dict
	frappe.session = SimpleNamespace(user="Administrator")
	frappe.get_traceback = lambda: "traceback"
	frappe.has_permission = lambda *args, **kwargs: True
	frappe.whitelist = lambda *args, **kwargs: (lambda fn: fn)
	db = RecordingDB()
	frappe.db = db

	def missing_get_doc(*args, **kwargs):
		raise AssertionError(f"unexpected frappe.get_doc call: {args!r}")

	frappe.get_doc = missing_get_doc
	frappe.get_all = lambda *args, **kwargs: []
	frappe.new_doc = lambda *args, **kwargs: (_ for _ in ()).throw(
		AssertionError("unexpected frappe.new_doc call")
	)
	frappe.throw = lambda message, *args, **kwargs: (_ for _ in ()).throw(RuntimeError(str(message)))

	utils_pkg = _module(
		"frappe.utils",
		flt=lambda value: float(value or 0),
		cint=lambda value: int(value or 0),
		get_datetime=lambda value: value if isinstance(value, _dt.datetime) else _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")),
		get_system_timezone=lambda: "Asia/Karachi",
		now_datetime=_fake_now,
		nowdate=lambda: _dt.date(2026, 12, 28),
		now=lambda: "2026-12-28 12:00:00",
		add_to_date=lambda value, **kwargs: value,
	)
	utils_pkg.__path__ = []
	synchronization = _module(
		"frappe.utils.synchronization",
		filelock=_filelock,
		LockTimeoutError=type("LockTimeoutError", (Exception,), {}),
	)
	frappe.utils = utils_pkg
	sys.modules["frappe"] = frappe
	sys.modules["frappe.utils"] = utils_pkg
	sys.modules["frappe.utils.synchronization"] = synchronization

	# The pure helper modules import cleanly; the surrounding app modules are
	# deferred to explicit test doubles.
	for name in (
		"shopify_integration.order",
		"shopify_integration.order_policy",
		"shopify_integration.retry",
		"shopify_integration.client",
		"shopify_integration.config",
		"shopify_integration.customer",
		"shopify_integration.product",
		"shopify_integration.taxes",
		"shopify_integration.utils",
		"shopify_integration.refund",
	):
		sys.modules.pop(name, None)

	# Stub the nested doctype import used by order_policy.
	doctype_pkg = "shopify_integration.shopify_integration"
	for name in (
		doctype_pkg,
		doctype_pkg + ".doctype",
		doctype_pkg + ".doctype.shopify_order_sync_record",
		doctype_pkg + ".doctype.shopify_order_sync_record.shopify_order_sync_record",
	):
		sys.modules[name] = _module(name)
	sys.modules[doctype_pkg + ".doctype.shopify_order_sync_record.shopify_order_sync_record"]._WRITE = object()

	# Stub the modules that import Frappe only for side effects.
	client = _module("shopify_integration.client", ShopifyClient=object, RequestBudget=object)
	config = _module(
		"shopify_integration.config",
		StoreConfig=object,
		config=lambda store=None: None,
		cost_center_for=lambda cfg, company_cfg: "Cost Center - Test",
		naming_series=lambda company_cfg, kind: "SO-",
	)
	customer = _module(
		"shopify_integration.customer",
		ensure_customer=lambda *args, **kwargs: None,
		find_customer=lambda *args, **kwargs: None,
	)
	product = _module("shopify_integration.product", ensure_items=lambda *args, **kwargs: [])
	taxes = _module(
		"shopify_integration.taxes",
		get_dummy_price_list=lambda: "Standard Selling",
		get_dummy_tax_category=lambda: None,
		get_order_taxes=lambda *args, **kwargs: [],
	)

	class Run:
		def __init__(self, *args, **kwargs):
			self.counters = {}
			self.budget = None
			self.failures = []
			self.notes = []

		def __enter__(self):
			return self

		def __exit__(self, *args):
			return False

		def bump(self, key, amount=1):
			self.counters[key] = self.counters.get(key, 0) + amount

		def fail(self, *args, **kwargs):
			self.failures.append(args)

		def note(self, text):
			self.notes.append(text)

	app_utils = _module(
		"shopify_integration.utils",
		Run=Run,
		log_error=lambda *args, **kwargs: None,
		money=lambda value: round(float(value or 0), 2),
		now=lambda: "2026-12-28 12:00:00",
		set_values=lambda *args, **kwargs: None,
		site_datetime=_site_datetime,
		claim_field=lambda *args, **kwargs: True,
		has_any_field=lambda *args, **kwargs: False,
	)

	retry = _module(
		"shopify_integration.retry",
		resolve=lambda *args, **kwargs: None,
		remember=lambda *args, **kwargs: None,
	)
	refund = _module("shopify_integration.refund", sync_refunds=lambda *args, **kwargs: [])

	for name, module in {
		"shopify_integration.client": client,
		"shopify_integration.config": config,
		"shopify_integration.customer": customer,
		"shopify_integration.product": product,
		"shopify_integration.taxes": taxes,
		"shopify_integration.utils": app_utils,
		"shopify_integration.retry": retry,
		"shopify_integration.refund": refund,
	}.items():
		sys.modules[name] = module

	# Real pure rules and the real order-policy module (which provides the
	# notification and optimistic-lock behaviour under test).
	for name in (
		"shopify_integration.constants",
		"shopify_integration.exceptions",
		"shopify_integration.payloads",
		"shopify_integration.order_rules",
		"shopify_integration.order_money",
		"shopify_integration.customer_quality",
	):
		sys.modules.pop(name, None)
	importlib.import_module("shopify_integration.constants")
	importlib.import_module("shopify_integration.exceptions")
	importlib.import_module("shopify_integration.payloads")
	importlib.import_module("shopify_integration.order_rules")
	importlib.import_module("shopify_integration.order_money")
	importlib.import_module("shopify_integration.customer_quality")
	policy = importlib.import_module("shopify_integration.order_policy")
	order = importlib.import_module("shopify_integration.order")
	return SimpleNamespace(
		order=order,
		policy=policy,
		frappe=frappe,
		db=db,
		config=config,
		client=client,
		customer=customer,
		product=product,
		taxes=taxes,
		utils=app_utils,
		retry=retry,
		refund=refund,
	)


@contextmanager
def isolated_order_environment():
	before = dict(sys.modules)
	try:
		yield _install()
	finally:
		for name in list(sys.modules):
			if name.startswith("frappe") or name.startswith("shopify_integration"):
				if name in before:
					sys.modules[name] = before[name]
				else:
					del sys.modules[name]
