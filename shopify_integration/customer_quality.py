"""Pure customer/address quality helpers (no Frappe dependency).

These helpers *warn*; they never merge customers, rewrite an address in place
without preserving the old values, or silently discard an original phone
number.  Callers decide whether a warning requires manual review.
"""

from __future__ import annotations

import re
from typing import Any

# Province names and the abbreviations Shopify commonly sends for Pakistan.
_PK_PROVINCES = {
    "punjab": "Punjab",
    "pb": "Punjab",
    "sindh": "Sindh",
    "sd": "Sindh",
    "sind": "Sindh",
    "khyber pakhtunkhwa": "Khyber Pakhtunkhwa",
    "kpk": "Khyber Pakhtunkhwa",
    "kp": "Khyber Pakhtunkhwa",
    "nwfp": "Khyber Pakhtunkhwa",
    "balochistan": "Balochistan",
    "baluchistan": "Balochistan",
    "ba": "Balochistan",
    "islamabad": "Islamabad Capital Territory",
    "islamabad capital territory": "Islamabad Capital Territory",
    "ict": "Islamabad Capital Territory",
    "is": "Islamabad Capital Territory",
    "gilgit baltistan": "Gilgit-Baltistan",
    "gilgit-baltistan": "Gilgit-Baltistan",
    "gb": "Gilgit-Baltistan",
    "azad jammu and kashmir": "Azad Jammu and Kashmir",
    "azad kashmir": "Azad Jammu and Kashmir",
    "ajk": "Azad Jammu and Kashmir",
    "jk": "Azad Jammu and Kashmir",
}

# A useful, deliberately non-exhaustive list for consistency checks.  A city
# outside this list is warned about, never rejected or renamed.
_PK_CITIES = {
    "karachi": ("Karachi", "Sindh"),
    "lahore": ("Lahore", "Punjab"),
    "islamabad": ("Islamabad", "Islamabad Capital Territory"),
    "rawalpindi": ("Rawalpindi", "Punjab"),
    "faisalabad": ("Faisalabad", "Punjab"),
    "multan": ("Multan", "Punjab"),
    "peshawar": ("Peshawar", "Khyber Pakhtunkhwa"),
    "quetta": ("Quetta", "Balochistan"),
    "hyderabad": ("Hyderabad", "Sindh"),
    "sialkot": ("Sialkot", "Punjab"),
    "gujranwala": ("Gujranwala", "Punjab"),
    "sargodha": ("Sargodha", "Punjab"),
    "bahawalpur": ("Bahawalpur", "Punjab"),
    "sahiwal": ("Sahiwal", "Punjab"),
    "jhang": ("Jhang", "Punjab"),
    "sheikhupura": ("Sheikhupura", "Punjab"),
    "mardan": ("Mardan", "Khyber Pakhtunkhwa"),
    "abbottabad": ("Abbottabad", "Khyber Pakhtunkhwa"),
    "mingora": ("Mingora", "Khyber Pakhtunkhwa"),
    "swat": ("Swat", "Khyber Pakhtunkhwa"),
    "sukkur": ("Sukkur", "Sindh"),
    "larkana": ("Larkana", "Sindh"),
    "nawabshah": ("Nawabshah", "Sindh"),
    "mirpur khas": ("Mirpur Khas", "Sindh"),
    "jacobabad": ("Jacobabad", "Sindh"),
    "dera ghazi khan": ("Dera Ghazi Khan", "Punjab"),
    "dera ismail khan": ("Dera Ismail Khan", "Khyber Pakhtunkhwa"),
    "kohat": ("Kohat", "Khyber Pakhtunkhwa"),
    "bannu": ("Bannu", "Khyber Pakhtunkhwa"),
    "chakwal": ("Chakwal", "Punjab"),
    "jhelum": ("Jhelum", "Punjab"),
    "gujrat": ("Gujrat", "Punjab"),
    "kasur": ("Kasur", "Punjab"),
    "okara": ("Okara", "Punjab"),
    "vehari": ("Vehari", "Punjab"),
    "khanewal": ("Khanewal", "Punjab"),
    "lodhran": ("Lodhran", "Punjab"),
    "rahim yar khan": ("Rahim Yar Khan", "Punjab"),
    "muzaffargarh": ("Muzaffargarh", "Punjab"),
    "layyah": ("Layyah", "Punjab"),
    "bhakkar": ("Bhakkar", "Punjab"),
    "khushab": ("Khushab", "Punjab"),
    "mianwali": ("Mianwali", "Punjab"),
    "nowshera": ("Nowshera", "Khyber Pakhtunkhwa"),
    "charsadda": ("Charsadda", "Khyber Pakhtunkhwa"),
    "swabi": ("Swabi", "Khyber Pakhtunkhwa"),
    "haripur": ("Haripur", "Khyber Pakhtunkhwa"),
    "mansehra": ("Mansehra", "Khyber Pakhtunkhwa"),
    "muzaffarabad": ("Muzaffarabad", "Azad Jammu and Kashmir"),
    "rawalakot": ("Rawalakot", "Azad Jammu and Kashmir"),
    "gilgit": ("Gilgit", "Gilgit-Baltistan"),
    "skardu": ("Skardu", "Gilgit-Baltistan"),
    "chitral": ("Chitral", "Khyber Pakhtunkhwa"),
    "gwadar": ("Gwadar", "Balochistan"),
    "turbat": ("Turbat", "Balochistan"),
    "khuzdar": ("Khuzdar", "Balochistan"),
    "hub": ("Hub", "Balochistan"),
    "thatta": ("Thatta", "Sindh"),
    "badin": ("Badin", "Sindh"),
    "jamshoro": ("Jamshoro", "Sindh"),
    "umerkot": ("Umerkot", "Sindh"),
    "dadu": ("Dadu", "Sindh"),
    "ghotki": ("Ghotki", "Sindh"),
    "shikarpur": ("Shikarpur", "Sindh"),
    "khairpur": ("Khairpur", "Sindh"),
    "rajanpur": ("Rajanpur", "Punjab"),
    "taunsa": ("Taunsa", "Punjab"),
    "kot addu": ("Kot Addu", "Punjab"),
    "burewala": ("Burewala", "Punjab"),
    "arifwala": ("Arifwala", "Punjab"),
    "pakpattan": ("Pakpattan", "Punjab"),
    "narowal": ("Narowal", "Punjab"),
    "hafizabad": ("Hafizabad", "Punjab"),
    "mandi bahauddin": ("Mandi Bahauddin", "Punjab"),
    "toba tek singh": ("Toba Tek Singh", "Punjab"),
    "kamalia": ("Kamalia", "Punjab"),
    "gojra": ("Gojra", "Punjab"),
    "samundri": ("Samundri", "Punjab"),
}

_PHONE_CHARS = re.compile(r"^[0-9+().\-\s]+$")
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PLACEHOLDERS = {"address", "unknown", "n/a", "na", "none", "-", "not provided", "null"}


def _text(value: Any) -> str:
	return str(value or "").strip()


def normalize_pakistan_phone(value: Any) -> str:
	"""Return canonical E.164 `+92...` for a Pakistani number, else ``""``.

	Original punctuation, spaces and the caller's original string are *not*
	modified here; use :func:`phone_quality` when the original must be audited.
	Local mobile (`03...`, `3...`), `92...`, `+92...` and `0092...` forms are
	accepted.  Landline numbers with a leading `0` or `92` area code are also
	accepted.  Ambiguous or malformed numbers are not guessed at.
	"""
	original = "" if value is None else str(value)
	text = original.strip()
	if not text or not _PHONE_CHARS.fullmatch(text):
		return ""

	plus = text.startswith("+")
	digits = re.sub(r"\D", "", text)
	if not digits:
		return ""

	if digits.startswith("00"):
		digits = digits[2:]
		prefix = "92"
	elif digits.startswith("92"):
		prefix = "92"
	elif digits.startswith("0"):
		prefix = "0"
	elif plus:
		# A + followed by anything other than Pakistan's country code is not a
		# Pakistani number.
		return ""
	else:
		# A local number typed without a leading zero (Shopify sometimes sends
		# this in a phone field).
		prefix = "local"

	if prefix in ("92", "0"):
		if prefix == "0":
			national = digits[1:]
		else:
			national = digits[2:]
	else:
		national = digits

	if not national:
		return ""
	if national.startswith("3"):
		# Mobile: 3 + 9 digits after the +92 country code.
		if len(national) != 10:
			return ""
	elif not re.fullmatch(r"[2-9]\d{8,9}", national):
		# Landline: area code plus subscriber, 9 or 10 national digits.
		return ""
	return f"+92{national}"


# A shorter alias is useful in callers that already work in a Pakistan context.
normalize_phone = normalize_pakistan_phone


def phone_quality(value: Any) -> dict:
	"""Return structured evidence about a phone value without losing it."""
	original = "" if value is None else str(value)
	text = original.strip()
	normalized = normalize_pakistan_phone(value)
	if not text:
		reason = "phone number is missing"
	elif not _PHONE_CHARS.fullmatch(text):
		reason = "phone contains unsupported characters"
	elif not normalized:
		reason = "phone is not a valid Pakistan number"
	else:
		reason = ""
	return {
		"original": original,
		"normalized": normalized,
		"valid": bool(normalized),
		"changed": bool(normalized and text != normalized),
		"reason": reason,
	}


def same_phone(left: Any, right: Any) -> bool:
	"""Compare two phone strings after safe Pakistan normalization."""
	a, b = normalize_pakistan_phone(left), normalize_pakistan_phone(right)
	return bool(a and b and a == b)


def _country_is_pakistan(address: dict) -> bool:
	country = _text(address.get("country") or address.get("country_code")).lower()
	return country in ("pk", "pak", "pakistan")


def _canonical_province(value: Any) -> str:
	key = re.sub(r"[-_]+", " ", _text(value).lower())
	key = re.sub(r"\s+", " ", key).strip()
	if key in _PK_PROVINCES:
		return _PK_PROVINCES[key]
	return ""


def _canonical_city(value: Any) -> tuple[str, str]:
	key = re.sub(r"[-_]+", " ", _text(value).lower())
	key = re.sub(r"\s+", " ", key).strip()
	return _PK_CITIES.get(key, ("", ""))


def _valid_city_text(value: Any) -> bool:
	text = _text(value)
	if not text or text.lower() in _PLACEHOLDERS:
		return False
	# City names must contain letters, not just numbers or punctuation.
	return bool(re.search(r"[A-Za-z]", text)) and len(text) >= 2


def address_warnings(address: dict, label: str = "Address") -> list[str]:
	"""Human-readable warnings for one Shopify address payload."""
	out: list[str] = []
	if not isinstance(address, dict):
		return [f"{label}: address data is missing."]
	line1 = _text(address.get("address1"))
	line2 = _text(address.get("address2"))
	if not (line1 or line2):
		out.append(f"{label}: address line is missing.")
	elif (line1 or line2).lower() in _PLACEHOLDERS:
		out.append(f"{label}: address line is a placeholder, not a real address.")

	city = _text(address.get("city"))
	pk = _country_is_pakistan(address)
	state_raw = _text(address.get("province") or address.get("province_code"))
	canonical_city, expected_province = _canonical_city(city)

	if not city or city.lower() in _PLACEHOLDERS:
		out.append(f"{label}: city is missing.")
	elif not _valid_city_text(city):
		out.append(f"{label}: city {city!r} is not a valid city name.")
	elif pk:
		if not canonical_city:
			out.append(
				f"{label}: city {city!r} is not in the known Pakistan city list; verify it."
			)
		if not state_raw:
			out.append(f"{label}: province/state is missing.")
		else:
			province = _canonical_province(state_raw)
			if not province:
				out.append(f"{label}: province {state_raw!r} is not a recognized Pakistan province.")
			elif expected_province and province != expected_province:
				out.append(
					f"{label}: city {canonical_city} belongs to {expected_province}, "
					f"not {province}; verify the address."
				)

	if pk:
		zip_code = _text(address.get("zip"))
		if not zip_code:
			out.append(f"{label}: postal code is missing.")
		elif not re.fullmatch(r"\d{5}", zip_code):
			out.append(f"{label}: postal code {zip_code!r} is not a 5-digit Pakistan code.")

	phone = address.get("phone")
	if _text(phone):
		quality = phone_quality(phone)
		if not quality["valid"]:
			out.append(f"{label}: phone {quality['original']!r} is not a valid Pakistan number.")
	return out


def _norm(value: Any) -> str:
	return " ".join(str(value or "").strip().lower().split())


def address_matches_payload(address: dict, payload: dict) -> bool:
	"""Compare a stored Address with an order's current Shopify address.

	Used for both ID-bearing and ID-less Shopify addresses: an address id is
	not proof that the stored content is still current, and Shopify frequently
	omits the id entirely.  The comparison is pure and never mutates either
	mapping.
	"""
	if not isinstance(address, dict) or not isinstance(payload, dict):
		return False
	payload_line1 = payload.get("address1") or payload.get("address2")
	if _norm(address.get("address_line1") or address.get("address1")) != _norm(payload_line1):
		return False
	line2 = payload.get('address2') if str(payload.get('address1') or '').strip() else ''
	if _norm(address.get('address_line2') or address.get('address2')) != _norm(line2):
		return False
	if _norm(address.get("city")) != _norm(payload.get("city")):
		return False
	if str(payload.get("zip") or "").strip() and _norm(address.get("pincode") or address.get("zip")) != _norm(payload.get("zip")):
		return False
	if str(payload.get("phone") or "").strip():
		current = phone_quality(address.get("phone"))
		incoming = phone_quality(payload.get("phone"))
		if current["valid"] and incoming["valid"]:
			if current["normalized"] != incoming["normalized"]:
				return False
		elif _norm(address.get("phone")) != _norm(payload.get("phone")):
			return False
	return True


def order_warnings(order: dict) -> list[str]:
	"""Return warnings for an order's customer/address quality.

	The function is pure: it never contacts Frappe, Shopify or a database and
	never changes the payload.  Duplicate customer records are flagged by the
	caller when they have DB evidence; conflicting phones/addresses within one
	order are flagged here instead of silently choosing one.
	"""
	if not isinstance(order, dict):
		return ["Shopify order payload is not a mapping."]
	out: list[str] = []
	customer = order.get("customer") if isinstance(order.get("customer"), dict) else {}
	shipping = order.get("shipping_address") if isinstance(order.get("shipping_address"), dict) else {}
	billing = order.get("billing_address") if isinstance(order.get("billing_address"), dict) else {}

	if not shipping:
		out.append("Shipping address is missing; a courier cannot book the parcel reliably.")
	else:
		out.extend(address_warnings(shipping, "Shipping address"))
	if billing:
		out.extend(address_warnings(billing, "Billing address"))
		if shipping and shipping.get("id") and billing.get("id") == shipping.get("id"):
			# Same Shopify address id should describe the same place. Do not
			# silently overwrite one with the other if they disagree.
			for key, name in (
				("city", "city"),
				("address1", "address line"),
				("zip", "postal code"),
			):
				a, b = _text(shipping.get(key)), _text(billing.get(key))
				if a and b and a.lower() != b.lower():
					out.append(
						f"Billing and shipping {name} differ for the same Shopify address id; "
						"verify before booking."
					)

	name = " ".join(
		part for part in (_text(customer.get("first_name")), _text(customer.get("last_name"))) if part
	)
	if not name and not _text(customer.get("email") or order.get("email")):
		out.append("Customer name and email are both missing.")
	email = _text(customer.get("email") or order.get("email"))
	if email and not _EMAIL.fullmatch(email):
		out.append(f"Customer email {email!r} is not a valid email address.")

	customer_phone = customer.get("phone") or order.get("phone")
	shipping_phone = shipping.get("phone") if shipping else None
	raw_phones = [p for p in (customer_phone, shipping_phone) if _text(p)]
	if not raw_phones:
		out.append("Customer phone number is missing.")
	else:
		for raw in raw_phones:
			if not phone_quality(raw)["valid"]:
				out.append(f"Phone {str(raw).strip()!r} is not a valid Pakistan number; original preserved.")
		valid = [normalize_pakistan_phone(p) for p in raw_phones if normalize_pakistan_phone(p)]
		if len(set(valid)) > 1:
			out.append(
				"Customer phone and shipping address phone differ; do not merge customer records automatically."
			)

	# Duplicate-looking values within one payload are warnings, never a merge.
	if billing and shipping and billing.get("id") and shipping.get("id") and billing["id"] != shipping["id"]:
		if all(
			_text(billing.get(k)).lower() == _text(shipping.get(k)).lower()
			for k in ("address1", "city", "zip")
		) and (_text(billing.get("address1")) or _text(billing.get("city"))):
			out.append("Billing and shipping addresses are identical; verify whether they are duplicates.")

	# Remove exact duplicate messages while preserving order.
	return list(dict.fromkeys(out))


def duplicate_contact_warnings(
	records: list[dict],
	*,
	phone_key: str = "phone",
	email_key: str = "email",
	name_key: str = "name",
) -> list[str]:
	"""Warn about possible duplicate contacts from DB rows; never merge them.

	``records`` is a list of mappings, typically existing Customer/Contact rows
	shaped with ``phone`` and ``email`` keys.  A shared phone is a warning, not
	proof of identity: family members and shared shop numbers are common.
	"""
	warnings: list[str] = []
	by_phone: dict[str, list[str]] = {}
	by_email: dict[str, list[str]] = {}
	for record in records or []:
		if not isinstance(record, dict):
			continue
		name = _text(record.get(name_key) or record.get("name")) or "(unnamed)"
		phone = normalize_pakistan_phone(record.get(phone_key))
		email = _text(record.get(email_key)).lower()
		if phone:
			by_phone.setdefault(phone, []).append(name)
		if email and _EMAIL.fullmatch(email):
			by_email.setdefault(email, []).append(name)
	for phone, names in by_phone.items():
		if len(set(names)) > 1:
			warnings.append(
				f"Possible duplicate customers for phone {phone}: {', '.join(sorted(set(names)))}; review, do not merge automatically."
			)
	for email, names in by_email.items():
		if len(set(names)) > 1:
			warnings.append(
				f"Possible duplicate customers for email {email}: {', '.join(sorted(set(names)))}; review, do not merge automatically."
			)
	return warnings
