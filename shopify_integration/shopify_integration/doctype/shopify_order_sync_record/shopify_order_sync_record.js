frappe.ui.form.on('Shopify Order Sync Record', {
	refresh(frm) {
		if (frm.is_new() || !frappe.user.has_role('System Manager')) return;
		const run = (action, reason = '') => frappe.call({
			method: 'shopify_integration.order_review.review',
			args: {name: frm.doc.name, modified: frm.doc.modified, action, reason},
			freeze: true,
			callback(r) {
				frappe.show_alert({message: frappe.utils.escape_html(String(r.message || '')), indicator: 'blue'});
				frm.reload_doc();
			},
		});
		frm.add_custom_button(__('Refresh from Shopify'), () => frappe.confirm(
			__('Recheck live Shopify data and run enabled import, cancellation and fulfilment rules?'),
			() => run('Refresh from Shopify')));
		if (!frm.doc.sales_order) return;
		frm.add_custom_button(__('Sales Order'), () => frappe.set_route('Form', 'Sales Order', frm.doc.sales_order));
		const ask = (action, description) => frm.add_custom_button(__(action), () => frappe.prompt([
			{fieldname:'reason', fieldtype:'Small Text', label:__('Reason'), reqd:1, description:__(description)},
		], values => run(action, values.reason), __(action), __('Confirm')), __('Review'));
		if (frm.doc.status === 'Cancellation Requested') {
			ask('Cancel Sales Order', 'Cancel only if safe. Check the separate PostEx cancellation result.');
		} else if (['Needs Review', 'Kept ERP Order'].includes(frm.doc.status)) {
			ask('Keep ERP order', 'Leave ERPNext unchanged. If ERPNext already matches Shopify, the baseline is re-accepted and Refresh from Shopify re-enables booking; if it differs, the hold stays until they match.');
			ask('Apply latest edit', 'Only before dispatch. Cancel and reopen an existing PostEx booking first. All financial checks still apply.');
		}
	},
});
