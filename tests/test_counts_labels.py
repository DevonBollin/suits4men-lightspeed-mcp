"""Count sheets, reading them back, settle_section, and the relabeling queue.

Same setup as test_writer.py: canned reads, a mocked write transport, the switch in a temp folder.
"""

from __future__ import annotations

import csv
import json
from datetime import datetime

import httpx
import pytest

from lightspeed_mcp import counts, labels
from lightspeed_mcp.reader import InventoryReader
from lightspeed_mcp.rules import RuleViolation
from lightspeed_mcp.writer import InventoryWriter
from tests.conftest import turn_on
from tests.test_writer import CannedReads, ids_in, item

NOW = lambda: datetime(2026, 12, 17, 14, 30, 0)  # noqa: E731


class SectionReads(CannedReads):
    """CannedReads, plus IN,[...] filters on matrix IDs, as the live API takes them."""

    def get_all(self, path, params=None, max_records=None):
        params = dict(params or {})
        wanted = params.get("itemMatrixID", "")
        if wanted.startswith("IN,"):
            params.pop("itemMatrixID")
            rows, more = super().get_all(path, params, max_records)
            return [r for r in rows if r.get("itemMatrixID") in ids_in(wanted)], more
        return super().get_all(path, params, max_records)


@pytest.fixture
def reads():
    r = SectionReads()
    r.data["Item"] += [
        item(3001, "Caravelli Suit Black (OLD)", "001111", qoh=5),
        item(3002, "Caravelli Suit Navy (OLD)", "001112", qoh=0),
        item(3003, "Caravelli Suit Grey (OLD)", "001113", qoh=2),
        item(3100, "Caravelli Black 40L Slim", "013060", 7, ("Black", "40L", "Slim"), qoh=0),
        item(3101, "Caravelli Black 40S Slim", "013061", 7, ("Black", "40S", "Slim"), qoh=1),
    ]
    r.data["InventoryCount"] = [{"inventoryCountID": "26", "name": "Caravelli suits", "archived": "false",
                                 "reconcileStatus": "awaiting_reconciliation"}]
    r.data["InventoryCountItem"] = [
        {"inventoryCountItemID": "1", "inventoryCountID": "26", "itemID": "1346", "qty": "4"},
        {"inventoryCountItemID": "2", "inventoryCountID": "26", "itemID": "3101", "qty": "2"},
        {"inventoryCountItemID": "3", "inventoryCountID": "26", "itemID": "3003", "qty": "1"},
    ]
    return r


@pytest.fixture
def reader(reads):
    return InventoryReader(reads)


@pytest.fixture
def writer(reader, make_write_client, fake_api):
    fake_api.handler = lambda request: httpx.Response(200, json={"InventoryCountItem": {"inventoryCountItemID": "9"}})
    return InventoryWriter(reader, make_write_client())


# ---- sizes ---------------------------------------------------------------------------------------------


def test_sizes_sort_like_the_racks():
    sizes = ["42R", "40L", "M", "40S", "3XL", "40R", "15.5 34/35", "S", "10.5", "XL", "15 32/33", "OS"]
    assert sorted(sizes, key=counts.size_key) == ["10.5", "15 32/33", "15.5 34/35", "40S", "40R", "40L", "42R",
                                                 "S", "M", "XL", "3XL", "OS"]


# ---- count sheets ----------------------------------------------------------------------------------------


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def test_count_sheet_groups_sorts_and_puts_old_items_last(reader, tmp_path):
    result = counts.count_sheet(reader, "Caravelli suits", category="83", sheet_dir=tmp_path, now=NOW)
    assert result["file"].endswith("Caravelli suits 2026-12-17.csv")
    rows = read_csv(result["file"])
    descriptions = [r["description"] for r in rows]
    # Matrix 7 first, sorted by color then size (40S, 40R, 40L, 42R, 50S), then items not in a matrix, then OLD.
    black = [r["size"] for r in rows if r["group"] == "Caravelli" and r["color"] == "Black"]
    assert black == ["40S", "40R", "40L", "42R"]
    assert rows[0]["color"] == "Beige"
    assert descriptions[-2:] == ["Caravelli Suit Black (OLD)", "Caravelli Suit Grey (OLD)"]  # Navy (OLD) has 0
    assert rows[-1]["note"].startswith("OLD:") and all(r["counted"] == "" for r in rows)
    assert "Old Caravelli Black 40R Slim" not in descriptions  # archived
    assert result["old_items_with_stock"] == 2 and result["old_units"] == 7


def test_count_sheet_without_zero_lines(reader, tmp_path):
    result = counts.count_sheet(reader, "x", category="83", include_zero=False, sheet_dir=tmp_path, now=NOW)
    assert "Caravelli Black 40L Slim" not in [r["description"] for r in read_csv(result["file"])]


def test_count_sheet_needs_a_section(reader, tmp_path):
    with pytest.raises(ValueError, match="section"):
        counts.count_sheet(reader, "x", sheet_dir=tmp_path)


def test_a_second_sheet_the_same_day_gets_its_own_file(reader, tmp_path):
    first = counts.count_sheet(reader, "Ties", item_ids=[1346], sheet_dir=tmp_path, now=NOW)["file"]
    second = counts.count_sheet(reader, "Ties", item_ids=[1346], sheet_dir=tmp_path, now=NOW)["file"]
    assert first != second and second.endswith("(2).csv")


def test_read_count_sheet(tmp_path):
    path = tmp_path / "sheet.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(counts.SHEET_COLUMNS)
        w.writerow(["Caravelli", "Black", "40R", "Classic", "Caravelli Black 40R Classic", 1346, "", 3, "4", ""])
        w.writerow(["Caravelli", "Black", "42R", "Slim", "Caravelli Black 42R Slim", 1644, "", 0, "", ""])
        w.writerow(["Caravelli", "Black", "40S", "Slim", "x", 3101, "", 1, "two", ""])
        w.writerow(["OLD items", "", "", "", "Caravelli Suit Black (OLD)", 3001, "", 5, "1", ""])
        w.writerow(["Caravelli", "Black", "40R", "Classic", "again", 1346, "", 3, "1", ""])
    result = counts.read_count_sheet(str(path))
    assert result["entries"] == [[{"item_id": 1346, "counted": 4}, {"item_id": 3001, "counted": 1}]]
    assert len(result["problems"]) == 2  # 'two' and the repeated item
    assert result["old_items_counted"]


# ---- settle_section ---------------------------------------------------------------------------------------


def test_settle_before_reconcile_adds_old_items_to_the_count_at_0(writer):
    result = counts.settle_section(writer, 26, category="83")
    reqs = result["requests"]
    # 3001 has stock and isn't counted; 3002 has none; 3003 is already in the count (at 1).
    assert [(r["method"], r["body"]) for r in reqs] == [
        ("POST", {"inventoryCountID": "26", "itemID": "3001", "qty": "0", "employeeID": "1"})]
    assert "takes their 5 unit(s) off stock" in result["summary"]
    assert any("3003" in w and "counted above 0" in w for w in result["warnings"])
    assert "reconcile" in result["after"]


def test_settle_never_reconciles(writer, fake_api, write_switch):
    turn_on(write_switch)
    code = counts.settle_section(writer, 26, category="83")["confirm_code"]
    counts.settle_section(writer, 26, category="83", dry_run=False, confirm_code=code)
    paths = [r.url.path for r in fake_api.requests]
    assert paths and all(p.endswith("InventoryCountItem.json") for p in paths)
    assert json.loads(fake_api.requests[0].content)["qty"] == "0"


def test_settle_after_reconcile_archives_old_items_the_count_settled(writer, reads):
    reads.data["InventoryCount"][0]["reconcileStatus"] = "reconciliation_success"
    reads.data["InventoryCountItem"].append(
        {"inventoryCountItemID": "4", "inventoryCountID": "26", "itemID": "3002", "qty": "0"})
    by_id = {i["itemID"]: i for i in reads.data["Item"]}
    for iid in ("3001",):
        by_id[iid]["ItemShops"] = {"ItemShop": [{"shopID": "0", "qoh": "0"}, {"shopID": "1", "qoh": "0"}]}
    reads.data["InventoryCountItem"].append(
        {"inventoryCountItemID": "5", "inventoryCountID": "26", "itemID": "3001", "qty": "0"})
    result = counts.settle_section(writer, 26, category="83")
    assert [(r["method"], r["path"].split("/Account/12345/")[1]) for r in result["requests"]] == [
        ("DELETE", "Item/3001.json"), ("DELETE", "Item/3002.json")]
    assert any("3003" in w and "still have stock" in w for w in result["warnings"])


def test_settle_after_reconcile_skips_old_items_not_in_the_count(writer, reads):
    reads.data["InventoryCount"][0]["reconcileStatus"] = "reconciliation_done"
    with pytest.raises(RuleViolation, match="no OLD item"):
        counts.settle_section(writer, 26, category="83")  # 3001 and 3002 were never counted; 3003 has stock


def test_settle_needs_a_section_and_a_count(writer):
    with pytest.raises(RuleViolation, match="section"):
        counts.settle_section(writer, 26)
    with pytest.raises(RuleViolation, match="not found"):
        counts.settle_section(writer, 99, category="83")


# ---- the label queue ------------------------------------------------------------------------------------


@pytest.fixture
def queue(reader, tmp_path):
    return labels.LabelQueue(reader, path=tmp_path / "state" / "label_queue.json", label_dir=tmp_path / "labels",
                             now=NOW)


def test_queue_from_a_po_uses_received_units(queue):
    result = queue.add(order_id=853)
    # Line 10: item 1644 received 1; line 11: item 1186 checked in 1.
    assert result["queued"] == "PO 853 (received)" and result["labels"] == 2
    assert queue.add(order_id=853, quantity_from="ordered", replace=True)["labels"] == 5


def test_the_same_source_is_not_queued_twice(queue):
    queue.add(order_id=853)
    with pytest.raises(ValueError, match="already queued"):
        queue.add(order_id=853)


def test_queue_from_a_count_skips_old_items(queue):
    result = queue.add(count_id=26)
    assert result["labels"] == 6  # 1346 x4, 3101 x2; 3003 (OLD) skipped
    assert result["skipped"]["old"] == [3003]


def test_queue_from_a_matrix_uses_on_hand(queue):
    result = queue.add(matrix_id=7)
    assert result["labels"] == 4  # 1346 x3, 3101 x1; negative and zero stock get none


def test_export_adds_up_sources_and_moves_them_to_history(queue):
    queue.add(count_id=26)
    queue.add(items=[{"item_id": 1346, "quantity": 2}], name="Window")
    result = queue.export()
    rows = read_csv(result["file"])
    by_id = {r["item_id"]: r for r in rows}
    assert by_id["1346"]["quantity"] == "6" and by_id["1346"]["barcode"] == "013050"
    assert by_id["1346"]["size"] == "40R" and by_id["1346"]["price"] == "599.95"
    assert [r["size"] for r in rows] == ["40S", "40R"]  # same color, sorted by size
    assert queue.show()["labels"] == 0
    with pytest.raises(ValueError, match="exported"):
        queue.add(count_id=26)


def test_export_one_row_per_label(queue):
    queue.add(items=[{"item_id": 3101, "quantity": 3}], name="x")
    rows = read_csv(queue.export(one_row_per_label=True)["file"])
    assert len(rows) == 3 and {r["quantity"] for r in rows} == {"1"}


def test_remove_and_clear(queue):
    queue.add(order_id=853)
    queue.add(matrix_id=7)
    assert queue.remove("PO 853 (received)")["queue"]["sources"] == 1
    assert queue.remove(None, everything=True)["queue"]["sources"] == 0
    with pytest.raises(ValueError, match="empty"):
        queue.export()
