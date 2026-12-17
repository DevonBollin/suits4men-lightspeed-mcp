"""The relabeling queue: which items need price labels, how many, and a file to print them from.

Lightspeed's API has no label printing (checked 2026-12-17: the label template addresses answer 404), so
this keeps a queue on this computer and writes a CSV that label software (DYMO Connect, ZebraDesigner,
BarTender, a mail merge) can print from, or that lists what to print from Lightspeed's own label screen.

Sources, each added once under its own name so the same PO or count is never queued twice:
  a purchase order   its lines' received units (checked in + received), or the ordered units
  an inventory count the counted units of each item (the relabeling count: every piece gets its new label)
  a matrix           every child's units on hand
  items              item IDs with how many labels each

(OLD) and archived items are skipped: their labels are the ones being replaced. Export adds up every
queued source per item, writes labels/labels_<date>_<time>.csv in the project folder, and moves the
exported sources to the queue's history, so the next export holds only what is new. GET only.
"""

from __future__ import annotations

import csv
import json
import os
import threading
from datetime import datetime
from pathlib import Path

from . import format as fmt
from .client import as_list
from .config import PROJECT_DIR, STATE_DIR
from .counts import attribute_triple, is_old, size_key
from .reader import batches, id_filter, relations

QUEUE_PATH = STATE_DIR / "label_queue.json"
LABEL_DIR = PROJECT_DIR / "labels"
MAX_LABELS_PER_ITEM = 1000
LABEL_COLUMNS = ["barcode", "custom_sku", "system_sku", "upc", "description", "brand", "color", "size", "fit",
                 "price", "quantity", "item_id"]
_lock = threading.Lock()


class LabelQueue:
    def __init__(self, reader, path: Path = QUEUE_PATH, label_dir: Path = LABEL_DIR, now=datetime.now):
        self.reader = reader
        self.path = Path(path)
        self.label_dir = Path(label_dir)
        self.now = now

    # ---- the file -------------------------------------------------------------------------------

    def _load(self) -> dict:
        if not self.path.exists():
            return {"sources": [], "history": []}
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _save(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    # ---- adding -----------------------------------------------------------------------------------

    def _from_order(self, order_id: int, quantity_from: str) -> tuple[str, dict[str, int]]:
        if quantity_from not in ("received", "ordered"):
            raise ValueError("For a purchase order, quantity_from is 'received' (checked in + received) or 'ordered'.")
        lines, _ = self.reader.client.get_all("OrderLine.json", {"orderID": str(int(order_id))})
        if not lines:
            raise ValueError(f"Purchase order {order_id} has no lines (or doesn't exist).")
        wanted: dict[str, int] = {}
        for line in lines:
            if quantity_from == "ordered":
                qty = fmt.integer(line.get("quantity")) or 0
            else:
                qty = (fmt.integer(line.get("checkedIn")) or 0) + (fmt.integer(line.get("numReceived")) or 0)
            iid = str(fmt.ref_id(line.get("itemID")) or "")
            if iid and qty > 0:
                wanted[iid] = wanted.get(iid, 0) + qty
        if not wanted:
            raise ValueError(f"Purchase order {order_id} has nothing {quantity_from} yet"
                             + (" (try quantity_from='ordered')." if quantity_from == "received" else "."))
        return f"PO {int(order_id)} ({quantity_from})", wanted

    def _from_count(self, count_id: int) -> tuple[str, dict[str, int]]:
        rows, _ = self.reader.client.get_all("InventoryCountItem.json", {"inventoryCountID": str(int(count_id))})
        wanted: dict[str, int] = {}
        for row in rows:  # repeated entries add up, as in Lightspeed
            iid = str(fmt.ref_id(row.get("itemID")) or "")
            if iid:
                wanted[iid] = wanted.get(iid, 0) + (fmt.integer(row.get("qty")) or 0)
        wanted = {k: v for k, v in wanted.items() if v > 0}
        if not wanted:
            raise ValueError(f"Inventory count {count_id} has no counted units.")
        return f"count {int(count_id)}", wanted

    def _from_matrix(self, matrix_id: int) -> tuple[str, dict[str, int]]:
        rows, _ = self.reader.client.get_all("Item.json", {"itemMatrixID": str(int(matrix_id)),
                                                           "load_relations": relations("ItemShops")})
        wanted = {str(r.get("itemID")): fmt.total_qoh(r) or 0 for r in rows}
        wanted = {k: v for k, v in wanted.items() if v > 0}
        if not wanted:
            raise ValueError(f"Matrix {matrix_id} has no items with stock on hand.")
        return f"matrix {int(matrix_id)} (on hand)", wanted

    def add(self, order_id: int | None = None, count_id: int | None = None, matrix_id: int | None = None,
            items: list[dict] | None = None, quantity_from: str = "received", name: str | None = None,
            replace: bool = False) -> dict:
        given = [x is not None and x != [] for x in (order_id, count_id, matrix_id, items)]
        if sum(given) != 1:
            raise ValueError("Give exactly one source: order_id, count_id, matrix_id or items.")
        if order_id is not None:
            source, wanted = self._from_order(order_id, quantity_from)
        elif count_id is not None:
            source, wanted = self._from_count(count_id)
        elif matrix_id is not None:
            source, wanted = self._from_matrix(matrix_id)
        else:
            wanted = {}
            for entry in items:
                iid, qty = str(int(entry["item_id"])), int(entry.get("quantity") or 1)
                if not 1 <= qty <= MAX_LABELS_PER_ITEM:
                    raise ValueError(f"Item {iid}: quantity must be from 1 to {MAX_LABELS_PER_ITEM}.")
                wanted[iid] = wanted.get(iid, 0) + qty
            source = (name or "").strip() or f"items {self.now().strftime('%Y-%m-%d %H:%M')}"

        found = self.reader._items_by_id(list(wanted))
        skipped = {"old": [], "archived": [], "not_found": []}
        lines = []
        for iid, qty in sorted(wanted.items(), key=lambda kv: int(kv[0])):
            item = found.get(iid)
            if item is None:
                skipped["not_found"].append(int(iid))
            elif fmt.flag(item.get("archived")):
                skipped["archived"].append(int(iid))
            elif is_old(item):
                skipped["old"].append(int(iid))
            else:
                lines.append({"item_id": int(iid), "quantity": min(qty, MAX_LABELS_PER_ITEM)})
        if not lines:
            raise ValueError(f"Nothing to label from {source}: every item is OLD, archived or missing.")

        with _lock:
            data = self._load()
            existing = next((s for s in data["sources"] if s["source"] == source), None)
            printed = next((h for h in data["history"] if h["source"] == source), None)
            if (existing or printed) and not replace:
                where = "is already queued" if existing else f"was exported on {printed['exported'][:16]}"
                raise ValueError(f"'{source}' {where}. Pass replace=true to queue it again with today's quantities.")
            data["sources"] = [s for s in data["sources"] if s["source"] != source]
            data["sources"].append({"source": source, "added": self.now().isoformat(timespec="seconds"),
                                    "lines": lines})
            self._save(data)
        result = {"queued": source, "items": len(lines), "labels": sum(l["quantity"] for l in lines),
                  "queue": self._totals(data)}
        notes = {k: v for k, v in skipped.items() if v}
        if notes:
            result["skipped"] = notes
            if notes.get("old"):
                result["skipped_note"] = "OLD items get no new labels: their pieces are relabeled to the new items."
        return result

    # ---- showing, removing, exporting -------------------------------------------------------------

    @staticmethod
    def _totals(data: dict) -> dict:
        return {"sources": len(data["sources"]),
                "items": len({l["item_id"] for s in data["sources"] for l in s["lines"]}),
                "labels": sum(l["quantity"] for s in data["sources"] for l in s["lines"])}

    def show(self) -> dict:
        data = self._load()
        return {**self._totals(data),
                "queued": {"columns": ["source", "added", "items", "labels"],
                           "rows": [[s["source"], s["added"][:16], len(s["lines"]),
                                     sum(l["quantity"] for l in s["lines"])] for s in data["sources"]]},
                "recent_exports": [{"source": h["source"], "exported": h["exported"][:16], "file": h["file"]}
                                   for h in data["history"][-10:]]}

    def remove(self, source: str | None, everything: bool = False) -> dict:
        with _lock:
            data = self._load()
            before = len(data["sources"])
            if everything:
                data["sources"] = []
            else:
                if not source:
                    raise ValueError("Name the source to remove (as label_queue shows it), or clear the whole queue.")
                data["sources"] = [s for s in data["sources"] if s["source"] != source]
                if len(data["sources"]) == before:
                    raise ValueError(f"'{source}' is not in the queue.")
            self._save(data)
        return {"removed": before - len(data["sources"]), "queue": self._totals(data)}

    def export(self, one_row_per_label: bool = False) -> dict:
        with _lock:
            data = self._load()
            if not data["sources"]:
                raise ValueError("The label queue is empty.")
            wanted: dict[str, int] = {}
            for s in data["sources"]:
                for l in s["lines"]:
                    wanted[str(l["item_id"])] = wanted.get(str(l["item_id"]), 0) + l["quantity"]
            items = self.reader._items_by_id(list(wanted), relations("ItemShops", "ItemAttributes"))
            brands = self._brand_names({str(fmt.ref_id(i.get("manufacturerID"))) for i in items.values()
                                        if fmt.ref_id(i.get("manufacturerID"))})
            sets = self.reader.attribute_sets()
            rows, problems = [], []
            for iid, qty in wanted.items():
                item = items.get(iid)
                if item is None or fmt.flag(item.get("archived")):
                    problems.append(f"item {iid} is {'archived' if item else 'missing'} now; left out")
                    continue
                color, size, fit = attribute_triple(item, sets)
                custom, system = fmt.text(item.get("customSku")), fmt.text(item.get("systemSku"))
                price = fmt.prices(item).get("Default")
                if not custom:
                    problems.append(f"item {iid} has no custom SKU; its barcode is the system SKU")
                if not price:
                    problems.append(f"item {iid} has no price")
                rows.append([custom or system or "", custom or "", system or "", fmt.text(item.get("upc")) or "",
                             fmt.text(item.get("description")) or "",
                             brands.get(str(fmt.ref_id(item.get("manufacturerID")))) or "", color, size, fit,
                             f"{price:.2f}" if price else "", qty, int(iid)])
            rows.sort(key=lambda r: (r[4].lower().replace(f" {r[6]} {r[7]} {r[8]}".lower(), ""), r[6].lower(),
                                     size_key(r[7]), r[8].lower()))
            stamp = self.now().strftime("%Y-%m-%d_%H%M%S")
            path = self.label_dir / f"labels_{stamp}.csv"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", newline="", encoding="utf-8-sig") as f:
                out = csv.writer(f)
                out.writerow(LABEL_COLUMNS)
                for r in rows:
                    if one_row_per_label:
                        out.writerows([r[:10] + [1, r[11]]] * r[10])
                    else:
                        out.writerow(r)
            exported = self.now().isoformat(timespec="seconds")
            data["history"] += [{"source": s["source"], "exported": exported, "file": str(path),
                                 "labels": sum(l["quantity"] for l in s["lines"])} for s in data["sources"]]
            data["history"] = data["history"][-500:]
            sources = [s["source"] for s in data["sources"]]
            data["sources"] = []
            self._save(data)
        result = {"file": str(path), "items": len(rows), "labels": sum(r[10] for r in rows), "sources": sources,
                  "barcode": "barcode = the custom SKU (the system SKU when an item has none); Lightspeed's register "
                             "scans either.",
                  "how_to_print": ("Open the CSV in the label printer's software (DYMO Connect, ZebraDesigner, "
                                   "BarTender) as a data source, map the columns onto the label, and print with "
                                   "'quantity' as copies" + (" (one row per label here)." if one_row_per_label else
                                                             ". Or print the same items from Lightspeed's label "
                                                             "screen using this list."))}
        if problems:
            result["check"] = problems
        return result

    def _brand_names(self, ids: set[str]) -> dict[str, str]:
        names: dict[str, str] = {}
        for batch in batches(sorted(ids, key=int)):
            rows, _ = self.reader.client.get_all("Manufacturer.json", {"manufacturerID": id_filter(batch)})
            names.update({str(m.get("manufacturerID")): fmt.text(m.get("name")) or "" for m in as_list(rows)})
        return names
