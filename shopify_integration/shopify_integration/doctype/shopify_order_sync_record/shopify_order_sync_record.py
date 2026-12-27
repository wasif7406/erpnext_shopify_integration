import frappe
from frappe.model.document import Document

from shopify_integration.order_rules import key

_WRITE = object()


class ShopifyOrderSyncRecord(Document):
	def validate(self):
		if self.flags.get('sync_writer') is not _WRITE or self.name != key(self.store, self.shopify_order_id):
			frappe.throw('Use the Shopify order review actions.')

	def on_trash(self):
		frappe.throw('Shopify order history cannot be deleted.')
