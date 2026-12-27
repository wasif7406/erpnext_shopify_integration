"""Customers, addresses and contacts pulled from Shopify orders.

A `Customer` is global in ERPNext, so one Shopify customer can serve several
companies; the store-specific link is `Shopify Customer Map` (one row per
store), which also lets two stores with colliding customer ids coexist. The
legacy `Customer.shopify_customer_id` field is kept up to date for reports but
is only trusted for the store that predates this app.
"""

import json

import frappe
from frappe import _
from frappe.utils import cint

from .config import StoreConfig, legacy_store_name
from .customer_quality import (
	address_matches_payload,
	normalize_pakistan_phone,
	order_warnings,
	phone_quality,
)
from .constants import (
	ADDRESS_ID_FIELD,
	CONSENT_SUBSCRIBED,
	CONSENT_UNSUBSCRIBED,
	CUSTOMER_ID_FIELD,
	CUSTOMER_MAP_DOCTYPE,
	MARKETING_CONSENT_FIELD,
	MARKETING_CONSENT_ON_FIELD,
	MARKETING_CUSTOMER_FIELD,
	MARKETING_OPT_IN_LEVEL_FIELD,
	MARKETING_SOURCE_FIELD,
	MARKETING_UNSUBSCRIBE_SOURCE,
)
from .exceptions import ShopifyRetryableError
from .payloads import consent_from_payload
from .utils import log_error


# ---------------------------------------------------------------------------
# Phone / history helpers
# ---------------------------------------------------------------------------
def _raw_order_phone(payload, order, *, include_shipping=False):
	payload = payload or {}
	order = order or {}
	customer = order.get("customer") or {}
	raw = payload.get("phone") or customer.get("phone") or order.get("phone")
	if not raw and include_shipping:
		raw = (order.get("shipping_address") or {}).get("phone")
	return raw


def _stored_phone(raw):
	"""Normalize a valid Pakistan number; keep an invalid original verbatim."""
	info = phone_quality(raw)
	if info["valid"]:
		return info["normalized"], info
	if info["original"]:
		return info["original"].strip(), info
	return "", info


def _comment_history(doc, text):
	if not doc or not text or not hasattr(doc, "add_comment"):
		return
	try:
		doc.add_comment(text=text)
	except Exception:
		# An audit comment must not stop an order. The normalized value is still
		# stored and the caller can surface quality warnings separately.
		pass


def _record_original_phone(doc, raw, normalized, source):
	if not raw or not normalized:
		return
	original = str(raw)
	if original.strip() == normalized:
		return
	_comment_history(doc, f"Shopify original phone ({source}): {original}")


def _note_warnings(run, warnings):
	if not run:
		return
	for warning in warnings or []:
		try:
			run.note(warning)
		except Exception:
			pass


def _sync_existing_phone(customer, payload, order, run=None):
	raw = _raw_order_phone(payload, order)
	info = phone_quality(raw)
	if not info["valid"]:
		return
	current = str(customer.get("mobile_no") or "").strip()
	if not current:
		frappe.db.set_value(
			"Customer", customer.name, "mobile_no", info["normalized"], update_modified=False
		)
		_record_original_phone(customer, raw, info["normalized"], "customer")
		return
	current_info = phone_quality(current)
	if current_info["valid"] and current_info["normalized"] != info["normalized"]:
		message = (
			f"Customer {customer.name} phone {current_info['normalized']} differs from Shopify "
			f"{info['normalized']}; the existing number was kept for review."
		)
		_note_warnings(run, [message])
	elif current_info["valid"] and current != info["normalized"]:
		frappe.db.set_value(
			"Customer", customer.name, "mobile_no", info["normalized"], update_modified=False
		)
		_comment_history(customer, f"Shopify previous stored phone: {current}")
		_record_original_phone(customer, raw, info["normalized"], "customer")


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------
def find_customer(
	cfg: StoreConfig, shopify_customer_id, payload: dict | None = None, warnings: list | None = None
):
	if shopify_customer_id:
		name = frappe.db.get_value(
			CUSTOMER_MAP_DOCTYPE,
			{"store": cfg.name, "shopify_customer_id": str(shopify_customer_id)},
			"customer",
		)
		if name:
			return frappe.get_doc("Customer", name)

		# Backward compatibility with rows created by the legacy connector.
		if legacy_store_name() == cfg.name:
			name = frappe.db.get_value("Customer", {CUSTOMER_ID_FIELD: str(shopify_customer_id)}, "name")
			if name:
				_remember_customer(cfg, shopify_customer_id, name)
				return frappe.get_doc("Customer", name)

	# The historical import created ~1,100 customers without a Shopify id, so a
	# Shopify id alone is not enough: match the same person by email and
	# normalized phone, or by exact name only when both are absent.  Ambiguous
	# matches are reported, never merged into an arbitrary first customer.
	if payload:
		return _find_by_identity(cfg, shopify_customer_id, payload, warnings=warnings)
	return None


def _customers_matching_email(email: str) -> set[str]:
	names = set()
	rows = frappe.db.sql(
		"""
		select name from `tabCustomer`
		where lower(ifnull(email_id, '')) = %s
		order by creation asc
		""",
		(email.lower(),),
	)
	names.update(row[0] for row in rows or [] if row and row[0])
	rows = frappe.db.sql(
		"""
		select dl.link_name
		from `tabContact Email` ce
		join `tabDynamic Link` dl on dl.parent = ce.parent and dl.parenttype = 'Contact'
		where lower(ce.email_id) = %s and dl.link_doctype = 'Customer'
		order by dl.creation asc
		""",
		(email.lower(),),
	)
	names.update(row[0] for row in rows or [] if row and row[0])
	return names


def _customers_matching_phone(canonical: str) -> set[str]:
	names = set()
	# Compare a short suffix in SQL, then normalize every candidate in Python.
	# Nine digits works for both 10-digit mobiles and 9-digit landlines; a
	# 10-digit SQL suffix would drop the 9 of +92 on the shorter number.
	last9 = canonical.lstrip("+")[-9:]
	rows = frappe.db.sql(
		"""
		select name, mobile_no from `tabCustomer`
		where right(regexp_replace(ifnull(mobile_no, ''), '[^0-9]', ''), 9) = %s
		order by creation asc
		""",
		(last9,),
	)
	for row in rows or []:
		if normalize_pakistan_phone(row[1]) == canonical:
			names.add(row[0])
	rows = frappe.db.sql(
		"""
		select dl.link_name, cp.phone
		from `tabContact Phone` cp
		join `tabDynamic Link` dl on dl.parent = cp.parent and dl.parenttype = 'Contact'
		where right(regexp_replace(ifnull(cp.phone, ''), '[^0-9]', ''), 9) = %s
		  and dl.link_doctype = 'Customer'
		order by dl.creation asc
		""",
		(last9,),
	)
	for row in rows or []:
		if normalize_pakistan_phone(row[1]) == canonical:
			names.add(row[0])
	return names


def _find_by_identity(
	cfg: StoreConfig, shopify_customer_id, payload: dict, warnings: list | None = None
):
	email = (payload.get("email") or "").strip().lower()
	raw_phone = payload.get("phone") or (payload.get("default_address") or {}).get("phone")
	phone = normalize_pakistan_phone(raw_phone)
	has_phone = bool(str(raw_phone or "").strip())
	name = " ".join(
		part for part in ((payload.get("first_name") or "").strip(), (payload.get("last_name") or "").strip()) if part
	).strip()

	candidates: set[str] = set()
	if email:
		candidates.update(_customers_matching_email(email))
	if phone:
		candidates.update(_customers_matching_phone(phone))
	if not candidates and name and not email and not has_phone:
		rows = frappe.get_all("Customer", filters={"customer_name": name}, pluck="name", limit=5)
		if len(rows) == 1:
			candidates.add(rows[0])
		elif len(rows) > 1:
			message = (
				f"Multiple Customers have the name {name!r}; not choosing one automatically."
			)
			if warnings is not None:
				warnings.append(message)
			log_error("Shopify: duplicate customer candidates", message)
			return None

	if len(candidates) > 1:
		names = ", ".join(sorted(candidates))
		message = (
			f"Shopify customer {shopify_customer_id or '(guest)'} matches multiple existing "
			f"Customers ({names}); they were not merged or linked automatically. Review the "
			"customer records before posting this order."
		)
		if warnings is not None:
			warnings.append(message)
		log_error(
			"Shopify: duplicate customer candidates",
			f"{cfg.name} / {shopify_customer_id or '(guest)'}: {message}",
		)
		return None
	if not candidates:
		return None

	candidate = next(iter(candidates))
	_remember_customer(cfg, shopify_customer_id, candidate) if shopify_customer_id else None
	if shopify_customer_id:
		current = frappe.db.get_value("Customer", candidate, CUSTOMER_ID_FIELD)
		if not current:
			frappe.db.set_value(
				"Customer", candidate, CUSTOMER_ID_FIELD, str(shopify_customer_id), update_modified=False
			)
	return frappe.get_doc("Customer", candidate)


def _remember_customer(cfg: StoreConfig, shopify_customer_id, customer):
	existing = frappe.db.get_value(
		CUSTOMER_MAP_DOCTYPE,
		{"store": cfg.name, "shopify_customer_id": str(shopify_customer_id)},
		"name",
	)
	if existing:
		return
	try:
		frappe.get_doc(
			{
				"doctype": CUSTOMER_MAP_DOCTYPE,
				"store": cfg.name,
				"shopify_customer_id": str(shopify_customer_id),
				"customer": customer,
			}
		).insert(ignore_permissions=True, ignore_mandatory=True)
	except frappe.UniqueValidationError:
		# Another worker inserted the same (store, customer id) row first; the
		# unique index is the source of truth.
		frappe.db.rollback()
	except Exception:
		frappe.db.rollback()
		raise


# ---------------------------------------------------------------------------
# Pull
# ---------------------------------------------------------------------------
def ensure_customer(cfg: StoreConfig, company_cfg, order: dict, run=None):
	"""Return the ERPNext Customer for a Shopify order, creating it if needed."""
	customer_payload = order.get("customer") or {}
	shopify_customer_id = customer_payload.get("id") or _fallback_customer_id(order)

	# Two different orders of the same customer can be imported concurrently;
	# one short lock per customer avoids duplicate Customer masters.
	if shopify_customer_id:
		import time

		from frappe.utils.synchronization import LockTimeoutError, filelock

		for attempt in range(3):
			try:
				with filelock(f"shopify-customer-{cfg.name}-{shopify_customer_id}", timeout=10):
					return _ensure_customer_locked(
						cfg, company_cfg, order, customer_payload, shopify_customer_id, run
					)
			except LockTimeoutError:
				# Never fall through unlocked: wait, then retry. Running the
				# unlocked path is exactly how duplicate masters appear.
				time.sleep(0.5 * (attempt + 1))

		# The holder may have created it while we waited.
		existing = find_customer(cfg, shopify_customer_id, payload=customer_payload)
		if existing:
			return existing
		_note_warnings(run, order_warnings(order))
		raise ShopifyRetryableError(
			f"Customer {shopify_customer_id} is locked by another worker; the order will be retried."
		)

	return _ensure_customer_locked(cfg, company_cfg, order, customer_payload, shopify_customer_id, run)


def _ensure_customer_locked(cfg, company_cfg, order, customer_payload, shopify_customer_id, run=None):
	lookup_warnings: list[str] = []
	_note_warnings(run, order_warnings(order))
	existing = find_customer(
		cfg, shopify_customer_id, payload=customer_payload, warnings=lookup_warnings
	)
	_note_warnings(run, lookup_warnings)

	if existing:
		if cfg.pull_customers:
			_sync_existing_phone(existing, customer_payload, order, run=run)
			update_addresses(cfg, existing, order)
		# Consent is not frozen at contact creation: a customer can subscribe or
		# unsubscribe long after their first order, and only a fresh payload
		# knows about it.
		sync_marketing_consent(cfg, existing, customer_payload, run=run)
		return existing

	if not shopify_customer_id:
		# Guest checkout: use the configured default customer, else a per-store guest.
		if company_cfg.default_customer:
			return frappe.get_doc("Customer", company_cfg.default_customer)
		shopify_customer_id = f"guest-{order.get('id')}"

	customer = create_customer(cfg, company_cfg, customer_payload, order, shopify_customer_id)
	if run:
		run.bump("customers_created")
	_remember_customer(cfg, shopify_customer_id, customer.name)

	if cfg.pull_customers:
		update_addresses(cfg, customer, order)
		ensure_contact(cfg, customer, customer_payload)
	sync_marketing_consent(cfg, customer, customer_payload, run=run)
	return customer


def _fallback_customer_id(order):
	email = ((order.get("customer") or {}).get("email")) or order.get("email")
	phone = ((order.get("customer") or {}).get("phone")) or order.get("phone")
	canonical = normalize_pakistan_phone(phone)
	return f"email:{email}" if email else (f"phone:{canonical or str(phone).strip()}" if phone else None)


def create_customer(cfg: StoreConfig, company_cfg, payload, order, shopify_customer_id):
	customer_name = " ".join(
		part for part in ((payload.get("first_name") or "").strip(), (payload.get("last_name") or "").strip()) if part
	).strip()
	if not customer_name:
		customer_name = payload.get("email") or order.get("email") or f"Shopify Customer {shopify_customer_id}"
	customer_name = _unique_customer_name(customer_name, shopify_customer_id)

	raw_phone = _raw_order_phone(payload, order, include_shipping=True)
	stored_phone, phone_info = _stored_phone(raw_phone)
	customer = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": customer_name[:140],
			"customer_type": "Individual",
			"customer_group": _customer_group(company_cfg.customer_group),
			"territory": _root_territory(),
			CUSTOMER_ID_FIELD: str(shopify_customer_id),
			"email_id": payload.get("email") or order.get("email"),
			"mobile_no": stored_phone,
		}
	)
	customer.flags.ignore_mandatory = True
	customer.insert(ignore_permissions=True, ignore_mandatory=True)
	_record_original_phone(customer, raw_phone, phone_info.get("normalized") or "", "customer")
	return customer


def _unique_customer_name(name, shopify_customer_id):
	if not frappe.db.exists("Customer", {"customer_name": name}):
		return name
	# Same person can legitimately be several Shopify customers (different
	# stores); keep the names distinct instead of failing the order.
	suffix = f" ({shopify_customer_id})"
	return (name[: 140 - len(suffix)] + suffix).strip()


def _customer_group(preferred=None):
	if preferred and frappe.db.exists("Customer Group", preferred):
		return preferred
	return "Individual" if frappe.db.exists("Customer Group", "Individual") else _root_of("Customer Group")


def _root_territory():
	return _root_of("Territory")


def _root_of(doctype):
	try:
		from frappe.utils.nestedset import get_root_of

		return get_root_of(doctype)
	except Exception:
		return None


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------
def _has_address_content(payload):
	return any(
		str(payload.get(key) or "").strip()
		for key in ("address1", "address2", "city", "zip", "phone")
	)


def _address_matches_payload(address, payload):
	"""Compatibility wrapper around the pure quality helper."""
	return address_matches_payload(address, payload)


def _customer_address_rows(customer_name, address_id=None):
	"""Addresses currently linked to this customer, optional Shopify id filter."""
	params = [customer_name]
	id_clause = ""
	if address_id not in (None, ""):
		id_clause = f"and ifnull(a.`{ADDRESS_ID_FIELD}`, '') = %s"
		params.append(str(address_id))
	rows = frappe.db.sql(
		f"""
		select distinct a.name, a.creation, a.address_line1, a.address_line2, a.city,
		       a.pincode, a.phone, a.address_type,
		       a.`{ADDRESS_ID_FIELD}` as shopify_address_id
		from `tabAddress` a
		join `tabDynamic Link` dl
		  on dl.parent = a.name and dl.parenttype = 'Address'
		where dl.link_doctype = 'Customer' and dl.link_name = %s
		  {id_clause}
		order by a.creation desc
		limit 100
		""",
		tuple(params),
		as_dict=True,
	)
	return list(rows or [])


def address_for_order(customer, order, address_type="Shipping"):
	"""Return the customer-linked Address matching this order's current address.

	Shopify often sends shipping addresses without an address id.  In that case
	the match is by *pure address content plus the customer link* (never by an
	unrelated newest address).  When an id is present it must also match.
	Returns ``None`` when there is no safe match.
	"""
	shipping = order.get("shipping_address") or {}
	billing = order.get("billing_address") or shipping
	payload = shipping if address_type == "Shipping" else (billing or shipping)
	if not payload:
		return None
	customer_name = getattr(customer, "name", None) or (customer or {}).get("name")
	if not customer_name:
		return None
	address_id = payload.get("id")
	for row in _customer_address_rows(customer_name, address_id):
		if address_matches_payload(row, payload):
			return row.get("name")
	return None


def _address_in_use(address_name):
	"""True when a submitted/draft business document already uses this Address.

	An Address is a shared snapshot: rewriting it would silently change the
	address printed on an earlier booked Sales Order, Delivery Note or Invoice.
	If the schema cannot be checked, fail closed and keep the old snapshot.
	"""
	if not address_name:
		return False
	for doctype in ("Sales Order", "Delivery Note", "Sales Invoice"):
		try:
			fields = [
				field
				for field in ("customer_address", "shipping_address_name")
				if frappe.db.has_column(doctype, field)
			]
		except Exception:
			fields = ["customer_address", "shipping_address_name"]
		if not fields:
			continue
		where = " or ".join(f"ifnull({field}, '') = %s" for field in fields)
		try:
			rows = frappe.db.sql(
				f"""
				select name from `tab{doctype}`
				where ifnull(docstatus, 0) < 2
				  and ({where})
				limit 1
				""",
				tuple([address_name] * len(fields)),
			)
		except Exception:
			return True
		if rows:
			return True
	return False


def update_addresses(cfg: StoreConfig, customer, order: dict):
	shipping = order.get("shipping_address") or {}
	billing = order.get("billing_address") or shipping

	if billing and _has_address_content(billing):
		upsert_address(cfg, customer, billing, "Billing", order)
	if shipping and _has_address_content(shipping):
		upsert_address(cfg, customer, shipping, "Shipping", order)


def _address_raw_phone(payload, order):
	return _raw_order_phone(payload, order, include_shipping=True)


def upsert_address(cfg: StoreConfig, customer, address_payload, address_type, order):
	if not address_payload or not _has_address_content(address_payload):
		return None

	address_id = address_payload.get("id")
	values = _address_values(address_payload, customer, address_type, order)
	raw_phone = _address_raw_phone(address_payload, order)
	phone_info = phone_quality(raw_phone)
	rows = _customer_address_rows(customer.name, address_id)

	# Pure content + customer dedup works for id-less addresses too. If the
	# current address is already stored for this customer, reuse it untouched;
	# this never rewrites a snapshot referenced by a booked order.
	for row in rows:
		if address_matches_payload(row, address_payload):
			return frappe.get_doc("Address", row.get("name"))

	existing = None
	if address_id:
		# Only reuse a row that belongs to this customer, is not used by a
		# booked document, and is therefore safe to update in place. Older
		# snapshots remain untouched.
		for row in rows:
			if not _address_in_use(row.get("name")):
				existing = frappe.get_doc("Address", row.get("name"))
				break

	if existing:
		changed = {}
		for key, value in values.items():
			if key in ("address_title", "address_type"):
				continue
			if value in (None, "") or str(existing.get(key) or "") == str(value):
				continue
			changed[key] = value
		if changed:
			previous = {key: existing.get(key) for key in changed}
			_comment_history(
				existing,
				f"Shopify address {address_id or '(no id)'} changed; previous: "
				f"{json.dumps(previous, default=str)}",
			)
			for key, value in changed.items():
				setattr(existing, key, value)
			existing.flags.ignore_mandatory = True
			existing.save(ignore_permissions=True)
			_record_original_phone(
				existing, raw_phone, phone_info.get("normalized") or "", f"{address_type} address"
			)
		return existing

	address = frappe.get_doc(
		{
			"doctype": "Address",
			**values,
			ADDRESS_ID_FIELD: str(address_id or ""),
			"links": [{"link_doctype": "Customer", "link_name": customer.name}],
		}
	)
	address.flags.ignore_mandatory = True
	address.insert(ignore_permissions=True, ignore_mandatory=True)
	if rows:
		retained = ", ".join(str(row.get("name")) for row in rows[:10])
		_comment_history(
			address,
			f"Shopify address {address_id or '(no id)'} is a new snapshot; "
			f"previous customer address snapshot(s) retained: {retained}",
		)
	_record_original_phone(
		address, raw_phone, phone_info.get("normalized") or "", f"{address_type} address"
	)
	return address


def _address_values(payload, customer, address_type, order):
	country = _country(payload.get("country") or payload.get("country_code"))
	raw_phone = _address_raw_phone(payload, order)
	stored_phone, _ = _stored_phone(raw_phone)
	line1 = str(payload.get("address1") or payload.get("address2") or "").strip()
	line2 = str(payload.get("address2") or "").strip() if str(payload.get("address1") or "").strip() else ""
	return {
		"address_title": customer.customer_name or customer.name,
		"address_type": address_type,
		"address_line1": line1,
		"address_line2": line2,
		"city": str(payload.get("city") or "").strip(),
		"state": payload.get("province") or payload.get("province_code"),
		"pincode": payload.get("zip"),
		"country": country,
		"email_id": (order.get("customer") or {}).get("email") or order.get("email"),
		"phone": stored_phone,
		"is_shipping_address": 1 if address_type == "Shipping" else 0,
		"is_primary_address": 1 if address_type == "Billing" else 0,
	}


def _address_linked_to(address: str, customer: str) -> bool:
	return bool(
		frappe.db.sql(
			"""
			select 1 from `tabDynamic Link`
			where parent = %s and parenttype = 'Address'
			  and link_doctype = 'Customer' and link_name = %s
			limit 1
			""",
			(address, customer),
		)
	)


def _country(value):
	value = (value or "").strip()
	if value and frappe.db.exists("Country", value):
		return value
	# Shopify may send a two-letter code.
	by_code = frappe.db.get_value("Country", {"code": value.upper()}, "name") if value else None
	if by_code:
		return by_code

	default = "Pakistan"
	for doctype, fieldname in (
		("Global Defaults", "country"),
		("Global Defaults", "default_country"),
		("System Settings", "country"),
	):
		try:
			default = frappe.db.get_single_value(doctype, fieldname) or default
		except Exception:
			continue
	return default if frappe.db.exists("Country", default) else None


# ---------------------------------------------------------------------------
# Contact
# ---------------------------------------------------------------------------
def ensure_contact(cfg: StoreConfig, customer, payload: dict):
	email = (payload.get("email") or "").strip()
	raw_phone = payload.get("phone")
	stored_phone, phone_info = _stored_phone(raw_phone)
	phone = stored_phone
	if not email and not phone:
		return None

	if _has_contact(customer.name):
		return None

	contact = frappe.get_doc(
		{
			"doctype": "Contact",
			"first_name": (payload.get("first_name") or customer.customer_name or "Shopify")[:140],
			"last_name": payload.get("last_name") or "",
			"status": "Passive",
			"unsubscribed": 0 if cint(payload.get("accepts_marketing")) else 1,
			"links": [{"link_doctype": "Customer", "link_name": customer.name}],
		}
	)
	if email:
		contact.append("email_ids", {"email_id": email, "is_primary": 1})
	if phone:
		contact.append("phone_nos", {"phone": phone, "is_primary_phone": 1})
	contact.flags.ignore_mandatory = True
	contact.insert(ignore_permissions=True, ignore_mandatory=True)
	_record_original_phone(contact, raw_phone, phone_info.get("normalized") or "", "contact")
	return contact


def _has_contact(customer: str) -> bool:
	rows = frappe.db.sql(
		"""
		select 1 from `tabDynamic Link`
		where link_doctype = 'Customer' and link_name = %s and parenttype = 'Contact'
		limit 1
		""",
		(customer,),
	)
	return bool(rows)


# ---------------------------------------------------------------------------
# Marketing consent
# ---------------------------------------------------------------------------
def sync_marketing_consent(cfg: StoreConfig, customer, payload: dict, run=None):
	"""Mirror Shopify's marketing consent onto the Customer and the Email Group.

	Called on **every** order sync, not only when a contact is created. The
	original behaviour captured `accepts_marketing` once, at contact creation,
	and then never looked again — so anyone who subscribed or unsubscribed
	after their first order stayed wrong forever.

	Shopify remains the source of truth. This writes only the mirror: the
	`custom_marketing_*` fields, membership of the store's subscriber
	`Email Group`, the global `Email Unsubscribe` block, and the legacy
	`Contact.unsubscribed` flag.

	Returns the stored state, or `None` when the payload carried no consent
	information (or the feature is switched off for this store).
	"""
	if not cfg.sync_marketing_consent:
		return None

	consent = consent_from_payload(payload)
	if consent is None:
		return None

	state = consent["state"]

	if _write_consent_fields(cfg, customer, consent) and run:
		run.bump("consent_updated")

	email = customer_email(customer, payload)

	membership = _sync_group_member(cfg, customer, email, state)
	if membership and run:
		run.bump("subscribers_added" if membership == "added" else "subscribers_removed")

	if _sync_unsubscribe(cfg, email, state) and run:
		run.bump("unsubscribe_written")

	_sync_contact_flag(cfg, customer, state)
	return state


def _write_consent_fields(cfg, customer, consent) -> bool:
	"""Store the mirror on the Customer. True when something actually changed."""
	if cfg.dry_run:
		return False

	meta = frappe.get_meta("Customer")
	values = {
		MARKETING_CONSENT_FIELD: consent["state"],
		MARKETING_CONSENT_ON_FIELD: consent["consent_on"],
		MARKETING_OPT_IN_LEVEL_FIELD: consent["opt_in_level"],
		MARKETING_SOURCE_FIELD: f"Shopify ({cfg.name})",
	}
	values = {field: value for field, value in values.items() if value is not None and meta.has_field(field)}
	if not values:
		# The app is installed but `after_migrate` has not created the fields yet.
		return False

	current = frappe.db.get_value("Customer", customer.name, list(values), as_dict=True) or {}
	changed = {
		field: value for field, value in values.items() if str(current.get(field) or "") != str(value or "")
	}
	if not changed:
		return False

	# `update_modified=False`: consent follows Shopify, so it must not bump the
	# Customer's `modified` timestamp every time an order is re-synced.
	frappe.db.set_value("Customer", customer.name, changed, update_modified=False)
	return True


def customer_email(customer, payload) -> str | None:
	"""The address to put on the list.

	`Customer.email_id` is empty on most of this site's records — the
	historical import left the address on the Contact — so fall through to the
	customer's primary contact address rather than silently skipping them.
	"""
	email = (payload.get("email") or customer.get("email_id") or "").strip()
	if email:
		return email.lower()

	contacts = frappe.get_all(
		"Dynamic Link",
		filters={"link_doctype": "Customer", "link_name": customer.name, "parenttype": "Contact"},
		pluck="parent",
	)
	for contact in contacts:
		email = (
			frappe.db.get_value("Contact Email", {"parent": contact, "is_primary": 1}, "email_id")
			or frappe.db.get_value("Contact Email", {"parent": contact}, "email_id")
			or ""
		).strip()
		if email:
			return email.lower()
	return None


def _sync_group_member(cfg, customer, email, state):
	"""Add or drop the address in the store's subscriber `Email Group`.

	Rows are only **created** for `Subscribed`. Someone who leaves keeps their
	row with `unsubscribed = 1` rather than being deleted, so the history (and
	the link to the Customer) survives, and `Newsletter` — which filters on
	`unsubscribed = 0` — will not mail them.
	"""
	group = cfg.marketing_email_group
	if not group or not email or cfg.dry_run:
		return None

	subscribed = 1 if state == CONSENT_SUBSCRIBED else 0
	name = frappe.db.get_value("Email Group Member", {"email_group": group, "email": email}, "name")

	if not name:
		if not subscribed:
			return None
		member = frappe.get_doc(
			{
				"doctype": "Email Group Member",
				"email_group": group,
				"email": email,
				"unsubscribed": 0,
			}
		)
		if frappe.get_meta("Email Group Member").has_field(MARKETING_CUSTOMER_FIELD):
			member.set(MARKETING_CUSTOMER_FIELD, customer.name)
		member.insert(ignore_permissions=True)
		_refresh_group_total(group)
		return "added"

	if cint(frappe.db.get_value("Email Group Member", name, "unsubscribed")) == 1 - subscribed:
		return None  # already in the wanted state

	frappe.db.set_value(
		"Email Group Member", name, "unsubscribed", 1 - subscribed, update_modified=False
	)
	_refresh_group_total(group)
	return "added" if subscribed else "removed"


def _refresh_group_total(group):
	total = frappe.db.count("Email Group Member", {"email_group": group, "unsubscribed": 0})
	if cint(frappe.db.get_value("Email Group", group, "total_subscribers")) != cint(total):
		frappe.db.set_value("Email Group", group, "total_subscribers", total, update_modified=False)


def _sync_unsubscribe(cfg, email, state):
	"""Block an unsubscribed address globally, and lift only *our* own block.

	A block a human (or an ERPNext unsubscribe link) created is never removed:
	that signal outranks a Shopify checkbox.
	"""
	if not email or cfg.dry_run:
		return None

	existing = frappe.db.get_value(
		"Email Unsubscribe",
		{"email": email},
		["name", "reference_doctype", "reference_name"],
		as_dict=True,
	)

	if state == CONSENT_UNSUBSCRIBED:
		if existing:
			return None
		frappe.get_doc(
			{
				"doctype": "Email Unsubscribe",
				"email": email,
				"global_unsubscribe": 1,
				"reference_doctype": MARKETING_UNSUBSCRIBE_SOURCE,
				"reference_name": cfg.name,
			}
		).insert(ignore_permissions=True)
		return "blocked"

	if (
		existing
		and existing.get("reference_doctype") == MARKETING_UNSUBSCRIBE_SOURCE
		and existing.get("reference_name") == cfg.name
	):
		frappe.delete_doc("Email Unsubscribe", existing.get("name"), ignore_permissions=True, force=True)
		return "unblocked"
	return None


def _sync_contact_flag(cfg, customer, state):
	"""Keep the legacy `Contact.unsubscribed` flag in step with the consent."""
	if cfg.dry_run:
		return

	unsubscribed = 0 if state == CONSENT_SUBSCRIBED else 1
	contacts = frappe.get_all(
		"Dynamic Link",
		filters={"link_doctype": "Customer", "link_name": customer.name, "parenttype": "Contact"},
		pluck="parent",
	)
	for contact in contacts:
		if cint(frappe.db.get_value("Contact", contact, "unsubscribed")) != unsubscribed:
			frappe.db.set_value("Contact", contact, "unsubscribed", unsubscribed, update_modified=False)


# ---------------------------------------------------------------------------
# Push (optional)
# ---------------------------------------------------------------------------
def push_customer(customer, cfg: StoreConfig | None = None):
	"""Create/update the Shopify customer for an ERPNext customer.

	Off by default and intentionally minimal: the connector's job is orders; a
	customer pushed from ERPNext is useful only when an order is created in
	ERPNext first. It is exposed through `api.push_customer`.
	"""
	from .client import ShopifyClient

	cfg = cfg or None
	if not cfg:
		from .config import config

		cfg = config()
	if not cfg.push_enabled:
		frappe.throw(_("ERPNext -> Shopify sync is disabled for this store."))

	client = ShopifyClient(cfg)
	payload = {
		"customer": {
			"first_name": (customer.customer_name or customer.name)[:100],
			"email": customer.email_id,
			"phone": customer.mobile_no,
		}
	}
	response = client.post("customers.json", payload) or {}
	shopify_customer = response.get("customer") or {}
	if shopify_customer.get("id"):
		_remember_customer(cfg, shopify_customer["id"], customer.name)
		frappe.db.set_value(
			"Customer", customer.name, CUSTOMER_ID_FIELD, str(shopify_customer["id"]), update_modified=False
		)
	return shopify_customer
