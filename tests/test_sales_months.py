"""sales_report: months fetched one at a time, finished months saved, reports grouped by vendor/matrix/month."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from lightspeed_mcp import sales_months as sm

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def sale(sale_id, when, lines, completed="true", voided="false"):
    return {"saleID": str(sale_id), "completed": completed, "voided": voided, "completeTime": when,
            "SaleLines": {"SaleLine": lines if len(lines) != 1 else lines[0]}}  # one line comes as an object


def line(item_id, qty, total, tax="0", cost="10"):
    return {"itemID": str(item_id), "unitQuantity": str(qty), "calcTotal": str(total), "calcTax1": tax,
            "calcTax2": "0", "avgCost": cost}


# Sales by month (the month a sale completed in).
SALES = {
    "2026-10": [sale(1, "2026-10-03T15:00:00+00:00", [line(100, 2, 220, tax="20", cost="40"), line(200, 1, 50)]),
                sale(2, "2026-10-09T15:00:00+00:00", [line(100, 9, 999)], voided="true")],
    "2026-11": [sale(3, "2026-11-12T15:00:00+00:00", [line(100, -1, -110, tax="-10", cost="40")]),
                sale(4, "2026-11-20T15:00:00+00:00", [line(300, 3, 90, cost="5")])],
    "2026-12": [sale(5, "2026-12-15T15:00:00+00:00", [line(200, 2, 100)])],
}


class Client:
    def __init__(self):
        self.calls = []

    def get_all(self, path, params=None, max_records=None):
        assert path == "Sale.json"
        self.calls.append(dict(params))
        start = params["completeTime"].split(",")[1]
        key = start[:7]
        return list(SALES.get(key, [])), False


class Reader:
    def __init__(self, client):
        self.client = client

    def vendor_ids(self, vendor):
        return {"tallia": ["7"]}.get(vendor.lower(), [vendor] if vendor.isdigit() else [])

    def category_ids(self, category):
        return ["83"] if category else []

    def attribute_sets(self):
        return {}

    def _items_by_id(self, ids, relations=None):
        return {i: {"itemID": i, "description": f"New item {i}", "defaultVendorID": "9"} for i in ids}


def item(iid, vendor, matrix="0", qoh=0, archived="false", category="83"):
    return {"itemID": str(iid), "description": f"Item {iid}", "defaultVendorID": vendor, "itemMatrixID": matrix,
            "categoryID": category, "manufacturerID": "0", "archived": archived,
            "ItemShops": {"ItemShop": [{"shopID": "0", "qoh": str(qoh)}, {"shopID": "1", "qoh": str(qoh)}]}}


CATALOG = {
    "snapshot": "2026-12-17_114305",
    "items": {"100": item(100, "7", matrix="7", qoh=4), "200": item(200, "21", qoh=-3),
              "400": item(400, "7", matrix="7", qoh=6)},  # 300 is newer than the snapshot
    "vendors": {"7": "Tallia", "21": "Brand Q", "9": "Renoir"},
    "categories": {"83": "Suits/Suit"},
    "matrices": {"7": "Caravelli Suit"},
    "brands": {},
}


@pytest.fixture
def months(tmp_path):
    return sm.SalesMonths(Client(), cache_dir=tmp_path / "months", now=lambda: NOW)


def report(months, **kwargs):
    return sm.sales_report(Reader(months.client), months, catalog=CATALOG, **{"months": 2, **kwargs})


def test_month_bounds_and_last_months():
    assert sm.last_months(2, NOW, True) == ["2026-10", "2026-11", "2026-12"]
    assert sm.last_months(1, NOW, False) == ["2026-11"]
    assert sm.add_months(2026, 12, 1) == (2027, 1)
    start, end = sm.month_bounds("2026-12")
    assert (start.month, end.year, end.month, start.day) == (12, 2027, 1, 1)


def test_one_request_per_month_with_lines_nested(months):
    report(months)
    params = months.client.calls[0]
    assert params["completed"] == "true" and params["voided"] == "false"
    assert params["load_relations"] == '["SaleLines"]'
    assert params["completeTime"].startswith("><,2026-12-01T00:00:00")
    assert len(months.client.calls) == 3


def test_finished_months_are_saved_and_never_fetched_again(months, tmp_path):
    report(months)
    saved = sorted(p.name for p in (tmp_path / "months").iterdir())
    assert saved == ["2026-10.json", "2026-11.json"]  # December is still open: never saved
    months.client.calls.clear()
    report(months)
    assert [c["completeTime"][3:10] for c in months.client.calls] == ["2026-12"]


def test_totals_skip_voided_sales_and_count_returns(months):
    result = report(months, include_current_month=False)
    assert result["units_sold"] == 6 and result["units_returned"] == 1 and result["net_units"] == 5
    assert result["net_sales"] == 200 + 50 - 100 + 90
    assert result["cost_of_goods"] == 80 + 10 - 40 + 15


def test_grouped_by_vendor_with_on_hand_and_sell_through(months):
    result = report(months, include_current_month=False)
    cols = result["rows"]["columns"]
    rows = {r[1]: dict(zip(cols, r)) for r in result["rows"]["rows"]}
    tallia = rows["Tallia"]
    assert tallia["net_units"] == 1 and tallia["on_hand"] == 10  # items 100 and 400
    assert tallia["sell_through_pct"] == round(100 * 1 / 11, 1)
    assert rows["Brand Q"]["on_hand"] == -3 and rows["Brand Q"]["sell_through_pct"] == 100.0  # negative counts as 0
    assert rows["Renoir"]["net_units"] == 3  # item 300 read live: it is newer than the snapshot
    assert "2026-12-17_114305" in result["on_hand_from"]


def test_grouped_by_matrix_and_filtered_by_vendor(months):
    result = report(months, group_by="matrix", vendor="tallia")
    assert [r[1] for r in result["rows"]["rows"]] == ["Caravelli Suit"]
    assert result["net_units"] == 1


def test_grouped_by_month(months):
    result = report(months, group_by="month")
    assert result["rows"]["columns"][:2] == ["month", "sales"]
    assert [r[0] for r in result["rows"]["rows"]] == ["2026-10", "2026-11", "2026-12"]
    assert result["rows"]["rows"][-1][2] == "to date"


def test_a_call_that_runs_out_of_time_says_so_and_keeps_what_it_fetched(tmp_path):
    ticks = iter(range(0, 1000, 50))
    months = sm.SalesMonths(Client(), cache_dir=tmp_path / "m", now=lambda: NOW, clock=lambda: next(ticks))
    result = sm.sales_report(Reader(months.client), months, months=3, budget=60, catalog=CATALOG)
    assert result["complete"] is False
    assert result["months_still_to_fetch"] and "call sales_report again" in result["note"].lower()
    # Newest first: the most recent months are the ones already fetched.
    assert "2026-12" in result["months_ready"]


def test_bad_arguments():
    months = sm.SalesMonths(Client(), now=lambda: NOW)
    with pytest.raises(ValueError, match="group_by"):
        sm.sales_report(Reader(months.client), months, group_by="color", catalog=CATALOG)
    with pytest.raises(ValueError, match="months"):
        sm.sales_report(Reader(months.client), months, months=40, catalog=CATALOG)


def test_a_damaged_cache_file_is_fetched_again(months, tmp_path):
    (tmp_path / "months").mkdir()
    (tmp_path / "months" / "2026-10.json").write_text("{not json")
    report(months)
    assert json.loads((tmp_path / "months" / "2026-10.json").read_text())["month"] == "2026-10"


def test_snapshot_catalog_reads_the_newest_complete_snapshot(tmp_path):
    for name, complete in (("2026-12-16_112336", True), ("2026-12-17_114305", True), ("2026-12-17_120000", False)):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "Item.json").write_text(json.dumps({"key": "itemID", "records": [{"itemID": "1", "n": name}]}))
        (folder / "Vendor.json").write_text(json.dumps({"key": "vendorID", "records": [{"vendorID": "7", "name": "T"}]}))
        if complete:
            (folder / "manifest.json").write_text("{}")
    sm._catalog_cache.clear()
    catalog = sm.snapshot_catalog(tmp_path)
    assert catalog["snapshot"] == "2026-12-17_114305"
    assert catalog["items"]["1"]["n"] == "2026-12-17_114305" and catalog["vendors"] == {"7": "T"}
