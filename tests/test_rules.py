"""The store's rules as plain functions, plus which tools the server exposes as writes."""

from __future__ import annotations

import asyncio

import pytest

from lightspeed_mcp import rules
from lightspeed_mcp.rules import RuleViolation
from lightspeed_mcp.write_path import WRITE_ROUTES


@pytest.mark.parametrize("text", ["3pc Suit", "3 pc", "3-piece", "Three Piece", "three-piece", "3PCS", "3 Pieces"])
def test_three_piece_spellings_are_caught(text):
    with pytest.raises(RuleViolation, match="3-piece"):
        rules.check_not_three_piece(text)


@pytest.mark.parametrize("text", ["3 pc Suit", "3-piece", "Three Piece", "3PCS", "3 Pieces"])
def test_descriptions_spell_three_piece_as_3pc(text):
    with pytest.raises(RuleViolation, match="Write '3pc'"):
        rules.check_three_piece_spelling(text)
    rules.check_three_piece_spelling("Caravelli 3pc Suit Black 42R Slim")


def test_a_3pc_suit_matrix_sits_in_the_suit_category():
    assert rules.check_garment_type("3pc suit", "Caravelli 3pc Suit", "Suits/Suit").name == "3pc suit"
    assert rules.check_garment_type("3pc", "Caravelli 3pc Suit", "Suits/Suit").name == "3pc suit"
    assert rules.check_plain_description("Caravelli 3pc Suit", "matrix description") == "Caravelli 3pc Suit"


@pytest.mark.parametrize("text", ["2pc Suit", "Suit", "Vest", "Slim 32"])
def test_two_piece_and_plain_words_pass(text):
    rules.check_not_three_piece(text)
    rules.check_not_boys(text)


@pytest.mark.parametrize("text", ["Boys Suit", "Boy's Suit", "Kids Tux", "Youth Vest", "Children's Pants"])
def test_boys_items_are_caught(text):
    with pytest.raises(RuleViolation, match="boys"):
        rules.check_not_boys(text)


@pytest.mark.parametrize("description, codes", [
    ("320-0S2 Suit Grey 62R Classic", ["320-0S2", "62R"]),
    ("Statement A0000200IX Suit", ["A0000200IX"]),
    ("Caravelli Super 120s Suit", []),
    ("Caravelli 2pc Suit", []),
    ("Caravelli 100% Wool 2-button Suit", []),
    ("Caravelli Suit", []),
])
def test_vendor_codes(description, codes):
    assert rules.vendor_codes_in(description) == codes


@pytest.mark.parametrize("description", ["Dress Shirt White 15.5 32/33", "Oxford Shoe Black 10.5D",
                                         "Dress Shirt Blue 16½ 34/35", "Polo Navy 3XL", "Loafer Brown 11W"])
def test_shirt_and_shoe_sizes_are_plain_in_item_descriptions(description):
    assert rules.check_plain_description(description, allow_sizes=True) == description


@pytest.mark.parametrize("description, code", [("Shirt 320-0S2 White", "320-0S2"), ("Shoe A0000200IX", "A0000200IX"),
                                               ("Tie BN-5851", "BN-5851")])
def test_vendor_codes_still_refused_next_to_sizes(description, code):
    with pytest.raises(RuleViolation, match=code):
        rules.check_plain_description(description, allow_sizes=True)


def test_sizes_are_allowed_in_item_descriptions_only():
    assert rules.check_plain_description("Caravelli Black 42R Slim", allow_sizes=True) == "Caravelli Black 42R Slim"
    with pytest.raises(RuleViolation, match="vendor code"):
        rules.check_plain_description("Caravelli Black 42R Slim")


@pytest.mark.parametrize("garment, good, bad", [
    ("pants", ["32", "40"], ["34x32", "34R", "34/30", "3", "100"]),                 # stocked uncut
    ("casual pants", ["34", "34S", "34R", "34L"], ["34XL", "34x32"]),               # Pellagio ships hemmed
    ("suit", ["40R", "41L", "50S", "44XL"], ["40", "40 R", "40r", "44PS", "M"]),
    ("vest", ["40R"], ["M"]),                                                        # by jacket size
    ("dress shirt", ["15.5 34/35", "16 32/33", "22 36/37"], ["15.5", "15.5/34", "M"]),
    ("shoes", ["10", "10.5", "7"], ["10 1/2", "10.5W", "M"]),
    ("sweater", ["S", "M", "XL", "2XL", "6XL"], ["Medium", "42", "7XL"]),
    ("belt", ["36"], ["M"]),
])
def test_sizes_by_garment_type(garment, good, bad):
    rules.check_sizes(rules.GARMENTS[garment], good)
    for size in bad:
        with pytest.raises(RuleViolation, match=f"{garment} sizes are"):
            rules.check_sizes(rules.GARMENTS[garment], [size])


def test_sizes_of_an_unknown_garment_or_one_size_items_are_not_checked():
    rules.check_sizes(None, ["anything"])
    rules.check_sizes(rules.GARMENTS["accessory"], ["anything"])


def test_garment_type_aliases_and_description():
    assert rules.check_garment_type("2pc", "Caravelli Suit").name == "suit"
    assert rules.check_garment_type("Tux", "Caravelli Tuxedo").name == "tuxedo"
    assert rules.check_garment_type("pants", "Caravelli Slacks").name == "pants"
    assert rules.check_garment_type("dinner jacket", "Mantoni Velvet Dinner Jacket").name == "tux jacket"
    assert rules.check_garment_type("denim", "Enzo Tovare Milan Denim").name == "casual pants"
    assert rules.check_garment_type("shirt", "Marquis Dress Shirt").name == "dress shirt"
    # Shoes: the style name stands in for the garment word.
    assert rules.check_garment_type("shoes", "Stacy Adams Dickinson").name == "shoes"
    with pytest.raises(RuleViolation, match="does not say"):
        rules.check_garment_type("pants", "Caravelli Suit")
    with pytest.raises(RuleViolation, match="not one of"):
        rules.check_garment_type("hat", "Caravelli Hat")


def test_a_matrix_goes_in_its_garment_types_category():
    assert rules.check_garment_type("tuxedo", "Caravelli Tuxedo", "Suits/Tuxedos").name == "tuxedo"
    assert rules.check_garment_type("sweater", "Pellagio Sweater", "Services").name == "sweater"   # says nothing
    with pytest.raises(RuleViolation, match="holds tuxedo matrices, not tux jacket"):
        rules.check_garment_type("tux jacket", "Mantoni Dinner Jacket", "Suits/Tuxedos")
    with pytest.raises(RuleViolation, match="holds vest matrices, not casual vest"):
        rules.check_garment_type("casual vest", "Pellagio Puffer Vest", "Dress Shirts, Sweaters, & Vests/Vests/Specialty")


@pytest.mark.parametrize("description, category, garment", [
    ("Caravelli", "Suits/Suit", "suit"),                                        # the category decides
    ("Caravelli Tux", "Suits/Tuxedos", "tuxedo"),
    ("Mantoni Vest", "Dress Shirts, Sweaters, & Vests/Vests/Standard", "vest"),
    ("Marquis Dress Shirt", "Dress Shirts, Sweaters, & Vests/Dress Shirts/Non Iron", "dress shirt"),
    ("Pellagio Puffer Vest", "Vests/Casual Vests", "casual vest"),
    ("Enzo Tovare Ace Jacket", "Outerwear/Jackets", "jacket"),
    ("Mantoni Velvet Jacket", "Sport Coats & Blazers", "sport coat"),
    ("Stacy Adams Dickinson", "Shoes/Dress", "shoes"),
    ("Mantoni Velvet Tuxedo Jacket", "", "tux jacket"),                         # no category: the description
    ("Renoir Linen Pants", "", "pants"),
    ("Enzo Tovare Ace Jacket", "", None),                                       # a bare "jacket" decides nothing
])
def test_garment_of_an_existing_matrix(description, category, garment):
    found = rules.garment_of(description, category)
    assert (found.name if found else None) == garment


def test_values_are_trimmed_but_never_recased():
    assert rules.check_values("color", ["  Lt. Grey ", "NAVY", "midnight blue"]) == ["Lt. Grey", "NAVY", "midnight blue"]
    with pytest.raises(RuleViolation, match="listed twice"):
        rules.check_values("color", ["Navy", "navy"])


def test_color_check_ignores_brand_names():
    rules.check_not_split_by_color("Ascott Brown Pants", {"brown", "Black"}, ("Ascott Brown",))
    with pytest.raises(RuleViolation, match="names the color 'Black'"):
        rules.check_not_split_by_color("Ascott Brown Black Pants", {"brown", "Black"}, ("Ascott Brown",))


@pytest.mark.parametrize("sku, ok", [("012911", True), ("013471", True), ("12911", False), ("0129111", False),
                                     ("01291A", False), ("", False)])
def test_custom_sku_format(sku, ok):
    if ok:
        assert rules.check_custom_sku_format(f" {sku} ") == sku
    else:
        with pytest.raises(RuleViolation, match="6-digit"):
            rules.check_custom_sku_format(sku)


@pytest.mark.parametrize("upc, expected", [
    ("036000291452", "036000291452"),       # UPC-A, check digit 2
    (" 0 36000 29145 2 ", "036000291452"),  # spaced as printed under the barcode
    ("4006381333931", "4006381333931"),     # EAN-13
    ("03600029145", "03600029145"),         # 11 digits: no check digit to test
])
def test_upc_accepted(upc, expected):
    assert rules.check_upc(upc) == expected


@pytest.mark.parametrize("upc, message", [
    ("036000291453", "check digit"),        # one digit misread
    ("4006381333932", "check digit"),
    ("0360002914", "11 to 14 digits"),
    ("03600029145A", "11 to 14 digits"),
    ("", "11 to 14 digits"),
])
def test_upc_refused(upc, message):
    with pytest.raises(RuleViolation, match=message):
        rules.check_upc(upc)


@pytest.mark.parametrize("a, b", [("San Malone, Inc.", "San Malone"), ("SAN  MALONE LLC", "san malone"),
                                  ("Johnston & Murphy", "Johnston and Murphy")])
def test_same_company_names(a, b):
    assert rules.name_key(a) == rules.name_key(b)


@pytest.mark.parametrize("name, existing", [("Tommmy Hilfiger", "Tommy Hilfiger"), ("Canoletto", "Canaletto"),
                                            ("Retro Partis", "Retro Paris"), ("Renoir Wool", "Renoir"),
                                            ("Renoir", "Renoir Wool")])
def test_similar_company_names(name, existing):
    same, similar = rules.same_and_similar_names(name, [{"id": "1", "name": existing, "archived": False}])
    assert not same and similar


@pytest.mark.parametrize("name, existing", [("Stacy Adams", "stac"), ("Caravelli", "Calvin Klein"),
                                            ("Florsheim", "Forsyth of Canada")])
def test_different_company_names(name, existing):
    assert rules.same_and_similar_names(name, [{"id": "1", "name": existing, "archived": False}]) == ([], [])


def test_server_marks_exactly_the_write_tools_as_writes():
    """Every other tool is read-only, except the ones that only add local files (GET only)."""
    import server

    local_files = {"take_snapshot", "sales_report", "count_sheet", "queue_labels", "label_queue"}
    tools = asyncio.run(server.mcp.list_tools())
    not_read_only = {t.name for t in tools if not (t.annotations and t.annotations.read_only_hint)}
    assert not_read_only == set(WRITE_ROUTES) | local_files
    for t in tools:
        if t.name in local_files:
            assert t.annotations.destructive_hint is False
    writes = set(WRITE_ROUTES)
    for t in tools:
        if t.name in writes:
            assert "dry_run" in t.input_schema["properties"]
            assert t.input_schema["properties"]["dry_run"]["default"] is True
            assert "approve" in t.description
