"""Vendor-number corrections, vendors, brands, categories and inventory counts.

Same setup as test_writer.py: canned reads, a mocked write transport, the switch in a temp folder.
"""

from __future__ import annotations

import json

import httpx
import pytest

import tests.test_writer as canned
from lightspeed_mcp.reader import InventoryReader
from lightspeed_mcp.rules import RuleViolation
from lightspeed_mcp.writer import InventoryWriter
from tests.conftest import turn_on
from tests.test_writer import CannedReads


@pytest.fixture
def reads():
    return CannedReads()


@pytest.fixture
def writer(reads, make_write_client, fake_api):
    fake_api.handler = lambda request: httpx.Response(200, json={"Item": {"itemID": "2001"}})
    return InventoryWriter(InventoryReader(reads), make_write_client())


# ---- correct_vendor_numbers ------------------------------------------------------------------------------


@pytest.fixture
def numbered(reads):
    by_id = {i["itemID"]: i for i in reads.data["Item"]}
    by_id["1346"]["ItemVendorNums"] = {"ItemVendorNum": [
        {"itemVendorNumID": "7", "vendorID": "1", "value": "CV-40RC", "cost": "63.5"},
        {"itemVendorNumID": "9", "vendorID": "21", "value": "OTHER-1"}]}
    by_id["1644"]["ItemVendorNums"] = {"ItemVendorNum": {"itemVendorNumID": "8", "vendorID": "1", "value": "CV-42RS"}}
    return reads


def test_correction_keeps_the_record_id_cost_and_other_vendors(writer, numbered):
    result = writer.correct_vendor_numbers(1, [{"item_id": 1346, "vendor_number": "CV-40R-C"}])
    assert result["requests"][0]["body"] == {"ItemVendorNums": {"ItemVendorNum": [
        {"itemVendorNumID": "7", "vendorID": "1", "value": "CV-40R-C", "cost": "63.5"},
        {"itemVendorNumID": "9", "vendorID": "21", "value": "OTHER-1"}]}, "manufacturerSku": "CV-40R-C"}


def test_correction_to_a_code_other_items_share_is_allowed(writer, numbered):
    result = writer.correct_vendor_numbers(1, [{"item_id": 1346, "vendor_number": "CV-42RS"}])  # 1644's number
    assert result["requests"][0]["body"]["ItemVendorNums"]["ItemVendorNum"][0]["value"] == "CV-42RS"


@pytest.mark.parametrize("items, message", [
    ([{"item_id": 1345, "vendor_number": "X"}], "has no vendor number for this vendor"),
    ([{"item_id": 1346, "vendor_number": "CV-40RC"}], "already has vendor number"),
    ([{"item_id": 1346, "vendor_number": ""}], "can't be blank"),
])
def test_correction_rules(writer, numbered, items, message):
    with pytest.raises(RuleViolation, match=message):
        writer.correct_vendor_numbers(1, items)


def test_clear_blanks_the_number_and_matching_manufacturer_sku(writer, numbered):
    by_id = {i["itemID"]: i for i in numbered.data["Item"]}
    by_id["1346"]["manufacturerSku"] = "CV-40RC"
    result = writer.clear_vendor_numbers(1, [1346])
    assert result["requests"][0]["body"] == {"ItemVendorNums": {"ItemVendorNum": [
        {"itemVendorNumID": "7", "vendorID": "1", "value": "", "cost": "63.5"},
        {"itemVendorNumID": "9", "vendorID": "21", "value": "OTHER-1"}]}, "manufacturerSku": ""}


def test_clear_keeps_a_different_manufacturer_sku(writer, numbered):
    result = writer.clear_vendor_numbers(1, [1644])
    assert "manufacturerSku" not in result["requests"][0]["body"]


@pytest.mark.parametrize("ids, message", [([1345], "has no vendor number"), ([], "at least one"),
                                          ([1346, 1346], "listed twice")])
def test_clear_rules(writer, numbered, ids, message):
    with pytest.raises(RuleViolation, match=message):
        writer.clear_vendor_numbers(1, ids)


# ---- vendors ------------------------------------------------------------------------------------------------


def test_rename_vendor_and_account_number(writer):
    result = writer.update_vendor(21, name="Fiorelli Supply Co.", account_number="FS-77")
    # "Co." doesn't make a different company name, but this is the vendor itself: allowed.
    assert result["requests"][0]["body"] == {"name": "Fiorelli Supply Co.", "accountNumber": "FS-77"}
    assert result["requests"][0]["path"].endswith("/Vendor/21.json")


def test_rename_vendor_to_another_vendors_name_is_refused(writer):
    with pytest.raises(RuleViolation, match="vendor 1 is already called 'San Malone'"):
        writer.update_vendor(21, name="San Malone")
    with pytest.raises(RuleViolation, match="nothing to change"):
        writer.update_vendor(21, name="Fiorelli Supply")


def test_archive_vendor(writer):
    result = writer.archive_vendor(21)        # no items, no open POs
    [request] = result["requests"]
    assert request["method"] == "DELETE" and request["path"].endswith("/Vendor/21.json") and request["body"] is None


def test_archive_vendor_in_use_is_refused(writer):
    with pytest.raises(RuleViolation, match="default vendor"):
        writer.archive_vendor(1)              # every canned item uses vendor 1


def test_archive_vendor_with_an_open_po_is_refused(writer, reads):
    reads.data["Order"].append({"orderID": "860", "vendorID": "21", "complete": "false", "archived": "false"})
    with pytest.raises(RuleViolation, match="unfinished purchase order"):
        writer.archive_vendor(21)


def test_archive_vendors(writer, reads):
    from tests.test_writer import VENDORS
    extra = [{"vendorID": "700", "name": "Broder Brothers", "archived": "false", "timeStamp": "t"},
             {"vendorID": "701", "name": "Yellowman (YMX)", "archived": "false", "timeStamp": "t"}]
    VENDORS.extend(extra)
    try:
        result = writer.archive_vendors([700, 701])
        assert [(r["method"], r["path"].split("/")[-1], r["body"]) for r in result["requests"]] == [
            ("DELETE", "700.json", None), ("DELETE", "701.json", None)]
        assert "700 Broder Brothers, 701 Yellowman (YMX)" in result["summary"]
        # one read of each kind for the batch, not one per vendor
        assert sum(1 for path, _ in reads.calls if path == "Vendor.json") == 1
        assert sum(1 for path, _ in reads.calls if path == "Item.json") == 1
    finally:
        for v in extra:
            VENDORS.remove(v)


@pytest.mark.parametrize("ids, message", [
    ([], "at least one"),
    ([21, 21], "listed twice"),
    ([21, 999], "999 do not exist"),
    ([1], "default vendor of"),                # every canned item and matrix uses vendor 1
    (list(range(2, 703)), "limit is 700"),
])
def test_archive_vendors_rules(writer, fake_api, ids, message):
    with pytest.raises(RuleViolation, match=message):
        writer.archive_vendors(ids)
    assert fake_api.requests == []


def test_archive_vendors_refuses_the_whole_call_for_an_open_po(writer, reads):
    reads.data["Order"].append({"orderID": "860", "vendorID": "21", "complete": "false", "archived": "false"})
    with pytest.raises(RuleViolation, match="21 'Fiorelli Supply' \\(unfinished purchase order 860\\)"):
        writer.archive_vendors([21])


def test_archive_vendors_refuses_a_matrix_default_vendor(writer, reads):
    reads.data["ItemMatrix"][0]["defaultVendorID"] = "21"
    with pytest.raises(RuleViolation, match="default vendor of matrix"):
        writer.archive_vendors([21])


# ---- brands --------------------------------------------------------------------------------------------------


def test_rename_brand(writer):
    result = writer.rename_brand(5, "Ascott Browne")
    assert result["requests"][0]["body"] == {"name": "Ascott Browne"}
    assert result["requests"][0]["path"].endswith("/Manufacturer/5.json")


@pytest.mark.parametrize("brand_id, name, message", [
    (5, "Caravelli", "brand 1 is already called 'Caravelli'"),
    (5, "Giorgio Fiorrelli", "looks like an existing brand"),
    (5, "Ascott Brown", "already called 'Ascott Brown'"),
    (99, "X", "does not exist"),
])
def test_rename_brand_rules(writer, brand_id, name, message):
    with pytest.raises(RuleViolation, match=message):
        writer.rename_brand(brand_id, name)


# ---- categories --------------------------------------------------------------------------------------------------


@pytest.fixture
def tree(monkeypatch):
    monkeypatch.setattr(canned, "CATEGORIES", [
        {"categoryID": "79", "name": "Pants", "fullPathName": "Pants", "parentID": "0"},
        {"categoryID": "82", "name": "Suits", "fullPathName": "Suits", "parentID": "0"},
        {"categoryID": "83", "name": "Suit", "fullPathName": "Suits/Suit", "parentID": "82"},
        {"categoryID": "84", "name": "Tuxedos", "fullPathName": "Suits/Tuxedos", "parentID": "82"},
        {"categoryID": "90", "name": "Ponchos", "fullPathName": "Suits/Ponchos", "parentID": "82"},
    ])


def test_create_category(writer, tree):
    result = writer.create_category("Vests", parent_id=82)
    assert result["requests"][0]["body"] == {"name": "Vests", "fullPathName": "Suits/Vests", "parentID": "82"}
    assert writer.create_category("Hats")["requests"][0]["body"] == {"name": "Hats", "fullPathName": "Hats",
                                                                     "parentID": "0"}


@pytest.mark.parametrize("name, parent, message", [
    ("suit", 82, "already has this name"),
    ("Hats/Caps", None, "can't contain '/'"),
    ("Boys Suits", 82, "boys"),
    ("Vests", 999, "does not exist"),
])
def test_create_category_rules(writer, tree, name, parent, message):
    with pytest.raises(RuleViolation, match=message):
        writer.create_category(name, parent_id=parent)


def test_rename_category(writer, tree):
    result = writer.rename_category(84, "Tuxedo")
    assert result["requests"][0]["body"] == {"name": "Tuxedo", "fullPathName": "Suits/Tuxedo"}


def test_rename_category_with_subcategories_is_refused(writer, tree):
    with pytest.raises(RuleViolation, match="subcategories"):
        writer.rename_category(82, "Suiting")


def test_move_category_to_a_new_parent(writer, tree):
    result = writer.move_category(84, 79)                 # Suits/Tuxedos under Pants, as a stand-in parent
    [request] = result["requests"]
    assert request["method"] == "PUT" and request["path"].endswith("/Category/84.json")
    assert request["body"] == {"parentID": "79", "fullPathName": "Pants/Tuxedos"}
    assert "first category move" in result["after"]
    top = writer.move_category(84, None)["requests"][0]["body"]
    assert top == {"parentID": "0", "fullPathName": "Tuxedos"}


def test_move_category_names_its_items(writer, tree):
    result = writer.move_category(83, None)              # the canned items are in 83
    assert "Suits/Suit' -> 'Suit' (top level)" in result["summary"] and "item(s)" in result["summary"]


@pytest.mark.parametrize("category, parent, message", [
    (82, 79, "subcategories"),                           # a branch: rebuilt leaf by leaf
    (84, 82, "already there"),
    (84, 84, "under itself"),
    (84, 999, "does not exist"),
    (90, 79, None),                                       # fine: checked separately
])
def test_move_category_rules(writer, tree, category, parent, message):
    if message is None:
        assert writer.move_category(category, parent)["requests"]
        return
    with pytest.raises(RuleViolation, match=message):
        writer.move_category(category, parent)


def test_move_category_refuses_a_name_taken_under_the_new_parent(writer, tree, monkeypatch):
    monkeypatch.setattr(canned, "CATEGORIES", canned.CATEGORIES + [
        {"categoryID": "91", "name": "Tuxedos", "fullPathName": "Pants/Tuxedos", "parentID": "79"}])
    with pytest.raises(RuleViolation, match="already has this name"):
        writer.move_category(84, 79)


def test_delete_only_an_empty_category(writer, tree):
    result = writer.delete_category(90)
    assert result["requests"][0]["method"] == "DELETE" and result["requests"][0]["path"].endswith("/Category/90.json")
    with pytest.raises(RuleViolation, match="still has items"):
        writer.delete_category(83)           # canned items are in 83
    with pytest.raises(RuleViolation, match="subcategories"):
        writer.delete_category(82)
    with pytest.raises(RuleViolation, match="matrix 12 uses"):
        writer.delete_category(79)           # matrix 12 "Caravelli Pants" is in 79


# ---- inventory counts -------------------------------------------------------------------------------------------------


def test_new_count_with_items(writer):
    result = writer.create_inventory_count("Neck ties 2026-10-27", [{"item_id": 1644, "counted": 0},
                                                                    {"item_id": 1186, "counted": 4}])
    reqs = result["requests"]
    assert [(r["method"], r["path"].split("/Account/12345/")[1]) for r in reqs] == [
        ("POST", "InventoryCount.json"), ("POST", "InventoryCountItem.json"), ("POST", "InventoryCountItem.json")]
    assert reqs[0]["body"] == {"name": "Neck ties 2026-10-27", "shopID": "1"}
    assert reqs[1]["body"] == {"inventoryCountID": "{new:count}", "itemID": "1644", "qty": "0", "employeeID": "1"}
    # On hand -27 and -16; counted 0 and 4: stock would change by +47 if reconciled.
    assert "+47" in result["summary"]
    assert any("on hand -27, counted 0 (+27)" in w for w in result["warnings"])
    assert "reconciled" in result["after"]


def test_count_is_never_reconciled(writer, fake_api, write_switch):
    turn_on(write_switch)
    replies = {"InventoryCount.json": {"InventoryCount": {"inventoryCountID": "26"}}}
    fake_api.handler = lambda request: httpx.Response(200, json=replies.get(
        request.url.path.split("/Account/12345/")[1], {"InventoryCountItem": {"inventoryCountItemID": "1"}}))
    args = ("Ties", [{"item_id": 1644, "counted": 3}])
    code = writer.create_inventory_count(*args)["confirm_code"]
    writer.create_inventory_count(*args, dry_run=False, confirm_code=code)
    paths = [r.url.path for r in fake_api.requests]
    assert not any("Reconcile" in p for p in paths)
    assert json.loads(fake_api.requests[1].content)["inventoryCountID"] == "26"


def test_add_to_an_existing_count(writer, reads):
    reads.data["InventoryCount"] = [{"inventoryCountID": "26", "name": "Ties", "archived": "false",
                                     "reconcileStatus": "awaiting_reconciliation"}]
    reads.data["InventoryCountItem"] = [{"inventoryCountItemID": "1", "inventoryCountID": "26", "itemID": "1644"}]
    result = writer.create_inventory_count(None, [{"item_id": 1186, "counted": 2}], count_id=26)
    assert [r["path"].split("/Account/12345/")[1] for r in result["requests"]] == ["InventoryCountItem.json"]
    with pytest.raises(RuleViolation, match="already in count 26"):
        writer.create_inventory_count(None, [{"item_id": 1644, "counted": 2}], count_id=26)
    reads.data["InventoryCount"][0]["reconcileStatus"] = "reconciliation_success"
    with pytest.raises(RuleViolation, match="already reconciled"):
        writer.create_inventory_count(None, [{"item_id": 1186, "counted": 2}], count_id=26)


@pytest.mark.parametrize("items, message", [
    ([{"item_id": 1644, "counted": -1}], "0 or more"),
    ([{"item_id": 1644, "counted": 1.5}], "0 or more"),
    ([{"item_id": 1644, "counted": 1}, {"item_id": 1644, "counted": 2}], "listed twice"),
    ([{"item_id": 1700, "counted": 1}], "archived"),
    ([], "at least one"),
])
def test_count_rules(writer, fake_api, items, message):
    with pytest.raises(RuleViolation, match=message):
        writer.create_inventory_count("Ties", items)
    assert fake_api.requests == []


# ---- recounts, removals and entering a sheet (the count path) ------------------------------------------------


@pytest.fixture
def open_count(reads):
    reads.data["InventoryCount"] = [{"inventoryCountID": "26", "name": "Ties", "archived": "false",
                                     "reconcileStatus": "awaiting_reconciliation"}]
    reads.data["InventoryCountItem"] = [
        {"inventoryCountItemID": "1", "inventoryCountID": "26", "itemID": "1644", "qty": "3"},
        {"inventoryCountItemID": "2", "inventoryCountID": "26", "itemID": "1644", "qty": "2"},   # entered twice
        {"inventoryCountItemID": "3", "inventoryCountID": "26", "itemID": "1186", "qty": "4"}]
    return reads


def _paths(result):
    return [(r["method"], r["path"].split("/Account/12345/")[1]) for r in result["requests"]]


def test_recount_sets_the_entry_and_drops_repeats(writer, open_count, fake_api):
    with pytest.raises(RuleViolation, match="replace_existing=true"):
        writer.create_inventory_count(None, [{"item_id": 1644, "counted": 4}], count_id=26)
    result = writer.create_inventory_count(None, [{"item_id": 1644, "counted": 4}], count_id=26, replace_existing=True)
    assert _paths(result) == [("PUT", "InventoryCountItem/1.json"), ("DELETE", "InventoryCountItem/2.json")]
    assert result["requests"][0]["body"] == {"qty": "4", "employeeID": "1"}
    assert "entry 5 -> 4" in result["requests"][0]["does"]
    assert any("recounted 4 (was entered as 5)" in w for w in result["warnings"])
    assert "+31" in result["summary"]                                     # on hand -27, counted 4
    assert fake_api.requests == []


def test_recount_at_the_same_total_is_refused(writer, open_count):
    with pytest.raises(RuleViolation, match="already in count 26 at 4"):
        writer.create_inventory_count(None, [{"item_id": 1186, "counted": 4}], count_id=26, replace_existing=True)


def test_recount_is_sent_without_reconciling(writer, open_count, fake_api, write_switch):
    turn_on(write_switch)
    fake_api.handler = lambda request: httpx.Response(200, json={"InventoryCountItem": {"inventoryCountItemID": "1"}})
    args = (None, [{"item_id": 1644, "counted": 4}], 26)
    code = writer.create_inventory_count(*args, replace_existing=True)["confirm_code"]
    writer.create_inventory_count(*args, dry_run=False, confirm_code=code, replace_existing=True)
    assert [(r.method, r.url.path.split("/Account/12345/")[1]) for r in fake_api.requests] == [
        ("PUT", "InventoryCountItem/1.json"), ("DELETE", "InventoryCountItem/2.json")]
    assert not any("Reconcile" in r.url.path for r in fake_api.requests)


def test_remove_an_item_from_a_count(writer, open_count):
    result = writer.create_inventory_count(None, [], count_id=26, remove_item_ids=[1644])
    assert _paths(result) == [("DELETE", "InventoryCountItem/1.json"), ("DELETE", "InventoryCountItem/2.json")]
    assert "take 1 item(s) out" in result["summary"]
    with pytest.raises(RuleViolation, match="not in count 26"):
        writer.create_inventory_count(None, [], count_id=26, remove_item_ids=[1345])
    with pytest.raises(RuleViolation, match="needs the count_id"):
        writer.create_inventory_count("Ties", [], remove_item_ids=[1644])
    with pytest.raises(RuleViolation, match="both counted and removed"):
        writer.create_inventory_count(None, [{"item_id": 1644, "counted": 1}], count_id=26, remove_item_ids=[1644])


def test_a_sheet_resumes_where_it_left_off(writer, open_count):
    rows = [{"item_id": 1186, "counted": 4}, {"item_id": 1345, "counted": 2}]   # 1186 is in at 4 already
    result = writer.create_inventory_count(None, rows, count_id=26, sheet="ties.csv")
    assert _paths(result) == [("POST", "InventoryCountItem.json")]
    assert "1 row(s) already in the count were skipped" in result["summary"]
    assert "this finishes the sheet" in result["summary"]
    with pytest.raises(RuleViolation, match="Nothing to enter"):
        writer.create_inventory_count(None, rows[:1], count_id=26, sheet="ties.csv")


def test_a_long_sheet_is_entered_100_at_a_time(writer, reads, monkeypatch):
    ids = [str(5000 + n) for n in range(130)]
    monkeypatch.setattr(writer, "_items_by_id", lambda wanted: {
        i: {"itemID": i, "description": f"Tie {i}", "archived": "false"} for i in wanted})
    result = writer.create_inventory_count("Ties", [{"item_id": int(i), "counted": 1} for i in ids], sheet="ties.csv")
    assert len(result["requests"]) == 101                                  # the count + 100 entries
    assert "30 more row(s) remain" in result["summary"]
    with pytest.raises(RuleViolation, match="limit is 100"):
        writer.create_inventory_count("Ties", [{"item_id": int(i), "counted": 1} for i in ids])
