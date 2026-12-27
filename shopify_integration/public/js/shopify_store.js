frappe.ui.form.on("Shopify Store", {
	refresh(frm) {
		bind_actions(frm);
		set_filters(frm);
		render_dashboard(frm);

		if (frm.doc.webhook_key && !frm.doc.webhook_url) {
			frappe.call({
				method: "shopify_integration.api.webhook_url",
				args: { store: frm.doc.name },
				callback: (r) => {
					if (r.message) frm.set_value("webhook_url", r.message);
				},
			});
		}
	},

	order_processing_policy(frm) {
		render_dashboard(frm);
	},
	enabled(frm) {
		render_dashboard(frm);
	},
	dry_run(frm) {
		render_dashboard(frm);
	},

	test_connection(frm) {
		run_connection_test(frm);
	},
	register_webhooks(frm) {
		run_register_webhooks(frm);
	},
	fetch_locations(frm) {
		run_fetch_locations(frm);
	},
	sync_orders_now(frm) {
		run_now(frm, "orders");
	},
	push_inventory_now(frm) {
		run_now(frm, "inventory");
	},
});

function run_connection_test(frm) {
	if (frm.is_new()) {
		frappe.msgprint(__("Save the store before testing the connection."));
		return;
	}
	frappe
		.call({
			method: "shopify_integration.api.test_connection",
			args: { store: frm.doc.name },
			freeze: true,
		})
		.then((r) => {
			const data = r.message || {};
			frappe.msgprint({
				title: __("Connected"),
				indicator: "green",
				message: __("{0} · {1} · {2}", [
					data.shop || "",
					data.domain || "",
					data.currency || "",
				]),
			});
		});
}

function run_inventory_comparison(frm) {
	if (!require_saved(frm)) return;
	frappe
		.call({
			method: "shopify_integration.api.compare_inventory",
			args: { store: frm.doc.name },
			freeze: true,
			freeze_message: __("Comparing inventory with Shopify…"),
		})
		.then((r) => {
			const data = r.message || {};
			const issues = data.issues || [];
			const rows = (data.rows || []).filter((row) => row.status !== "matched");
			const has_attention =
				Number(data.mismatches || 0) +
					Number(data.unmapped || 0) +
					Number(data.blocked || 0) +
					Number(data.failed || 0) +
					issues.length >
				0;
			const summary = __(
				"Checked {0} item/location pairs: {1} matched, {2} mismatched, {3} missing, {4} unmapped, {5} blocked, {6} failed.",
				[
					Number(data.checked || 0),
					Number(data.matched || 0),
					Number(data.mismatches || 0),
					Number(data.missing || 0),
					Number(data.unmapped || 0),
					Number(data.blocked || 0),
					Number(data.failed || 0),
				]
			);
			let message = `<p>${esc(summary)}</p>`;
			if (!rows.length && !issues.length) {
				message += `<p>${esc(__("All mapped inventory levels match Shopify."))}</p>`;
			}
			if (rows.length) {
				const visible = rows.slice(0, 15);
				message += `<table class="table table-sm"><thead><tr>
					<th>${esc(__("Item"))}</th><th>${esc(__("Location"))}</th>
					<th>${esc(__("ERPNext"))}</th><th>${esc(__("Shopify"))}</th>
					<th>${esc(__("Status"))}</th></tr></thead><tbody>`;
				visible.forEach((row) => {
					const erp = row.erp_available == null ? "—" : esc(row.erp_available);
					const shopify = row.shopify_available == null ? "—" : esc(row.shopify_available);
					const detail = row.reason ? ` — ${esc(row.reason)}` : "";
					message += `<tr><td>${esc(row.item_code || "")}</td><td>${esc(row.location_id || "")}</td>
						<td>${erp}</td><td>${shopify}</td>
						<td>${esc(row.status || "")}${detail}</td></tr>`;
				});
				message += `</tbody></table>`;
				if (rows.length > visible.length) {
					message += `<p class="small text-muted">${esc(
						__("{0} more issue rows not shown.", [rows.length - visible.length])
					)}</p>`;
				}
			}
			if (issues.length) {
				message += `<p class="small text-muted">${esc(
					issues.map((issue) => issue.reason || "").filter(Boolean).join("; ")
				)}</p>`;
			}
			frappe.msgprint({
				title: __("Inventory Comparison"),
				indicator: has_attention ? "orange" : "green",
				message,
			});
		});
}

function run_register_webhooks(frm) {
	if (frm.is_new()) {
		frappe.msgprint(__("Save the store first (the webhook key is created on save)."));
		return;
	}
	frappe.confirm(
		__("Replace the webhooks registered for this site with the current topic list?"),
		() =>
			frappe
				.call({
					method: "shopify_integration.api.register_webhooks",
					args: { store: frm.doc.name },
					freeze: true,
					freeze_message: __("Registering webhooks…"),
				})
				.then((r) => {
					const result = r.message || {};
					frappe.show_alert({
						message: __("{0} webhooks registered.", [result.registered || 0]),
						indicator: "green",
					});
					frm.reload_doc();
				})
	);
}

function run_fetch_locations(frm) {
	if (frm.is_new()) {
		frappe.msgprint(__("Save the store first."));
		return;
	}
	frappe
		.call({
			method: "shopify_integration.api.fetch_locations",
			args: { store: frm.doc.name },
			freeze: true,
		})
		.then((r) => {
			const locations = r.message || [];
			if (!locations.length) {
				frappe.msgprint(__("Shopify returned no locations."));
				return;
			}
			let html = "<table class='table table-bordered'><thead><tr><th>ID</th><th>Name</th><th>City</th><th>Country</th></tr></thead><tbody>";
			locations.forEach((row) => {
				html += `<tr><td>${esc(row.id)}</td><td>${esc(row.name || "")}</td><td>${esc(row.city || "")}</td><td>${esc(row.country || "")}</td></tr>`;
			});
			html += "</tbody></table>";
			frappe.msgprint({
				title: __("Shopify Locations"),
				message: html,
				wide: true,
				primary_action: {
					label: __("Add missing mappings using each company's default warehouse"),
					action() {
						frappe
							.call({
								method: "shopify_integration.api.provision_warehouse_mapping",
								args: { store: frm.doc.name },
								freeze: true,
							})
							.then((res) => {
								frappe.show_alert({
									message: __("{0} mapping rows added.", [(res.message || {}).added || 0]),
									indicator: "green",
								});
								hide_msgprint();
								frm.reload_doc();
							});
					},
				},
			});
		});
}

const POLICY_HINTS = {
	Automatic: "PostEx COD orders use the courier workflow; prepaid orders use Shopify processing.",
	Courier: "The courier workflow creates invoices and delivery notes for orders.",
	Shopify: "This connector creates invoices and delivery notes from Shopify statuses.",
	Manual: "Imported orders are held for manual review.",
};

function policy_label(policy) {
	return __("Order Processing: {0}", [policy || "Automatic"]);
}

function policy_hint(policy) {
	return __(POLICY_HINTS[policy] || POLICY_HINTS.Automatic);
}

function esc(value) {
	const text = value == null ? "" : String(value);
	if (frappe.utils && typeof frappe.utils.escape_html === "function") {
		return frappe.utils.escape_html(text);
	}
	return text.replace(/[&<>"']/g, (char) => ({
		"&": "&amp;",
		"<": "&lt;",
		">": "&gt;",
		'"': "&quot;",
		"'": "&#39;",
	})[char]);
}

function fmt_datetime(value) {
	if (!value) return __("Never");
	try {
		if (frappe.datetime && typeof frappe.datetime.str_to_user === "function") {
			return frappe.datetime.str_to_user(value);
		}
	} catch (e) {
		// Fall back to the stored value when a desk date helper is unavailable.
	}
	return String(value);
}

function is_unsaved(frm) {
	return !frm || !frm.doc || !frm.doc.name || (typeof frm.is_new === "function" && frm.is_new());
}

function store_status(frm, counts) {
	if (is_unsaved(frm)) return { label: __("Not saved"), tone: "gray" };
	if (!frm.doc.enabled) return { label: __("Disabled"), tone: "gray" };
	if (frm.doc.dry_run) return { label: __("Dry run"), tone: "blue" };
	if (!counts) return { label: __("Checking…"), tone: "blue" };
	if (attention_count(counts) > 0) return { label: __("Needs attention"), tone: "orange" };
	return { label: __("Ready"), tone: "green" };
}

function attention_count(counts) {
	return [
		"order_sync_review",
		"cancellation_requested",
		"refund_review",
		"refund_ready",
		"import_retry_pending",
		"webhook_error",
	].reduce((total, key) => total + (Number(counts[key]) || 0), 0);
}

function dashboard_count_specs(store) {
	return [
		{
			key: "order_sync_review",
			doctype: "Shopify Order Sync Record",
			filters: { store, status: "Needs Review" },
		},
		{
			key: "cancellation_requested",
			doctype: "Shopify Order Sync Record",
			filters: { store, status: "Cancellation Requested" },
		},
		{
			key: "refund_review",
			doctype: "Shopify Refund Record",
			filters: { store, status: "Needs Review" },
		},
		{
			key: "refund_ready",
			doctype: "Shopify Refund Record",
			filters: { store, status: "Ready" },
		},
		{
			key: "import_retry_pending",
			doctype: "Shopify Import Retry",
			filters: { store, status: "Pending" },
		},
		{
			key: "webhook_error",
			doctype: "Shopify Webhook Log",
			filters: { store, status: "Error" },
		},
		{ key: "mapped_products", doctype: "Shopify Item Map", filters: { store }, attention: false },
	];
}

function dashboard_html(frm) {
	const doc = frm.doc || {};
	const policy = doc.order_processing_policy || "Automatic";
	const state = store_status(frm, null);
	const unsaved = is_unsaved(frm);
	const disabled = unsaved ? " disabled" : "";
	const action = (label, name, cls) =>
		`<button type="button" class="btn ${cls || "btn-default"} btn-sm" data-action="${name}"${disabled}>${esc(label)}</button>`;
	const count = (key) =>
		`<span class="font-weight-bold" data-dashboard-count="${key}">—</span>`;
	const attention_rows = [
		["Orders needing review", "order_sync_review", "open_order_sync"],
		["Cancellation requests", "cancellation_requested", "open_cancellations"],
		["Refunds needing review", "refund_review", "open_refunds"],
		["Unlinked refunds", "refund_ready", "open_refund_ready"],
		["Pending import retries", "import_retry_pending", "open_retries"],
		["Webhook errors", "webhook_error", "open_webhook_errors"],
	]
		.map(
			([label, key, name]) => `
			<tr>
				<td>${esc(label)}</td>
				<td class="text-right">${count(key)}</td>
				<td class="text-right">${action(__("Open"), name, "btn-default btn-xs")}</td>
			</tr>`
		)
		.join("");
	const arrow = " → ";
	const sync_state = `${doc.enable_shopify_to_erpnext ? __("On") : __("Off")}${arrow}${doc.enable_erpnext_to_shopify ? __("On") : __("Off")}`;
	const note = unsaved ? `<div class="text-muted small mt-2">${esc(__("Save the store to run syncs and see live counts."))}</div>` : "";
	return `
	<div class="shopify-store-dashboard">
		<div class="border rounded p-3 mb-3">
			<div class="d-flex flex-wrap justify-content-between align-items-start" style="gap: 12px;">
				<div>
					<div class="d-flex align-items-center" style="gap: 8px;">
						<h5 class="mb-0">${esc(__("Daily Operations"))}</h5>
						<span class="indicator-pill ${state.tone}" data-dashboard-status>${esc(state.label)}</span>
					</div>
					<div class="small text-muted mt-1">${esc(policy_hint(policy))}</div>
				</div>
				<div class="d-flex flex-wrap" style="gap: 6px;">
					${action(__("Sync Orders"), "sync_orders", "btn-primary")}
					${action(__("Sync Inventory"), "sync_inventory")}
					${action(__("Compare Inventory"), "compare_inventory")}
					${action(__("Refresh"), "refresh_dashboard")}
				</div>
			</div>
			${note}
		</div>

		<div class="row">
			<div class="col-md-7">
				<div class="border rounded p-3 mb-3 h-100">
					<h6 class="mb-3">${esc(__("Needs Attention"))}</h6>
					<table class="table table-sm mb-0">
						<tbody>${attention_rows}</tbody>
					</table>
					<div class="small text-muted mt-2">${esc(__("Counts are for this store. Refresh after resolving issues or starting a sync."))}</div>
				</div>
			</div>
			<div class="col-md-5">
				<div class="border rounded p-3 mb-3">
					<h6 class="mb-3">${esc(__("Mapping"))}</h6>
					<div class="d-flex justify-content-between align-items-center mb-2">
						<span class="small text-muted">${esc(__("Mapped item rows"))}</span>
						${count("mapped_products")}
					</div>
					${action(__("Open Product Mapping"), "open_product_mapping", "btn-default w-100")}
				</div>
				<div class="border rounded p-3 mb-3">
					<h6 class="mb-3">${esc(__("Sync Health"))}</h6>
					<div class="small">
						<div class="d-flex justify-content-between mb-1">
							<span class="text-muted">${esc(__("Last order sync"))}</span>
							<span>${esc(fmt_datetime(doc.last_order_sync_on))}</span>
						</div>
						<div class="d-flex justify-content-between mb-1">
							<span class="text-muted">${esc(__("Last inventory sync"))}</span>
							<span>${esc(fmt_datetime(doc.last_inventory_push_on))}</span>
						</div>
						<div class="d-flex justify-content-between mb-1">
							<span class="text-muted">${esc(__("Last webhook"))}</span>
							<span>${esc(fmt_datetime(doc.last_webhook_on))}</span>
						</div>
						<div class="d-flex justify-content-between mb-1">
							<span class="text-muted">${esc(__("Last connection test"))}</span>
							<span>${esc(fmt_datetime(doc.last_connection_on))}</span>
						</div>
						<div class="d-flex justify-content-between mb-1">
							<span class="text-muted">${esc(__("Sync switches"))}</span>
							<span>${esc(sync_state)}</span>
						</div>
					</div>
					<div class="d-flex flex-wrap mt-3" style="gap: 6px;">
						${action(__("View Order Sync"), "open_order_sync")}
						${action(__("View Refunds"), "open_refunds")}
						${action(__("Test Connection"), "test_connection")}
					</div>
				</div>
			</div>
		</div>
		<div class="small text-muted">
			${esc(policy_label(policy))} · ${esc(__("Open Advanced Settings below for company routing, tax and integration controls."))}
		</div>
	</div>`;
}

function render_dashboard(frm) {
	const field = frm && frm.fields_dict && frm.fields_dict.operations_dashboard;
	if (!field || !field.$wrapper || typeof field.$wrapper.html !== "function") return;
	const wrapper = field.$wrapper;
	wrapper.html(dashboard_html(frm));
	const buttons = wrapper.find("[data-action]");
	if (buttons && typeof buttons.on === "function") {
		buttons.on("click", function (event) {
			if (event && typeof event.preventDefault === "function") event.preventDefault();
			const action = this && this.getAttribute ? this.getAttribute("data-action") : null;
			handle_dashboard_action(frm, action);
		});
	}
	const token = (frm.__shopify_dashboard_token || 0) + 1;
	frm.__shopify_dashboard_token = token;
	if (is_unsaved(frm)) return;
	load_dashboard_counts(frm, wrapper, token);
}

function update_dashboard_count(wrapper, key, value) {
	const node = wrapper.find(`[data-dashboard-count="${key}"]`);
	if (!node || typeof node.text !== "function") return;
	node.text(value == null ? "—" : String(value));
}

function update_dashboard_status(frm, wrapper, counts) {
	const node = wrapper.find("[data-dashboard-status]");
	if (!node || typeof node.text !== "function") return;
	const state = store_status(frm, counts);
	node.text(state.label);
	if (typeof node.removeClass === "function") node.removeClass("gray blue orange green");
	if (typeof node.addClass === "function") node.addClass(state.tone);
}

function load_dashboard_counts(frm, wrapper, token) {
	const counts = {};
	frm.__shopify_dashboard_counts = counts;
	dashboard_count_specs(frm.doc.name).forEach((spec) => {
		let settled = false;
		const done = (value) => {
			if (settled) return;
			settled = true;
			if (frm.__shopify_dashboard_token !== token) return;
			counts[spec.key] = value;
			update_dashboard_count(wrapper, spec.key, value);
			update_dashboard_status(frm, wrapper, counts);
		};
		try {
			const request = frappe.call({
				method: "frappe.client.get_count",
				args: { doctype: spec.doctype, filters: spec.filters },
				callback: (r) => {
					const raw = r && r.message;
					done(raw == null ? null : Number(raw));
				},
			});
			if (request && typeof request.catch === "function") {
				request.catch(() => done(null));
			}
		} catch (e) {
			done(null);
		}
	});
}

function require_saved(frm) {
	if (is_unsaved(frm)) {
		frappe.msgprint(__("Save the store first."));
		return false;
	}
	return true;
}

function open_list(frm, doctype, extra) {
	if (!require_saved(frm)) return;
	frappe.route_options = Object.assign({ store: frm.doc.name }, extra || {});
	frappe.set_route("List", doctype);
}

function open_order_sync(frm, status) {
	open_list(frm, "Shopify Order Sync Record", status ? { status } : {});
}

function open_refunds(frm, status) {
	open_list(frm, "Shopify Refund Record", status ? { status } : {});
}

function open_product_mapping(frm) {
	if (!require_saved(frm)) return;
	frappe.route_options = { store: frm.doc.name };
	frappe.set_route("shopify-product-mapping", { store: frm.doc.name });
}

function handle_dashboard_action(frm, action) {
	switch (action) {
		case "sync_orders":
			run_now(frm, "orders");
			break;
		case "sync_inventory":
			run_now(frm, "inventory");
			break;
		case "compare_inventory":
			run_inventory_comparison(frm);
			break;
		case "refresh_dashboard":
			if (typeof frm.reload_doc === "function") frm.reload_doc();
			break;
		case "test_connection":
			run_connection_test(frm);
			break;
		case "open_order_sync":
			open_order_sync(frm);
			break;
		case "open_cancellations":
			open_order_sync(frm, "Cancellation Requested");
			break;
		case "open_refunds":
			open_refunds(frm);
			break;
		case "open_refund_ready":
			open_refunds(frm, "Ready");
			break;
		case "open_retries":
			open_list(frm, "Shopify Import Retry", { status: "Pending" });
			break;
		case "open_webhook_errors":
			open_list(frm, "Shopify Webhook Log", { status: "Error" });
			break;
		case "open_product_mapping":
			open_product_mapping(frm);
			break;
		default:
			break;
	}
}

frappe.shopify_store_ui = Object.assign(frappe.shopify_store_ui || {}, {
	dashboard_html,
	dashboard_count_specs,
	render_dashboard,
	handle_dashboard_action,
	run_inventory_comparison,
	open_order_sync,
	open_refunds,
	open_product_mapping,
	policy_hint,
	store_status,
	attention_count,
});

frappe.ui.form.on("Shopify Store Company", {
	company(frm, cdt, cdn) {
		frappe.model.set_value(cdt, cdn, "cash_bank_account", "");
		frappe.model.set_value(cdt, cdn, "default_warehouse", "");
		frappe.model.set_value(cdt, cdn, "cost_center", "");
		frappe.model.set_value(cdt, cdn, "default_sales_tax_account", "");
		frappe.model.set_value(cdt, cdn, "default_shipping_charges_account", "");
	},
	route_field(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (row.route_field === "Any") {
			frappe.model.set_value(cdt, cdn, "route_value", "");
		}
	},
	is_default(frm, cdt, cdn) {
		const row = locals[cdt][cdn];
		if (!row.is_default) return;
		(frm.doc.companies || []).forEach((other) => {
			if (other.name !== row.name && other.is_default) {
				frappe.model.set_value(other.doctype, other.name, "is_default", 0);
			}
		});
	},
});

frappe.ui.form.on("Shopify Store Warehouse", {
	company(frm, cdt, cdn) {
		frappe.model.set_value(cdt, cdn, "warehouse", "");
	},
});

frappe.ui.form.on("Shopify Store Tax", {
	company(frm, cdt, cdn) {
		frappe.model.set_value(cdt, cdn, "tax_account", "");
	},
});

function bind_actions(frm) {
	if (frm.__shopify_buttons_added) return;
	frm.__shopify_buttons_added = true;
	frm.add_custom_button(__("Add Item Mapping"), () => add_item_mapping(frm));
	frm.add_custom_button(__("View Item Mappings"), () => {
		frappe.route_options = { store: frm.doc.name };
		frappe.set_route("List", "Shopify Item Map");
	});
	frm.add_custom_button(__("Show Webhook URL"), () => {
		if (!frm.doc.name) return;
		frappe.call({
			method: "shopify_integration.api.webhook_url",
			args: { store: frm.doc.name },
			callback: (r) => {
				if (r.message) {
					frappe.msgprint({
						title: __("Webhook URL"),
						message: `<code style="word-break:break-all">${r.message}</code>`,
						wide: true,
					});
				}
			},
		});
	});
}

function set_filters(frm) {
	const by_company = (field) => (doc, cdt, cdn) => {
		const row = locals[cdt][cdn] || {};
		return { filters: { company: row.company, is_group: 0 } };
	};
	const account = (field) => (doc, cdt, cdn) => {
		const row = locals[cdt][cdn] || {};
		return { filters: { company: row.company, is_group: 0 } };
	};

	["default_warehouse"].forEach((field) => frm.set_query(field, "companies", by_company(field)));
	["cost_center"].forEach((field) =>
		frm.set_query(field, "companies", (doc, cdt, cdn) => {
			const row = locals[cdt][cdn] || {};
			return { filters: { company: row.company, is_group: 0 } };
		})
	);
	[
		"cash_bank_account",
		"default_sales_tax_account",
		"default_shipping_charges_account",
	].forEach((field) => frm.set_query(field, "companies", account(field)));

	frm.set_query("tax_account", "taxes", (doc, cdt, cdn) => {
		const row = locals[cdt][cdn] || {};
		return { filters: { company: row.company, is_group: 0 } };
	});
	frm.set_query("warehouse", "warehouse_mapping", (doc, cdt, cdn) => {
		const row = locals[cdt][cdn] || {};
		return { filters: { company: row.company, is_group: 0 } };
	});
}

function add_item_mapping(frm) {
	if (frm.is_new()) {
		frappe.msgprint(__("Save the store first."));
		return;
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Map a Shopify product to an ERPNext Item"),
		fields: [
			{
				fieldname: "item_code",
				fieldtype: "Link",
				options: "Item",
				label: __("ERPNext Item"),
				reqd: 1,
			},
			{
				fieldname: "hint",
				fieldtype: "HTML",
				options: `<p class="text-muted small">${__(
					"Next, pick the product or variant from this store's live catalogue. The product ID, variant ID and SKU are filled in automatically."
				)}</p>`,
			},
		],
		primary_action_label: __("Choose Shopify Product…"),
		primary_action(values) {
			if (!values.item_code) {
				frappe.msgprint(__("Select an ERPNext Item first."));
				return;
			}
			dialog.hide();
			open_picker({
				store: frm.doc.name,
				title: __("Select a Shopify product for {0}", [values.item_code]),
				on_select(row) {
					map_picked_item(frm, values.item_code, row);
				},
			});
		},
		secondary_action_label: __("Enter IDs manually"),
		secondary_action() {
			dialog.hide();
			add_item_mapping_manual(frm);
		},
	});
	dialog.show();
}

function map_picked_item(frm, item_code, row) {
	frappe.call({
		method: "shopify_integration.api.map_item",
		args: {
			item_code: item_code,
			store: frm.doc.name,
			product_id: row.product_id,
			variant_id: row.variant_id || null,
			sku: row.sku || null,
			inventory_item_id: row.inventory_item_id || null,
			has_variants: row.variant_id ? 0 : 1,
		},
		freeze: true,
		freeze_message: __("Saving the mapping…"),
		callback(response) {
			if (response.exc) return;
			const mapping = response.message || {};
			frappe.show_alert({
				message: __("{0} mapped to {1}", [item_code, mapping.name || __("Shopify Item Map")]),
				indicator: "green",
			});
			frm.reload_doc();
		},
	});
}

function add_item_mapping_manual(frm) {
	if (frm.is_new()) {
		frappe.msgprint(__("Save the store first."));
		return;
	}
	const dialog = new frappe.ui.Dialog({
		title: __("Map a Shopify product to an ERPNext Item"),
		fields: [
			{
				fieldname: "item_code",
				fieldtype: "Link",
				options: "Item",
				label: __("ERPNext Item"),
				reqd: 1,
			},
			{
				fieldname: "sku",
				fieldtype: "Data",
				label: __("Shopify SKU"),
				description: __("Usually the simplest key: the SKU on the Shopify order line."),
			},
			{
				fieldname: "product_id",
				fieldtype: "Data",
				label: __("Shopify Product ID"),
			},
			{
				fieldname: "variant_id",
				fieldtype: "Data",
				label: __("Shopify Variant ID"),
			},
		],
		primary_action_label: __("Add Mapping"),
		primary_action(values) {
			if (!values.sku && !values.product_id && !values.variant_id) {
				frappe.msgprint(__("Enter at least a SKU, a product ID or a variant ID."));
				return;
			}
			frappe.call({
				method: "frappe.client.insert",
				args: {
					doc: Object.assign(
						{ doctype: "Shopify Item Map", store: frm.doc.name },
						values
					),
				},
				freeze: true,
				callback: (r) => {
					if (!r.exc) {
						dialog.hide();
						frappe.show_alert({
							message: __("Item mapping added."),
							indicator: "green",
						});
					}
				},
			});
		},
	});
	dialog.show();
}

/** Load the shared picker on first use (see shopify_item_map.js for why). */
function open_picker(options) {
	const ready =
		window.shopify_integration &&
		shopify_integration.picker &&
		typeof shopify_integration.picker.open === "function";
	if (ready) {
		shopify_integration.picker.open(options);
		return;
	}
	frappe.require("/assets/shopify_integration/js/shopify_picker.js", () => {
		if (
			window.shopify_integration &&
			shopify_integration.picker &&
			typeof shopify_integration.picker.open === "function"
		) {
			shopify_integration.picker.open(options);
			return;
		}
		frappe.msgprint({
			title: __("Shopify"),
			indicator: "red",
			message: __(
				"Could not load the catalogue picker script. Reload the page with Ctrl+Shift+R and try again."
			),
		});
	});
}

function run_now(frm, mode) {
	if (frm.is_new()) return;
	frappe
		.call({
			method: "shopify_integration.api.sync_now",
			args: { store: frm.doc.name, mode, background: 1 },
			freeze: true,
			freeze_message: __("Queued. This can take a while for a large catalogue."),
		})
		.then(() => {
			frappe.show_alert({ message: __("Sync queued."), indicator: "green" });
		});
}

function hide_msgprint() {
	if (cur_dialog) cur_dialog.hide();
}
