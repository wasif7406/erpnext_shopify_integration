/**
 * Shopify Product Mapping workspace.
 *
 * Scan a store's catalogue, review exact-SKU candidates and conflicts, then
 * explicitly confirm only the ready rows selected by the user. No automatic
 * replacement of an existing mapping and no bulk mapping of conflicts.
 */
frappe.pages["shopify-product-mapping"].on_page_load = function (wrapper) {
	const page = frappe.ui.make_app_page({
		parent: wrapper,
		title: __("Shopify Product Mapping"),
		single_column: true,
	});
	const controller = new ShopifyProductMappingPage(page);
	wrapper.__shopify_mapping_page = controller;
};

frappe.pages["shopify-product-mapping"].on_page_show = function (wrapper) {
	const controller = wrapper.__shopify_mapping_page;
	if (controller) controller.on_show();
};

function mapping_esc(value) {
	return frappe.utils.escape_html(value == null ? "" : String(value));
}

class ShopifyProductMappingPage {
	constructor(page) {
		this.page = page;
		this.$wrap = $(page.body);
		this.stores = [];
		this.state = {
			store: this.initial_store(),
			rows: [],
			summary: {},
			token: "",
			selected: new Map(),
			search: "",
			category: "all",
			meta: {},
			loading: false,
			loaded: false,
		};
		this.render_shell();
		this.bind();
		this.load_stores();
	}

	initial_store() {
		try {
			const from_url = new URLSearchParams(window.location.search).get("store");
			if (from_url) return from_url;
		} catch (e) {
			// Older browsers: fall through to Frappe's route options.
		}
		const options = frappe.route_options || {};
		return options.store || options["store"] || "";
	}

	render_shell() {
		this.$wrap.html(`
			<style>
				.si-map-page { padding: 4px 2px 30px; }
				.si-map-toolbar { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-bottom:12px; }
				.si-map-toolbar .si-map-store { min-width:230px; max-width:320px; }
				.si-map-toolbar .si-map-search { min-width:210px; flex:1; max-width:360px; }
				.si-map-toolbar .si-map-category { min-width:150px; max-width:190px; }
				.si-map-cards { display:flex; gap:8px; flex-wrap:wrap; margin:10px 0 14px; }
				.si-map-card { border:1px solid var(--border-color); border-radius:8px; padding:9px 14px; min-width:115px; background:var(--card-bg); cursor:pointer; text-align:left; }
				.si-map-card.active { border-color:var(--primary); box-shadow:0 0 0 1px var(--primary) inset; }
				.si-map-card .si-map-card-number { font-size:20px; font-weight:600; line-height:1.2; }
				.si-map-card .si-map-card-label { color:var(--text-muted); font-size:12px; }
				.si-map-card.ready .si-map-card-number { color:var(--green-600, #2e7d32); }
				.si-map-card.conflict .si-map-card-number { color:var(--red-600, #c62828); }
				.si-map-card.disabled .si-map-card-number { color:var(--orange-600, #b26a00); }
				.si-map-card.missing .si-map-card-number { color:var(--text-muted); }
				.si-map-notice { margin:8px 0 12px; }
				.si-map-actions { display:flex; gap:8px; flex-wrap:wrap; margin:8px 0 10px; }
				.si-map-table-wrap { overflow:auto; border:1px solid var(--border-color); border-radius:8px; background:var(--card-bg); }
				.si-map-table { margin:0; min-width:940px; }
				.si-map-table th { white-space:nowrap; background:var(--bg-light-gray, #f8f8f8); position:sticky; top:0; z-index:1; }
				.si-map-table td { vertical-align:middle; }
				.si-map-row-muted { opacity:0.72; }
				.si-map-reason { color:var(--text-muted); font-size:12px; margin-top:3px; white-space:normal; }
				.si-map-sku { font-family:var(--font-monospace, monospace); font-size:12px; }
				.si-map-sku-badge { display:inline-block; margin-left:4px; padding:0 5px; border-radius:8px; font-size:10px; background:var(--yellow-100, #fff3cd); color:var(--yellow-800, #7a5d00); }
				.si-map-footer { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-top:10px; color:var(--text-muted); font-size:12px; }
			</style>
			<div class="si-map-page">
				<div class="si-map-toolbar">
					<select class="form-control si-map-store" aria-label="${mapping_esc(__("Shopify Store"))}"></select>
					<input class="form-control si-map-search" type="search" placeholder="${mapping_esc(__("Search product, SKU, item or ID"))}" />
					<select class="form-control si-map-category" aria-label="${mapping_esc(__("Mapping category"))}">
						<option value="all">${mapping_esc(__("All variants"))}</option>
						<option value="ready">${mapping_esc(__("Ready to map"))}</option>
						<option value="conflict">${mapping_esc(__("Conflicts"))}</option>
						<option value="disabled">${mapping_esc(__("Disabled / inactive"))}</option>
						<option value="missing">${mapping_esc(__("Missing ERP item"))}</option>
						<option value="mapped">${mapping_esc(__("Already mapped"))}</option>
					</select>
					<button class="btn btn-primary btn-sm si-map-scan">${mapping_esc(__("Scan catalogue"))}</button>
					<button class="btn btn-default btn-sm si-map-refresh">${mapping_esc(__("Refresh from Shopify"))}</button>
				</div>
				<div class="si-map-notice"></div>
				<div class="si-map-cards"></div>
				<div class="si-map-actions">
					<button class="btn btn-primary btn-sm si-map-bulk" disabled></button>
					<button class="btn btn-default btn-sm si-map-manual">${mapping_esc(__("Browse variant and map manually"))}</button>
				</div>
				<div class="si-map-table-wrap"></div>
				<div class="si-map-footer"></div>
			</div>
		`);
	}

	bind() {
		this.$wrap.find(".si-map-store").on("change", () => {
			this.state.store = this.$wrap.find(".si-map-store").val() || "";
			this.state.selected.clear();
			this.state.rows = [];
			this.state.loaded = false;
			this.render();
			this.load_rows({ refresh: false, reset_selection: true });
		});
		this.$wrap.find(".si-map-category").on("change", () => {
			this.state.category = this.$wrap.find(".si-map-category").val() || "all";
			this.load_rows({ refresh: false, reset_selection: false });
		});
		let search_timer = null;
		this.$wrap.find(".si-map-search").on("input", () => {
			clearTimeout(search_timer);
			search_timer = setTimeout(() => {
				this.state.search = this.$wrap.find(".si-map-search").val() || "";
				this.load_rows({ refresh: false, reset_selection: false });
			}, 350);
		});
		this.$wrap.find(".si-map-scan").on("click", () => this.scan(false));
		this.$wrap.find(".si-map-refresh").on("click", () => this.scan(true));
		this.$wrap.find(".si-map-bulk").on("click", () => this.confirm_selected());
		this.$wrap.find(".si-map-manual").on("click", () => this.open_manual_picker());
		this.$wrap.on("click", ".si-map-card", (event) => {
			this.state.category = $(event.currentTarget).attr("data-category") || "all";
			this.$wrap.find(".si-map-category").val(this.state.category);
			this.load_rows({ refresh: false, reset_selection: false });
		});
		this.$wrap.on("change", ".si-map-check", (event) => {
			const index = Number($(event.currentTarget).attr("data-index"));
			const row = this.state.rows[index];
			if (!row || !row.selectable) return;
			if (event.currentTarget.checked) {
				this.state.selected.set(row.row_key, {
					product_id: row.product_id,
					variant_id: row.variant_id,
					item_code: row.item_code,
					sku: row.sku,
				});
			} else {
				this.state.selected.delete(row.row_key);
			}
			this.update_bulk_button();
		});
		this.$wrap.on("change", ".si-map-check-all", (event) => {
			const checked = event.currentTarget.checked;
			this.state.rows.forEach((row) => {
				if (!row.selectable) return;
				if (checked) {
					this.state.selected.set(row.row_key, {
						product_id: row.product_id,
						variant_id: row.variant_id,
						item_code: row.item_code,
						sku: row.sku,
					});
				} else {
					this.state.selected.delete(row.row_key);
				}
			});
			this.render();
		});
		this.$wrap.on("click", ".si-map-manual-row", (event) => {
			const index = Number($(event.currentTarget).attr("data-index"));
			const row = this.state.rows[index];
			if (row) this.open_item_dialog(row);
		});
	}

	on_show() {
		const target = this.initial_store();
		if (target && target !== this.state.store) {
			this.state.store = target;
			this.set_store_select();
			this.state.loaded = false;
			this.load_rows({ refresh: false, reset_selection: true });
		}
	}

	load_stores() {
		frappe.call({
			method: "shopify_integration.mapping_api.mapping_stores",
			callback: (response) => {
				this.stores = response.message || [];
				this.render_store_select();
				if (!this.stores.length) {
					this.notice(__("No Shopify Store is available to mapping permission."), "orange");
					return;
				}
				const known = this.stores.some((store) => store.name === this.state.store);
				if (!known) this.state.store = this.stores[0].name;
				this.set_store_select();
				if (this.state.store) this.load_rows({ refresh: false, reset_selection: true });
			},
		});
	}

	render_store_select() {
		const options = this.stores
			.map((store) => {
				const suffix = store.enabled ? "" : ` (${__("disabled")})`;
				return `<option value="${mapping_esc(store.name)}">${mapping_esc(
					store.store_name || store.name
				)}${mapping_esc(suffix)}</option>`;
			})
			.join("");
		this.$wrap.find(".si-map-store").html(options);
		this.set_store_select();
	}

	set_store_select() {
		if (this.state.store) this.$wrap.find(".si-map-store").val(this.state.store);
	}

	scan(refresh) {
		if (!this.state.store) {
			frappe.msgprint(__("Select a Shopify Store first."));
			return;
		}
		this.load_rows({ refresh: refresh, reset_selection: true });
	}

	load_rows({ refresh = false, reset_selection = false }) {
		if (!this.state.store) return;
		if (reset_selection) this.state.selected.clear();
		this.state.loading = true;
		this.$wrap.find(".si-map-table-wrap").html(
			`<p class="text-muted" style="padding:18px">${
				refresh
					? mapping_esc(__("Refreshing the Shopify catalogue…"))
					: mapping_esc(__("Scanning the Shopify catalogue…"))
			}</p>`
		);
		this.update_bulk_button();
		frappe.call({
			method: "shopify_integration.mapping_api.get_product_mapping_workspace",
			args: {
				store: this.state.store,
				refresh: refresh ? 1 : 0,
				search: this.state.search,
				category: this.state.category,
				limit: 500,
				offset: 0,
			},
			freeze: true,
			freeze_message: refresh
				? __("Refreshing the Shopify catalogue…")
				: __("Scanning the Shopify catalogue…"),
			callback: (response) => {
				this.state.loading = false;
				const data = response.message || {};
				const tokenChanged = Boolean(this.state.token && data.preview_token && data.preview_token !== this.state.token);
				if (tokenChanged) {
					this.state.selected.clear();
					frappe.show_alert({
						message: __("The catalogue, items or mappings changed. Scan again before confirming."),
						indicator: "orange",
					});
				}
				this.state.rows = data.rows || [];
				this.state.summary = data.summary || {};
				this.state.meta = data;
				this.state.token = data.preview_token || "";
				this.state.loaded = true;
				this.render();
			},
			error: () => {
				this.state.loading = false;
				this.state.loaded = false;
				this.render();
			},
		});
	}

	notice(message, indicator = "orange") {
		const colour = indicator === "red" ? "var(--red-600, #c62828)" : indicator === "blue" ? "var(--blue-600, #1565c0)" : "var(--orange-600, #b26a00)";
		this.$wrap
			.find(".si-map-notice")
			.html(
				message
					? `<div class="alert alert-${mapping_esc(indicator)}" style="margin-bottom:0;color:${colour}">${mapping_esc(message)}</div>`
					: ""
			);
	}

	render() {
		const state = this.state;
		const meta = state.meta || {};
		const notices = [];
		if (!this.stores.length) {
			this.notice(__("No Shopify Store is available to mapping permission."), "orange");
		} else if (meta.truncated) {
			notices.push(__("The Shopify catalogue is truncated at 5,000 products. Bulk confirmation is disabled; narrow the catalogue or map manually."));
		}
		if (meta.has_more) {
			notices.push(__("Showing the first {0} filtered rows. Search or choose a category to narrow the list.", [meta.limit || 500]));
		}
		if (notices.length) this.notice(notices.join(" "), "orange");
		else this.notice("");

		this.render_cards();
		this.update_bulk_button();
		if (!state.loaded) {
			this.$wrap.find(".si-map-table-wrap").html(`<p class="text-muted" style="padding:18px">${mapping_esc(__("Choose Scan catalogue to review product mappings."))}</p>`);
			return;
		}
		this.$wrap.find(".si-map-table-wrap").html(this.table_html());
		this.render_footer();
	}

	render_cards() {
		const summary = this.state.summary || {};
		const defs = [
			["all", __("All variants"), summary.total_variants],
			["ready", __("Ready to map"), summary.ready],
			["conflict", __("Conflicts"), summary.conflict],
			["disabled", __("Disabled / inactive"), summary.disabled],
			["missing", __("Missing ERP item"), summary.missing],
			["mapped", __("Already mapped"), summary.mapped],
		];
		const cards = defs
			.map(([key, label, count]) => {
				const active = this.state.category === key ? " active" : "";
				return `<button type="button" class="si-map-card ${key}${active}" data-category="${key}">
					<div class="si-map-card-number">${Number(count || 0)}</div>
					<div class="si-map-card-label">${mapping_esc(label)}</div>
				</button>`;
			})
			.join("");
		this.$wrap.find(".si-map-cards").html(cards || `<span class="text-muted small">${mapping_esc(__("No scan results yet."))}</span>`);
	}

	render_footer() {
		const meta = this.state.meta || {};
		const bits = [
			`${__("Showing {0} of {1} filtered variants", [this.state.rows.length, meta.filtered_total || 0])}`,
			`${__("Products read: {0}", [meta.fetched_products || 0])}`,
		];
		if (meta.cached_on) bits.push(__("Catalogue cached on {0}", [meta.cached_on]));
		if (this.state.selected.size) bits.push(__("{0} selected", [this.state.selected.size]));
		this.$wrap.find(".si-map-footer").text(bits.join(" · "));
	}

	update_bulk_button() {
		const button = this.$wrap.find(".si-map-bulk");
		const count = this.state.selected.size;
		const truncated = Boolean(this.state.meta && this.state.meta.truncated);
		button.prop("disabled", !count || truncated);
		button.text(count ? __("Confirm selected mappings ({0})", [count]) : __("Confirm selected mappings"));
		if (truncated && count) button.attr("title", __("The catalogue is truncated; narrow the scan before bulk confirmation."));
		else button.removeAttr("title");
	}

	table_html() {
		const rows = this.state.rows || [];
		const all_ready = rows.filter((row) => row.selectable);
		const all_checked = all_ready.length && all_ready.every((row) => this.state.selected.has(row.row_key));
		let html = `<table class="table table-sm table-hover si-map-table">
			<thead><tr>
				<th style="width:30px"><input type="checkbox" class="si-map-check-all" ${all_checked ? "checked" : ""} aria-label="${mapping_esc(__("Select all ready rows"))}" /></th>
				<th>${mapping_esc(__("Shopify product / variant"))}</th>
				<th style="width:150px">${mapping_esc(__("SKU"))}</th>
				<th style="width:220px">${mapping_esc(__("ERPNext Item"))}</th>
				<th style="width:220px">${mapping_esc(__("Result"))}</th>
				<th style="width:125px"></th>
			</tr></thead><tbody>`;
		if (!rows.length) {
			html += `<tr><td colspan="6" class="text-muted" style="padding:18px">${
				this.state.search || this.state.category !== "all"
					? mapping_esc(__("No variants match the current filters."))
					: mapping_esc(__("No Shopify variants were found in this catalogue."))
			}</td></tr>`;
		}
		rows.forEach((row, index) => {
			html += this.row_html(row, index);
		});
		return html + "</tbody></table>";
	}

	row_html(row, index) {
		const checked = this.state.selected.has(row.row_key) ? "checked" : "";
		const disabled = !row.selectable ? "disabled" : "";
		const variant = row.variant_title ? ` — ${row.variant_title}` : "";
		const image = row.image
			? `<img src="${mapping_esc(row.image)}" alt="" style="width:30px;height:30px;object-fit:cover;border-radius:4px;margin-right:7px" />`
			: "";
		const product = `<div style="display:flex;align-items:flex-start">
			${image}
			<div>
				<div><b>${mapping_esc(row.product_title || row.product_handle || __("Unnamed product"))}</b>${mapping_esc(variant)}</div>
				<div class="text-muted small">${mapping_esc(__("Product {0} · Variant {1}", [row.product_id || "—", row.variant_id || "—"]))}</div>
			</div>
		</div>`;
		const sku = row.sku
			? `<span class="si-map-sku">${mapping_esc(row.sku)}</span>`
			: `<span class="text-muted">${mapping_esc(__("No SKU"))}</span>`;
		const item = row.item_code
			? `<div><b>${mapping_esc(row.item_code)}</b>${row.item_name ? `<div class="text-muted small">${mapping_esc(row.item_name)}</div>` : ""}</div>`
			: `<span class="text-muted">${mapping_esc(__("Not found"))}</span>`;
		const badge = this.category_pill(row.category);
		const reason = `<div class="si-map-reason">${mapping_esc(row.reason || "")}</div>`;
		let action = "";
		if (row.mapping_name) {
			action += `<a class="btn btn-xs btn-default" href="#Form/Shopify Item Map/${encodeURIComponent(row.mapping_name)}">${mapping_esc(__("Open mapping"))}</a>`;
		}
		if (!row.mapping_name) {
			action += ` <button type="button" class="btn btn-xs btn-default si-map-manual-row" data-index="${index}">${mapping_esc(__("Map manually"))}</button>`;
		}
		return `<tr class="${row.selectable ? "" : "si-map-row-muted"}">
			<td><input type="checkbox" class="si-map-check" data-index="${index}" ${checked} ${disabled} aria-label="${mapping_esc(__("Select {0}", [row.sku || row.variant_id || __("variant")]))}" /></td>
			<td>${product}</td>
			<td>${sku}</td>
			<td>${item}</td>
			<td>${badge}${reason}</td>
			<td class="text-right">${action}</td>
		</tr>`;
	}

	category_pill(category) {
		const labels = {
			ready: __("Ready to map"),
			conflict: __("Conflict"),
			disabled: __("Disabled / inactive"),
			missing: __("Missing ERP item"),
			mapped: __("Already mapped"),
		};
		const colours = { ready: "green", conflict: "red", disabled: "orange", missing: "gray", mapped: "blue" };
		return `<span class="indicator-pill ${colours[category] || "gray"}">${mapping_esc(labels[category] || category || "")}</span>`;
	}

	confirm_selected() {
		const selected = Array.from(this.state.selected.values());
		if (!selected.length) return;
		if (this.state.meta && this.state.meta.truncated) {
			frappe.msgprint(__("The Shopify catalogue is truncated; narrow the scan before confirming mappings."));
			return;
		}
		frappe.confirm(
			__("Create {0} exact-SKU mapping(s)? Only the selected ready rows will be linked. Existing mappings are never replaced.", [selected.length]),
			() => {
				frappe.call({
					method: "shopify_integration.mapping_api.confirm_exact_mappings",
					args: {
						store: this.state.store,
						selections: JSON.stringify(selected),
						preview_token: this.state.token,
					},
					freeze: true,
					freeze_message: __("Confirming mappings…"),
					callback: (response) => {
						const result = response.message || {};
						frappe.show_alert({
							message: result.message || __("{0} mapping(s) created.", [result.created || 0]),
							indicator: "green",
						});
						this.state.selected.clear();
						this.load_rows({ refresh: false, reset_selection: true });
					},
				});
			}
		);
	}

	open_manual_picker() {
		if (!this.state.store) {
			frappe.msgprint(__("Select a Shopify Store first."));
			return;
		}
		this.with_picker((picker) => {
			picker.open({
				store: this.state.store,
				mode: "variants",
				title: __("Choose a Shopify variant to map"),
				on_select: (selected) => this.open_item_dialog(selected),
			});
		});
	}

	with_picker(callback) {
		if (
			window.shopify_integration &&
			shopify_integration.picker &&
			typeof shopify_integration.picker.open === "function"
		) {
			callback(shopify_integration.picker);
			return;
		}
		frappe.require("/assets/shopify_integration/js/shopify_picker.js", () => {
			if (window.shopify_integration && shopify_integration.picker) {
				callback(shopify_integration.picker);
				return;
			}
			frappe.msgprint({
				title: __("Shopify"),
				indicator: "red",
				message: __("Could not load the catalogue picker script. Reload the page and try again."),
			});
		});
	}

	open_item_dialog(selected) {
		const label =
			selected.label ||
			selected.title ||
			[selected.product_title, selected.variant_title].filter(Boolean).join(" — ") ||
			__("Shopify variant");
		const summary = `<div class="text-muted small" style="line-height:1.7">
			<div><b>${mapping_esc(label)}</b></div>
			<div>${mapping_esc(__("Product {0} · Variant {1}", [selected.product_id || "—", selected.variant_id || "—"]))}</div>
			<div>${mapping_esc(__("SKU: {0}", [selected.sku || "—"]))}</div>
			<div>${mapping_esc(__("This creates an explicit mapping. It will not replace an existing one."))}</div>
		</div>`;
		const dialog = new frappe.ui.Dialog({
			title: __("Map variant to ERPNext Item"),
			fields: [
				{ fieldname: "selected", fieldtype: "HTML", options: summary },
				{
					fieldname: "item_code",
					fieldtype: "Link",
					options: "Item",
					label: __("ERPNext Item"),
					reqd: 1,
					get_query: () => ({
						filters: { disabled: 0, has_variants: 0, is_sales_item: 1 },
					}),
				},
			],
			primary_action_label: __("Confirm mapping"),
			primary_action: (values) => {
				if (!values.item_code) return;
				frappe.call({
					method: "shopify_integration.mapping_api.confirm_manual_mapping",
					args: {
						store: this.state.store,
						product_id: selected.product_id,
						variant_id: selected.variant_id,
						item_code: values.item_code,
						sku: selected.sku || "",
					},
					freeze: true,
					freeze_message: __("Confirming mapping…"),
					callback: (response) => {
						const result = response.message || {};
						dialog.hide();
						if (result.already_mapped) {
							frappe.show_alert({ message: __("This variant is already mapped to {0}.", [result.item_code]), indicator: "blue" });
						} else {
							frappe.show_alert({ message: __("Mapped to {0}.", [result.item_code]), indicator: "green" });
						}
						this.load_rows({ refresh: false, reset_selection: false });
					},
				});
			},
		});
		dialog.show();
	}
}
