# Shopify Integration — Multi-Company / Multi-Store Architecture

**Lifecycle update (2026-12-28.2).** `commercial_hash` excludes payment and shipping progress; `payment_hash` tracks status, gateway names and outstanding amount separately. All payments still undergo transaction assessment. An unchanged order skips line remapping, not verification. Legacy baselines upgrade only on an exact legacy match; a changed protected legacy order needs review. Approved quantity reductions are normalized again on an exact replay. Paid COD requires original full COD and tracked delivery. Its verified COD principal remains available to PostEx settlement, not another booking. Payment stage reflects the most recent verification, not a live wallet balance.

Status: v0.1.0 implementation. The app lives in `shopify_integration/`; see
`README.md` for install, configuration, operation and migration.

---

## 1. Purpose

Run one ERPNext site with several Shopify shops and several companies, in every
legal configuration:

```
1 store  -> 1 company        (the normal setup)
N stores -> 1 company        (several shopfronts, one ledger)
1 store  -> N companies      (one shop routed to different legal entities)
N stores -> N companies      (arbitrary)
```

A store never posts into another store's documents, and a company never settles
another company's revenue: the store and the company are resolved per order and
recorded on every document created.

The app replaces the Shopify half of `ecommerce_integrations` feature-for-
feature. Both sync directions are opt-in and default **off**.

---

## 2. Non-goals

* Creating Shopify orders from ERPNext (order push).
* Refund / credit-note automation from Shopify refunds.
* Multi-currency settlement beyond the document exchange rate.
* Replacing `ecommerce_integrations` for Amazon / Unicommerce / Zenoti.

---

## 3. Baseline (what the old connector does)

`ecommerce_integrations.shopify`:

| Area | Behaviour |
|---|---|
| Settings | Single `Shopify Setting`: one shop, one company, one warehouse |
| Auth | static token or OAuth client credentials |
| Webhooks | 5 topics, HMAC, one site URL, documents created asynchronously |
| Pull | customers + addresses + contacts, items from products, Sales Orders, invoice on paid, DN on fulfilled, cancel |
| Push | new items, item updates, variants, inventory levels |
| Logs | `Ecommerce Integration Log` |
| Backfill | `sync_old_orders` by created_at range |
| Taxes | `Shopify Tax Account` child → account, Actual rows |

Everything above exists here. The only new hard requirement is company routing.

---

## 4. Target model

```
Shopify Store S1 ──┬── Shopify Store Company (company=A, default)     ── token S1, webhooks S1
                   └── Shopify Store Company (company=B, route=pos)   ── same token, same catalogue

Shopify Store S2 ──── Shopify Store Company (company=A, default)       ── token S2, webhooks S2

Company A  <- orders from S1 (web), S2 (all)
Company B  <- orders from S1 (source_name=pos)
```

Rules:

1. A store has one `shop_domain`, one token and one webhook URL.
2. A store has one or more company rows. With several, exactly one is the
   default and the others must have a routing rule.
3. An order is routed to exactly one company (`routing.resolve_company`). Two
   matches are an error.
4. A document created by the app belongs to the company of its store row, never
   to a hard-coded company.
5. An item or customer master is global; the store-specific link is a mapping
   row (`Shopify Item Map`, `Shopify Customer Map`).
6. Disabling a store row or a company row stops that flow without touching the
   other store/company.

---

## 5. DocTypes

### 5.1 `Shopify Store` (regular, not Single)

Identity and auth:

| Field | Notes |
|---|---|
| `store_name`, `shop_domain` | `shop_domain` unique |
| `authentication_method` | Static Token / OAuth 2.0 Client Credentials |
| `access_token`, `shared_secret` | Password fields |
| `client_id`, `client_secret`, `oauth_access_token`, `token_expires_at` | OAuth |
| `api_version` | per-store Admin API version |
| `webhook_key`, `webhook_url`, `webhook_secret` | per-store callback identity |

Direction and features:

| Field | Default |
|---|---|
| `enabled` | on |
| `enable_shopify_to_erpnext` | **off** |
| `enable_erpnext_to_shopify` | **off** |
| `dry_run` | off |
| `pull_orders` / `pull_customers` | on (only relevant when the pull master is on) |
| `pull_products` | **off** — explicit `Shopify Item Map` only; on = auto-create Items |
| `create_sales_invoice` / `create_delivery_note` / `cancel_sales_order` | **off** |
| `push_items` / `push_item_updates` / `push_variants` / `push_inventory` | **off** |
| `order_sync_lookback_days` | 3 |
| `pull_order_from` | empty |
| `inventory_sync_frequency` | 60 min |
| `request_delay_seconds` / `run_request_budget` | 0.5 s / 800 |
| `sync_old_orders`, `old_orders_from/to` | one-shot backfill |

Child tables:

* `companies` → `Shopify Store Company`
* `warehouse_mapping` → `Shopify Store Warehouse`
* `taxes` → `Shopify Store Tax`
* `webhooks` → `Shopify Store Webhook`
* result fields: `last_order_sync_on`, `last_inventory_push_on`,
  `last_webhook_on`, `last_run_on`, `last_run_result`, `last_connection_status`.

### 5.2 `Shopify Store Company` (child)

`company`, `is_default`, `enabled`, `route_field`, `route_value`,
`customer_group`, `default_customer`, `default_warehouse`, `cost_center`,
`cash_bank_account`, three naming series, default sales-tax / shipping
accounts, `create_payment_entry`, `invoice_posting_date_basis`.

A company row is the *whole* company-specific configuration; nothing about a
company is hard-coded in the modules.

### 5.3 `Shopify Store Warehouse` / `Shopify Store Tax` (children)

* location id → warehouse, per company.
* Shopify tax title → ERPNext account + optional description, per company.

Both are separate child tables because Frappe child tables cannot nest.

### 5.4 `Shopify Item Map` / `Shopify Customer Map` (regular)

One row per (store, Shopify product/variant) → ERPNext Item and per (store,
Shopify customer id) → ERPNext Customer. The legacy `Ecommerce Item` table and
`Customer.shopify_customer_id` field are **read once** by the migration; the app
itself never depends on them.

### 5.5 Observability

* `Shopify Sync Run` — one row per run: store, mode, trigger, status, counters,
  request count/budget flag, note and a `failures` table
  (`Shopify Sync Failure`).
* `Shopify Webhook Log` — store, topic, `X-Shopify-Webhook-Id`, order id,
  status, result, payload, traceback. Failed rows can be replayed.

### 5.6 Catalogue picker (desk only)

Mapping a product by typing a 13-digit id is error-prone, so the desk can pick
from the live catalogue. `api.search_catalogue` reads `products.json`
(`fields=id,title,handle,status,product_type,vendor,image,variants`), normalises
it in `picker.py` (pure, unit-tested) and caches the result per store for
10 minutes — the REST API has no text search, so the term is matched in memory
against title, handle, type, vendor, ids, SKUs and barcodes. `mode=variants`
flattens one row per variant with its product context.

Writing a mapping always goes through `api.map_item` → `product.remember_item`,
so the `Shopify Item Map` row stays the only source of truth: nothing is
duplicated onto the Item master, and a product already owned by another item is
refused unless the caller explicitly forces it. The picker never creates
documents and never posts to Shopify.

---

## 6. Resolution rules

```
store    = Shopify Store (explicit for every job)
company  = routing.resolve_company(store.companies, order)
           - one enabled row -> it
           - matching route rows -> exactly one
           - is_default row
           - error (never guess)

warehouse = mapping[company][shopify_location_id]
            or company.default_warehouse
            or Stock Settings.default_warehouse (if same company)
            or error

tax account = mapping[company][tax title]
              or company.default_sales_tax_account / default_shipping_charges_account
              or error

series / cost center / cash account = company row, then company defaults
```

Fallbacks never cross a company boundary.

---

## 7. Flows

### 7.0 Order policy, the Order Sync Record and review

Every order import runs under `order_rules` + `order_policy`:

* **`Shopify Order Sync Record`** (one per `(store, shopify_order_id)`, keyed
  `SHOP-<digest>`, autoname, no trash) is the permanent audit trail: source
  revision and hash, commercial/ERP/address hash baseline, payment
  classification (`order_money.assess`: COD / Prepaid / Partial / Free /
  Unknown with the verified amounts), processing owner
  (Automatic → Courier for COD/Partial, Shopify for prepaid; Courier for any
  order PostEx has already booked; Manual otherwise), status
  (Processing / Verified / Needs Review / Cancellation Requested / Cancelled /
  Kept ERP Order / Skipped) and reason. It is written only by the sync worker
  (a write token is required by the controller) and is read-only in the desk.
* **Stale protection**: a payload whose `updated_at` revision is older than the
  last processed revision is ignored without a write; an equal revision with a
  different content hash triggers a fresh fetch from Shopify before anything is
  written.
* **Verification before booking**: `policy.verify` re-reads the submitted SO
  and records the accepted hashes. `policy.booking_amount` is the single
  amount PostEx may collect: it requires a Verified record, PKR, Courier
  ownership, an unmoved SO, a verified shipping address and an amount that
  matches the payment type (COD = grand total, Prepaid = 0, Partial = the
  outstanding part). Anything else fails closed — PostEx's
  `shopify_integration.order_policy.booking_amount` bridge refuses to book.
* **Manual review** (`order_review`, whitelisted POST): a manager can Keep the
  ERP order, Apply the latest Shopify edit or Cancel the Sales Order. Every
  action is checked against a fresh fetch under the same per-order lock, with a
  stale-`modified` guard; `rules.protected` (booked / dispatched / billed) can
  never be bypassed. `Needs Review` outcomes notify the store owner and
  Administrator (deduplicated per outcome+reason).
* A `ReviewRequired` failure resolves the transient `Shopify Import Retry`
  row: review lives in the Order Sync Record, not in the retry queue.

### 7.1 Pull: order

`webhook orders/create|updated` or the 15-minute poll → `order.import_order`
(inside a per-order `filelock`, sharing `postex-book-<SO>` with PostEx):

1. dedupe by `(store, shopify_order_id)`; adopt a legacy row only when its
   ownership is unambiguous (frozen/history-guarded, single store, company
   match); duplicates raise for review instead of adopting;
2. resolve company;
3. refunds embedded in the payload are recorded first
   (`refund.sync_refunds`) — a refund present on an uncancelled order puts the
   order into review, never automatic posting;
4. ensure customer (create/update + addresses + contact) if `pull_customers`,
   else use the mapping / default customer;
5. ensure items: `Shopify Item Map` is authoritative. When `pull_products`
   is off (default), an order containing an unmapped product is **skipped**
   as a whole; nothing is auto-created. When it is on, missing products are
   fetched once and Items are created;
6. build the Sales Order: net rates (discounts and included tax removed),
   `Actual` tax rows from the store/company mapping, dummy price list and tax
   category, currency conversion when needed, and the merchant's `order.note`
   into `custom_shopify_note`. The total is verified against the Shopify
   payment (`order_money.assess`) before submit, and re-verified from a fresh
   read before the commit;
7. submit and commit;
8. run opt-in downstream steps, each gated by
   `order_policy.downstream_allowed` (processing owner): invoice when paid and
   enabled; delivery notes for fulfillments when enabled; cancellation when
   cancelled and enabled. A Shopify-side payment fetch
   (`orders/{id}/transactions.json`) is done for paid / partial / refunded
   orders before the money decision.

A line without an item and `pull_products` off fails the whole order with the
missing SKU: a partial order would silently change the customer's invoice.
Line-quantity edits (`current_quantity < quantity`) are flagged for review;
they are only applied through the explicit **Apply latest edit** action.

`refresh_existing` (every webhook/poll for an order that already exists) re-copies
the status and the note. The note is normally typed *after* the order is placed,
so a create-only copy would be empty forever; the field is only written when it
changed, and the change is also recorded as a timeline comment. `note_attributes`
and `customer.note` are deliberately not synced. Booked / dispatched / billed
orders never take an automatic edit; local ERPNext changes or address/phone
changes hold the order for review instead of overwriting.

### 7.2 Pull: invoice

`orders/paid` (or an import of a paid order) → `invoice.ensure_invoice`, only
when the processing owner allows Shopify-side documents:

* skip unless `create_sales_invoice` and the SO is submitted;
* dedupe `(store, shopify_order_id)`, lock per order;
* `make_sales_invoice`, posting date per company basis, series, cost center;
  an invoice that would move stock or differ from the verified order total is
  refused before submit;
* submit, then optionally create a Payment Entry into the company's cash/bank
  account (`get_payment_entry`, allocated to the invoice); a resumed payment
  re-checks invoice ownership and total first.

The invoice does **not** move stock; Delivery Notes do. The webhook handlers
never run a second ensure on the payload: import/refresh owns freshness and
the downstream decision, so a stale payload cannot create documents.

### 7.3 Pull: delivery note

`orders/fulfilled|partially_fulfilled` → `fulfillment.ensure_delivery_notes`,
only when the processing owner allows Shopify-side documents:

* one DN per fulfillment, dedupe `(store, shopify_fulfillment_id)`;
* posting date = fulfillment `created_at`;
* items = only the fulfilled lines (`fulfillment_rules`: exact Shopify line id
  first, unique SKU fallback only for legacy rows, ambiguous or duplicate
  mappings refused, over-fulfilment clamped to the pending quantity and
  noted), warehouse from the location mapping;
* submit, commit; per-order lock so two fulfillments cannot both read the same
  pending quantity. Non-success fulfillment statuses
  (`pending/open/failure/failed/error/cancelled/restocked`) never ship.

### 7.4 Pull: cancellation

`orders/cancelled` → `_cancellation`: the ERPNext Sales Order is cancelled
when `cancel_sales_order` is on (or a manager presses **Cancel Sales Order**
in the review) and nothing has moved — no invoice, no Delivery Note, no
courier history, no booking doubt. Protected orders are held as
`Cancellation Requested` with a notification instead of being forced. When
PostEx has a tracking number, the booking cancellation is verified separately:
PostEx's own auto-cancel setting stays in charge, and the outcome is reported,
never assumed. The Shopify order status is always stamped. Cancelling a
Shopify fulfilment only cancels a Delivery Note the connector itself created
for this order (store, order id, company, exclusive SO ownership all checked);
anything else goes to review rather than reversing stock automatically.

### 7.5 Push: items

`Item.after_insert` / `on_update` → `product.upload_item`:

* runs only if at least one store has push enabled + `push_items`;
* skips items created from Shopify (`flags.from_shopify`);
* simple items → one product; variant items → template product with options and
  all variants (`push_variants`);
* mapping rows store product/variant/inventory item ids;
* `push_item_updates` controls updates.

### 7.5.1 Push: fulfillment

`Delivery Note.on_submit` → `fulfillment.enqueue_delivery_note_push` (hooks)
queues `run_delivery_note_push` with `enqueue_after_commit=True`. The hook
does no reads, writes or API calls inside the submit transaction; the worker
reloads the committed DN and rechecks every condition:

* skipped for a DN that came *from* Shopify (`flags.from_shopify`), a return,
  or one that already carries `shopify_fulfillment_id`;
* ownership: only stores whose processing policy allows outbound pushes;
* the line ids come from `Sales Order Item.shopify_line_item_id`, else are
  matched by unique SKU against the live Shopify order; ambiguous mappings,
  unmapped lines or over-fulfilment are refused before the POST;
* one `orders/{id}/fulfillments.json` POST, location from the warehouse map
  (an absent or ambiguous location mapping refuses the push rather than
  fulfilling from a guessed location);
* the returned fulfillment id is stamped on the DN; a per-order filelock
  prevents two DNs from both pushing.

A Shopify error is logged and never blocks the Delivery Note: the ERPNext stock
movement is the source of truth.

### 7.6 Push: inventory

Every 5 minutes, each store that is due (`inventory_sync_frequency`) pushes
changed `(warehouse, item)` pairs per Shopify location mapping:

* `Shopify Inventory Checkpoint` (one row per store/item-map/location) records
  the last success, failure, retry time and config signature — the change
  signal is `(store, map, location)`-independent and survives restarts;
* `available = actual_qty − reserved_qty − safety_stock` (per-mapping safety
  stock), floored at 0, clamping noted on the checkpoint;
* a `Bin`-less item is published as zero **only** when the mapped Item is a
  proven stock item; disabled items, templates and missing items are failures,
  never silent zeros;
* one Shopify location mapped twice, or two locations of one company sharing
  a leaf warehouse, blocks both mappings instead of double-publishing;
* `POST inventory_levels/set.json` per location; failures retry with backoff
  (unmapped daily), a manual **Push Inventory Now** forces a re-check without
  bypassing any protection;
* `inventory_synced_on` stamped on success; `inventory_item_id` fetched once
  per variant and cached on the map;
* `api.compare_inventory` is a read-only full comparison for review.

### 7.7 Backfill and polling

`sync_old_orders` flag or `api.sync_old_orders(store, from, to)` paginates
`orders.json?created_at_min/max` and imports each order. The window is bounded
at the start of the run (`updated_at_max`), the page cursor is stored with its
window and only advanced after a whole page is handled, a deliberate range
change resets the checkpoint, and dry runs never write cursors. The flag is
cleared only after a completed run, so a budget-exhausted run resumes from the
last completed page instead of skipping orders. The 15-minute poll uses the
same checkpoint scheme for its incremental window. Page sizes stay small
(≤10) so per-order transaction reads always fit the request budget.

### 7.8 Refunds (manual reconciliation)

Every Shopify refund is recorded once (`Shopify Refund Record` + transaction,
line and action child tables) with verified amounts. The record **never
creates or changes accounting documents**: an operator links an existing
submitted credit note / return note (or ignores the refund with a reason).
Changed sources go back to review, stale screens are rejected by a
`modified` token, a credit note / return note belongs to at most one refund,
and PostEx-managed orders surface their booking/return references as warnings
that require an acknowledgement note. Orders carrying refunds are never
posted automatically; partial/prepaid courier settlements are likewise held
for manual reconciliation by the PostEx evidence verifier.

### 7.9 Product mapping workspace

The `/app/shopify-product-mapping` desk page (per store, via route options)
previews the Shopify catalogue against ERPNext items and offers one-click
confirmation of unambiguous exact-SKU matches. Preview never writes; bulk
confirm refuses existing owners, conflicts and stale catalogues, and requires
Item Map write permission.

---

## 8. Idempotency and concurrency

| Risk | Mitigation |
|---|---|
| Webhook + poll import the same order | `(store, order_id)` lookup inside a per-order `filelock`, re-checked after acquiring the lock |
| Two DNs / invoices for one fulfillment | per-fulfillment `filelock` + `(store, shipment id)` lookup + pending-quantity clamp |
| Two runs create the same link | `utils.claim_field` conditional UPDATE before keeping a created document (Sales Order adoption, Payment Entry) |
| Two customers / items for one Shopify id | per-customer `filelock` that waits instead of proceeding, plus a unique index on the mapping tables |
| Duplicate webhook delivery | `X-Shopify-Webhook-Id` existing log is acknowledged and ignored |
| Two cron ticks for one store | `filelock("shopify-<kind>-<store>")`, timeout 0 |
| A broken order blocks the queue | errors are recorded in `Shopify Import Retry` and replayed with backoff; the poll continues; review-needed orders live in the Order Sync Record instead |
| Shopify edits race a booking | the import shares the `postex-book-<SO>` lock with PostEx booking; a stale Shopify revision is ignored before any write |
| Two workers book/verify one order | `policy.start` commits a Processing stamp before any work; `booking_amount` takes a locking read of the record |
| A failed async webhook job is lost | sweeper replays `Shopify Webhook Log` rows in `Error` / stale `Queued` (capped attempts) |
| Poll window skipped after a crash | `last_order_sync_on` only advances when the poll completed |
| API budget blowout | one `RequestBudget` per run, shared by every client call; the run stops cleanly and reports `budget exhausted` |
| Rate limits | 0.5 s between calls (~2 req/s), `Retry-After` honoured on 429, bounded 5xx retries |

---

## 9. Scheduler (`hooks.py`)

| Job | Cron | Notes |
|---|---|---|
| `poll_all_stores` | `*/15 * * * *` | one locked job per pulling store |
| `push_inventory_all_stores` | `*/5 * * * *` | per-store frequency gate |
| `old_order_sync` | `*/30 * * * *` | only for stores with the flag set |
| `webhook_watchdog` | `0 7 * * *` | 24 h silence alert |
| `daily_digest` | `30 8 * * *` | counts, last run, webhook age |
| `prune_logs` | daily | 90 days |

No `Scheduled Job Type` rows are created by the app; removing/renaming the app
removes the schedule with it (the failure mode that left an orphan PostEx
scheduler does not exist here).

---

## 10. API and security

* Every write endpoint checks System Manager + document permission.
* Tokens and secrets are `Password` fields (encrypted at rest).
* Webhook: guest-callable, HMAC-SHA256 over the raw body, constant-time compare,
  per-store secret and unguessable key. It creates no documents.
* The app never logs secrets; error messages contain status/response text only.

---

## 11. Migration

`migrate.import_legacy_settings`:

1. read `Shopify Setting` (Single) — never modify it;
2. create/reuse one `Shopify Store` for its domain with token, company row,
   tax rows and warehouse rows;
3. both direction masters stay **off**;
4. backfill `custom_shopify_store` on SO/SI/DN by `shopify_order_id`;
5. copy `Customer.shopify_customer_id` and `Ecommerce Item` into the new maps.

`migrate.status()` reports what is missing. Disabling the old connector is a
manual step because both enabled at once would import every order twice.

---

## 12. Implementation map

| Concern | Module |
|---|---|
| DocTypes | `doctype/shopify_store*`, `shopify_sync_run`, `shopify_sync_failure`, `shopify_webhook_log`, `shopify_item_map`, `shopify_customer_map` |
| Constants / topics / fieldnames | `constants.py` |
| Store + company resolution, validation | `config.py` |
| Pure company routing | `routing.py` |
| Pure payload maths (dates, rates, shipping, HMAC) | `payloads.py` |
| REST client, pagination, budget, retries | `client.py` |
| Static token + OAuth client credentials | `oauth.py` |
| Customers / addresses / contacts | `customer.py` |
| Products, item pull and push | `product.py` |
| Orders, poll, backfill, cancel | `order.py` |
| Order-import retry queue | `retry.py`, doctype `shopify_import_retry` |
| Invoice + Payment Entry | `invoice.py` |
| Delivery notes | `fulfillment.py` |
| Inventory push | `inventory.py` |
| Tax/price-list helpers | `taxes.py` |
| Guest webhook + signature + replay | `webhook.py` |
| Cron entry points and locks | `tasks.py` |
| Whitelisted endpoints | `api.py` |
| Custom fields | `fields.py` |
| Install / patches | `install.py`, `patches/` |
| Legacy migration | `migrate.py` |
| Desk | `public/js/*.js` |
| Reports | `report/shopify_store_health`, `report/shopify_unmapped_orders` |
| Tests | `tests/test_routing.py`, `tests/test_payloads.py` |

---

## 13. Decisions recorded

1. **Both directions default off**, including sub-features; installation is
   side-effect free.
2. **N:M store/company via a child table with routing rules**, not one company
   per store and not a hard-coded site company.
3. **One token per store**; several companies share it (Shopify cannot issue
   company-scoped tokens).
4. **Item/customer maps are per store**, because Shopify ids are store-scoped
   and two stores may collide.
5. **No stock movement on invoice** (legacy behaviour); Delivery Notes move
   stock.
6. **Tax amounts are preserved exactly** (`Actual` rows), because Shopify sends
   money, not a rate to recompute.
7. **Raw `requests` client** instead of the `shopify` python package: fewer
   pinned dependencies, explicit retries/pagination/budget.
8. **Webhook creates no documents**; one writer per document type.
9. **Company routing errors are fatal**, never guessed.

### Deferred

* Order/fulfilment push (ERPNext → Shopify).
* Refund/credit-note automation.
* Per-store ROAS/analytics dashboard (the data is present in the maps/logs).
* A UI for “sync this item now” on the Item form (API exists:
  `api.push_item`).
