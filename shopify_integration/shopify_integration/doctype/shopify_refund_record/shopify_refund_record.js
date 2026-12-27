frappe.ui.form.on("Shopify Refund Record", {
	refresh(frm) {
		if (frm.is_new()) {
			return;
		}

		open_document_buttons(frm);

		if (frm.doc.status === "Ignored") {
			frm.add_custom_button(__("Reopen Refund"), () => {
				reason_prompt(frm, "Reopen Refund", "Reopen", "reopen_refund");
			});
			return;
		}

		if (frm.doc.transaction_status === "Verified" && frm.doc.sales_order) {
			frm.add_custom_button(
				frm.doc.credit_note || frm.doc.return_note
					? __("Update ERPNext Links")
					: __("Link ERPNext Documents"),
				() => link_dialog(frm)
			);
		}
		if (frm.doc.credit_note || frm.doc.return_note) {
			frm.add_custom_button(__("Unlink ERPNext Documents"), () => {
				reason_prompt(frm, "Unlink ERPNext Documents", "Unlink", "unlink_documents");
			});
		}
		if (!frm.doc.credit_note && !frm.doc.return_note && frm.doc.status !== "Linked") {
			frm.add_custom_button(__("Ignore Refund"), () => {
				reason_prompt(frm, "Ignore Refund", "Ignore", "ignore_refund");
			});
		}
	},
});

function open_document_buttons(frm) {
	[
		["Open Sales Order", "Sales Order", frm.doc.sales_order],
		["Open Credit Note", "Sales Invoice", frm.doc.credit_note],
		["Open Return Note", "Delivery Note", frm.doc.return_note],
	].forEach(([label, doctype, name]) => {
		if (!name) {
			return;
		}
		frm.add_custom_button(__(label), () => frappe.set_route("Form", doctype, name));
	});
}

function link_dialog(frm) {
	const dialog = new frappe.ui.Dialog({
		title: __("Link Existing ERPNext Documents"),
		fields: [
			{
				fieldname: "credit_note",
				fieldtype: "Link",
				label: __("Credit Note (Return Sales Invoice)"),
				options: "Sales Invoice",
				default: frm.doc.credit_note || "",
				description: __(
					"Select an existing submitted return Sales Invoice. This record never creates or changes accounting."
				),
				get_query: () => ({ filters: { is_return: 1, docstatus: 1 } }),
			},
			{
				fieldname: "return_note",
				fieldtype: "Link",
				label: __("Return Note (Return Delivery Note)"),
				options: "Delivery Note",
				default: frm.doc.return_note || "",
				description: __(
					"Select an existing submitted return Delivery Note, or leave blank for a value-only credit."
				),
				get_query: () => ({ filters: { is_return: 1, docstatus: 1 } }),
			},
			{
				fieldname: "note",
				fieldtype: "Small Text",
				label: __("Link Note"),
				description: __(
					"Required when the credit amount differs, the refund changed, or a PostEx return needs acknowledgement."
				),
			},
		],
		primary_action_label: __("Link Documents"),
		primary_action(values) {
			if (!values.credit_note && !values.return_note) {
				frappe.msgprint(__("Select a credit note and/or a return note."));
				return;
			}
			frappe.call({
				method: "shopify_integration.refund.link_documents",
				args: {
					name: frm.doc.name,
					credit_note: values.credit_note || "",
					return_note: values.return_note || "",
					note: values.note || "",
					modified: frm.doc.modified,
				},
				freeze: true,
				freeze_message: __("Validating ERPNext documents..."),
				callback(r) {
					if (r.exc) {
						return;
					}
					dialog.hide();
					frappe.show_alert({
						message: r.message && r.message.warning
							? r.message.warning
							: __("Refund linked to existing ERPNext documents."),
						indicator: r.message && r.message.warning ? "orange" : "green",
					});
					frm.reload_doc();
				},
			});
		},
	});
	dialog.show();
}

function reason_prompt(frm, title, action_label, method) {
	frappe.prompt(
		[
			{
				fieldname: "reason",
				fieldtype: "Small Text",
				label: __("Reason"),
				reqd: 1,
				description: __("This reason is retained in the refund action history."),
			},
		],
		(values) => {
			if (!values.reason || !values.reason.trim()) {
				frappe.msgprint(__("A reason is required."));
				return;
			}
			frappe.call({
				method: "shopify_integration.refund." + method,
				args: { name: frm.doc.name, reason: values.reason.trim(), modified: frm.doc.modified },
				freeze: true,
				callback(r) {
					if (r.exc) {
						return;
					}
					frappe.show_alert({
						message: __("{0} completed.", [action_label]),
						indicator: "green",
					});
					frm.reload_doc();
				},
			});
		},
		__(title),
		__(action_label)
	);
}
