"""Count sheets for a section of the store, reading a filled-in sheet back, and settling a counted section.

The migration's order (structure doc, NOTES.md): split into matrices, enter the backlog, count each section,
reconcile, then zero the section's (OLD) items and archive them. This module covers the count end of it:

  count_sheet         a CSV to count from: every item in a section, grouped by matrix and sorted by color,
                      size and fit, with the (OLD) items it replaces at the end and a blank "counted" column.
  read_count_sheet    the filled-in sheet back as create_inventory_count entries (100 per call).
  settle_section      a write tool in two steps, both tied to the section's inventory count:
                      before the count is reconciled, it adds each (OLD) item that still has stock to the count
                      at 0, so reconciling in Lightspeed zeroes them through the count (recorded as a count, the
                      way Lightspeed costs a write-off) instead of a direct stock change; after it is reconciled,
                      it archives the (OLD) items the count settled at 0. It never reconciles: that stays in
                      Lightspeed, as create_inventory_count already says.

Sheets are written to count_sheets/ in the project folder (not committed: they hold stock levels).
"""

from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path

from . import format as fmt
from .config import PROJECT_DIR
from .errors import ApiError
from .reader import batches, id_filter, relations
from .rules import RuleViolation

SHEET_DIR = PROJECT_DIR / "count_sheets"
MAX_SECTION_ITEMS = 5000
MAX_SETTLE_REQUESTS = 100
OLD_SUFFIX = re.compile(r"\(\s*old\s*\)\s*$", re.IGNORECASE)
RECONCILED = ("reconciliation_success", "reconciliation_done")
SHEET_COLUMNS = ["group", "color", "size", "fit", "description", "item_id", "custom_sku", "on_hand", "counted", "note"]
OLD_NOTE = "OLD: relabel each piece to its new item and count it there. Leave blank; settle_section counts it at 0."

# ---- sorting sizes the way the racks are --------------------------------------------------------------

LENGTHS = {"XS": 0, "S": 1, "SHORT": 1, "R": 2, "REG": 2, "L": 3, "LONG": 3, "XL": 4, "XXL": 5}
LETTER_SIZES = ["XXS", "XS", "S", "M", "L", "XL", "XXL", "2XL", "XXXL", "3XL", "4XL", "5XL", "6XL"]
FIRST_NUMBER = re.compile(r"^(\d+(?:\.\d+)?)\s*([A-Za-z]*)(.*)$")


def size_key(size: str | None) -> tuple:
    """40S < 40R < 40L < 42R; 15.5 34/35 < 16 32/33; S < M < XL < 3XL; anything else after, by text."""
    text = (size or "").strip()
    upper = text.upper()
    if upper in LETTER_SIZES:
        return (1, LETTER_SIZES.index(upper), 0, "")
    m = FIRST_NUMBER.match(text)
    if m:
        return (0, float(m.group(1)), LENGTHS.get(m.group(2).upper(), 9), m.group(3).strip().lower())
    return (2, 0, 0, upper)


def is_old(item: dict) -> bool:
    return bool(OLD_SUFFIX.search(fmt.text(item.get("description")) or ""))


# ---- which items a section holds -----------------------------------------------------------------------


def section_filters(reader, category: str | None, vendor: str | None) -> dict[str, str]:
    params: dict[str, str] = {}
    if category:
        ids = reader.category_ids(category)
        if not ids:
            raise ValueError(f"No category matches '{category}'.")
        params["categoryID"] = id_filter(ids)
    if vendor:
        ids = reader.vendor_ids(vendor)
        if not ids:
            raise ValueError(f"No vendor matches '{vendor}'.")
        params["defaultVendorID"] = id_filter(ids)
    return params


def section_items(reader, category: str | None = None, vendor: str | None = None,
                  matrix_ids: list[int] | None = None, item_ids: list[int] | None = None) -> list[dict]:
    """Active items in the section: in the category (and its subcategories) and/or from the vendor,
    plus every child of the listed matrices, plus the listed items. At least one is required."""
    if not (category or vendor or matrix_ids or item_ids):
        raise ValueError("Say which section: a category, a vendor, matrix IDs or item IDs.")
    item_relations = relations("ItemShops", "ItemAttributes")
    found: dict[str, dict] = {}
    if category or vendor:
        params = {**section_filters(reader, category, vendor), "load_relations": item_relations}
        rows, truncated = reader.client.get_all("Item.json", params, max_records=MAX_SECTION_ITEMS)
        if truncated:
            raise ValueError(f"The section has more than {MAX_SECTION_ITEMS} items; narrow it.")
        found.update({str(r.get("itemID")): r for r in rows})
    for batch in batches([str(int(m)) for m in matrix_ids or []]):
        rows, _ = reader.client.get_all("Item.json", {"itemMatrixID": id_filter(batch), "load_relations": item_relations},
                                        max_records=MAX_SECTION_ITEMS)
        found.update({str(r.get("itemID")): r for r in rows})
    if item_ids:
        listed = reader._items_by_id([str(int(i)) for i in item_ids], item_relations)
        missing = [str(int(i)) for i in item_ids if str(int(i)) not in listed]
        if missing:
            raise ValueError(f"Item(s) {', '.join(missing)} not found.")
        found.update(listed)
    return [i for i in found.values() if not fmt.flag(i.get("archived"))]


def matrix_names(reader, matrix_ids: set[str]) -> dict[str, str]:
    names: dict[str, str] = {}
    for batch in batches(sorted(matrix_ids, key=int)):
        try:
            rows, _ = reader.client.get_all("ItemMatrix.json", {"itemMatrixID": id_filter(batch), "archived": "true"})
        except ApiError:
            rows = []
        names.update({str(m.get("itemMatrixID")): fmt.text(m.get("description")) or "" for m in rows})
    return names


def attribute_triple(item: dict, sets: dict) -> tuple[str, str, str]:
    """(color, size, fit) by attribute name, falling back to slots 1-3."""
    values = fmt.attribute_values(item, sets) or {}
    lower = {k.lower(): v for k, v in values.items()}
    color = lower.get("color", "")
    size = lower.get("size", "")
    fit = lower.get("fit", lower.get("width", ""))
    if not size and values:
        others = [v for k, v in values.items() if k.lower() not in ("color", "fit", "width")]
        size = others[0] if others else ""
    return color or "", size or "", fit or ""


# ---- the sheet -------------------------------------------------------------------------------------------


def safe_name(text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 ._-]+", " ", text or "").strip()
    return re.sub(r"\s+", " ", cleaned)[:80] or "Count"


def count_sheet(reader, name: str, category: str | None = None, vendor: str | None = None,
                matrix_ids: list[int] | None = None, item_ids: list[int] | None = None,
                include_zero: bool = True, sheet_dir: Path = SHEET_DIR, now=datetime.now) -> dict:
    items = section_items(reader, category, vendor, matrix_ids, item_ids)
    if not items:
        raise ValueError("No active items in that section.")
    sets = reader.attribute_sets()
    names = matrix_names(reader, {str(fmt.ref_id(i.get("itemMatrixID"))) for i in items
                                  if fmt.ref_id(i.get("itemMatrixID"))})

    current, old = [], []
    for item in items:
        qoh = fmt.total_qoh(item) or 0
        if is_old(item):
            if qoh != 0:
                old.append(item)
            continue
        if not include_zero and qoh == 0:
            continue
        current.append(item)

    def row(item: dict, group: str, note: str = "") -> list:
        color, size, fit = attribute_triple(item, sets)
        return [group, color, size, fit, fmt.text(item.get("description")) or "", fmt.integer(item.get("itemID")),
                fmt.text(item.get("customSku")) or "", fmt.total_qoh(item) or 0, "", note]

    def group_of(item: dict) -> str:
        mid = fmt.ref_id(item.get("itemMatrixID"))
        return (names.get(str(mid)) or f"Matrix {mid}") if mid else "Not in a matrix"

    def order(item: dict) -> tuple:
        color, size, fit = attribute_triple(item, sets)
        in_matrix = 0 if fmt.ref_id(item.get("itemMatrixID")) else 1
        return (in_matrix, group_of(item).lower(), color.lower(), size_key(size), fit.lower(),
                (fmt.text(item.get("description")) or "").lower())

    rows = [row(i, group_of(i)) for i in sorted(current, key=order)]
    rows += [row(i, "OLD items (to relabel)", OLD_NOTE)
             for i in sorted(old, key=lambda i: (fmt.text(i.get("description")) or "").lower())]

    stamp = now().strftime("%Y-%m-%d")
    path = Path(sheet_dir) / f"{safe_name(name)} {stamp}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    n = 2
    while path.exists():
        path = Path(sheet_dir) / f"{safe_name(name)} {stamp} ({n}).csv"
        n += 1
    with path.open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig: Excel opens it cleanly
        writer = csv.writer(f)
        writer.writerow(SHEET_COLUMNS)
        writer.writerows(rows)

    groups: dict[str, list[int]] = {}
    for r in rows:
        g = groups.setdefault(r[0], [0, 0])
        g[0] += 1
        g[1] += r[7]
    return {
        "file": str(path),
        "items": len(rows),
        "on_hand_total": sum(r[7] for r in rows),
        "new_items": len(current),
        "new_items_on_hand": sum(fmt.total_qoh(i) or 0 for i in current),
        "old_items_with_stock": len(old),
        "old_units": sum(fmt.total_qoh(i) or 0 for i in old),
        "groups": {"columns": ["group", "items", "on_hand"], "rows": [[g, v[0], v[1]] for g, v in groups.items()]},
        "next": ("Count into the 'counted' column (every piece under its new item; blank = not counted). Then "
                 "create_inventory_count(sheet=...) enters it on a Lightspeed count. After the count is "
                 "reconciled in Lightspeed, settle_section zeroes and archives the OLD items."),
    }


def read_count_sheet(path: str, sheet_dir: Path = SHEET_DIR) -> dict:
    """The counted rows of a filled-in sheet as [{item_id, counted}], in chunks of 100 for create_inventory_count."""
    target = Path(path)
    if not target.is_absolute():
        target = Path(sheet_dir) / target
    if not target.exists():
        raise ValueError(f"No file at {target}.")
    entries, problems, old_counted = [], [], []
    seen: dict[int, int] = {}
    with target.open(newline="", encoding="utf-8-sig") as f:
        for n, record in enumerate(csv.DictReader(f), start=2):
            counted = (record.get("counted") or "").strip()
            if not counted:
                continue
            try:
                item_id = int(str(record.get("item_id") or "").strip())
                qty = float(counted)
            except ValueError:
                problems.append(f"row {n}: '{counted}' for item '{record.get('item_id')}' is not a number")
                continue
            if qty < 0 or qty != int(qty):
                problems.append(f"row {n}: item {item_id} counted '{counted}': give a whole number of 0 or more")
                continue
            if item_id in seen:
                problems.append(f"row {n}: item {item_id} is on the sheet twice (rows {seen[item_id]} and {n})")
                continue
            seen[item_id] = n
            if OLD_SUFFIX.search(record.get("description") or "") and int(qty) > 0:
                old_counted.append(f"row {n}: {record.get('description')} counted {int(qty)}")
            entries.append({"item_id": item_id, "counted": int(qty)})
    chunks = [entries[i:i + 100] for i in range(0, len(entries), 100)]
    result = {"file": str(target), "counted_items": len(entries), "counted_units": sum(e["counted"] for e in entries),
              "chunks": len(chunks), "entries": chunks}
    if problems:
        result["problems"] = problems
    if old_counted:
        result["old_items_counted"] = old_counted
        result["old_note"] = ("These OLD items were counted with stock. Relabel those pieces to their new items and "
                              "count them there; an OLD item kept above 0 can't be archived.")
    result["next"] = ("Enter the sheet with create_inventory_count(sheet=<this file>, name=...) after the user "
                      "approves the dry run; it enters 100 rows per call, so call again with the new count's "
                      "count_id until it says the sheet is finished. (Or enter each chunk as items.)")
    return result


# ---- settle_section (a write tool) --------------------------------------------------------------------------


def settle_section(writer, count_id: int, category: str | None = None, vendor: str | None = None,
                   item_ids: list[int] | None = None, dry_run: bool = True, confirm_code: str | None = None) -> dict:
    """See the module docstring. `writer` is the InventoryWriter (for its checks and the write path)."""
    from .writer import COUNT_EMPLOYEE_ID, Plan, PlannedRequest, item_label

    def build() -> "Plan":
        count = writer._get_record(f"InventoryCount/{int(count_id)}.json", "InventoryCount")
        if count is None or fmt.flag(count.get("archived")):
            raise RuleViolation(f"Refused: inventory count {count_id} was not found (or is archived).")
        status = fmt.text(count.get("reconcileStatus")) or "awaiting_reconciliation"
        count_name = fmt.text(count.get("name")) or f"count {count_id}"
        if not (category or vendor or item_ids):
            raise RuleViolation("Refused: say which section the count covered: a category, a vendor, or item IDs.")
        reader = writer.reader
        items = section_items(reader, category, vendor, None, item_ids)
        # The section's OLD items. Listed items are taken as given (e.g. brand generics that stay generic).
        listed = {str(int(i)) for i in item_ids or []}
        old = sorted((i for i in items if is_old(i) or str(i.get("itemID")) in listed),
                     key=lambda i: int(i.get("itemID")))
        if not old:
            raise RuleViolation("Refused: the section has no active (OLD) items (and no items were listed).")

        count_items, _ = writer.client.get_all("InventoryCountItem.json", {"inventoryCountID": str(int(count_id))})
        counted: dict[str, int] = {}
        for entry in count_items:  # repeated entries add up, as in Lightspeed
            iid = str(entry.get("itemID"))
            counted[iid] = counted.get(iid, 0) + (fmt.integer(entry.get("qty")) or 0)

        section_ids = {str(i.get("itemID")) for i in items}
        old_ids = {str(i.get("itemID")) for i in old}
        on_hand_before = sum(fmt.total_qoh(i) or 0 for i in items)
        new_counted = sum(q for iid, q in counted.items() if iid in section_ids and iid not in old_ids)
        outside = sorted((iid for iid in counted if iid not in section_ids), key=int)

        warnings: list[str] = []
        if outside:
            warnings.append(f"{len(outside)} item(s) in count {count_id} are outside this section (e.g. "
                            f"{', '.join(outside[:10])}); check the section matches what was counted.")
        requests: list[PlannedRequest] = []
        basis = {"count": str(int(count_id)), "status": status, "items": {}}

        if status not in RECONCILED:
            # Step 1: put each OLD item that still has stock into the count at 0.
            adding, kept = [], []
            for item in old:
                iid = str(item.get("itemID"))
                qoh = fmt.total_qoh(item) or 0
                if iid in counted:
                    if counted[iid] > 0:
                        kept.append(f"{item_label(item)} is in the count at {counted[iid]}")
                    continue
                if qoh == 0:
                    continue
                adding.append(item)
            if kept:
                warnings.append("These OLD items are counted above 0, so reconciling keeps that stock and they "
                                "won't be archived: " + "; ".join(kept) + ".")
            if not adding:
                raise RuleViolation(
                    f"Refused: every OLD item in the section is already in count {count_id} or has no stock, so "
                    "there is nothing to add. Reconcile the count in Lightspeed, then call settle_section again "
                    "to archive them.")
            more = len(adding) - MAX_SETTLE_REQUESTS
            adding = adding[:MAX_SETTLE_REQUESTS]
            zeroed = 0
            for item in adding:
                iid = str(item.get("itemID"))
                qoh = fmt.total_qoh(item) or 0
                zeroed += qoh
                basis["items"][iid] = {"timeStamp": item.get("timeStamp"), "qoh": qoh}
                requests.append(PlannedRequest(
                    f"count {item_label(item)} at 0 (on hand now {qoh})", "POST", "InventoryCountItem.json",
                    {"inventoryCountID": str(int(count_id)), "itemID": iid, "qty": "0",
                     "employeeID": COUNT_EMPLOYEE_ID}))
            if more > 0:
                warnings.append(f"{more} more OLD item(s) with stock are left for the next call (100 per call).")
            old_left = sum(fmt.total_qoh(i) or 0 for i in old) - zeroed
            summary = (
                f"Add {len(requests)} OLD item(s) to inventory count '{count_name}' ({count_id}) at 0. Reconciling "
                f"the count in Lightspeed then takes their {zeroed} unit(s) off stock as part of the count. "
                f"Section check: on hand now {on_hand_before} in total; the new items are counted at "
                f"{new_counted} so far" + (f", and {old_left} unit(s) stay on OLD items not settled here" if old_left
                                            else "") + f". If reconciled as is, the section would hold "
                f"{new_counted + old_left} ({new_counted + old_left - on_hand_before:+d} against now). Nothing "
                "changes stock now.")
            after = ("Check the count's differences in Lightspeed and reconcile it there (this server never "
                     "reconciles). Then call settle_section again with the same section and count to archive the "
                     "OLD items it settled at 0.")
            return Plan("settle_section", summary, requests, warnings, after, basis=basis)

        # Step 2: the count is reconciled. Archive OLD items that are at 0 and were in the count.
        open_orders = writer._open_orders_by_item(sorted(old_ids, key=int))
        not_counted, still_stocked, blocked = [], [], []
        for item in old:
            iid = str(item.get("itemID"))
            qoh = fmt.total_qoh(item) or 0
            if iid not in counted:
                not_counted.append(item_label(item))
                continue
            if qoh != 0:
                still_stocked.append(f"{item_label(item)} has {qoh}")
                continue
            if open_orders.get(iid):
                blocked.append(f"{item_label(item)} is on open PO {', '.join(open_orders[iid])}")
                continue
            if len(requests) >= MAX_SETTLE_REQUESTS:
                continue
            request, stock = writer._archive_request(item, [])
            requests.append(request)
            basis["items"][iid] = {"timeStamp": item.get("timeStamp"), "stock": stock}
        if not_counted:
            warnings.append(f"Not archived, not in count {count_id}: " + "; ".join(not_counted[:20])
                            + (" ..." if len(not_counted) > 20 else "") + ". Count them (at 0 if they are gone).")
        if still_stocked:
            warnings.append("Not archived, still have stock after the count: " + "; ".join(still_stocked[:20]) + ".")
        if blocked:
            warnings.append("Not archived, on an open purchase order: " + "; ".join(blocked[:20]) + ".")
        if not requests:
            raise RuleViolation("Refused: no OLD item in the section is ready to archive. " + " ".join(warnings))
        warnings.append(writer.ARCHIVE_WARNING)
        summary = (f"Archive {len(requests)} OLD item(s) that inventory count '{count_name}' ({count_id}) settled "
                   f"at 0. Each has stock 0 and is on no open PO. Section on hand now: {on_hand_before}. Items "
                   "only, never a matrix.")
        return Plan("settle_section", summary, requests, warnings, basis=basis)

    return writer._run("settle_section", dry_run, confirm_code, build)
