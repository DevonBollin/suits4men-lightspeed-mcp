"""Sales history built a month at a time, for reports longer than one tool call can fetch.

get_sales_history reads every sale line for the period in one go. A whole year is about 14,600 lines,
and the Sale lookups double that, so 180 or 365 days runs past the tool-call timeout (seen 2026-12-17).
This module asks for one calendar month of completed sales at a time (Sale.json, completeTime between
the month's first and last moment in this computer's time zone, with the lines nested: about a tenth of
the requests), totals it per item, and keeps each finished month in state/sales_months/YYYY-MM.json.
A finished month is never fetched again; the current month is always read fresh and never saved.

sales_report adds the months up by item, matrix, vendor, category, brand or month. Each call fetches
missing months until its time budget is spent, newest first; if months are still missing it says so
and the next call carries on, so no call times out and no work is lost.

Item details (vendor, category, matrix, brand) and the on-hand quantities that sell-through needs come
from the newest complete snapshot under backups/ (read-only, taken with take_snapshot), so a report
doesn't read all 11,000 items again. Items newer than the snapshot are looked up directly.

GET only: everything here goes through the read client.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import format as fmt
from . import snapshots
from .client import as_list
from .config import STATE_DIR

CACHE_DIR = STATE_DIR / "sales_months"
MAX_MONTHS = 36
DEFAULT_BUDGET_SECONDS = 70.0  # a tool call is cut off at about 100 s (writer.py, 2026-12-16)
GROUPS = ("vendor", "matrix", "category", "brand", "item", "month")
# A month is final once its last day is this far behind: a sale rung up late or a layaway completed
# just after midnight belongs to the month it completed in, so give it a little time.
SETTLE = timedelta(days=2)
CACHE_VERSION = 1


# ---- months ------------------------------------------------------------------------------------


def month_key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def add_months(year: int, month: int, n: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + n
    return index // 12, index % 12 + 1


def month_bounds(key: str) -> tuple[datetime, datetime]:
    """The month's first moment and the next month's first moment, in this computer's time zone
    (the store's laptop), with the UTC offset each one has then (so daylight saving is right)."""
    year, month = (int(p) for p in key.split("-"))
    ny, nm = add_months(year, month, 1)
    return datetime(year, month, 1).astimezone(), datetime(ny, nm, 1).astimezone()


def last_months(count: int, now: datetime, include_current: bool) -> list[str]:
    """The last `count` whole months before `now` (oldest first), plus the current month if asked."""
    keys = []
    for n in range(count, 0, -1):
        keys.append(month_key(*add_months(now.year, now.month, -n)))
    if include_current:
        keys.append(month_key(now.year, now.month))
    return keys


def is_final(key: str, now: datetime) -> bool:
    _, end = month_bounds(key)
    return now.astimezone() >= end + SETTLE


# ---- one month's totals ------------------------------------------------------------------------


def line_net_sales(line: dict) -> float:
    """What the customer paid for the line, after discounts and before tax (NOTES.md, Sales)."""
    return ((fmt.number(line.get("calcTotal")) or 0) - (fmt.number(line.get("calcTax1")) or 0)
            - (fmt.number(line.get("calcTax2")) or 0))


def total_sales(sales: list[dict]) -> dict[str, dict]:
    """{item ID: {sold, returned, net_sales, cost, last_sold}} from completed, unvoided sales."""
    items: dict[str, dict] = {}
    for sale in sales:
        if not fmt.flag(sale.get("completed")) or fmt.flag(sale.get("voided")):
            continue
        when = fmt.date(sale.get("completeTime"))
        for line in as_list((sale.get("SaleLines") or {}).get("SaleLine")):
            item_id = fmt.ref_id(line.get("itemID"))
            if not item_id:
                continue  # a line with no item (e.g. a note or a fee)
            qty = fmt.integer(line.get("unitQuantity")) or 0
            row = items.setdefault(str(item_id), {"sold": 0, "returned": 0, "net_sales": 0.0, "cost": 0.0,
                                                  "last_sold": None})
            if qty >= 0:
                row["sold"] += qty
                if when and (row["last_sold"] is None or when > row["last_sold"]):
                    row["last_sold"] = when
            else:
                row["returned"] -= qty
            row["net_sales"] += line_net_sales(line)
            row["cost"] += (fmt.number(line.get("avgCost")) or 0) * qty
    for row in items.values():
        row["net_sales"] = round(row["net_sales"], 2)
        row["cost"] = round(row["cost"], 2)
    return items


class SalesMonths:
    """Fetches and caches months of sales. `client` is the GET-only read client."""

    def __init__(self, client, cache_dir: Path = CACHE_DIR, clock=time.monotonic, now=None):
        self.client = client
        self.cache_dir = Path(cache_dir)
        self.clock = clock
        self.now = now or (lambda: datetime.now().astimezone())
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        return self.cache_dir / f"{key}.json"

    def cached(self, key: str) -> dict | None:
        path = self._path(key)
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None  # a damaged file is fetched again
        return data if data.get("version") == CACHE_VERSION and data.get("month") == key else None

    def fetch(self, key: str) -> dict:
        """Read one month from Lightspeed and, if it is over, save it."""
        start, end = month_bounds(key)
        sales, _ = self.client.get_all("Sale.json", {
            "completeTime": f"><,{start.isoformat(timespec='seconds')},{end.isoformat(timespec='seconds')}",
            "completed": "true", "voided": "false", "archived": "true",
            "load_relations": json.dumps(["SaleLines"]), "sort": "saleID"})
        items = total_sales(sales)
        final = is_final(key, self.now())
        data = {"version": CACHE_VERSION, "month": key, "from": start.isoformat(timespec="seconds"),
                "to": end.isoformat(timespec="seconds"), "fetched": self.now().isoformat(timespec="seconds"),
                "final": final, "sales": len(sales), "items": items}
        if final:
            with self._lock:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                tmp = self._path(key).with_suffix(".tmp")
                tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, self._path(key))
        return data

    def gather(self, keys: list[str], budget: float = DEFAULT_BUDGET_SECONDS) -> tuple[dict[str, dict], list[str]]:
        """({month: data} for every month that is cached or could be fetched in time, [months still missing]).

        Missing months are fetched newest first; the budget is checked before each one."""
        found: dict[str, dict] = {}
        for key in keys:
            data = self.cached(key)
            if data is not None:
                found[key] = data
        started = self.clock()
        missing = []
        for key in sorted((k for k in keys if k not in found), reverse=True):
            if self.clock() - started > budget:
                missing.append(key)
                continue
            found[key] = self.fetch(key)
        return found, sorted(missing)


# ---- item details from the newest snapshot -------------------------------------------------------


_catalog_cache: dict[str, dict] = {}


def snapshot_catalog(backup_dir: Path = snapshots.BACKUP_DIR) -> dict | None:
    """Items, vendors, categories, matrices and brands from the newest complete snapshot, or None.

    Parsed once per snapshot and kept while the server runs."""
    complete = [s for s in snapshots.list_snapshots(backup_dir) if s.get("status") == "complete"]
    if not complete:
        return None
    name = complete[0]["snapshot"]  # newest first
    if name in _catalog_cache:
        return _catalog_cache[name]
    folder = Path(backup_dir) / name

    def records(record_type: str) -> list[dict]:
        path = folder / f"{record_type}.json"
        if not path.exists():
            return []
        return json.loads(path.read_text(encoding="utf-8")).get("records", [])

    catalog = {
        "snapshot": name,
        "items": {str(i.get("itemID")): i for i in records("Item")},
        "vendors": {str(v.get("vendorID")): fmt.text(v.get("name")) or "" for v in records("Vendor")},
        "categories": {str(c.get("categoryID")): fmt.text(c.get("fullPathName")) or fmt.text(c.get("name")) or ""
                       for c in records("Category")},
        "matrices": {str(m.get("itemMatrixID")): fmt.text(m.get("description")) or "" for m in records("ItemMatrix")},
        "brands": {str(m.get("manufacturerID")): fmt.text(m.get("name")) or "" for m in records("Manufacturer")},
    }
    _catalog_cache.clear()
    _catalog_cache[name] = catalog
    return catalog


# ---- the report ------------------------------------------------------------------------------------


GROUP_FIELDS = {"vendor": ("defaultVendorID", "vendors", "(no vendor)"),
                "matrix": ("itemMatrixID", "matrices", "(not in a matrix)"),
                "category": ("categoryID", "categories", "(no category)"),
                "brand": ("manufacturerID", "brands", "(no brand)")}


def group_key(item: dict, group_by: str) -> str:
    field = GROUP_FIELDS[group_by][0]
    return str(fmt.ref_id(item.get(field)) or 0)


def sales_report(reader, months_source: SalesMonths, months: int = 12, group_by: str = "vendor",
                 include_current_month: bool = True, vendor: str | None = None, category: str | None = None,
                 matrix_id: int | None = None, limit: int = 50, budget: float = DEFAULT_BUDGET_SECONDS,
                 catalog: dict | None = None) -> dict:
    """Units, net sales, cost and margin over whole months, grouped; with on hand and sell-through."""
    group_by = (group_by or "vendor").strip().lower()
    if group_by not in GROUPS:
        raise ValueError(f"group_by must be one of: {', '.join(GROUPS)}.")
    months = int(months)
    if not 1 <= months <= MAX_MONTHS:
        raise ValueError(f"months must be from 1 to {MAX_MONTHS}.")
    now = months_source.now()
    keys = last_months(months, now, include_current_month)
    found, missing = months_source.gather(keys, budget)
    if missing:
        done = [k for k in keys if k in found]
        return {
            "complete": False,
            "months_ready": done,
            "months_still_to_fetch": missing,
            "note": (f"Fetched {len(done)} of {len(keys)} months so far (finished months are saved on this "
                     "computer and never fetched again). Call sales_report again with the same arguments to "
                     "fetch the rest; nothing is lost between calls."),
        }

    catalog = catalog if catalog is not None else snapshot_catalog()
    items: dict[str, dict] = dict((catalog or {}).get("items") or {})
    sold_ids = {iid for data in found.values() for iid in data["items"]}
    unknown = [iid for iid in sold_ids if iid not in items]
    if unknown:
        items.update(reader._items_by_id(unknown))  # items newer than the snapshot

    # Which items the filters keep.
    keep_vendor = set(reader.vendor_ids(vendor)) if vendor else None
    keep_category = set(reader.category_ids(category)) if category else None
    if vendor and not keep_vendor:
        raise ValueError(f"No vendor matches '{vendor}'.")
    if category and not keep_category:
        raise ValueError(f"No category matches '{category}'.")

    def kept(item: dict | None) -> bool:
        if item is None:
            return not (keep_vendor or keep_category or matrix_id)
        if keep_vendor is not None and str(fmt.ref_id(item.get("defaultVendorID")) or 0) not in keep_vendor:
            return False
        if keep_category is not None and str(fmt.ref_id(item.get("categoryID")) or 0) not in keep_category:
            return False
        if matrix_id and str(fmt.ref_id(item.get("itemMatrixID")) or 0) != str(int(matrix_id)):
            return False
        return True

    names = {"vendors": dict((catalog or {}).get("vendors") or {}),
             "categories": dict((catalog or {}).get("categories") or {}),
             "matrices": dict((catalog or {}).get("matrices") or {}),
             "brands": dict((catalog or {}).get("brands") or {})}

    def blank() -> dict:
        return {"sold": 0, "returned": 0, "net_sales": 0.0, "cost": 0.0, "last_sold": None}

    def add(into: dict, row: dict) -> None:
        into["sold"] += row["sold"]
        into["returned"] += row["returned"]
        into["net_sales"] += row["net_sales"]
        into["cost"] += row["cost"]
        if row.get("last_sold") and (into["last_sold"] is None or row["last_sold"] > into["last_sold"]):
            into["last_sold"] = row["last_sold"]

    # How many months the period covers, for months of supply: the current month counts by days gone.
    span_months = len(keys) - 1 + now.day / 30.4 if include_current_month else len(keys)

    totals = blank()
    groups: dict[str, dict] = {}
    for key in keys:
        for iid, row in found[key]["items"].items():
            item = items.get(iid)
            if not kept(item):
                continue
            add(totals, row)
            if group_by == "month":
                gkey = key
            elif group_by == "item":
                gkey = iid
            else:
                gkey = group_key(item or {}, group_by)
            add(groups.setdefault(gkey, blank()), row)

    # On hand: active items in the snapshot (fresh for items looked up above), by the same groups.
    on_hand: dict[str, int] = {}
    on_hand_total = 0
    have_stock = bool(catalog) or group_by == "item"
    if have_stock and group_by != "month":
        for iid, item in items.items():
            if fmt.flag(item.get("archived")) or not kept(item):
                continue
            qoh = fmt.total_qoh(item) or 0
            if group_by == "item" and iid not in groups:
                continue
            gkey = iid if group_by == "item" else group_key(item, group_by)
            on_hand[gkey] = on_hand.get(gkey, 0) + qoh
            on_hand_total += qoh

    def finish(row: dict) -> dict:
        net_units = row["sold"] - row["returned"]
        margin = (round(100 * (row["net_sales"] - row["cost"]) / row["net_sales"], 1)
                  if row["net_sales"] > 0 else None)
        return {"net_units": net_units, "net_sales": round(row["net_sales"], 2), "cost": round(row["cost"], 2),
                "margin_pct": margin}

    def stock_columns(net_units: int, qoh: int | None) -> list:
        if qoh is None:
            return [None, None, None]
        positive = max(qoh, 0)
        through = round(100 * net_units / (net_units + positive), 1) if net_units > 0 and net_units + positive else None
        per_month = net_units / span_months
        supply = round(positive / per_month, 1) if per_month > 0 else None
        return [qoh, through, supply]

    rows = []
    sets = reader.attribute_sets() if group_by == "item" else {}
    for gkey, row in groups.items():
        f = finish(row)
        if group_by == "month":
            label = gkey
            extra = [found[gkey].get("sales"), "final" if found[gkey].get("final") else "to date"]
        elif group_by == "item":
            item = items.get(gkey) or {}
            attrs = fmt.attribute_values(item, sets)
            label = fmt.text(item.get("description")) or f"item {gkey}"
            extra = [fmt.text(item.get("customSku")), " / ".join(attrs.values()) if attrs else None]
        else:
            label = names[GROUP_FIELDS[group_by][1]].get(gkey) or (GROUP_FIELDS[group_by][2] if gkey == "0"
                                                                    else f"{group_by} {gkey}")
            extra = []
        qoh = on_hand.get(gkey, 0) if (have_stock and group_by != "month") else None
        rows.append([int(gkey) if gkey.isdigit() else gkey, label, *extra, row["sold"], row["returned"],
                     f["net_units"], f["net_sales"], f["cost"], f["margin_pct"],
                     *([] if group_by == "month" else stock_columns(f["net_units"], qoh)),
                     (row["last_sold"] or "")[:10] or None])

    columns = ["id", group_by]
    if group_by == "month":
        rows.sort(key=lambda r: r[0])
        columns = ["month", "month_label", "sales", "status"]
    elif group_by == "item":
        columns += ["custom_sku", "attributes"]
    columns += ["sold", "returned", "net_units", "net_sales", "cost", "margin_pct"]
    if group_by != "month":
        columns += ["on_hand", "sell_through_pct", "months_of_supply"]
        rows.sort(key=lambda r: -r[columns.index("net_sales")])
    columns.append("last_sold")
    if group_by == "month":  # the label column repeats the month; drop it
        rows = [[r[0], *r[2:]] for r in rows]
        columns = [c for c in columns if c != "month_label"]
    limit = max(1, min(int(limit), 500))
    shown = rows if group_by == "month" else rows[:limit]

    t = finish(totals)
    result = {
        "complete": True,
        "months": keys,
        "period": f"{found[keys[0]]['from'][:10]} to {found[keys[-1]]['to'][:10]}"
                  + (" (current month to date)" if include_current_month else ""),
        "grouped_by": group_by,
        "filters": fmt.prune({"vendor": vendor, "category": category, "matrix_id": matrix_id}),
        "units_sold": totals["sold"],
        "units_returned": totals["returned"],
        "net_units": t["net_units"],
        "net_sales": t["net_sales"],
        "cost_of_goods": t["cost"],
        "margin_pct": t["margin_pct"],
        "rows": {"columns": columns, "rows": shown},
    }
    if len(rows) > len(shown):
        result["more_rows"] = len(rows) - len(shown)
    if group_by != "month":
        if catalog:
            result["on_hand_from"] = (f"snapshot {catalog['snapshot']} (take_snapshot for newer numbers); items "
                                      "newer than it are read live")
            result["on_hand_total"] = on_hand_total
        elif group_by != "item":
            result["on_hand_from"] = "no snapshot found: run take_snapshot to add on hand and sell-through"
        result["how_to_read"] = ("sell_through_pct = net units / (net units + on hand now). months_of_supply = on hand "
                                 "/ net units per month over the period. Negative on hand (catch-all items sold "
                                 "without receiving) counts as 0. Costs are Lightspeed's average cost at the sale.")
    return fmt.prune(result)
