import frappe
from frappe.model.document import Document


IDENTITY_FIELDS = ("store", "shopify_refund_id", "refund_key", "shopify_order_id")


class ShopifyRefundRecord(Document):
	"""Audit record for one Shopify refund; only the refund workflow changes it."""

	def validate(self):
		before = self.get_doc_before_save()
		token = self.flags.get("shopify_refund_write")
		try:
			from shopify_integration.refund import WRITE_TOKEN

			trusted = token is WRITE_TOKEN
		except Exception:
			trusted = False
		if not trusted:
			if before is None:
				frappe.throw(
					frappe._(
						"Shopify Refund Records are created only by Shopify refund synchronization."
					)
				)
			frappe.throw(
				frappe._(
					"Shopify Refund Records are changed only through the Link, Unlink, Ignore and "
					"Reopen actions. No accounting documents are created by this record."
				)
			)

		if before is not None:
			for fieldname in IDENTITY_FIELDS:
				previous = str(before.get(fieldname) or "")
				current = str(self.get(fieldname) or "")
				# A missing Shopify order id may be filled in once; a recorded
				# identity is never replaced or cleared.
				if previous and previous != current:
					frappe.throw(
						frappe._("Shopify refund identity ({0}) cannot be changed after recording.").format(
							fieldname
						)
					)

		if not self.get("store") or not self.get("shopify_refund_id") or not self.get("refund_key"):
			frappe.throw(
				frappe._("A Shopify Refund Record needs a store, refund ID and deterministic refund key.")
			)
		if self.get("status") not in ("Needs Review", "Ready", "Linked", "Ignored"):
			frappe.throw(frappe._("Unknown Shopify refund status: {0}.").format(self.get("status")))
		if self.get("transaction_status") not in ("Verified", "Pending", "Failed", "Needs Review"):
			frappe.throw(
				frappe._("Unknown Shopify refund transaction status: {0}.").format(
					self.get("transaction_status")
				)
			)
