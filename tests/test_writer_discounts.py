"""Store discounts, markdowns (lower Default price, restorable) and the discountable flag."""

from __future__ import annotations

import json

import httpx
import pytest

from lightspeed_mcp.rules import RuleViolation
from tests.conftest import turn_on
from tests.test_writer import reads, writer  # noqa: F401 - fixtures

DISCOUNTS = [
    {"discountID": "1", "name": "50%", "discountAmount": "0", "discountPercent": "0.5", "requireCustomer": "false",
     "archived": "false"},
    {"discountID": "4", "name": "Socks", "discountAmount": "14.9", "discountPercent": "0", "requireCustomer": "false",
     "archived": "false"},
    {"discountID": "9", "name": "Old", "discountAmount": "5", "discountPercent": "0", "requireCustomer": "false",
     "archived": "true"},
]


@pytest.fixture(autouse=True)
def discount_data(reads):  # noqa: F811
    reads.data["Discount"] = [dict(d) for d in DISCOUNTS]
    for record in reads.data["Item"]:
        record["discountable"] = "true"
        record["Prices"]["ItemPrice"].append({"amount": "795", "useTypeID": "2", "useType": "MSRP"})
    return reads


def sent_bodies(fake_api):
    return [(r.method, r.url.path.split("/12345/")[1], json.loads(r.content) if r.content else None)
            for r in fake_api.requests]


# ---- discounts -------------------------------------------------------------------------------------------


def test_list_discounts_reads_percent_as_percent(writer):  # noqa: F811
    result = writer.list_discounts()
    assert [d["takes"] for d in result["discounts"]] == ["50% off", "$14.90 off"]  # archived left out
    assert len(writer.list_discounts(include_archived=True)["discounts"]) == 3


def test_create_percent_discount_sends_a_fraction(writer, fake_api):  # noqa: F811
    result = writer.create_discount("Holiday 20%", percent=20)
    [req] = result["requests"]
    assert req["method"] == "POST" and req["path"].endswith("/Discount.json")
    assert req["body"] == {"name": "Holiday 20%", "discountPercent": "0.2", "discountAmount": "0",
                           "requireCustomer": "false"}
    assert fake_api.requests == []


def test_create_dollar_discount(writer):  # noqa: F811
    [req] = writer.create_discount("Tie $10", amount=10, require_customer=True)["requests"]
    assert req["body"] == {"name": "Tie $10", "discountPercent": "0", "discountAmount": "10.00",
                           "requireCustomer": "true"}


@pytest.mark.parametrize("kwargs, message", [
    (dict(name="x"), "exactly one"),
    (dict(name="x", percent=10, amount=5), "exactly one"),
    (dict(name="x", percent=0.2), "under 1%"),
    (dict(name="x", percent=150), "at most 100"),
    (dict(name="x", amount=-3), "more than 0"),
    (dict(name="  ", percent=10), "needs a name"),
    (dict(name="socks", percent=10), "already called"),
])
def test_create_discount_refusals(writer, kwargs, message):  # noqa: F811
    with pytest.raises(RuleViolation, match=message):
        writer.create_discount(**kwargs)


def test_an_archived_discounts_name_can_be_reused(writer):  # noqa: F811
    assert writer.create_discount("Old", percent=10)["request_count"] == 1


def test_create_discount_real_call(writer, fake_api, write_switch, write_log):  # noqa: F811
    turn_on(write_switch)
    fake_api.handler = lambda request: httpx.Response(200, json={"Discount": {"discountID": "12"}})
    code = writer.create_discount("Holiday 20%", percent=20)["confirm_code"]
    result = writer.create_discount("Holiday 20%", percent=20, dry_run=False, confirm_code=code)
    assert result["finished"] and result["created"] == {"discount": "12"}
    assert sent_bodies(fake_api)[0][:2] == ("POST", "Discount.json")


def test_update_discount_sends_only_changes_and_switches_kind(writer):  # noqa: F811
    [req] = writer.update_discount(4, percent=25)["requests"]
    assert req["method"] == "PUT" and req["path"].endswith("/Discount/4.json")
    assert req["body"] == {"discountPercent": "0.25", "discountAmount": "0"}
    [req] = writer.update_discount(4, name="Socks Bundle")["requests"]
    assert req["body"] == {"name": "Socks Bundle"}
    with pytest.raises(RuleViolation, match="nothing to change"):
        writer.update_discount(4, amount=14.9, name="Socks")
    with pytest.raises(RuleViolation, match="already called"):
        writer.update_discount(4, name="50%")
    with pytest.raises(RuleViolation, match="archived"):
        writer.update_discount(9, percent=10)
    with pytest.raises(RuleViolation, match="not found"):
        writer.update_discount(77, percent=10)


def test_archive_discount(writer):  # noqa: F811
    [req] = writer.archive_discount(1)["requests"]
    assert req["method"] == "DELETE" and req["path"].endswith("/Discount/1.json") and not req.get("body")
    with pytest.raises(RuleViolation, match="already archived"):
        writer.archive_discount(9)


# ---- markdowns ---------------------------------------------------------------------------------------------


def test_markdown_percent_keeps_other_levels(writer, fake_api):  # noqa: F811
    result = writer.markdown_items(item_ids=[1345], percent_off=30)
    [req] = result["requests"]
    assert req["body"] == {"Prices": {"ItemPrice": [{"amount": "419.97", "useTypeID": "1", "useType": "Default"},
                                                    {"amount": "795", "useTypeID": "2", "useType": "MSRP"}]}}
    assert fake_api.requests == []


def test_markdown_rounds_down_to_95(writer):  # noqa: F811
    [req] = writer.markdown_items(item_ids=[1345], percent_off=30, end_in_95=True)["requests"]  # 419.97
    assert req["body"]["Prices"]["ItemPrice"][0]["amount"] == "419.95"
    [req] = writer.markdown_items(item_ids=[1345], price=419.90, end_in_95=True)["requests"]
    assert req["body"]["Prices"]["ItemPrice"][0]["amount"] == "418.95"
    [req] = writer.markdown_items(item_ids=[1345], price=420, end_in_95=True)["requests"]
    assert req["body"]["Prices"]["ItemPrice"][0]["amount"] == "419.95"


def test_markdown_refusals(writer):  # noqa: F811
    with pytest.raises(RuleViolation, match="exactly one"):
        writer.markdown_items(item_ids=[1345])
    with pytest.raises(RuleViolation, match="either item_ids or matrix_id"):
        writer.markdown_items(percent_off=10)
    with pytest.raises(RuleViolation, match="not below"):
        writer.markdown_items(item_ids=[1345], price=650)
    with pytest.raises(RuleViolation, match="at or below cost"):
        writer.markdown_items(item_ids=[1345], price=50)
    assert writer.markdown_items(item_ids=[1345], price=50, allow_below_cost=True)["warnings"]
    with pytest.raises(RuleViolation, match="archived"):
        writer.markdown_items(item_ids=[1700], percent_off=10)
    with pytest.raises(RuleViolation, match="under 100"):
        writer.markdown_items(item_ids=[1345], percent_off=100)


def test_markdown_a_matrix_takes_active_items_only(writer):  # noqa: F811
    result = writer.markdown_items(matrix_id=7, percent_off=20)
    assert [r["path"].rsplit("/", 1)[-1] for r in result["requests"]] == ["1345.json", "1346.json", "1644.json"]
    assert any("matrix's own Default price" in w for w in result["warnings"])


def test_markdown_then_end_markdown_round_trip(writer, reads, fake_api, write_switch):  # noqa: F811
    turn_on(write_switch)
    fake_api.handler = lambda request: httpx.Response(200, json={"Item": {"itemID": "1345"}})
    code = writer.markdown_items(item_ids=[1345, 1346], percent_off=30)["confirm_code"]
    assert writer.markdown_items(item_ids=[1345, 1346], percent_off=30, dry_run=False, confirm_code=code)["finished"]
    saved = writer.list_markdowns()
    assert [(m["item_id"], m["price_before"], m["markdown_price"]) for m in saved["markdowns"]] == [
        (1345, "599.95", "419.97"), (1346, "599.95", "419.97")]
    # Lightspeed now shows the markdown price
    for record in reads.data["Item"]:
        if record["itemID"] in ("1345", "1346"):
            record["Prices"]["ItemPrice"][0]["amount"] = "419.97"
    # a deeper markdown counts from the original, not from 419.97
    [req, _] = writer.markdown_items(item_ids=[1345, 1346], percent_off=40)["requests"]
    assert req["body"]["Prices"]["ItemPrice"][0]["amount"] == "359.97"
    # someone changed 1346 by hand: end_markdown leaves it alone
    reads.data["Item"][6]["Prices"]["ItemPrice"][0]["amount"] = "399.95"
    assert reads.data["Item"][6]["itemID"] == "1346"
    dry = writer.end_markdown(all_items=True)
    [req] = dry["requests"]
    assert req["path"].endswith("/Item/1345.json") and req["body"]["Prices"]["ItemPrice"][0]["amount"] == "599.95"
    assert any("1346" in w and "changed it" in w for w in dry["warnings"])
    fake_api.requests.clear()
    assert writer.end_markdown(all_items=True, dry_run=False, confirm_code=dry["confirm_code"])["finished"]
    assert [m["item_id"] for m in writer.list_markdowns()["markdowns"]] == [1346]


def test_end_markdown_refuses_items_not_marked_down(writer):  # noqa: F811
    with pytest.raises(RuleViolation, match="not marked down"):
        writer.end_markdown(item_ids=[1345])
    with pytest.raises(RuleViolation, match="no items are marked down"):
        writer.end_markdown(all_items=True)


# ---- discountable --------------------------------------------------------------------------------------------


def test_set_discountable_sends_only_the_flag_and_skips_items_already_set(writer, reads):  # noqa: F811
    reads.data["Item"][1]["discountable"] = "false"  # 1345
    result = writer.set_discountable(False, matrix_id=7)
    assert [r["path"].rsplit("/", 1)[-1] for r in result["requests"]] == ["1346.json", "1644.json"]
    assert all(r["body"] == {"discountable": "false"} for r in result["requests"])
    assert any("already had that setting" in w for w in result["warnings"])
    with pytest.raises(RuleViolation, match="nothing to change"):
        writer.set_discountable(True, item_ids=[1346])
