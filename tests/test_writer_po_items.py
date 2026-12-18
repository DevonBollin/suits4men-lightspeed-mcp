"""Standalone items, purchase orders and PO lines: payloads, rules, and "{new:...}" references.

Same setup as test_writer.py: canned reads, a mocked write transport, the switch in a temp folder.
"""

from __future__ import annotations

import json

import httpx
import pytest

from lightspeed_mcp.errors import WriteRefused
from lightspeed_mcp.reader import InventoryReader
from lightspeed_mcp.rules import RuleViolation
from lightspeed_mcp.writer import InventoryWriter, Plan, PlannedRequest, fill_in_new_ids, new_ref
from tests.conftest import turn_on
from tests.test_writer import CannedReads


@pytest.fixture
def reads():
    return CannedReads()


@pytest.fixture
def writer(reads, make_write_client, fake_api):
    fake_api.handler = lambda request: httpx.Response(200, json={"Item": {"itemID": "2001"}})
    return InventoryWriter(InventoryReader(reads), make_write_client())


SHIRT = {"description": "Dress Shirt White 15.5 32/33", "category_id": 116, "vendor_id": 21, "cost": 18,
         "price": 59.95}


# ---- create_items ---------------------------------------------------------------------------------


def test_standalone_item_payload_gets_the_next_free_sku(writer):
    result = writer.create_items([SHIRT])
    [request] = result["requests"]
    assert request["method"] == "POST" and request["path"].endswith("/Item.json")
    assert request["body"] == {
        "description": "Dress Shirt White 15.5 32/33", "itemType": "default", "categoryID": "116",
        "defaultVendorID": "21", "tax": "true", "taxClassID": "1", "customSku": "013101", "defaultCost": "18.00",
        "Prices": {"ItemPrice": [{"amount": "59.95", "useTypeID": "1", "useType": "Default"}]},
    }
    assert "itemMatrixID" not in request["body"] and "ItemAttributes" not in request["body"]


def test_standalone_items_get_distinct_skus_and_keep_given_ones(writer):
    result = writer.create_items([SHIRT, {**SHIRT, "description": "Dress Shirt Blue 16 34/35", "custom_sku": "013102"}])
    assert [r["body"]["customSku"] for r in result["requests"]] == ["013101", "013102"]
    result = writer.create_items([{**SHIRT, "custom_sku": "013101"}, {**SHIRT, "description": "Dress Shirt Pink 15"}])
    assert [r["body"]["customSku"] for r in result["requests"]] == ["013101", "013102"]


def test_suit_like_standalone_items_are_flagged(writer):
    result = writer.create_items([{**SHIRT, "description": "Caravelli Navy 44R Slim", "category_id": 83}])
    assert any("looks like a suit" in w or "variant of matrix 7" in w for w in result["warnings"])


@pytest.mark.parametrize("entry, message", [
    ({**SHIRT, "description": "Caravelli Pants Black 34"}, "Pants are stocked in their own matrices"),
    ({**SHIRT, "description": "Caravelli Suits"}, "already has the description"),   # an active item's
    ({**SHIRT, "description": "Shirt A0000200IX White"}, "vendor code"),
    ({**SHIRT, "description": "Boys Dress Shirt 8"}, "boys"),
    ({**SHIRT, "custom_sku": "012911"}, "already used by item 1345"),
    ({**SHIRT, "category_id": 999}, "category 999"),
    ({**SHIRT, "vendor_id": 999}, "vendor 999"),
    ({**SHIRT, "price": 0}, "more than 0"),
    ({**SHIRT, "cost": None}, "not a number"),
])
def test_standalone_item_rules(writer, fake_api, entry, message):
    with pytest.raises(RuleViolation, match=message):
        writer.create_items([entry])
    assert fake_api.requests == []


def test_the_same_new_description_twice_is_refused(writer):
    with pytest.raises(RuleViolation, match="already has the description"):
        writer.create_items([SHIRT, dict(SHIRT)])


# ---- create_purchase_order ------------------------------------------------------------------------


def test_new_po_payload(writer):
    result = writer.create_purchase_order(vendor_id=1, ref_num="INV-5521", ship_cost=58.82)
    [request] = result["requests"]
    assert request["method"] == "POST" and request["path"].endswith("/Order.json")
    assert request["body"] == {"vendorID": "1", "shopID": "1", "refNum": "INV-5521", "shipCost": "58.82",
                               "otherCost": "0.00", "shippingCostMethod": "evenly",
                               "discountMethod": "evenly"}


@pytest.mark.parametrize("kwargs, message", [
    (dict(vendor_id=1, ref_num="112423"), "already purchase order 853"),   # the same invoice entered twice
    (dict(vendor_id=1, ref_num=" 112423 "), "already purchase order 853"),
    (dict(vendor_id=1, ref_num=""), "invoice or order number"),
    (dict(vendor_id=999, ref_num="1"), "vendor 999"),
    (dict(vendor_id=1, ref_num="1", ship_cost=-5), "negative"),
])
def test_new_po_rules(writer, fake_api, kwargs, message):
    with pytest.raises(RuleViolation, match=message):
        writer.create_purchase_order(**kwargs)
    assert fake_api.requests == []


def test_another_vendor_may_use_the_same_reference(writer):
    assert writer.create_purchase_order(vendor_id=21, ref_num="112423")["request_count"] == 1


# ---- remove_po_lines ----------------------------------------------------------------------------------


def test_remove_unreceived_line(writer, reads, fake_api, write_log, write_switch):
    reads.data["OrderLine"].append({"orderLineID": "13", "orderID": "853", "itemID": "1345", "quantity": "2",
                                    "numReceived": "0", "checkedIn": "0", "price": "63.50", "timeStamp": "t"})
    result = writer.remove_po_lines(853, [13])
    [request] = result["requests"]
    assert request["method"] == "DELETE" and request["path"].endswith("/OrderLine/13.json") and request["body"] is None
    turn_on(write_switch)
    writer.remove_po_lines(853, [13], dry_run=False, confirm_code=result["confirm_code"])
    assert fake_api.requests[0].method == "DELETE" and fake_api.requests[0].content == b""
    assert write_log.entries()[0]["before"]["quantity"] == "2"


@pytest.mark.parametrize("order_id, line_ids, message", [
    (853, [10], "1 received"),            # something already received
    (853, [11], "1 checked in"),
    (853, [12], "not on purchase order 853"),
    (400, [1], "finished"),
    (853, [], "at least one"),
])
def test_remove_line_rules(writer, fake_api, order_id, line_ids, message):
    with pytest.raises((RuleViolation, WriteRefused), match=message):
        writer.remove_po_lines(order_id, line_ids)
    assert fake_api.requests == []


# ---- "{new:...}": a later request uses an ID created earlier in the same plan --------------------------


def test_new_ids_are_filled_in_from_earlier_replies(writer, fake_api, write_switch):
    turn_on(write_switch)
    replies = iter([httpx.Response(200, json={"Order": {"orderID": "900"}}),
                    httpx.Response(200, json={"Item": {"itemID": "2500"}}),
                    httpx.Response(200, json={"OrderLine": {"orderLineID": "3000"}})])
    fake_api.handler = lambda request: next(replies)
    plan = Plan("intake_invoice", "test", [
        PlannedRequest("po", "POST", "Order.json", {"vendorID": "1", "shopID": "1", "refNum": "X"}, creates="order"),
        PlannedRequest("item", "POST", "Item.json", {"description": "Tie Navy", "customSku": "013101"}, creates="item:1"),
        PlannedRequest("line", "POST", "OrderLine.json", {"orderID": new_ref("order"), "itemID": new_ref("item:1"),
                                                          "quantity": "1"}),
    ])
    result = writer._execute(plan, plan.confirm_code())
    assert result["finished"] is True and result["created"] == {"order": "900", "item:1": "2500"}
    assert json.loads(fake_api.requests[2].content) == {"orderID": "900", "itemID": "2500", "quantity": "1"}


def test_an_unknown_new_reference_is_an_error():
    with pytest.raises(WriteRefused, match="was not created"):
        fill_in_new_ids({"orderID": new_ref("order")}, {})


# ---- update_purchase_order and update_po_lines ---------------------------------------------------------


def test_update_po_sends_only_changes(writer):
    result = writer.update_purchase_order(853, ref_num="112423", ship_cost=58.82, ordered_date="2026-10-20",
                                          received_date="2026-10-27")
    assert result["requests"][0]["body"] == {"shipCost": "58.82", "orderedDate": "2026-10-20",
                                             "receivedDate": "2026-10-27"}
    assert any("Check In" in w for w in result["warnings"])


def test_update_po_shipping_split(writer, reads):
    result = writer.update_purchase_order(853, shipping_split="evenly")
    assert result["requests"][0]["body"] == {"shippingCostMethod": "evenly"}
    assert any("already added to inventory" in w for w in result["warnings"])  # line 11 is checked in
    reads.data["Order"][0]["shippingCostMethod"] = "evenly"
    with pytest.raises((RuleViolation, WriteRefused), match="nothing to change"):  # sent only when it changes
        writer.update_purchase_order(853, shipping_split="Evenly")
    with pytest.raises((RuleViolation, WriteRefused), match="shipping_split must be one of"):
        writer.update_purchase_order(853, shipping_split="by cost")


@pytest.mark.parametrize("kwargs, message", [
    (dict(order_id=854, ref_num="112423"), "already purchase order 853"),
    (dict(order_id=853, ref_num="112423"), "nothing to change"),
    (dict(order_id=853, ordered_date="20/10/2026"), "not a date"),
    (dict(order_id=400, ship_cost=1), "finished"),
])
def test_update_po_rules(writer, kwargs, message):
    with pytest.raises((RuleViolation, WriteRefused), match=message):
        writer.update_purchase_order(**kwargs)


def test_dates_need_lines(writer, reads):
    reads.data["Order"].append({"orderID": "855", "vendorID": "1", "refNum": "9999", "complete": "false",
                                "archived": "false"})
    with pytest.raises(RuleViolation, match="no lines yet"):
        writer.update_purchase_order(855, ordered_date="2026-10-20")


def test_update_line_quantity_and_cost(writer):
    result = writer.update_po_lines(853, [{"order_line_id": 10, "quantity": 5, "unit_cost": 70}])
    assert result["requests"][0]["body"] == {"quantity": "5", "price": "70.00", "originalPrice": "70.00"}


def test_line_rules(writer, reads):
    reads.data["OrderLine"][0]["numReceived"] = "2"
    with pytest.raises(RuleViolation, match="can't be lowered to 1"):
        writer.update_po_lines(853, [{"order_line_id": 10, "quantity": 1}])
    with pytest.raises(RuleViolation, match="already added to inventory"):
        writer.update_po_lines(853, [{"order_line_id": 11, "unit_cost": 50}])   # 1 checked in
    with pytest.raises(RuleViolation, match="nothing to change"):
        writer.update_po_lines(853, [{"order_line_id": 10, "quantity": 3}])


# ---- set_vendor_numbers -------------------------------------------------------------------------------------


@pytest.fixture
def numbered(reads):
    by_id = {i["itemID"]: i for i in reads.data["Item"]}
    by_id["1346"]["ItemVendorNums"] = {"ItemVendorNum": {"itemVendorNumID": "7", "vendorID": "1", "value": "CV-40RC"}}
    by_id["1345"]["ItemVendorNums"] = {"ItemVendorNum": {"itemVendorNumID": "8", "vendorID": "21", "value": "GF-1"}}
    return reads


def test_vendor_number_payload_keeps_existing_numbers(writer, numbered):
    result = writer.set_vendor_numbers(1, [{"item_id": 1345, "vendor_number": "CV-50SC"}])
    # The new number carries the item's cost: Lightspeed would otherwise set the vendor cost to 0.
    assert result["requests"][0]["body"] == {"ItemVendorNums": {"ItemVendorNum": [
        {"itemVendorNumID": "8", "vendorID": "21", "value": "GF-1"},
        {"vendorID": "1", "value": "CV-50SC", "cost": "63.50"}]}, "manufacturerSku": "CV-50SC"}


def test_one_style_code_on_many_items(writer, numbered):
    """Renoir prints '201-19' for every size and fit of a style and color: it may go on all of them."""
    result = writer.set_vendor_numbers(1, [{"item_id": 1644, "vendor_number": "cv-40rc"},
                                           {"item_id": 1345, "vendor_number": "CV-40RC"}])
    assert [r["body"]["ItemVendorNums"]["ItemVendorNum"][-1]["value"] for r in result["requests"]] == [
        "cv-40rc", "CV-40RC"]
    # Already on item 1346: noted once, not refused.
    [note] = [w for w in result["warnings"] if "also on" in w]
    assert "item 1346" in note and "matched by matrix" in note


def test_same_number_already_saved_fills_only_manufacturer_sku(writer, numbered):
    """An item that has the vendor's number but no Manufacturer SKU gets the SKU alone."""
    result = writer.set_vendor_numbers(1, [{"item_id": 1346, "vendor_number": "CV-40RC"}])
    [req] = result["requests"]
    assert req["body"] == {"manufacturerSku": "CV-40RC"}
    assert "already saved" in req["does"]


def test_same_number_and_manufacturer_sku_is_refused(writer, numbered):
    by_id = {i["itemID"]: i for i in numbered.data["Item"]}
    by_id["1346"]["manufacturerSku"] = "CV-40RC"
    with pytest.raises(RuleViolation, match="nothing to change"):
        writer.set_vendor_numbers(1, [{"item_id": 1346, "vendor_number": "CV-40RC"}])


@pytest.mark.parametrize("items, message", [
    ([{"item_id": 1346, "vendor_number": "CV-NEW"}], "already has vendor number 'CV-40RC'"),  # one per vendor
    ([{"item_id": 1644, "vendor_number": " "}], "blank"),
    ([{"item_id": 1644, "vendor_number": "A"}, {"item_id": 1644, "vendor_number": "B"}], "listed twice"),
])
def test_vendor_number_rules(writer, numbered, items, message):
    with pytest.raises(RuleViolation, match=message):
        writer.set_vendor_numbers(1, items)


# ---- intake_invoice ------------------------------------------------------------------------------------------


INVOICE = dict(vendor_id=1, invoice_number="INV-7001", invoice_date="2026-10-24", ship_cost=40, lines=[
    {"item_id": 1345, "quantity": 2, "unit_cost": 63.5, "vendor_number": "CV-50SC"},
    {"matrix_id": 7, "color": "Cobalt", "size": "44R", "fit": "Slim", "quantity": 1, "unit_cost": 63.5, "price": 599.95},
    {"new_item": {"description": "Silk Tie Navy", "category_id": 116, "price": 39.95}, "quantity": 6, "unit_cost": 8},
])


def test_intake_plan_for_a_new_invoice(writer):
    result = writer.intake_invoice(**INVOICE)
    reqs = result["requests"]
    assert [(r["method"], r["path"].split("/Account/12345/")[1]) for r in reqs] == [
        ("POST", "Order.json"), ("PUT", "Item/1345.json"), ("POST", "Item.json"), ("POST", "Item.json"),
        ("POST", "OrderLine.json"), ("POST", "OrderLine.json"), ("POST", "OrderLine.json"),
        ("PUT", "Order/{new:order}.json")]
    assert reqs[0]["body"] == {"vendorID": "1", "shopID": "1", "refNum": "INV-7001", "shipCost": "40.00",
                               "otherCost": "0.00", "shippingCostMethod": "evenly",
                               "discountMethod": "evenly"}
    assert reqs[1]["body"] == {"ItemVendorNums": {"ItemVendorNum": [{"vendorID": "1", "value": "CV-50SC",
                                                                     "cost": "63.50"}]}, "manufacturerSku": "CV-50SC"}
    variant, tie = reqs[2]["body"], reqs[3]["body"]
    assert variant["itemMatrixID"] == "7" and variant["description"] == "Caravelli Cobalt 44R Slim"
    assert variant["Prices"]["ItemPrice"][0]["amount"] == "599.95" and variant["customSku"] == "013101"
    assert tie["description"] == "Silk Tie Navy" and tie["defaultVendorID"] == "1" and tie["customSku"] == "013102"
    assert [r["body"]["itemID"] for r in reqs[4:7]] == ["1345", "{new:item:2}", "{new:item:3}"]
    assert all(r["body"]["orderID"] == "{new:order}" for r in reqs[4:7])
    assert [r["body"]["numReceived"] for r in reqs[4:7]] == ["2", "1", "6"]
    assert reqs[7]["body"]["orderedDate"] == "2026-10-24" and "receivedDate" in reqs[7]["body"]
    assert "Add Received To Inventory" in result["after"]


def test_intake_runs_with_real_ids_filled_in(writer, fake_api, write_switch):
    turn_on(write_switch)
    new_ids = iter(["2501", "2502"])

    def api(request):
        path = request.url.path.split("/Account/12345/")[1]
        if path == "Order.json":
            return httpx.Response(200, json={"Order": {"orderID": "900"}})
        if path == "Item.json":
            return httpx.Response(200, json={"Item": {"itemID": next(new_ids)}})
        return httpx.Response(200, json={path.split("/")[0].removesuffix(".json"): {"ok": "1"}})

    fake_api.handler = api
    code = writer.intake_invoice(**INVOICE)["confirm_code"]
    result = writer.intake_invoice(**INVOICE, dry_run=False, confirm_code=code)
    assert result["finished"] is True and result["created"] == {"order": "900", "item:2": "2501", "item:3": "2502"}
    lines = [json.loads(r.content) for r in fake_api.requests if r.url.path.endswith("/OrderLine.json")]
    assert [(line["orderID"], line["itemID"]) for line in lines] == [("900", "1345"), ("900", "2501"), ("900", "2502")]
    assert fake_api.requests[-1].method == "PUT" and fake_api.requests[-1].url.path.endswith("/Order/900.json")


def test_intake_against_an_existing_po(writer):
    result = writer.intake_invoice(vendor_id=1, invoice_number="112423", order_id=853, lines=[
        {"item_id": 1644, "quantity": 3, "unit_cost": 65.0}])
    [cost, line, header] = result["requests"]
    assert cost["path"].endswith("/Item/1644.json") and cost["body"] == {"defaultCost": "65.00"}
    assert line["path"].endswith("/OrderLine/10.json")
    # 1 already received + 3 now = 4, more than the 3 ordered: the quantity is raised to match.
    assert line["body"] == {"numReceived": "4", "quantity": "4"}
    assert any("more arrived than was ordered" in w for w in result["warnings"])
    assert any("negative stock (-27); after check-in it would be -24" in w for w in result["warnings"])
    assert header["path"].endswith("/Order/853.json") and "receivedDate" in header["body"]


def test_intake_updates_the_cost_when_the_invoice_differs(writer):
    result = writer.intake_invoice(vendor_id=1, invoice_number="112423", order_id=853, lines=[
        {"item_id": 1644, "quantity": 1, "unit_cost": 70}])
    assert result["requests"][0]["body"] == {"defaultCost": "70.00"}
    assert result["requests"][1]["body"] == {"numReceived": "2", "price": "70.00", "originalPrice": "70.00"}


def test_intake_sets_default_cost_to_the_invoice_cost(writer):
    # Standing rule: the default cost follows the latest invoice. It rides in the same PUT as a
    # vendor number, and an unchanged cost sends nothing.
    result = writer.intake_invoice(vendor_id=1, invoice_number="INV-COST", lines=[
        {"item_id": 1345, "quantity": 1, "unit_cost": 66.25, "vendor_number": "CV-50SC"},
        {"item_id": 1346, "quantity": 1, "unit_cost": 63.5}])
    item_puts = [r for r in result["requests"] if r["method"] == "PUT" and "/Item/" in r["path"]]
    assert len(item_puts) == 1 and item_puts[0]["path"].endswith("/Item/1345.json")
    assert item_puts[0]["body"]["defaultCost"] == "66.25"
    assert item_puts[0]["body"]["ItemVendorNums"]["ItemVendorNum"][-1]["value"] == "CV-50SC"
    assert "default costs set to the invoice cost: 1" in result["summary"]


def test_intake_without_receiving(writer):
    result = writer.intake_invoice(**{**INVOICE, "mark_received": False})
    lines = [r for r in result["requests"] if r["path"].endswith("/OrderLine.json")]
    assert {r["body"]["numReceived"] for r in lines} == {"0"}
    assert "receivedDate" not in result["requests"][-1]["body"]


def test_style_codes_on_several_lines_are_saved_on_each_item(writer):
    result = writer.intake_invoice(vendor_id=1, invoice_number="INV-7002", lines=[
        {"item_id": 1345, "quantity": 1, "unit_cost": 63.5, "vendor_number": "CV-STYLE"},
        {"item_id": 1644, "quantity": 1, "unit_cost": 63.5, "vendor_number": "CV-STYLE"}])
    saved = {r["path"].rsplit("/", 1)[1]: r["body"]["ItemVendorNums"]["ItemVendorNum"][-1]["value"]
             for r in result["requests"] if "ItemVendorNums" in (r["body"] or {})}
    assert saved == {"1345.json": "CV-STYLE", "1644.json": "CV-STYLE"}


def test_intake_receives_into_an_existing_boys_item_but_never_creates_one(writer):
    result = writer.intake_invoice(**{**INVOICE, "lines": [{"item_id": 2000, "quantity": 1, "unit_cost": 1}]})
    assert any("sell-through" in w for w in result["warnings"])
    with pytest.raises(RuleViolation, match="boys"):
        writer.intake_invoice(**{**INVOICE, "lines": [{"new_item": {"description": "Boys Dress Shirt 8",
                                                                    "category_id": 116, "price": 20},
                                                       "quantity": 1, "unit_cost": 5}]})


@pytest.mark.parametrize("overrides, message", [
    (dict(lines=[{"description": "mystery jacket", "quantity": 1, "unit_cost": 5}]), "match an item"),
    (dict(invoice_number="112423"), "already purchase order 853"),   # the same invoice twice
    (dict(lines=[{"item_id": 1345, "quantity": 1, "unit_cost": 1}, {"item_id": 1345, "quantity": 2, "unit_cost": 1}]),
     "same item"),
    (dict(lines=[{"matrix_id": 7, "color": "Cobalt", "size": "44R", "fit": "Slim", "quantity": 1, "unit_cost": 63.5}]),
     "give its selling price"),
    (dict(vendor_id=21, order_id=853), "another vendor"),
    (dict(lines=[{"matrix_id": 12, "color": "Black", "size": "34x32", "fit": "Standard", "quantity": 1,
                  "unit_cost": 20, "price": 99}]), "waist alone"),
    (dict(lines=[]), "lines"),
])
def test_intake_rules(writer, fake_api, overrides, message):
    with pytest.raises((RuleViolation, WriteRefused), match=message):
        writer.intake_invoice(**{**INVOICE, **overrides})
    assert fake_api.requests == []


# ---- create_vendor / create_brand, and intake from a new vendor ---------------------------------------------------


@pytest.fixture
def with_archived_vendor(monkeypatch):
    import tests.test_writer as canned
    monkeypatch.setattr(canned, "VENDORS", canned.VENDORS + [
        {"vendorID": "30", "name": "Old Ties Ltd", "archived": "true"}])


def test_new_vendor_payload(writer):
    result = writer.create_vendor("Bruno Piattelli Inc.", account_number="SM-4411")
    assert result["requests"][0]["body"] == {"name": "Bruno Piattelli Inc.", "accountNumber": "SM-4411"}
    assert result["requests"][0]["path"].endswith("/Vendor.json")


@pytest.mark.parametrize("name, message", [
    ("San Malone, Inc.", "vendor 1 is already called 'San Malone'"),
    ("old ties", "archived: unarchive it in Lightspeed"),
    ("San Malonee", "looks like an existing vendor"),
    ("  ", "empty"),
])
def test_new_vendor_rules(writer, with_archived_vendor, fake_api, name, message):
    with pytest.raises(RuleViolation, match=message):
        writer.create_vendor(name)
    assert fake_api.requests == []


def test_a_similar_vendor_can_be_created_once_confirmed(writer):
    result = writer.create_vendor("San Malone Shirts", allow_similar_name=True)
    assert any("Similar existing vendor" in w and "San Malone" in w for w in result["warnings"])


def test_new_brand_payload_and_rules(writer):
    result = writer.create_brand("Bruno Piattelli")
    assert result["requests"][0]["body"] == {"name": "Bruno Piattelli"}
    assert result["requests"][0]["path"].endswith("/Manufacturer.json")
    with pytest.raises(RuleViolation, match="brand 1 is already called 'Caravelli'"):
        writer.create_brand("CARAVELLI")
    with pytest.raises(RuleViolation, match="looks like an existing brand"):
        writer.create_brand("Giorgio Fiorrelli")


NEW_VENDOR_INVOICE = dict(vendor_id=None, new_vendor={"name": "Bruno Piattelli Inc.", "account_number": "88"},
                          invoice_number="BP-100", lines=[
    {"new_item": {"description": "Silk Tie Teal", "category_id": 116, "price": 49.95, "new_brand": "Bruno Piattelli"},
     "quantity": 4, "unit_cost": 12, "vendor_number": "BP-TIE-TEAL"},
    {"item_id": 1345, "quantity": 1, "unit_cost": 63.5}])


def test_intake_creates_the_new_vendor_and_brand_first(writer):
    result = writer.intake_invoice(**NEW_VENDOR_INVOICE)
    reqs = result["requests"]
    assert [(r["method"], r["path"].split("/Account/12345/")[1]) for r in reqs][:4] == [
        ("POST", "Vendor.json"), ("POST", "Manufacturer.json"), ("POST", "Order.json"), ("POST", "Item.json")]
    assert reqs[0]["body"] == {"name": "Bruno Piattelli Inc.", "accountNumber": "88"}
    assert reqs[2]["body"]["vendorID"] == "{new:vendor}"
    tie = reqs[3]["body"]
    assert tie["defaultVendorID"] == "{new:vendor}" and tie["manufacturerID"] == "{new:brand:1}"
    assert tie["ItemVendorNums"] == {"ItemVendorNum": [{"vendorID": "{new:vendor}", "value": "BP-TIE-TEAL",
                                                        "cost": "12.00"}]}
    assert result["summary"].startswith("Creates the new vendor 'Bruno Piattelli Inc.' and 1 new brand(s) first.")


def test_intake_fills_in_the_new_vendor_and_brand_ids(writer, fake_api, write_switch):
    turn_on(write_switch)
    replies = {"Vendor.json": {"Vendor": {"vendorID": "700"}}, "Manufacturer.json": {"Manufacturer": {"manufacturerID": "60"}},
               "Order.json": {"Order": {"orderID": "901"}}, "Item.json": {"Item": {"itemID": "2600"}}}
    fake_api.handler = lambda request: httpx.Response(200, json=replies.get(
        request.url.path.split("/Account/12345/")[1], {"OrderLine": {"orderLineID": "1"}}))
    code = writer.intake_invoice(**NEW_VENDOR_INVOICE)["confirm_code"]
    result = writer.intake_invoice(**NEW_VENDOR_INVOICE, dry_run=False, confirm_code=code)
    assert result["finished"] is True
    sent = {r.url.path.split("/Account/12345/")[1]: json.loads(r.content) if r.content else None
            for r in fake_api.requests if r.method == "POST"}
    assert sent["Order.json"]["vendorID"] == "700"
    assert sent["Item.json"]["defaultVendorID"] == "700" and sent["Item.json"]["manufacturerID"] == "60"
    assert sent["Item.json"]["ItemVendorNums"]["ItemVendorNum"][0]["vendorID"] == "700"


@pytest.mark.parametrize("overrides, message", [
    (dict(vendor_id=1), "not both"),
    (dict(new_vendor=None), "give vendor_id"),
    (dict(new_vendor={"name": "San Malone LLC"}), "already called 'San Malone'"),
    (dict(order_id=853), "can't belong to a new vendor"),
    (dict(lines=[{"new_item": {"description": "Silk Tie Teal", "category_id": 116, "price": 49.95,
                               "new_brand": "Caravelli"}, "quantity": 1, "unit_cost": 1}]), "already called 'Caravelli'"),
])
def test_intake_new_vendor_rules(writer, fake_api, overrides, message):
    with pytest.raises(RuleViolation, match=message):
        writer.intake_invoice(**{**NEW_VENDOR_INVOICE, **overrides})
    assert fake_api.requests == []


def test_similar_names_need_confirming_in_intake_too(writer):
    with pytest.raises(RuleViolation, match="allow_similar_names=true"):
        writer.intake_invoice(**{**NEW_VENDOR_INVOICE, "new_vendor": {"name": "San Malonee"}})
    assert writer.intake_invoice(**{**NEW_VENDOR_INVOICE, "new_vendor": {"name": "San Malonee"},
                                    "allow_similar_names": True})["request_count"] >= 5


# ---- update_item_prices -----------------------------------------------------------------------------------------


@pytest.fixture
def three_levels(reads):
    for item in reads.data["Item"]:
        item["Prices"] = {"ItemPrice": [{"amount": "599.95", "useTypeID": "1", "useType": "Default"},
                                        {"amount": "695", "useTypeID": "2", "useType": "MSRP"},
                                        {"amount": "549.95", "useTypeID": "3", "useType": "Online"}]}
    return reads


def test_price_change_sends_every_level_with_only_the_asked_one_changed(writer, three_levels):
    result = writer.update_item_prices([{"item_id": 1644, "msrp": 795}])
    [request] = result["requests"]
    assert request["method"] == "PUT" and request["path"].endswith("/Item/1644.json")
    assert request["body"] == {"Prices": {"ItemPrice": [
        {"amount": "599.95", "useTypeID": "1", "useType": "Default"},
        {"amount": "795.00", "useTypeID": "2", "useType": "MSRP"},
        {"amount": "549.95", "useTypeID": "3", "useType": "Online"}]}}
    assert "MSRP 695.0 -> 795.00" in request["does"]


@pytest.mark.parametrize("entry, message", [
    ({"item_id": 1644, "default": 599.95}, "nothing to change"),
    ({"item_id": 1644, "default": 0}, "more than 0"),
    ({"item_id": 1644, "online": -1}, "negative"),
    ({"item_id": 1700, "default": 1}, "archived"),
])
def test_price_rules(writer, three_levels, entry, message):
    with pytest.raises(RuleViolation, match=message):
        writer.update_item_prices([entry])


def test_price_warnings(writer, three_levels):
    result = writer.update_item_prices([{"item_id": 1644, "default": 60, "msrp": 50}])
    assert any("not above its cost" in w for w in result["warnings"])
    assert any("MSRP 50.00 is below" in w for w in result["warnings"])


# ---- set_reorder_levels ---------------------------------------------------------------------------------------------


def test_reorder_payload_is_the_shop_row_only(writer, reads):
    for item in reads.data["Item"]:
        for row in item["ItemShops"]["ItemShop"]:
            row["itemShopID"] = "9" + row["shopID"] + item["itemID"]
    result = writer.set_reorder_levels([{"item_id": 1644, "reorder_point": 1, "reorder_level": 3}])
    [request] = result["requests"]
    assert request["method"] == "PUT" and request["path"].endswith("/ItemShop/911644.json")   # the shop-1 row
    assert request["body"] == {"reorderPoint": "1", "reorderLevel": "3"}
    assert "qoh" not in json.dumps(result["requests"])


def test_reorder_rules(writer, reads):
    for item in reads.data["Item"]:
        for row in item["ItemShops"]["ItemShop"]:
            row["itemShopID"] = "9" + row["shopID"] + item["itemID"]
    with pytest.raises(RuleViolation, match="whole number of 0 or more"):
        writer.set_reorder_levels([{"item_id": 1644, "reorder_point": -1}])
    with pytest.raises(RuleViolation, match="nothing to change"):
        writer.set_reorder_levels([{"item_id": 1644, "reorder_point": 0}])
    result = writer.set_reorder_levels([{"item_id": 1644, "reorder_point": 4, "reorder_level": 2}])
    assert any("below its reorder point" in w for w in result["warnings"])


# ---- archive_purchase_order --------------------------------------------------------------------------------------------


def test_archive_po_payload_and_log(writer, reads, fake_api, write_log, write_switch):
    reads.data["Order"].append({"orderID": "353", "vendorID": "1", "refNum": "267751", "complete": "false",
                                "archived": "false", "createTime": "2024-06-05T00:00:00+00:00", "timeStamp": "t"})
    reads.data["OrderLine"].append({"orderLineID": "50", "orderID": "353", "itemID": "1345", "quantity": "2",
                                    "numReceived": "0", "checkedIn": "0", "price": "63.50"})
    result = writer.archive_purchase_order(353)
    [request] = result["requests"]
    assert request["method"] == "DELETE" and request["path"].endswith("/Order/353.json") and request["body"] is None
    turn_on(write_switch)
    writer.archive_purchase_order(353, dry_run=False, confirm_code=result["confirm_code"])
    before = write_log.entries()[0]["before"]
    assert before["order"]["refNum"] == "267751" and before["lines"][0]["quantity"] == "2"


@pytest.mark.parametrize("order_id, message", [
    (853, "goods received or checked in"),   # line 10 has 1 received
    (400, "finished"),
    (404, "not found"),
])
def test_archive_po_rules(writer, fake_api, order_id, message):
    with pytest.raises(RuleViolation, match=message):
        writer.archive_purchase_order(order_id)
    assert fake_api.requests == []


# ---- update_matrix ---------------------------------------------------------------------------------------------


def test_matrix_rename_previews_every_item(writer):
    result = writer.update_matrix(7, description="Caravelli Suit")
    assert result["requests"][0]["body"] == {"description": "Caravelli Suit"}
    renames = next(w for w in result["warnings"] if "does not rename" in w)
    assert "3 item(s)" in renames and "rename_matrix_items" in renames
    assert "-> 'Caravelli Suit Black 42R Slim'" in renames


def test_matrix_price_keeps_other_levels_and_shows_every_value_items_would_get(writer, reads, three_levels):
    reads.data["ItemMatrix"][0]["Prices"]["ItemPrice"] += [{"amount": "995", "useTypeID": "2", "useType": "MSRP"},
                                                           {"amount": "0", "useTypeID": "3", "useType": "Online"}]
    result = writer.update_matrix(7, price=599.95)
    assert result["requests"][0]["body"] == {"Prices": {"ItemPrice": [
        {"amount": "599.95", "useTypeID": "1", "useType": "Default"},
        {"amount": "995", "useTypeID": "2", "useType": "MSRP"},
        {"amount": "0", "useTypeID": "3", "useType": "Online"}]}}
    warning = next(w for w in result["warnings"] if "Reset Items To Defaults" in w)
    assert "Default 599.95 (0 of 3 differ today: 3 at 599.95)" in warning
    assert "MSRP 995.00 (3 of 3 differ today: 3 at 695.00)" in warning
    assert "Online 0.00 (3 of 3 differ today: 3 at 549.95)" in warning
    assert "Every price level is sent" in warning and "default cost" not in warning


def test_matrix_cost_warning_names_only_the_cost(writer, reads):
    reads.data["Item"][0]["defaultCost"] = "70"
    result = writer.update_matrix(7, default_cost=70)
    assert result["requests"][0]["body"] == {"defaultCost": "70.00"}
    warning = next(w for w in result["warnings"] if "Reset Items To Defaults" in w)
    assert "default cost 70.00 (" in warning and "differ today" in warning
    assert "MSRP" not in warning and "Every price level is sent" not in warning


def test_matrix_category_change_counts_affected_items(writer):
    result = writer.update_matrix(7, category_id=84)
    assert result["requests"][0]["body"] == {"categoryID": "84"}
    assert any("all 3 item(s); 3 of them" in w for w in result["warnings"])


@pytest.mark.parametrize("kwargs, message", [
    (dict(description="Caravelli Classic"), "holds suit matrices, so its description names the garment"),
    (dict(description="Caravelli Pants"), "names the garment"),          # in Suits/Suit
    (dict(category_id=81), "shoes matrices use matrix type MT2"),
    (dict(description="Caravelli Black Suit"), "names the color 'Black'"),
    (dict(description="Caravelli 320-0S2 Suit"), "vendor code"),
    (dict(description="Caravelli"), "nothing to change"),
    (dict(category_id=83), "nothing to change"),
    (dict(matrix_id=404, price=1), "not found"),
    (dict(manufacturer_id=999), "manufacturer 999"),
])
def test_matrix_update_rules(writer, fake_api, kwargs, message):
    with pytest.raises(RuleViolation, match=message):
        writer.update_matrix(**{"matrix_id": 7, **kwargs})
    assert fake_api.requests == []


def test_matrix_update_refuses_another_matrixs_name(writer, reads):
    reads.data["ItemMatrix"][1]["description"] = "Giorgio Fiorelli Suit"     # matrix 8
    with pytest.raises(RuleViolation, match="already called"):
        writer.update_matrix(7, description="Giorgio Fiorelli Suit")


# ---- incidentals: freight, handling, hangers, credits ----------------------------------------------------------

INCIDENTALS = [{"label": "Freight", "amount": 25}, {"label": "Handling", "amount": 4},
               {"label": "Hangers", "amount": 6.5}, {"label": "Credit", "amount": -10}]


def test_incidentals_net_into_shipping_with_the_breakdown_on_the_po(writer):
    # Every cost is split onto the items (Devon 2026-12-16); Lightspeed keeps no money discount from the API,
    # so charges and credits all net into Shipping.
    result = writer.create_purchase_order(vendor_id=1, ref_num="INV-5522", incidentals=INCIDENTALS)
    body = result["requests"][0]["body"]
    assert body["shipCost"] == "25.50" and body["otherCost"] == "0.00"        # 25 + 4 + 6.50 - 10
    assert "discountMoneyValue" not in body and "discount" not in body
    assert body["stockInstructions"] == ("Incidentals: Freight 25.00 (shipping); Handling 4.00; Hangers 6.50; "
                                         "Credit -10.00")


def test_kind_can_be_given_and_other_costs_net_into_shipping(writer):
    body = writer.create_purchase_order(vendor_id=1, ref_num="INV-5523", incidentals=[
        {"label": "Fuel surcharge", "amount": 3, "kind": "shipping"}])["requests"][0]["body"]
    assert body["shipCost"] == "3.00" and body["otherCost"] == "0.00"
    body = writer.create_purchase_order(vendor_id=1, ref_num="INV-5524", ship_cost=20, other_cost=-15)["requests"][0]["body"]
    assert body["shipCost"] == "5.00" and body["otherCost"] == "0.00" and "stockInstructions" not in body
    body = writer.create_purchase_order(vendor_id=1, ref_num="INV-5525", ship_cost=10, other_cost=5)["requests"][0]["body"]
    assert body["shipCost"] == "15.00" and body["otherCost"] == "0.00"
    with pytest.raises(RuleViolation, match="below zero"):
        writer.create_purchase_order(vendor_id=1, ref_num="INV-5526", other_cost=-15)


def test_intake_takes_incidentals(writer):
    result = writer.intake_invoice(**{**INVOICE, "ship_cost": None, "incidentals": INCIDENTALS})
    order = result["requests"][0]
    assert order["path"].endswith("/Order.json")
    assert order["body"]["shipCost"] == "25.50" and order["body"]["otherCost"] == "0.00"
    assert order["body"]["stockInstructions"].startswith("Incidentals: Freight 25.00 (shipping)")


def test_updating_incidentals_replaces_only_their_line(writer, reads):
    reads.data["Order"][0].update(shipCost="10", otherCost="0",
                                  stockInstructions="Count the vests twice\nIncidentals: Freight 10.00 (shipping)")
    result = writer.update_purchase_order(853, incidentals=[{"label": "Freight", "amount": 12},
                                                           {"label": "Hangers", "amount": 6}])
    body = result["requests"][0]["body"]
    assert body == {"shipCost": "18.00",
                    "stockInstructions": "Count the vests twice\nIncidentals: Freight 12.00 (shipping); Hangers 6.00"}
    assert "shipping 10.00 -> 18.00" in result["summary"]


@pytest.mark.parametrize("kwargs, message", [
    (dict(incidentals=[{"label": "Freight", "amount": 5}], ship_cost=5), "not both"),
    (dict(incidentals=[{"label": "", "amount": 5}]), "needs a label"),
    (dict(incidentals=[{"label": "Freight", "amount": 0}]), "is 0"),
    (dict(incidentals=[{"label": "Freight refund", "amount": -5}]), "credits go under other"),
    (dict(incidentals=[{"label": "Hangers", "amount": 5, "kind": "misc"}]), "kind is 'shipping', 'discount' or 'other'"),
    (dict(incidentals=[{"label": "Hangers; boxes", "amount": 5}]), "no ';'"),
    (dict(incidentals=[{"label": "Hangers", "amount": "five"}]), "not a number"),
])
def test_incidental_rules(writer, fake_api, kwargs, message):
    with pytest.raises(RuleViolation, match=message):
        writer.create_purchase_order(vendor_id=1, ref_num="INV-5525", **kwargs)
    assert fake_api.requests == []


def test_new_items_from_an_invoice_get_the_style_code_as_manufacturer_sku(writer):
    # Standing rule: Manufacturer SKU = the vendor's style-color code, wherever a vendor number is saved.
    result = writer.intake_invoice(vendor_id=1, invoice_number="INV-MSKU", lines=[
        {"matrix_id": 7, "color": "Cobalt", "size": "44R", "fit": "Slim", "quantity": 1, "unit_cost": 63.5,
         "price": 599.95, "vendor_number": "CV-COB"}])
    [new] = [r for r in result["requests"] if r["path"].endswith("/Item.json")]
    assert new["body"]["manufacturerSku"] == "CV-COB"


# ---- intake_invoices: many invoices from a file -------------------------------------------------------------


def _invoice_file(tmp_path, invoices) -> str:
    path = tmp_path / "batch.json"
    path.write_text(json.dumps(invoices), encoding="utf-8")
    return str(path)


SECOND = {**INVOICE, "invoice_number": "INV-7002", "ship_cost": None, "lines": [
    {"matrix_id": 7, "color": "Cobalt", "size": "44R", "fit": "Slim", "quantity": 2, "unit_cost": 63.5, "price": 599.95}]}
TAKEN = {**SECOND, "invoice_number": "112423"}  # already PO 853 for vendor 1


def test_intake_batch_dry_run_is_a_summary_and_a_plan_file(writer, fake_api, tmp_path):
    path = _invoice_file(tmp_path, [INVOICE, TAKEN, SECOND])
    result = writer.intake_invoices(path, 1, 3)
    assert fake_api.requests == [] and result["dry_run"] is True
    rows = result["invoices"]
    assert [r["invoice"] for r in rows] == ["INV-7001", "112423", "INV-7002"]
    assert rows[0]["lines"] == 3 and rows[0]["units"] == 9 and rows[0]["cost"] == 238.5 and rows[0]["requests"] == 8
    assert "853" in rows[1]["skipped"]
    assert rows[2]["units"] == 2 and rows[2]["new_items"] == 1
    assert result["new_items"] == ["Caravelli Cobalt 44R Slim", "Silk Tie Navy"]
    plan = json.loads((tmp_path / "batch plan 1-3.json").read_text(encoding="utf-8"))
    assert plan["confirm_code"] == result["confirm_code"] and [p["invoice"] for p in plan["invoices"]] == [
        "INV-7001", "INV-7002"]
    assert plan["result"] == result  # the chat's reply, for when the chat stops waiting
    assert "body" not in json.dumps(result)  # no request bodies in the reply itself


def test_intake_batch_code_depends_on_the_file_and_the_range(writer, tmp_path):
    path = _invoice_file(tmp_path, [INVOICE, SECOND])
    code = writer.intake_invoices(path, 1, 2)["confirm_code"]
    assert writer.intake_invoices(path, 1, 1)["confirm_code"] != code
    assert writer.intake_invoices(path, 1, 2)["confirm_code"] == code
    _invoice_file(tmp_path, [INVOICE, {**SECOND, "lines": [{**SECOND["lines"][0], "quantity": 3}]}])
    assert writer.intake_invoices(path, 1, 2)["confirm_code"] != code


def test_intake_batch_sends_each_invoice_and_records_progress(writer, fake_api, write_switch, tmp_path):
    turn_on(write_switch)
    orders, items = iter(["900", "901"]), iter(["2501", "2502", "2503"])

    def api(request):
        path = request.url.path.split("/Account/12345/")[1]
        if path == "Order.json" and request.method == "POST":
            return httpx.Response(200, json={"Order": {"orderID": next(orders)}})
        if path == "Item.json" and request.method == "POST":
            return httpx.Response(200, json={"Item": {"itemID": next(items)}})
        return httpx.Response(200, json={path.split("/")[0].removesuffix(".json"): {"ok": "1"}})

    fake_api.handler = api
    path = _invoice_file(tmp_path, [INVOICE, TAKEN, SECOND])
    code = writer.intake_invoices(path, 1, 3)["confirm_code"]
    result = writer.intake_invoices(path, 1, 3, dry_run=False, confirm_code=code)
    assert result["finished"] is True
    assert [(r["invoice"], r.get("order_id"), r.get("skipped") is not None) for r in result["invoices"]] == [
        ("INV-7001", "900", False), ("112423", None, True), ("INV-7002", "901", False)]
    saved = json.loads((tmp_path / "batch result 1-3.json").read_text(encoding="utf-8"))
    assert saved["finished"] is True and len(saved["invoices"]) == 3
    refs = [json.loads(r.content)["refNum"] for r in fake_api.requests
            if r.method == "POST" and r.url.path.endswith("/Order.json")]
    assert refs == ["INV-7001", "INV-7002"]


def test_intake_batch_send_needs_the_matching_code(writer, fake_api, write_switch, tmp_path):
    turn_on(write_switch)
    path = _invoice_file(tmp_path, [INVOICE])
    with pytest.raises(WriteRefused, match="confirm_code"):
        writer.intake_invoices(path, 1, 1, dry_run=False)
    with pytest.raises(WriteRefused, match="no readable dry-run plan file"):
        writer.intake_invoices(path, 1, 1, dry_run=False, confirm_code="0000000000")
    code = writer.intake_invoices(path, 1, 1)["confirm_code"]
    with pytest.raises(WriteRefused, match="not the one in this batch's plan file"):
        writer.intake_invoices(path, 1, 1, dry_run=False, confirm_code="0000000000")
    plan_file = tmp_path / "batch plan 1-1.json"
    plan = json.loads(plan_file.read_text(encoding="utf-8"))
    plan["entries"][0]["sig"]["lines"][0][1] = "99"  # an edited plan file
    plan_file.write_text(json.dumps(plan), encoding="utf-8")
    with pytest.raises(WriteRefused, match="doesn't match its confirm code"):
        writer.intake_invoices(path, 1, 1, dry_run=False, confirm_code=code)
    writer.intake_invoices(path, 1, 1)
    _invoice_file(tmp_path, [{**INVOICE, "ship_cost": 41}])  # an edited invoice file
    with pytest.raises(WriteRefused, match="invoice file changed"):
        writer.intake_invoices(path, 1, 1, dry_run=False, confirm_code=code)
    assert fake_api.requests == []


def test_intake_batch_stops_when_an_invoice_changed(writer, fake_api, write_switch, tmp_path, monkeypatch):
    turn_on(write_switch)
    path = _invoice_file(tmp_path, [INVOICE, SECOND])
    code = writer.intake_invoices(path, 1, 2)["confirm_code"]
    real = InventoryWriter._intake_signature
    calls = {"n": 0}

    def drifting(plan):
        calls["n"] += 1
        sig = real(writer, plan)
        return {**sig, "lines": sig["lines"] + [["something else", 1, "1.00", "1"]]}  # differs at the send

    monkeypatch.setattr(InventoryWriter, "_intake_signature", lambda self, plan: drifting(plan))
    result = writer.intake_invoices(path, 1, 2, dry_run=False, confirm_code=code)
    assert result["finished"] is False and "changed" in result["invoices"][0]["stopped"]
    assert fake_api.requests == []


@pytest.mark.parametrize("content, message", [
    ({"not": "a list"}, "list of invoices"),
    ([{**INVOICE, "new_vendor": {"name": "X"}}], "doesn't take: new_vendor"),
    ([{**INVOICE, "vendor_id": None}], "vendor_id"),
    ([{**INVOICE, "lines": []}], "no lines"),
    ([{**INVOICE, "lines": [{"new_item": {"description": "Tie", "category_id": 116, "price": 1,
                                          "new_brand": "Acme"}, "quantity": 1, "unit_cost": 1}]}], "new_brand"),
])
def test_intake_batch_file_rules(writer, fake_api, tmp_path, content, message):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(content), encoding="utf-8")
    with pytest.raises(RuleViolation, match=message):
        writer.intake_invoices(str(path))
    assert fake_api.requests == []


def test_intake_batch_refuses_an_invoice_intake_invoice_would_refuse(writer, tmp_path):
    path = _invoice_file(tmp_path, [INVOICE, {**SECOND, "lines": [{**SECOND["lines"][0], "price": None}]}])
    with pytest.raises(RuleViolation, match="#2 \\(INV-7002\\).*selling price"):
        writer.intake_invoices(path, 1, 2)
    refused = json.loads((tmp_path / "batch refused 1-2.json").read_text(encoding="utf-8"))
    assert "selling price" in refused["refused"]
    _invoice_file(tmp_path, [INVOICE, SECOND])
    writer.intake_invoices(path, 1, 2)
    assert not (tmp_path / "batch refused 1-2.json").exists()


def test_server_checks_file_lines_like_intake_invoice(writer, tmp_path):
    import server
    path = _invoice_file(tmp_path, [{**INVOICE, "lines": [{"quantity": "two", "unit_cost": 1}]}])
    with pytest.raises(RuleViolation, match="quantity"):
        writer.intake_invoices(path, normalize=server._invoice_from_file)


def test_intake_batch_records_an_invoice_whose_plan_fails_to_rebuild(writer, fake_api, write_switch, tmp_path,
                                                                     monkeypatch):
    turn_on(write_switch)
    path = _invoice_file(tmp_path, [SECOND])
    code = writer.intake_invoices(path, 1, 1)["confirm_code"]
    def refusing(self, *args, **kwargs):  # the rebuild just before sending is refused
        raise RuleViolation("Refused: lines 10 and 12 are the same item.")

    monkeypatch.setattr(InventoryWriter, "intake_invoice", refusing)
    result = writer.intake_invoices(path, 1, 1, dry_run=False, confirm_code=code)
    assert result["finished"] is False and "same item" in result["invoices"][0]["stopped"]
    saved = json.loads((tmp_path / "batch result 1-1.json").read_text(encoding="utf-8"))
    assert "same item" in saved["invoices"][0]["stopped"]
    assert fake_api.requests == []


def test_intake_batch_dry_run_reads_each_thing_once(writer, reads, tmp_path):
    """Lightspeed allows about a request a second: the batch's invoices share their reads."""
    path = _invoice_file(tmp_path, [INVOICE])
    reads.calls.clear()
    writer.intake_invoices(path, 1, 1)
    one = len(reads.calls)
    path = _invoice_file(tmp_path, [INVOICE, {**INVOICE, "invoice_number": "INV-7003"},
                                    {**INVOICE, "invoice_number": "INV-7004"}])
    reads.calls.clear()
    writer.intake_invoices(path, 1, 3)
    assert len(reads.calls) < one + 6  # two more ref checks and little else, not three times the reads


def test_intake_batch_send_rereads_after_each_invoice(writer, reads, fake_api, write_switch, tmp_path):
    turn_on(write_switch)
    orders, items = iter(["900", "901"]), iter(["2501", "2502", "2503", "2504"])

    def api(request):
        path = request.url.path.split("/Account/12345/")[1]
        if path == "Order.json" and request.method == "POST":
            return httpx.Response(200, json={"Order": {"orderID": next(orders)}})
        if path == "Item.json" and request.method == "POST":
            return httpx.Response(200, json={"Item": {"itemID": next(items)}})
        return httpx.Response(200, json={path.split("/")[0].removesuffix(".json"): {"ok": "1"}})

    fake_api.handler = api
    path = _invoice_file(tmp_path, [INVOICE, SECOND])
    code = writer.intake_invoices(path, 1, 2)["confirm_code"]
    reads.calls.clear()
    assert writer.intake_invoices(path, 1, 2, dry_run=False, confirm_code=code)["finished"] is True
    relations_ = '["ItemVendorNums", "ItemAttributes", "ItemShops"]'  # the matcher's reads
    item_loads = [c for c in reads.calls if c[0] == "Item.json" and (c[1] or {}).get("load_relations") == relations_]
    # Each invoice is planned afresh, but only what its lines name is read: never every item.
    assert item_loads and all(set(c[1]) - {"archived", "load_relations"} for c in item_loads)
    # The SKUs: one read of every item for the invoice with a new standalone item (its description is checked
    # against every item's); none for the second, which creates nothing.
    assert len([c for c in reads.calls if c[0] == "Item.json" and set(c[1] or {}) <= {"archived", "limit"}]) == 1


def test_new_variants_pick_skus_without_reading_every_item(writer, reads):
    """After one full read the highest SKU is kept (state/sku_highest.txt); later plans read only SKUs above it."""
    variant = {**SECOND, "invoice_number": "INV-7003"}
    first = writer.intake_invoice(**variant)
    reads.calls.clear()
    reads.data["Item"].append({**reads.data["Item"][0], "itemID": "2999", "customSku": "019999", "itemMatrixID": "0"})
    second = writer.intake_invoice(**variant)
    assert not [c for c in reads.calls if c[0] == "Item.json" and set(c[1] or {}) <= {"archived", "limit"}]
    assert [c for c in reads.calls if c[0] == "Item.json" and str(c[1].get("customSku", "")).startswith(">,")]
    picked = lambda r: [q["body"]["customSku"] for q in r["requests"] if q["path"].endswith("/Item.json")]
    assert picked(second) == ["020000"] and picked(first) != picked(second)


def test_intake_batch_dry_run_reads_every_item_once(writer, reads, tmp_path):
    """The dry run shares one read of every item across its invoices (the batch's read cache)."""
    path = _invoice_file(tmp_path, [INVOICE, SECOND])
    reads.calls.clear()
    writer.intake_invoices(path, 1, 2)
    relations_ = '["ItemVendorNums", "ItemAttributes", "ItemShops"]'
    full = [c for c in reads.calls if c[0] == "Item.json" and c[1] == {"archived": "true", "load_relations": relations_}]
    assert len(full) == 1


# ---- replace: correcting a document already entered on its PO ------------------------------------------------


def test_replace_makes_the_po_exactly_the_document(writer, reads):
    reads.data["OrderLine"][1]["checkedIn"] = "0"  # nothing on PO 853 checked in
    result = writer.intake_invoice(vendor_id=1, invoice_number="112423", order_id=853, replace=True, lines=[
        {"item_id": 1644, "quantity": 2, "unit_cost": 63.5},
        {"matrix_id": 7, "color": "Cobalt", "size": "44R", "fit": "Slim", "quantity": 1, "unit_cost": 63.5,
         "price": 599.95}])
    by = [(r["method"], r["path"].split("/Account/12345/")[1], r["body"]) for r in result["requests"]]
    [edit] = [b for m, p, b in by if p == "OrderLine/10.json"]
    assert edit["quantity"] == "2" and edit["numReceived"] == "2"  # set, not added to
    assert ("DELETE", "OrderLine/11.json", None) in by  # 1186 is no longer on the document
    assert any(m == "POST" and p == "OrderLine.json" and b["numReceived"] == "1" for m, p, b in by)
    assert any("removed" in w for w in result["warnings"])


@pytest.mark.parametrize("overrides, message", [
    (dict(order_id=None), "needs order_id"),
    (dict(mark_received=False), "needs order_id and mark_received"),
    (dict(), "checked in"),  # PO 853's line 11 has one checked in
])
def test_replace_rules(writer, fake_api, overrides, message):
    with pytest.raises(RuleViolation, match=message):
        writer.intake_invoice(**{**dict(vendor_id=1, invoice_number="112423", order_id=853, replace=True,
                                        lines=[{"item_id": 1644, "quantity": 2, "unit_cost": 63.5}]), **overrides})
    assert fake_api.requests == []


def test_batch_reenters_onto_the_po_named(writer, reads, tmp_path):
    reads.data["OrderLine"][1]["checkedIn"] = "0"
    again = dict(vendor_id=1, invoice_number="112423", order_id=853, replace=True,
                 lines=[{"item_id": 1644, "quantity": 2, "unit_cost": 63.5}])
    result = writer.intake_invoices(_invoice_file(tmp_path, [again]), 1, 1)
    [row] = result["invoices"]
    assert "skipped" not in row and row["units"] == 2  # its number is on its own PO: re-entered, not skipped
    plan = json.loads((tmp_path / "batch plan 1-1.json").read_text(encoding="utf-8"))
    assert [e[0] for e in plan["entries"][0]["sig"]["edits"]] == ["DELETE", "PUT"]
    with pytest.raises(RuleViolation, match="has reference 112423, not 999"):
        writer.intake_invoices(_invoice_file(tmp_path, [{**again, "invoice_number": "999"}]), 1, 1)


# ---- update_item_costs -------------------------------------------------------------------------------------------


def test_cost_change_sets_default_and_default_vendor_number_cost(writer, numbered):
    by_id = {i["itemID"]: i for i in numbered.data["Item"]}
    by_id["1346"]["defaultVendorID"] = "1"
    by_id["1346"]["ItemVendorNums"] = {"ItemVendorNum": [
        {"itemVendorNumID": "7", "vendorID": "1", "value": "CV-40RC", "cost": "60"},
        {"itemVendorNumID": "9", "vendorID": "21", "value": "X-1", "cost": "10"}]}
    result = writer.update_item_costs([{"item_id": 1346, "cost": 70}])
    [req] = result["requests"]
    assert req["body"]["defaultCost"] == "70.00"
    assert req["body"]["ItemVendorNums"]["ItemVendorNum"] == [
        {"itemVendorNumID": "7", "vendorID": "1", "value": "CV-40RC", "cost": "70.00"},
        {"itemVendorNumID": "9", "vendorID": "21", "value": "X-1", "cost": "10"}]


def test_cost_change_without_vendor_number_sends_default_cost_only(writer, reads):
    result = writer.update_item_costs([{"item_id": 1644, "cost": 12.5}])
    [req] = result["requests"]
    assert set(req["body"]) == {"defaultCost"} and req["body"]["defaultCost"] == "12.50"


@pytest.mark.parametrize("items, message", [
    ([{"item_id": 1700, "cost": 1}], "archived"),
    ([{"item_id": 1644, "cost": 1}, {"item_id": 1644, "cost": 2}], "listed twice"),
])
def test_cost_rules(writer, reads, items, message):
    with pytest.raises(RuleViolation, match=message):
        writer.update_item_costs(items)


def test_cost_already_set_is_refused(writer, reads):
    by_id = {i["itemID"]: i for i in reads.data["Item"]}
    cost = float(by_id["1644"]["defaultCost"])
    with pytest.raises(RuleViolation, match="nothing to change"):
        writer.update_item_costs([{"item_id": 1644, "cost": cost}])


# ---- discounts: the PO's own Discount, split evenly like shipping (Devon 2026-12-16) ------------------------


def test_a_discount_incidental_nets_into_shipping(writer):
    body = writer.create_purchase_order(vendor_id=1, ref_num="INV-5530", incidentals=[
        {"label": "Freight", "amount": 20}, {"label": "Courtesy discount", "amount": -12.5},
        {"label": "Credit", "amount": -3}])["requests"][0]["body"]
    assert body["shipCost"] == "4.50" and body["otherCost"] == "0.00" and "discountMoneyValue" not in body
    assert body["shippingCostMethod"] == "evenly" and body["discountMethod"] == "evenly"
    assert body["stockInstructions"] == ("Incidentals: Freight 20.00 (shipping); Courtesy discount -12.50 (discount); "
                                         "Credit -3.00")


def test_a_discount_can_be_named_by_kind_and_entered_positive(writer):
    body = writer.create_purchase_order(vendor_id=1, ref_num="INV-5531", incidentals=[
        {"label": "Freight", "amount": 10}, {"label": "Early pay", "amount": 7, "kind": "discount"}])["requests"][0]["body"]
    assert body["shipCost"] == "3.00" and body["otherCost"] == "0.00"
    with pytest.raises(RuleViolation, match="exceed the charges"):
        writer.create_purchase_order(vendor_id=1, ref_num="INV-5532", incidentals=[
            {"label": "Early pay", "amount": 7, "kind": "discount"}])


def test_no_discount_sends_no_discount_amount(writer):
    body = writer.create_purchase_order(vendor_id=1, ref_num="INV-5532",
                                        incidentals=[{"label": "Freight", "amount": 5}])["requests"][0]["body"]
    assert "discountMoneyValue" not in body and body["discountMethod"] == "evenly"


def test_updating_incidentals_clears_an_old_discount(writer, reads):
    reads.data["Order"][0].update(shipCost="10", otherCost="0", discountIsPercent="false", discountPercentValue="0",
                                  discountMoneyValue="4", discount="4",
                                  stockInstructions="Incidentals: Freight 10.00 (shipping); Discount -4.00 (discount)")
    result = writer.update_purchase_order(853, incidentals=[{"label": "Freight", "amount": 10},
                                                           {"label": "Discount", "amount": -4}])
    body = result["requests"][0]["body"]
    assert body["shipCost"] == "6.00"
    assert {k: body[k] for k in ("discountIsPercent", "discountMoneyValue", "discount")} == \
        {"discountIsPercent": "true", "discountMoneyValue": "0", "discount": "0"}


def test_update_po_discount_split(writer, reads):
    reads.data["Order"][0].update(shippingCostMethod="total", discountMethod="total")
    result = writer.update_purchase_order(853, shipping_split="evenly", discount_split="evenly")
    assert result["requests"][0]["body"] == {"shippingCostMethod": "evenly", "discountMethod": "evenly"}
    assert sum("already added to inventory" in w for w in result["warnings"]) == 1
    with pytest.raises((RuleViolation, WriteRefused), match="discount_split must be one of"):
        writer.update_purchase_order(853, discount_split="by cost")


# ---- shipping and discount on the lines (Lightspeed doesn't compute them for API writes, 2026-12-16) ----------


def test_a_new_pos_lines_carry_their_share_of_the_shipping(writer):
    result = writer.intake_invoice(**INVOICE)                    # 2 + 1 + 6 = 9 units, shipping 40
    lines = [r["body"] for r in result["requests"] if r["method"] == "POST" and r["path"].endswith("/OrderLine.json")]
    assert [(b["originalPrice"], b["shippingCost"], b["price"]) for b in lines] == [
        ("63.50", "4.44444", "67.94444"), ("63.50", "4.44444", "67.94444"), ("8.00", "4.44444", "12.44444")]


def test_a_discount_comes_off_every_line_evenly(writer):
    invoice = {**INVOICE, "ship_cost": None, "incidentals": [{"label": "Freight", "amount": 18},
                                                             {"label": "Discount", "amount": -9}]}
    result = writer.intake_invoice(**invoice)                   # net 9 over 9 units
    lines = [r["body"] for r in result["requests"] if r["method"] == "POST" and r["path"].endswith("/OrderLine.json")]
    assert {(b["shippingCost"], b["price"]) for b in lines} == {("1", "64.50"), ("1", "9.00")}
    assert not any("discountMoneyValue" in b for b in lines)


def test_split_po_costs_spreads_the_shipping_onto_unchecked_lines(writer, reads):
    reads.data["Order"][0].update(shipCost="10", shippingCostMethod="total", discountMethod="total")
    reads.data["OrderLine"][0].update(originalPrice="65")      # line 10: 3 units; line 11: 2 units, checked in
    result = writer.split_po_costs([853])
    bodies = {r["path"].split("/")[-1]: r["body"] for r in result["requests"]}
    assert bodies["853.json"] == {"shippingCostMethod": "evenly", "discountMethod": "evenly"}
    assert bodies["10.json"] == {"price": "67.00", "shippingCost": "2", "shippingVendorCost": "2", "discountMoneyValue": "0", "discountMoneyVendorValue": "0"}   # 10 / 5 units
    assert "11.json" not in bodies and any("already have goods added" in w for w in result["warnings"])


def test_split_po_costs_leaves_a_split_po_alone(writer, reads):
    reads.data["Order"][2].update(shipCost="5", shippingCostMethod="evenly", discountMethod="evenly")
    reads.data["OrderLine"][2].update(originalPrice="30", shippingCost="5", shippingVendorCost="5", price="35")
    with pytest.raises((RuleViolation, WriteRefused), match="already carries its share"):
        writer.split_po_costs([854])


def test_changing_the_shipping_re_splits_the_lines(writer, reads):
    reads.data["Order"][2].update(shipCost="5", shippingCostMethod="evenly", discountMethod="evenly")
    reads.data["OrderLine"][2].update(originalPrice="30", shippingCost="5", price="35")
    result = writer.update_purchase_order(854, ship_cost=8)
    assert result["requests"][1]["body"] == {"price": "38.00", "shippingCost": "8", "shippingVendorCost": "8", "discountMoneyValue": "0", "discountMoneyVendorValue": "0"}


def test_five_decimal_shares_already_written_are_seen_as_done(writer, reads):
    reads.data["Order"][2].update(shipCost="94.40", shippingCostMethod="evenly", discountMethod="evenly")
    reads.data["OrderLine"][2].update(quantity="35", originalPrice="69.9", price="72.59714", shippingCost="2.69714",
                                      shippingVendorCost="2.69714")
    with pytest.raises((RuleViolation, WriteRefused), match="already carries its share"):
        writer.split_po_costs([854])


def test_a_long_split_is_sent_in_the_background(writer, reads, fake_api, write_switch):
    import json as _json
    import time as _time
    reads.data["Order"][0].update(shipCost="10", shippingCostMethod="evenly", discountMethod="evenly")
    for n in range(45):
        reads.data["OrderLine"].append({"orderLineID": str(100 + n), "orderID": "853", "itemID": "1644", "quantity": "1",
                                        "numReceived": "0", "checkedIn": "0", "price": "5", "originalPrice": "5"})
    result = writer.split_po_costs([853])
    assert result["request_count"] == 46 and result["requests_not_shown"] == 34
    turn_on(write_switch)
    started = writer.split_po_costs([853], dry_run=False, confirm_code=result["confirm_code"])
    assert started["started_in_background"]
    for _ in range(100):
        saved = _json.loads(open(started["result_file"], encoding="utf-8").read())
        if saved["status"] != "running":
            break
        _time.sleep(0.05)
    assert saved["status"] == "finished" and len(fake_api.requests) == 46


def test_split_po_costs_nets_other_costs_into_shipping(writer, reads):
    reads.data["Order"][2].update(shipCost="10", otherCost="7.96", shippingCostMethod="evenly", discountMethod="evenly",
                                  discountIsPercent="true", discountMoneyValue="0",
                                  stockInstructions="Incidentals: Freight 10.00 (shipping); Handling 8.00; "
                                                    "Rounding (averaged line costs) -0.04")
    reads.data["OrderLine"][2].update(originalPrice="30")
    result = writer.split_po_costs([854])
    bodies = {r["path"].split("/")[-1]: r["body"] for r in result["requests"]}
    assert bodies["854.json"] == {"shipCost": "17.96", "otherCost": "0.00"}
    assert bodies["12.json"] == {"price": "47.96", "shippingCost": "17.96", "shippingVendorCost": "17.96", "discountMoneyValue": "0", "discountMoneyVendorValue": "0"}


def test_other_without_a_breakdown_folds_by_its_sign(writer, reads):
    reads.data["Order"][2].update(shipCost="21.85", otherCost="2.5", shippingCostMethod="evenly", discountMethod="evenly")
    reads.data["OrderLine"][2].update(originalPrice="30")
    bodies = {r["path"].split("/")[-1]: r["body"] for r in writer.split_po_costs([854])["requests"]}
    assert bodies["854.json"] == {"shipCost": "24.35", "otherCost": "0.00"}


def test_a_po_whose_credits_went_to_the_discount_gets_them_netted_into_shipping(writer, reads):
    # PO 1061, 2026-12-16: Other folded into Shipping, credits sent to a Discount Lightspeed did not keep
    # (it kept only 'discount' 0.03).
    reads.data["Order"][2].update(shipCost="76.1", otherCost="0", shippingCostMethod="evenly", discountMethod="evenly",
                                  discountIsPercent="false", discountMoneyValue="0", discount="0.03",
                                  stockInstructions="Incidentals: Freight 76.10 (shipping); Rounding (averaged line costs) -0.03")
    reads.data["OrderLine"][2].update(quantity="23", originalPrice="30", shippingCost="3.3087", shippingVendorCost="3.3087",
                                      price="33.3087")
    result = writer.split_po_costs([854])
    bodies = {r["path"].split("/")[-1]: r["body"] for r in result["requests"]}
    assert bodies["854.json"] == {"shipCost": "76.07", "discountIsPercent": "true", "discountMoneyValue": "0",
                                  "discount": "0"}
    assert bodies["12.json"] == {"price": "33.30739", "shippingCost": "3.30739", "shippingVendorCost": "3.30739", "discountMoneyValue": "0", "discountMoneyVendorValue": "0"}




def test_after_a_header_cost_change_every_line_is_rewritten_in_full(writer, reads):
    # PO 1063, 2026-12-16: the header PUT made Lightspeed re-split the lines with stale discounts; lines that
    # looked right were skipped and stayed 0.00122 short.
    reads.data["Order"][2].update(shipCost="10", otherCost="0", shippingCostMethod="evenly", discountMethod="evenly",
                                  discountIsPercent="false", discountMoneyValue="0", discount="0",
                                  stockInstructions="Incidentals: Freight 10.00 (shipping); Rounding (averaged line costs) -0.05")
    reads.data["OrderLine"][2].update(quantity="5", originalPrice="30", shippingCost="2", shippingVendorCost="2",
                                      discountMoneyValue="0.01", discountMoneyVendorValue="0.01", price="31.99")
    bodies = {r["path"].split("/")[-1]: r["body"] for r in writer.split_po_costs([854])["requests"]}
    assert bodies["854.json"] == {"shipCost": "9.95"}
    assert bodies["12.json"] == {"price": "31.99", "shippingCost": "1.99", "shippingVendorCost": "1.99",
                                 "discountMoneyValue": "0", "discountMoneyVendorValue": "0"}


# ---- vendor size upcharges onto the large sizes' cost (Weyco "Large Size Charges", Devon 2026-12-16) ----------

from lightspeed_mcp import writer as writer_module  # noqa: E402


def test_size_of_reads_shoe_sizes_only():
    assert writer_module.size_of("Stacy Adams Maddox Black 14 W") == 14.0
    assert writer_module.size_of("Stacy Adams Vogel Black Multi 10.5 M") == 10.5
    assert writer_module.size_of("15") == 15.0
    assert writer_module.size_of("Caravelli Black 44R Slim") is None
    assert writer_module.size_of("Wescott Shoe") is None


def test_weyco_schedule_puts_the_charge_on_the_large_pairs():
    entries = [{"label": "Freight", "amount": 26.75}, {"label": "Large Size Charges", "amount": 5.5}]
    sized = [("a", 13.0, 1), ("b", 14.0, 1), ("c", 15.0, 1), ("d", 10.0, 6)]     # PO 868
    out, extras, notes = writer_module.allocate_size_upcharges("89", entries, sized, refuse=True)
    assert extras == {"b": 2.5, "c": 3.0} and out[1]["kind"] == "sizes" and out[0] == entries[0]
    with pytest.raises(RuleViolation, match="come to 0.00"):                       # PO 897: only a 13
        writer_module.allocate_size_upcharges("89", [{"label": "Large Size Charges", "amount": 2.5}],
                                             [("a", 13.0, 1)], refuse=True)
    out, extras, notes = writer_module.allocate_size_upcharges("89", [{"label": "Large Size Charges", "amount": 2.5}],
                                                               [("a", 13.0, 1)], refuse=False)
    assert extras == {} and out[0].get("kind") in (None, "") and "Left split evenly" in notes[0]
    assert writer_module.allocate_size_upcharges("1", entries, sized, refuse=True) == (entries, {}, [])


def test_a_sizes_charge_stays_out_of_shipping_and_is_marked_in_the_note():
    ship, other, _, note = writer_module.incidental_totals([{"label": "Freight", "amount": 50.81},
                                                            {"label": "Large Size Charges", "amount": 5, "kind": "sizes"}])
    assert ship == "50.81" and other == "0.00"
    assert note == "Incidentals: Freight 50.81 (shipping); Large Size Charges 5.00 (sizes)"


def test_split_po_costs_moves_a_folded_size_charge_onto_the_large_pair(writer, reads, monkeypatch):
    monkeypatch.setitem(writer_module.SIZE_UPCHARGES, "1", writer_module.SIZE_UPCHARGES["89"])
    reads.data["Item"].append({"itemID": "9014", "description": "Stacy Adams Maddox Black 14 M", "customSku": "",
                               "itemMatrixID": "0", "defaultVendorID": "1", "archived": "false", "defaultCost": "45"})
    reads.data["Order"][2].update(shipCost="12.50", otherCost="0", shippingCostMethod="evenly", discountMethod="evenly",
                                  stockInstructions="Incidentals: Freight 10.00 (shipping); Large Size Charges 2.50")
    reads.data["OrderLine"][2].update(originalPrice="30", quantity="1", shippingCost="6.25", shippingVendorCost="6.25",
                                      price="36.25")
    reads.data["OrderLine"].append({"orderLineID": "20", "orderID": "854", "itemID": "9014", "quantity": "1",
                                    "numReceived": "1", "checkedIn": "0", "originalPrice": "45", "price": "51.25",
                                    "shippingCost": "6.25", "shippingVendorCost": "6.25"})
    bodies = {r["path"].split("/")[-1]: r["body"] for r in writer.split_po_costs([854])["requests"]}
    assert bodies["854.json"]["shipCost"] == "10.00"
    assert bodies["854.json"]["stockInstructions"] == ("Incidentals: Freight 10.00 (shipping); "
                                                       "Large Size Charges 2.50 (sizes)")
    assert bodies["20.json"]["originalPrice"] == "47.50" and bodies["20.json"]["price"] == "52.50"   # 47.50 + 5
    assert bodies["12.json"]["price"] == "35.00"                                                      # 30 + 5
    reads.data["Order"][2].update(shipCost="10", stockInstructions=bodies["854.json"]["stockInstructions"])
    reads.data["OrderLine"][-1].update(originalPrice="47.5", price="52.5", shippingCost="5", shippingVendorCost="5",
                                       discountMoneyValue="0", discountMoneyVendorValue="0")
    reads.data["OrderLine"][2].update(price="35", shippingCost="5", shippingVendorCost="5")
    with pytest.raises((RuleViolation, WriteRefused), match="already carries its share"):   # moved only once
        writer.split_po_costs([854])


def test_intake_puts_the_size_charge_on_the_large_pairs_line(writer, reads, monkeypatch):
    monkeypatch.setitem(writer_module.SIZE_UPCHARGES, "1", writer_module.SIZE_UPCHARGES["89"])
    reads.data["Item"].append({"itemID": "9014", "description": "Stacy Adams Maddox Black 14 M", "customSku": "019014",
                               "itemMatrixID": "0", "defaultVendorID": "1", "archived": "false", "defaultCost": "45",
                               "ItemShops": {"ItemShop": [{"shopID": "1", "qoh": "0"}]}})
    invoice = dict(vendor_id=1, invoice_number="INV-7100", invoice_date="2026-12-03", lines=[
        {"item_id": 9014, "quantity": 1, "unit_cost": 45}, {"item_id": 1345, "quantity": 1, "unit_cost": 63.5}],
        incidentals=[{"label": "Freight", "amount": 10}, {"label": "Large Size Charges", "amount": 2.5}])
    result = writer.intake_invoice(**invoice)
    lines = {b["itemID"]: b for b in (r["body"] for r in result["requests"]
                                      if r["method"] == "POST" and r["path"].endswith("/OrderLine.json"))}
    assert lines["9014"]["originalPrice"] == "47.50" and lines["9014"]["price"] == "52.50"
    assert lines["1345"]["originalPrice"] == "63.50" and lines["1345"]["price"] == "68.50"
    order = result["requests"][0]["body"]
    assert order["shipCost"] == "10.00" and order["stockInstructions"].endswith("Large Size Charges 2.50 (sizes)")
    item_costs = [r["body"].get("defaultCost") for r in result["requests"] if r["path"].endswith("/Item/9014.json")]
    assert "47.50" not in item_costs                                   # the item's default cost stays the invoice's
    with pytest.raises(RuleViolation, match="come to"):
        writer.intake_invoice(**{**invoice, "invoice_number": "INV-7101",
                                 "incidentals": [{"label": "Large Size Charges", "amount": 5}]})


# ---- move_po_lines ----------------------------------------------------------------------------------


def test_move_received_line_zeroes_adds_then_deletes(writer, reads, fake_api, write_log, write_switch):
    reads.data["OrderLine"].append({"orderLineID": "14", "orderID": "853", "itemID": "1345", "quantity": "10",
                                    "numReceived": "10", "checkedIn": "0", "price": "11.51", "originalPrice": "11",
                                    "shippingCost": "0.51", "shippingVendorCost": "0.51", "timeStamp": "t"})
    result = writer.move_po_lines(853, [{"order_line_id": 14, "item_id": 1801}])
    zero, add, delete = result["requests"]
    assert zero["method"] == "PUT" and zero["path"].endswith("/OrderLine/14.json") and zero["body"] == {"numReceived": "0"}
    assert add["method"] == "POST" and add["path"].endswith("/OrderLine.json")
    assert add["body"] == {"orderID": "853", "itemID": "1801", "quantity": "10", "price": "11.51",
                           "originalPrice": "11", "numReceived": "10", "shippingCost": "0.51",
                           "shippingVendorCost": "0.51"}
    assert delete["method"] == "DELETE" and delete["path"].endswith("/OrderLine/14.json")
    turn_on(write_switch)
    writer.move_po_lines(853, [{"order_line_id": 14, "item_id": 1801}], dry_run=False,
                         confirm_code=result["confirm_code"])
    assert [r.method for r in fake_api.requests] == ["PUT", "POST", "DELETE"]
    assert any((e.get("before") or {}).get("numReceived") == "10" for e in write_log.entries())


def test_move_unreceived_line_skips_the_reset(writer, reads):
    reads.data["OrderLine"].append({"orderLineID": "14", "orderID": "853", "itemID": "1345", "quantity": "2",
                                    "numReceived": "0", "checkedIn": "0", "price": "63.50", "timeStamp": "t"})
    result = writer.move_po_lines(853, [{"order_line_id": 14, "item_id": 1801}])
    assert [r["method"] for r in result["requests"]] == ["POST", "DELETE"]
    assert result["requests"][0]["body"]["numReceived"] == "0"
    assert result["requests"][0]["body"]["originalPrice"] == "63.50"


def test_a_line_can_move_onto_an_item_whose_line_is_moving_away(writer, reads):
    # line 10 (item 1644) moves to 1345 while line 14 (item 1345) moves to 1801: no clash
    reads.data["OrderLine"].append({"orderLineID": "14", "orderID": "853", "itemID": "1345", "quantity": "2",
                                    "numReceived": "0", "checkedIn": "0", "price": "63.50", "timeStamp": "t"})
    result = writer.move_po_lines(853, [{"order_line_id": 10, "item_id": 1345}, {"order_line_id": 14, "item_id": 1801}])
    assert len(result["requests"]) == 5


@pytest.mark.parametrize("order_id, moves, message", [
    (853, [{"order_line_id": 11, "item_id": 1801}], "1 checked in"),
    (853, [{"order_line_id": 12, "item_id": 1801}], "not on purchase order 853"),
    (853, [{"order_line_id": 10, "item_id": 1644}], "already on"),
    (853, [{"order_line_id": 10, "item_id": 1186}], "already on PO 853"),   # line 11 stays
    (853, [{"order_line_id": 10, "item_id": 999999}], "not found"),
    (853, [{"order_line_id": 10, "item_id": 1801}, {"order_line_id": 10, "item_id": 1345}], "listed twice"),
    (400, [{"order_line_id": 1, "item_id": 1801}], "finished"),
    (853, [], "at least one"),
])
def test_move_line_rules(writer, fake_api, order_id, moves, message):
    with pytest.raises((RuleViolation, WriteRefused), match=message):
        writer.move_po_lines(order_id, moves)
    assert fake_api.requests == []


# ---- free lines (no charge on the document) -------------------------------------------------------------------


def test_a_free_line_is_a_zero_po_line_and_keeps_the_default_cost(writer):
    result = writer.intake_invoice(vendor_id=1, invoice_number="302547", lines=[
        {"item_id": 1345, "quantity": 7, "unit_cost": 0, "free": True, "vendor_number": "CV-50SC"},
        {"item_id": 1346, "quantity": 1, "unit_cost": 70}])
    puts = {r["path"].split("/Account/12345/")[1]: r["body"] for r in result["requests"] if r["method"] == "PUT"}
    assert "defaultCost" not in puts["Item/1345.json"]                     # free: default cost left alone
    assert "cost" not in puts["Item/1345.json"]["ItemVendorNums"]["ItemVendorNum"][-1] or \
        puts["Item/1345.json"]["ItemVendorNums"]["ItemVendorNum"][-1]["cost"] != "0.00"
    assert puts["Item/1346.json"] == {"defaultCost": "70.00"}             # paid lines as before
    lines = [r for r in result["requests"] if r["path"].endswith("/OrderLine.json")]
    assert (lines[0]["body"]["price"], lines[0]["body"]["originalPrice"], lines[0]["body"]["quantity"]) == \
        ("0.00", "0.00", "7")
    assert "(free)" in lines[0]["does"]
    assert any("free;" in w and "keeps its default cost" in w for w in result["warnings"])


@pytest.mark.parametrize("line, message", [
    ({"item_id": 1345, "quantity": 7, "unit_cost": 0}, "mark the line free=true"),
    ({"item_id": 1345, "quantity": 7, "unit_cost": 8.5, "free": True}, "a free line costs 0"),
    ({"new_item": {"description": "Silk Tie Navy", "category_id": 116, "price": 39.95}, "quantity": 6,
      "unit_cost": 0, "free": True}, "Create the item first"),
])
def test_free_line_rules(writer, fake_api, line, message):
    with pytest.raises(RuleViolation, match=message):
        writer.intake_invoice(vendor_id=1, invoice_number="302547", lines=[line])
    assert fake_api.requests == []


def test_a_free_new_variant_gets_the_matrix_default_cost(writer):
    line = {"matrix_id": 7, "color": "Cobalt", "size": "44R", "fit": "Slim", "quantity": 1, "unit_cost": 0,
            "free": True, "price": 599.95}
    result = writer.intake_invoice(vendor_id=1, invoice_number="302547", lines=[line])
    new = next(r for r in result["requests"] if r["path"].endswith("/Item.json"))
    assert new["body"]["defaultCost"] == "61.21"                        # matrix 7's default cost
    po_line = next(r for r in result["requests"] if r["path"].endswith("/OrderLine.json"))
    assert po_line["body"]["price"] == "0.00"
