"""Durable window and cursor helpers for bounded Shopify imports.

A page cursor is only meaningful for the query window that produced it.  Store
the window alongside the opaque cursor, and save a new cursor only after the
whole page has been handled.  If the request budget stops a run, the next run
replays that same page and continues from there instead of restating the full
date range.  These helpers are deliberately free of Frappe imports.
"""

from dataclasses import dataclass
from datetime import datetime, timezone

POLL_FIELDS = (
	"poll_checkpoint_from",
	"poll_checkpoint_to",
	"poll_checkpoint_cursor",
)
OLD_ORDER_FIELDS = (
	"old_orders_checkpoint_from",
	"old_orders_checkpoint_to",
	"old_orders_checkpoint_cursor",
)
MAX_ORDER_PAGE_SIZE = 10
REQUESTS_PER_ORDER = 2


def order_page_limit(budget=None, max_page: int = MAX_ORDER_PAGE_SIZE) -> int:
	"""Choose a small page that leaves budget for per-order transaction reads.

	A page fetch costs one request; a paid/partial order can need another read
	before its posting decision. Reserve two requests per order so a minimum
	request budget (10) gets four orders, not a page that can never finish.
	Default run budgets still use the bounded ten-order page.
	"""
	if budget is None:
		return max(1, int(max_page))
	if isinstance(budget, (int, float)):
		remaining = int(budget)
	else:
		try:
			remaining = int(budget.limit) - int(budget.spent)
		except (AttributeError, TypeError, ValueError):
			return max(1, int(max_page))
	headroom = max(1, remaining - 1)
	return max(1, min(int(max_page), headroom // REQUESTS_PER_ORDER))


@dataclass(frozen=True)
class Checkpoint:
	start: datetime
	end: datetime
	cursor: str = ""


def _get(store, field):
	if isinstance(store, dict):
		return store.get(field)
	return getattr(store, field, None)


def store_value(store, field):
	"""Read a field from a Frappe document/mapping or a test double."""
	return _get(store, field)


def parse_datetime(value):
	if isinstance(value, datetime):
		return value
	text = str(value or "").strip()
	if not text:
		raise ValueError("checkpoint datetime is empty")
	if text.endswith("Z"):
		text = text[:-1] + "+00:00"
	return datetime.fromisoformat(text)


def comparable_datetime(value):
	"""Compare Frappe's naive site-local datetimes without mixing offsets."""
	value = parse_datetime(value)
	if value.tzinfo is not None:
		value = value.astimezone(timezone.utc).replace(tzinfo=None)
	return value


def read_checkpoint(store, fields) -> Checkpoint | None:
	"""Return the stored in-progress window, or None when no window is saved."""
	start_field, end_field, cursor_field = fields
	start_raw = _get(store, start_field)
	end_raw = _get(store, end_field)
	if not start_raw or not end_raw:
		return None
	start = parse_datetime(start_raw)
	end = parse_datetime(end_raw)
	if comparable_datetime(end) < comparable_datetime(start):
		raise ValueError(f"{start_field}/{end_field} end is before start")
	cursor = str(_get(store, cursor_field) or "").strip()
	return Checkpoint(start=start, end=end, cursor=cursor)


def checkpoint_values(checkpoint: Checkpoint, fields) -> dict:
	start_field, end_field, cursor_field = fields
	return {
		start_field: checkpoint.start,
		end_field: checkpoint.end,
		cursor_field: checkpoint.cursor or None,
	}


def clear_values(fields) -> dict:
	start_field, end_field, cursor_field = fields
	return {start_field: None, end_field: None, cursor_field: None}


def same_range(checkpoint: Checkpoint, start, end) -> bool:
	return (
		comparable_datetime(checkpoint.start) == comparable_datetime(start)
		and comparable_datetime(checkpoint.end) == comparable_datetime(end)
	)


def safe_cursor(cursor):
	"""A saved page_info is an opaque query value, never a URL or header."""
	text = str(cursor or "").strip()
	if "://" in text or any(char in text for char in "\r\n"):
		raise ValueError("invalid saved Shopify page cursor")
	return text


def pages(client, path: str, resource_key: str, params=None, page_limit: int = 250, cursor: str = ""):
	"""Yield ``(items, next_cursor)`` for one page at a time.

	New clients expose `iter_pages`, which keeps the cursor and query-window
	contract explicit.  A simple client implementing only `paginate` remains
	usable for a fresh unscoped run; it must not be used to pretend a saved
	cursor was resumed.
	"""
	cursor = safe_cursor(cursor)
	seen = {cursor} if cursor else set()
	iterate = getattr(client, "iter_pages", None)
	if callable(iterate):
		for items, next_cursor in iterate(
			path,
			resource_key,
			params=params,
			page_limit=page_limit,
			cursor=cursor or None,
		):
			next_cursor = safe_cursor(next_cursor)
			if next_cursor:
				if next_cursor in seen:
					raise ValueError("Shopify returned a repeated page cursor")
				seen.add(next_cursor)
			yield list(items or []), next_cursor
		return
	if cursor:
		raise RuntimeError("Shopify client cannot resume a saved page cursor")
	yield list(client.paginate(path, resource_key, params=params, page_limit=page_limit) or ()), ""
