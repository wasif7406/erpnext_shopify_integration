"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.resolve(__dirname, "..");
const SCRIPT = path.join(ROOT, "public/js/shopify_store.js");
const STORE_JSON = path.join(
	ROOT,
	"shopify_integration/doctype/shopify_store/shopify_store.json"
);

function make_wrapper() {
	let html = "";
	const actions = {};
	const counts = {};
	let status = {};
	const action_collection = {
		on(event, handler) {
			actions[event] = handler;
		},
	};
	const status_node = {
		text(value) {
			if (value !== undefined) status.text = value;
			return status.text;
		},
		removeClass(names) {
			status.removed = names;
			return this;
		},
		addClass(name) {
			status.added = name;
			return this;
		},
	};
	return {
		get markup() {
			return html;
		},
		set_html(value) {
			html = value;
		},
		get actions() {
			return actions;
		},
		get counts() {
			return counts;
		},
		get status() {
			return status;
		},
		html(value) {
			html = value;
		},
		find(selector) {
			if (selector === "[data-action]") return action_collection;
			if (selector === "[data-dashboard-status]") return status_node;
			const match = /^\[data-dashboard-count="(.+)"\]$/.exec(selector);
			if (match) {
				const key = match[1];
				return {
					text(value) {
						if (value !== undefined) counts[key] = value;
						return counts[key];
					},
				};
			}
			return null;
		},
	};
}

function load_script(counts_by_key) {
	const events = {};
	const calls = [];
	const routes = [];
	const messages = [];
	const frappe = {
		ui: { form: { on(name, handlers) { events[name] = handlers; } } },
		utils: { escape_html: (value) => String(value).replace(/[&<>"']/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[char]) },
		datetime: { str_to_user: (value) => `display:${value}` },
		call(options) {
			calls.push(options);
			if (options.method === "frappe.client.get_count") {
				const spec = options.args || {};
				const key = spec.doctype + "|" + object_key(spec.filters || {});
				const value = counts_by_key && Object.prototype.hasOwnProperty.call(counts_by_key, key)
					? counts_by_key[key]
					: 0;
				if (options.callback) options.callback({ message: value });
				return undefined;
			}
			if (options.method === "shopify_integration.api.webhook_url") {
				if (options.callback) options.callback({ message: "https://desk.example/api/method/x" });
				return undefined;
			}
			return {
				then(fn) { fn({ message: {} }); return this; },
				catch() { return this; },
			};
		},
		set_route(...args) { routes.push(args); },
		msgprint(message) { messages.push(message); },
		show_alert() {},
		confirm(message, callback) { if (callback) callback(); },
		require() {},
		route_options: null,
	};
	const context = {
		frappe,
		__: (text, values) => {
			let result = String(text);
			if (Array.isArray(values)) {
				values.forEach((value, index) => {
					result = result.replace(`{${index}}`, String(value));
				});
			}
			return result;
		},
		window: {},
		console,
		locals: {},
		cur_dialog: null,
	};
	vm.runInNewContext(fs.readFileSync(SCRIPT, "utf8"), context);
	return { frappe, events, calls, routes, messages };
}

function object_key(value) {
	return Object.keys(value)
		.sort()
		.map((key) => `${key}=${value[key]}`)
		.join("&");
}

function make_form(doc) {
	const wrapper = make_wrapper();
	let reloaded = 0;
	const frm = {
		doc: Object.assign(
			{
				name: "SHOP-00001",
				store_name: "Test Store",
				enabled: 1,
				dry_run: 0,
				order_processing_policy: "Automatic",
				enable_shopify_to_erpnext: 1,
				enable_erpnext_to_shopify: 0,
				webhook_key: "secret-key",
				webhook_url: "https://desk.example/api/method/x",
			},
			doc || {}
		),
		is_new() {
			return false;
		},
		fields_dict: { operations_dashboard: { $wrapper: wrapper } },
		reload_doc() { reloaded += 1; },
		set_value() {},
		set_query() {},
		add_custom_button() {},
		__reloaded: () => reloaded,
	};
	return { frm, wrapper };
}

function captured_count_call(calls, doctype, key, value) {
	return calls.some((call) => {
		if (call.method !== "frappe.client.get_count") return false;
		const args = call.args || {};
		return (
			args.doctype === doctype &&
			args.filters.store === "SHOP-00001" &&
			args.filters[key] === value
		);
	});
}

// --- Schema contract -------------------------------------------------------
{
	const doc = JSON.parse(fs.readFileSync(STORE_JSON, "utf8"));
	const fields = Object.fromEntries(doc.fields.map((field) => [field.fieldname, field]));
	assert.equal(fields.order_processing_policy.fieldtype, "Select");
	assert.equal(fields.order_processing_policy.default, "Automatic");
	assert.equal(
		fields.order_processing_policy.options,
		"Automatic\nCourier\nShopify\nManual"
	);
	assert.equal(fields.operations_dashboard.fieldtype, "HTML");
	assert.equal(fields.section_break_dashboard.fieldtype, "Section Break");
	for (const name of [
		"poll_checkpoint_from",
		"poll_checkpoint_to",
		"poll_checkpoint_cursor",
		"old_orders_checkpoint_from",
		"old_orders_checkpoint_to",
		"old_orders_checkpoint_cursor",
	]) {
		assert.ok(fields[name], `missing ${name}`);
		assert.equal(fields[name].read_only, 1, `${name} must be read-only`);
	}
	for (const name of [
		"section_break_pull",
		"section_break_push",
		"section_break_companies",
		"section_break_auth",
		"section_break_diagnostics",
	]) {
		assert.equal(fields[name].collapsible, 1, `${name} should be collapsible`);
	}
	assert.ok(doc.field_order.indexOf("operations_dashboard") < doc.field_order.indexOf("store_name"));
	assert.ok(doc.field_order.indexOf("section_break_auth") > doc.field_order.indexOf("section_break_direction"));
}

// --- Dashboard HTML and escaping -----------------------------------------
{
	const { frappe } = load_script({});
	const { frm } = make_form({ last_order_sync_on: '<img src=x onerror=alert(1)>' });
	const html = frappe.shopify_store_ui.dashboard_html(frm);
	assert.ok(html.includes("Daily Operations"));
	assert.ok(html.includes("Needs Attention"));
	assert.ok(html.includes("Sync Orders"));
	assert.ok(html.includes("Sync Inventory"));
	assert.ok(html.includes("Compare Inventory"));
	assert.ok(html.includes("Open Product Mapping"));
	assert.ok(html.includes("Orders needing review"));
	assert.ok(html.includes("Refunds needing review"));
	assert.ok(html.includes("Unlinked refunds"));
	assert.ok(html.includes("Order Processing: Automatic"));
	assert.ok(html.includes("PostEx COD orders use the courier workflow"));
	assert.ok(!html.includes("<img src=x onerror=alert(1)>"));
	assert.ok(html.includes("&lt;img src=x onerror=alert(1)&gt;"));
}

// --- Unsaved store is safe and disabled ----------------------------------
{
	const { events, calls } = load_script({});
	const { frm, wrapper } = make_form({ name: null });
	frm.is_new = () => true;
	events["Shopify Store"].refresh(frm);
	assert.ok(wrapper.markup.includes("Not saved"));
	assert.ok(wrapper.markup.includes("Save the store to run syncs"));
	assert.ok(wrapper.markup.includes('data-action="sync_orders" disabled'));
	assert.equal(calls.filter((call) => call.method === "frappe.client.get_count").length, 0);
}

// --- Refresh loads scoped counts and updates dashboard -------------------
{
	const { events, calls } = load_script({
		"Shopify Order Sync Record|status=Needs Review&store=SHOP-00001": 2,
		"Shopify Order Sync Record|status=Cancellation Requested&store=SHOP-00001": 1,
		"Shopify Refund Record|status=Needs Review&store=SHOP-00001": 1,
		"Shopify Refund Record|status=Ready&store=SHOP-00001": 4,
		"Shopify Import Retry|status=Pending&store=SHOP-00001": 3,
		"Shopify Webhook Log|status=Error&store=SHOP-00001": 0,
		"Shopify Item Map|store=SHOP-00001": 17,
	});
	const { frm, wrapper } = make_form({});
	events["Shopify Store"].refresh(frm);
	assert.ok(captured_count_call(calls, "Shopify Order Sync Record", "status", "Needs Review"));
	assert.ok(captured_count_call(calls, "Shopify Order Sync Record", "status", "Cancellation Requested"));
	assert.ok(captured_count_call(calls, "Shopify Refund Record", "status", "Needs Review"));
	assert.ok(captured_count_call(calls, "Shopify Refund Record", "status", "Ready"));
	assert.ok(captured_count_call(calls, "Shopify Import Retry", "status", "Pending"));
	assert.ok(captured_count_call(calls, "Shopify Webhook Log", "status", "Error"));
	assert.equal(wrapper.counts.order_sync_review, "2");
	assert.equal(wrapper.counts.cancellation_requested, "1");
	assert.equal(wrapper.counts.refund_review, "1");
	assert.equal(wrapper.counts.refund_ready, "4");
	assert.equal(wrapper.counts.import_retry_pending, "3");
	assert.equal(wrapper.counts.mapped_products, "17");
	assert.equal(wrapper.status.text, "Needs attention");
	assert.equal(wrapper.status.added, "orange");
}

// --- Policy and status helpers ------------------------------------------
{
	const { frappe } = load_script({});
	const { frm } = make_form({});
	const ui = frappe.shopify_store_ui;
	assert.equal(ui.policy_hint("Courier").includes("courier workflow"), true);
	assert.notEqual(ui.policy_hint("Manual"), ui.policy_hint("Automatic"));
	assert.equal(ui.store_status(frm, {}).label, "Ready");
	assert.equal(ui.store_status(frm, { order_sync_review: 1 }).label, "Needs attention");
	frm.doc.dry_run = 1;
	assert.equal(ui.store_status(frm, {}).label, "Dry run");
	frm.doc.dry_run = 0;
	frm.doc.enabled = 0;
	assert.equal(ui.store_status(frm, {}).label, "Disabled");
}

// --- Dashboard actions route to scoped records --------------------------
{
	const { frappe, calls, routes } = load_script({});
	const { frm } = make_form({});
	const ui = frappe.shopify_store_ui;
	ui.handle_dashboard_action(frm, "open_order_sync");
	assert.deepEqual(frappe.route_options, { store: "SHOP-00001" });
	assert.deepEqual(routes[routes.length - 1], ["List", "Shopify Order Sync Record"]);

	ui.handle_dashboard_action(frm, "open_cancellations");
	assert.deepEqual(frappe.route_options, {
		store: "SHOP-00001",
		status: "Cancellation Requested",
	});
	assert.deepEqual(routes[routes.length - 1], ["List", "Shopify Order Sync Record"]);

	ui.handle_dashboard_action(frm, "open_refunds");
	assert.deepEqual(frappe.route_options, { store: "SHOP-00001" });
	assert.deepEqual(routes[routes.length - 1], ["List", "Shopify Refund Record"]);

	ui.handle_dashboard_action(frm, "open_refund_ready");
	assert.deepEqual(frappe.route_options, { store: "SHOP-00001", status: "Ready" });

	ui.handle_dashboard_action(frm, "open_retries");
	assert.deepEqual(frappe.route_options, { store: "SHOP-00001", status: "Pending" });
	assert.deepEqual(routes[routes.length - 1], ["List", "Shopify Import Retry"]);

	ui.handle_dashboard_action(frm, "open_product_mapping");
	assert.deepEqual(frappe.route_options, { store: "SHOP-00001" });
	assert.deepEqual(routes[routes.length - 1], ["shopify-product-mapping", { store: "SHOP-00001" }]);

	ui.handle_dashboard_action(frm, "sync_orders");
	const sync_call = calls.find((call) => call.method === "shopify_integration.api.sync_now");
	assert.ok(sync_call);
	assert.deepEqual(sync_call.args, { store: "SHOP-00001", mode: "orders", background: 1 });

	ui.handle_dashboard_action(frm, "compare_inventory");
	const compare_call = calls.find(
		(call) => call.method === "shopify_integration.api.compare_inventory"
	);
	assert.ok(compare_call);
	assert.deepEqual(compare_call.args, { store: "SHOP-00001" });

	const before = routes.length;
	ui.handle_dashboard_action(frm, "refresh_dashboard");
	assert.equal(frm.__reloaded(), 1);
	assert.equal(routes.length, before);
}

// --- Clicking dashboard button is wired --------------------------------
{
	const { events, routes } = load_script({});
	const { frm, wrapper } = make_form({});
	events["Shopify Store"].refresh(frm);
	assert.equal(typeof wrapper.actions.click, "function");
	wrapper.actions.click.call(
		{ getAttribute: () => "open_product_mapping" },
		{ preventDefault() {} }
	);
	assert.deepEqual(routes[routes.length - 1], ["shopify-product-mapping", { store: "SHOP-00001" }]);
}

// --- Changing policy refreshes the dashboard hint -----------------------
{
	const { events } = load_script({});
	const { frm, wrapper } = make_form({});
	events["Shopify Store"].refresh(frm);
	assert.ok(wrapper.markup.includes("PostEx COD orders use the courier workflow"));
	frm.doc.order_processing_policy = "Manual";
	events["Shopify Store"].order_processing_policy(frm);
	assert.ok(wrapper.markup.includes("Imported orders are held for manual review"));
	assert.ok(wrapper.markup.includes("Order Processing: Manual"));
}

console.log("Shopify Store Desk UI harness passed");
