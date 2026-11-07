"""add_variants_from_file: many new variants from a JSON file, one approval."""

from __future__ import annotations

import json

import httpx
import pytest

from lightspeed_mcp.errors import WriteRefused
from tests.conftest import turn_on
from tests.test_writer import reads, writer  # noqa: F401  (fixtures)


def _file(tmp_path, groups) -> str:
    path = tmp_path / "variants.json"
    path.write_text(json.dumps(groups), encoding="utf-8")
    return str(path)


GROUPS = [{"matrix_id": 7, "price": 599.95, "cost": 63.5, "variants": [
    {"color": "Cobalt", "size": "42R", "fit": "Slim"},
    {"color": "Cobalt", "size": "44R", "fit": "Slim"},
    {"color": "Black", "size": "42R", "fit": "Slim"},  # matrix 7 already has it (item 1644)
]}]


def test_dry_run_leaves_out_existing_combinations_and_picks_skus(writer, tmp_path, fake_api):
    path = _file(tmp_path, GROUPS)
    result = writer.add_variants_from_file(path)
    assert result["dry_run"] is True and fake_api.requests == []
    assert "1 of the 3 listed combinations already exist" in result["summary"]
    [row] = result["matrices"]
    assert row["matrix_id"] == 7 and row["new"] == 2 and row["calls"] == 1
    saved = json.loads((tmp_path / "variants plan.json").read_text(encoding="utf-8"))
    skus = [v["custom_sku"] for c in saved["chunks"] for v in c["variants"]]
    assert len(set(skus)) == 2 and all(len(s) == 6 for s in skus)
    assert saved["confirm_code"] == result["confirm_code"]


def test_big_groups_are_split_into_calls_of_100(writer, tmp_path):
    sizes = [f"{c}{f}" for c in range(34, 62, 2) for f in ("S", "R", "L", "XL")]  # 56 sizes
    groups = [{"matrix_id": 7, "price": 599.95, "cost": 63.5, "variants": [
        {"color": color, "size": size, "fit": "Slim"} for color in ("Cobalt", "Teal") for size in sizes]}]
    result = writer.add_variants_from_file(_file(tmp_path, groups))
    [row] = result["matrices"]
    assert row["new"] == 112 and row["calls"] == 2


def test_send_creates_what_the_dry_run_showed(writer, reads, tmp_path, fake_api, write_switch):
    turn_on(write_switch)
    ids = iter(range(5001, 5100))
    fake_api.handler = lambda request: httpx.Response(200, json={"Item": {"itemID": str(next(ids))}})
    path = _file(tmp_path, GROUPS)
    code = writer.add_variants_from_file(path)["confirm_code"]
    out = writer.add_variants_from_file(path, dry_run=False, confirm_code=code)
    assert out["finished"] is True and out["created"] == 2
    sent = [json.loads(r.content) for r in fake_api.requests]
    assert [b["ItemAttributes"]["attribute2"] for b in sent] == ["42R", "44R"]
    assert json.loads((tmp_path / "variants result.json").read_text(encoding="utf-8"))["finished"] is True


def test_send_needs_the_dry_runs_code_and_an_unchanged_file(writer, tmp_path, fake_api, write_switch):
    turn_on(write_switch)
    path = _file(tmp_path, GROUPS)
    code = writer.add_variants_from_file(path)["confirm_code"]
    with pytest.raises(WriteRefused):
        writer.add_variants_from_file(path, dry_run=False, confirm_code="0000000000")
    _file(tmp_path, GROUPS + [{"matrix_id": 7, "price": 599.95, "cost": 63.5,
                               "variants": [{"color": "Teal", "size": "40R", "fit": "Slim"}]}])
    with pytest.raises(WriteRefused, match="changed since the dry run"):
        writer.add_variants_from_file(path, dry_run=False, confirm_code=code)
    assert fake_api.requests == []


def test_given_skus_and_repeats_are_refused(writer, tmp_path):
    from lightspeed_mcp.rules import RuleViolation
    with pytest.raises(RuleViolation, match="leave custom_sku out"):
        writer.add_variants_from_file(_file(tmp_path, [{**GROUPS[0], "variants": [
            {"color": "Cobalt", "size": "42R", "fit": "Slim", "custom_sku": "013900"}]}]))
    with pytest.raises(RuleViolation, match="listed twice"):
        writer.add_variants_from_file(_file(tmp_path, [GROUPS[0], GROUPS[0]]))


def test_a_refused_dry_run_leaves_its_reason_in_a_file(writer, tmp_path):
    """A long dry run outlasts the chat's wait, so the refusal is also written beside the file."""
    from lightspeed_mcp.rules import RuleViolation
    path = _file(tmp_path, [GROUPS[0], GROUPS[0]])
    with pytest.raises(RuleViolation):
        writer.add_variants_from_file(path)
    assert "listed twice" in json.loads((tmp_path / "variants refused.json").read_text(encoding="utf-8"))["refused"]
    _file(tmp_path, GROUPS)
    writer.add_variants_from_file(path)
    assert not (tmp_path / "variants refused.json").exists() and not (tmp_path / "variants progress.json").exists()


def test_the_dry_run_reads_each_matrix_once(writer, reads, tmp_path):
    groups = [{**GROUPS[0], "cost": cost, "variants": [{"color": "Teal", "size": size, "fit": "Slim"}]}
              for cost, size in ((60, "40R"), (61, "42R"), (62, "44R"))]
    reads.calls.clear()
    writer.add_variants_from_file(_file(tmp_path, groups))
    children = [c for c in reads.calls if c[0] == "Item.json" and c[1].get("itemMatrixID") == "7"]
    assert len(children) == 1
