from frappe.model.document import Document


class ShopifyInventoryCheckpoint(Document):
	"""Per store/item-map/location inventory synchronization state.

	Rows are written by :mod:`shopify_integration.inventory` with
	`ignore_permissions=True`; they are read-only evidence for operators.
	"""

	pass
