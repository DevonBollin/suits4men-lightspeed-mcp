"""The write tools' logic: plan a change, show it as a dry run, and send it only when allowed.

Each public method of InventoryWriter is one write tool (server.py describes them for Claude):

  create_matrix         POST ItemMatrix.json         a new, empty matrix under attribute set 5
  add_matrix_variants   POST Item.json, per item     new child items (color/size/fit) in a matrix
  update_item_fields    PUT  Item/<id>.json          custom SKU, default cost, description; never prices
  add_po_lines          POST OrderLine.json, per line   new lines on an open purchase order
  receive_po_lines      PUT  OrderLine/<id>.json     mark quantities as received on PO lines
  move_po_lines         PUT/POST/DELETE OrderLine    point PO lines (nothing checked in) at another item
  move_items_into_matrix  PUT Item/<id>.json, per item   put existing items into a matrix with Color/Size/Fit
  rename_matrix_items   PUT  Item/<id>.json, per item   rebuild matrix items' names from the matrix description
  sync_matrix_brand     PUT  Item/<id>.json, per item   give matrix items the matrix's brand
  assign_custom_skus    PUT  Item/<id>.json, per item   give items without a SKU their own one
  archive_item          DELETE Item/<id>.json        archive one item (only with stock 0); never a matrix
  create/update/archive_discount  POST/PUT/DELETE Discount   store discounts picked at checkout
  markdown_items / end_markdown   PUT Item/<id>.json (Prices)  lower Default price, keep and restore the price before
  set_discountable      PUT  Item/<id>.json          only the discountable flag

Every method works the same way:
  1. With dry_run=False and the master write switch off, refuse at once, before
     reading anything.
  2. Read what it needs (GET only, through the read client) and check the
     store's rules (rules.py). Any problem refuses the whole request.
  3. Build the exact requests it would send (a Plan), and run each through
     WriteClient.check, so a dry run only ever shows payloads the write path accepts.
  4. dry_run=True, the default: return the plan (method, path, JSON body,
     plain-language summary, warnings) and its confirm code. Nothing is sent.
  5. dry_run=False: the confirm code must match the plan as rebuilt now, i.e.
     the payload the user saw is unchanged. Then each request goes through
     WriteClient.send (write_path.py), which checks the switch again and logs it.

What the Lightspeed docs say about these requests, and what is still
unconfirmed on the live account, is in NOTES.md ("Phase 2: writes").
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from datetime import date, datetime

from . import format as fmt
from . import info, intake, rules
from .config import COUNT_EMPLOYEE_ID
from .errors import ApiError, LightspeedError, WriteRefused
from .reader import InventoryReader, batches, id_filter, relations
from .rules import RuleViolation
from .write_path import WriteClient

MAX_REQUESTS_PER_CALL = 100  # variants or PO lines in one call
MAX_VENDOR_ARCHIVES_PER_CALL = 700  # archive_vendors: a whole imported supplier directory at once
MAX_LINE_QUANTITY = 1000  # a sanity limit for one PO line
MAX_INVOICE_LINES = 100  # one invoice; each line can need up to 3 requests (item, vendor number, PO line)
MAX_BATCH_INVOICES = 25  # intake_invoices: invoices in one approval
# The intake_invoice arguments an invoice in an intake_invoices file may have (no new vendors or existing POs).
INTAKE_FILE_KEYS = frozenset({"vendor_id", "invoice_number", "invoice_date", "lines", "ship_cost", "other_cost",
                              "incidentals", "mark_received", "save_vendor_numbers", "order_id", "replace"})


# ---- the plan: exactly what would be sent ---------------------------------------------------


@dataclass
class PlannedRequest:
    label: str  # what this one request does, in a few words
    method: str
    path: str  # relative to the account, e.g. "Item.json"
    body: dict | None  # None for a DELETE
    before: dict | None = None  # the record as it is now, saved in the write log (archiving, removing)
    # For a request that creates a record another request in the same plan needs (an invoice's
    # new PO, a new item): its name, e.g. "order". Later bodies say "{new:order}" where the new
    # record's ID goes; the real ID is filled in from Lightspeed's reply when the plan is run.
    creates: str | None = None


# Which ID field a created record's ID is read from, by record type.
CREATED_ID_FIELDS = {"Order": "orderID", "Item": "itemID", "OrderLine": "orderLineID", "ItemMatrix": "itemMatrixID",
                     "Vendor": "vendorID", "Manufacturer": "manufacturerID", "Category": "categoryID",
                     "InventoryCount": "inventoryCountID", "ItemAttributeSet": "itemAttributeSetID",
                     "Discount": "discountID"}


def new_ref(name: str) -> str:
    """How a body refers to a record the same plan creates first."""
    return "{new:" + name + "}"


NEW_REF = re.compile(r"\{new:([^}]+)\}")


def fill_in_path(path: str, created: dict[str, str]) -> str:
    """'Order/{new:order}.json' -> 'Order/900.json' once the new PO exists."""
    def replace(m):
        if m.group(1) not in created:
            raise WriteRefused(f"'{m.group(1)}' was not created, so this request can't be sent.")
        return created[m.group(1)]
    return NEW_REF.sub(replace, path)


def fill_in_new_ids(value, created: dict[str, str]):
    """Replace every "{new:name}" in a body with the ID that request got. Unknown names are an error."""
    if isinstance(value, dict):
        return {k: fill_in_new_ids(v, created) for k, v in value.items()}
    if isinstance(value, list):
        return [fill_in_new_ids(v, created) for v in value]
    if isinstance(value, str) and value.startswith("{new:") and value.endswith("}"):
        name = value[5:-1]
        if name not in created:
            raise WriteRefused(f"'{name}' was not created, so this request can't be sent.")
        return created[name]
    return value


@dataclass
class Plan:
    tool: str
    summary: str
    requests: list[PlannedRequest]
    warnings: list[str] = field(default_factory=list)
    after: str | None = None  # anything the user still has to do in Lightspeed afterwards
    # Facts the plan relies on that the requests don't show (e.g. an item's stock before
    # archiving). They are part of the confirm code, so a change since the dry run is caught.
    basis: dict | None = None
    max_requests: int = 100  # an invoice intake may need more (a PO, items, lines, dates)
    shown_requests: int | None = None  # a dry run of a long plan shows only this many request bodies
    # A long plan (thousands of requests at Lightspeed's rate of about one write per 1.6 s) outlasts a tool call
    # (about 100 s, seen 2026-12-16), so it is sent by a background thread; the reply returns at once and the
    # outcome goes to this file (progress: the write log, by confirm code).
    background_result: Path | None = None

    def confirm_code(self) -> str:
        """A short fingerprint of the exact requests (and basis). Any change to either changes it."""
        canonical = json.dumps([self.tool, [[r.method, r.path, r.body] for r in self.requests], self.basis],
                               sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:10]


# ---- small value helpers --------------------------------------------------------------------


def money(value, what: str) -> str:
    """A positive amount as Lightspeed's string form with 2 decimals, e.g. 65.5 -> "65.50"."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise RuleViolation(f"Refused: {what} '{value}' is not a number.") from None
    if not math.isfinite(amount) or amount <= 0:
        raise RuleViolation(f"Refused: {what} must be more than 0 (got {value}).")
    return f"{round(amount, 2):.2f}"


def quantity(value, what: str = "quantity") -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise RuleViolation(f"Refused: {what} '{value}' is not a whole number.") from None
    if n != float(value) or n < 1:
        raise RuleViolation(f"Refused: {what} must be a whole number of at least 1 (got {value}).")
    if n > MAX_LINE_QUANTITY:
        raise RuleViolation(f"Refused: {what} {n} is more than {MAX_LINE_QUANTITY}; split it or check the number.")
    return n


def money_or_zero(value, what: str) -> str:
    """Like money(), but 0 is allowed (e.g. no shipping cost on an invoice)."""
    if value in (None, "", 0, 0.0, "0"):
        return "0.00"
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise RuleViolation(f"Refused: {what} '{value}' is not a number.") from None
    if not math.isfinite(amount) or amount < 0:
        raise RuleViolation(f"Refused: {what} can't be negative (got {value}).")
    return f"{round(amount, 2):.2f}"


def line_cost(line: dict, what: str) -> str:
    """An invoice line's unit cost. 0 only for a line marked free (the vendor sent it at no charge), so a
    misread or missing cost is still caught; a free line with a cost is refused too."""
    if line.get("free"):
        try:
            amount = float(line.get("unit_cost") or 0)
        except (TypeError, ValueError):
            raise RuleViolation(f"Refused: {what} '{line.get('unit_cost')}' is not a number.") from None
        if amount != 0:
            raise RuleViolation(f"Refused: {what} is marked free but has a cost of {line.get('unit_cost')}; "
                                "a free line costs 0.")
        return "0.00"
    try:
        amount = float(line.get("unit_cost"))
    except (TypeError, ValueError):
        amount = None
    if amount == 0:
        raise RuleViolation(f"Refused: {what} is 0. If the document shows the line at no charge ($0.00, N/C, "
                            "free), mark the line free=true; otherwise check the cost.")
    return money(line.get("unit_cost"), what)


def signed_money(value, what: str) -> str:
    """An amount that may be negative (a PO's other costs: negative is a discount, per Lightspeed's docs)."""
    try:
        amount = float(value)
    except (TypeError, ValueError):
        raise RuleViolation(f"Refused: {what} '{value}' is not a number.") from None
    if not math.isfinite(amount):
        raise RuleViolation(f"Refused: {what} '{value}' is not a number.")
    return f"{round(amount, 2):.2f}"


def iso_date(value, what: str) -> str:
    """A date as YYYY-MM-DD (Lightspeed accepts a date alone and stores it as a full timestamp)."""
    text = rules.clean(value)
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise RuleViolation(f"Refused: {what} '{value}' is not a date like 2026-10-26.") from None
    return text


# Incidentals whose label says they are freight go to the PO's Shipping, which Lightspeed spreads onto
# the items' cost at check-in (live: PO 219). The rest go to Other.
SHIPPING_WORDS = re.compile(r"\b(freight|shipping|ship|delivery|postage|courier|ups|fedex|usps|dhl)\b", re.IGNORECASE)
# Incidentals whose label says they are a discount go to the PO's own Discount (a money amount), which Lightspeed
# spreads onto the items' cost at check-in by the PO's discountMethod ("evenly", by quantity: the store's rule,
# Devon 2026-12-16). A credit (returned goods, an error) stays under Other.
DISCOUNT_WORDS = re.compile(r"\b(discount|allowance|rebate)\b", re.IGNORECASE)
INCIDENTAL_KINDS = ("shipping", "discount", "other", "sizes")

# Vendor size upcharges printed as one lump on the invoice, put on the cost of the sizes they are for instead of
# being spread over the PO (Devon, 2026-12-16). Weyco (Stacy Adams, vendor 89) "Large Size Charges": size 13 free,
# 14 $2.50, 15 and 16 $3.00 a pair, any width; fits 13 of the 14 open Weyco POs that carry one (PO 868: a 14
# and a 15 = $5.50; PO 884: 14 + 15 + 16 = $8.50). Keyed by vendor ID: (label pattern, {size: per pair}).
SIZE_UPCHARGES: dict[str, tuple[re.Pattern, dict[float, float]]] = {
    "89": (re.compile(r"\blarge size", re.IGNORECASE), {14.0: 2.50, 15.0: 3.00, 16.0: 3.00}),
}
SHOE_SIZE_AT_END = re.compile(r" (\d{1,2}(?:\.5)?)(?: [A-Z]{1,4})?$")


def size_of(text: str | None) -> float | None:
    """A shoe size from an item description or size value ('Stacy Adams Maddox Black 14 W' -> 14.0, '10.5' -> 10.5)."""
    text = (text or "").strip()
    m = SHOE_SIZE_AT_END.search(" " + text)
    return float(m.group(1)) if m else None


def allocate_size_upcharges(vendor_id, entries: list[dict], sized: list[tuple[object, float | None, int]],
                            refuse: bool) -> tuple[list[dict], dict[object, float], list[str]]:
    """Find the vendor's size-upcharge entries among `entries` and put each on the sizes it is for. `sized`:
    (key, size, quantity) per line. Returns the entries (a matched one gets kind 'sizes'), the extra unit cost per
    key, and notes. A charge whose sizes don't add up to it is refused (`refuse`) or left to be split evenly."""
    rule = SIZE_UPCHARGES.get(str(vendor_id))
    if not rule:
        return entries, {}, []
    pattern, rates = rule
    out, extras, notes = [], {}, []
    for entry in entries:
        kind = (rules.clean(entry.get("kind")) or "").lower()
        label = rules.clean(entry.get("label")) or ""
        if not pattern.search(label) or kind not in ("", "sizes"):
            out.append(entry)
            continue
        amount = round(float(entry.get("amount") or 0), 2)
        per_line = {key: rates[size] for key, size, qty in sized if size in rates and qty}
        total = round(sum(rates[size] * qty for key, size, qty in sized if size in rates), 2)
        if per_line and abs(total - amount) < 0.005:
            for key, rate in per_line.items():
                extras[key] = extras.get(key, 0.0) + rate
            out.append({**entry, "kind": "sizes"})
            notes.append(f"'{label}' {amount:.2f} goes on the large sizes' cost ({total:.2f} by the schedule).")
        else:
            message = (f"'{label}' is {amount:.2f}, but the sizes on this document come to {total:.2f} by the vendor's "
                       f"schedule ({', '.join(f'{k:g}: {v:.2f}' for k, v in sorted(rates.items()))} a pair).")
            if refuse:
                raise RuleViolation("Refused: " + message + " Check the sizes, or give the charge kind 'other' to "
                                    "split it evenly over the whole PO.")
            notes.append(message + " Left split evenly.")
            out.append(entry)
    return out, extras, notes
INCIDENTALS_PREFIX = "Incidentals: "
MAX_INSTRUCTIONS_LENGTH = 255


def incidental_totals(entries: list[dict]) -> tuple[str, str, str, str]:
    """Labeled extra charges on a document (freight, handling, hangers, a discount, a credit ...) as the PO's
    Shipping, Other cost and Discount, plus the line that records the breakdown on the PO. Each entry: label,
    amount, and kind "shipping", "discount" or "other" (by default from the label). Shipping may not be negative;
    a discount is entered negative (as on the document) or positive.

    Every cost is split onto the items (Devon, 2026-12-16), and Lightspeed spreads only Shipping (and Discount)
    onto them, never Other. Lightspeed did not keep a money Discount written through the API (PO 1061,
    2026-12-16: neither discountMoneyValue nor discount took), so every entry is netted into Shipping: charges
    add, credits, rounding and discounts subtract. Other and Discount are always 0; the breakdown keeps each
    entry and its kind. A net below zero is refused: that discount has to be entered in Lightspeed."""
    ship, parts = 0.0, []
    for n, entry in enumerate(entries, 1):
        label = rules.clean(entry.get("label"))
        if not label:
            raise RuleViolation(f"Refused: incidental {n} needs a label, e.g. 'Freight' or 'Hangers'.")
        if len(label) > 40 or ";" in label:
            raise RuleViolation(f"Refused: incidental label '{label}' (at most 40 characters, no ';').")
        kind = rules.clean(entry.get("kind")).lower() or ("discount" if DISCOUNT_WORDS.search(label) else
                                                          "shipping" if SHIPPING_WORDS.search(label) else "other")
        if kind not in INCIDENTAL_KINDS:
            raise RuleViolation(f"Refused: incidental '{label}': kind is 'shipping', 'discount' or 'other', "
                                f"not '{entry.get('kind')}'.")
        amount = float(signed_money(entry.get("amount"), f"incidental '{label}'"))
        if amount == 0:
            raise RuleViolation(f"Refused: incidental '{label}' is 0.")
        if kind == "shipping" and amount < 0:
            raise RuleViolation(f"Refused: incidental '{label}' is a credit; credits go under other costs (kind 'other').")
        if kind == "discount":
            amount = -abs(amount)
        if kind == "sizes" and amount < 0:
            raise RuleViolation(f"Refused: incidental '{label}' (a size upcharge) can't be negative.")
        if kind != "sizes":  # a size upcharge is on its lines' unit cost (allocate_size_upcharges)
            ship += amount
        parts.append(f"{label} {amount:.2f}" + (f" ({kind})" if kind != "other" else ""))
    if round(ship, 2) < 0:
        raise RuleViolation(f"Refused: the credits and discounts ({ship:.2f} net) exceed the charges, and Lightspeed "
                            "does not take a PO discount through the API. Enter this PO's discount in Lightspeed.")
    return f"{round(ship, 2):.2f}", "0.00", "0.00", INCIDENTALS_PREFIX + "; ".join(parts)


NOTE_ENTRY = re.compile(r"^(.*) (-?\d+\.\d{2})(?: \((shipping|discount|sizes)\))?$")
# Lightspeed's values for a PO with no discount (what a new PO has).
NO_DISCOUNT = {"discountIsPercent": "true", "discountMoneyValue": "0", "discount": "0"}


def note_entries(order: dict) -> list[tuple[str, float, str]]:
    """The incidentals breakdown kept on a PO: (label, amount, kind) per entry."""
    for line in (fmt.text(order.get("stockInstructions")) or "").splitlines():
        if line.startswith(INCIDENTALS_PREFIX):
            out = []
            for part in line[len(INCIDENTALS_PREFIX):].split("; "):
                m = NOTE_ENTRY.match(part.strip())
                if m:
                    out.append((m.group(1), float(m.group(2)), m.group(3) or "other"))
            return out
    return []


def discount_set(order: dict) -> bool:
    """Whether the PO carries any money discount, kept or half-kept (PO 1061 kept 'discount' 0.03 alone)."""
    return bool((fmt.number(order.get("discountMoneyValue")) or 0) or
                (fmt.text(order.get("discountIsPercent")) == "false" and (fmt.number(order.get("discount")) or 0)))


def other_folded(order: dict) -> float:
    """How much of a PO's Shipping is 'other' charges and credits already netted in (by its breakdown), when its
    Other is 0; 0 for a PO whose Other still holds them."""
    if abs(fmt.number(order.get("otherCost")) or 0) > 0.001:
        return 0.0
    return sum(a for _, a, k in note_entries(order) if k in ("other", "discount"))


def fold_other_costs(order: dict) -> dict:
    """For a PO entered before every cost was split: the header fields that net its Other into Shipping, and clear
    any discount. A PO whose Other is already 0 but whose credits went to the Discount (which Lightspeed did not
    keep) gets them netted into Shipping. {} if nothing changes."""
    other = fmt.number(order.get("otherCost")) or 0.0
    ship = fmt.number(order.get("shipCost")) or 0.0
    fields: dict = {}
    if abs(other) >= 0.005:
        fields = {"shipCost": f"{round(ship + other, 2):.2f}", "otherCost": "0.00"}
    else:
        entries = note_entries(order)
        credits = round(sum(a for _, a, _k in entries if a < 0), 2)
        charges = round(sum(a for _, a, _k in entries if a > 0 and _k != "sizes"), 2)
        if credits and abs(charges - ship) < 0.005:  # Shipping holds the charges alone: net the credits in
            fields = {"shipCost": f"{round(ship + credits, 2):.2f}"}
    if fields and float(fields["shipCost"]) < 0:
        raise RuleViolation(f"Refused: PO {order.get('orderID')}'s credits exceed its charges; enter its discount "
                            "in Lightspeed.")
    if discount_set(order):
        fields.update(NO_DISCOUNT)
    return fields


def with_incidentals_note(current: str | None, note: str) -> str:
    """A PO's stockInstructions with the incidentals line replaced; any other instructions on it are kept."""
    kept = [line for line in (current or "").splitlines() if line.strip() and not line.startswith(INCIDENTALS_PREFIX)]
    text = "\n".join(kept + [note])
    if len(text) > MAX_INSTRUCTIONS_LENGTH:
        raise RuleViolation(f"Refused: the PO's instructions with the incidentals would be {len(text)} characters; "
                            f"keep it under {MAX_INSTRUCTIONS_LENGTH} (shorter labels).")
    return text


# ---- shipping and discount on PO lines ----------------------------------------------------------------------
# Lightspeed does not spread a PO's shipping or discount onto its lines by itself when the PO or its lines are
# written through the API: the web app does it (each line's shippingCost / discountMoneyValue per unit, and its
# price = originalPrice + shippingCost - discount) only when someone changes the split there (seen 2026-12-16:
# POs entered through the API showed the plain invoice cost until the split was switched off and on again; the
# switched POs 935 and 948 then had shippingCost = shipCost / total units on every line). So every plan that
# changes a PO's lines, quantities, shipping, discount or split ends by writing each line's share itself.

def unit_text(value: float) -> str:
    """A per-unit amount as Lightspeed stores it (up to 5 decimals, no trailing zeros), e.g. 2.588."""
    text = f"{round(value, 5):.5f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def raw_number(value) -> float:
    try:
        return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def price_text(value: float) -> str:
    """A line's cost on the PO: 2 decimals when that is exact (63.50), else up to 5 (23.088)."""
    return f"{value:.2f}" if abs(round(value, 2) - round(value, 5)) < 1e-9 else unit_text(value)


def line_original(line: dict, body: dict | None = None) -> float | None:
    """A PO line's unit cost before shipping and discount: the body's or the line's originalPrice, else its
    price less the shares it already carries."""
    body = body or {}
    for source in (body, line):
        value = fmt.number(source.get("originalPrice"))
        if value is not None:
            return value
    price = fmt.number(body.get("price") if "price" in body else line.get("price"))
    if price is None:
        return None
    return price - (fmt.number(line.get("shippingCost")) or 0) + (fmt.number(line.get("discountMoneyValue")) or 0)


def po_unit_shares(order: dict, total_units: int) -> tuple[float, float]:
    """Each unit's share of the PO's shipping and of its money discount, by the PO's own split settings."""
    if total_units <= 0:
        return 0.0, 0.0
    ship = fmt.number(order.get("shipCost")) or 0.0
    ship_share = ship / total_units if (fmt.text(order.get("shippingCostMethod")) or "").lower() == "evenly" else 0.0
    discount = 0.0
    if fmt.text(order.get("discountIsPercent")) == "false":
        discount = fmt.number(order.get("discountMoneyValue")) or 0.0
    discount_share = (discount / total_units
                      if (fmt.text(order.get("discountMethod")) or "").lower() == "evenly" else 0.0)
    return ship_share, discount_share


def split_onto_lines(requests: list["PlannedRequest"], order: dict, lines: list[dict], warnings: list[str],
                     order_ref: str) -> None:
    """Give every line of the PO, as it will be after `requests`, its share of the shipping and discount: new
    lines (POST bodies of this PO) get it in their body; existing lines in their PUT, or in a new PUT. `order`
    is the PO's header as it will be after the plan. Lines with goods already checked in are left as they are."""
    posted = [r for r in requests if r.method == "POST" and r.path == "OrderLine.json"
              and str((r.body or {}).get("orderID")) == str(order_ref)]
    puts = {r.path: r for r in requests if r.method == "PUT" and r.path.startswith("OrderLine/")}
    # A PUT of the PO's costs makes Lightspeed re-split the lines itself, from its own (possibly stale) line
    # discounts (PO 1063, 2026-12-16: every price came out 0.00122 short). After one, every line's full set of
    # values is written, even those that look right now.
    header_changes_costs = any(
        r.method == "PUT" and r.path == f"Order/{order_ref}.json"
        and set(r.body or {}) & {"shipCost", "otherCost", "discount", "discountMoneyValue", "discountIsPercent",
                                 "shippingCostMethod", "discountMethod"}
        for r in requests)
    deleted = {r.path for r in requests if r.method == "DELETE" and r.path.startswith("OrderLine/")}
    current = []
    for line in lines:
        path = f"OrderLine/{line.get('orderLineID')}.json"
        if path in deleted:
            continue
        body = (puts.get(path).body if path in puts else {}) or {}
        current.append((line, path, body))
    units = sum(fmt.integer(b.get("quantity") if "quantity" in b else line.get("quantity")) or 0
                for line, _, b in current) + sum(fmt.integer(r.body.get("quantity")) or 0 for r in posted)
    ship_share, discount_share = po_unit_shares(order, units)

    # The web app also fills the vendor-currency copies (PO 948: shippingVendorCost = shippingCost). The store
    # buys in USD at rate 1; another rate is refused rather than guessed.
    rate = fmt.number(order.get("vendorCurrencyRate")) or 1.0
    if abs(rate - 1.0) > 1e-9:
        raise RuleViolation(f"Refused: this PO's vendor currency rate is {rate}, not 1; split it in Lightspeed.")

    def targets(original: float) -> dict:
        out = {"price": price_text(original + ship_share - discount_share), "shippingCost": unit_text(ship_share),
               "shippingVendorCost": unit_text(ship_share)}
        if discount_share:
            out["discountMoneyValue"] = out["discountMoneyVendorValue"] = unit_text(discount_share)
        return out

    for r in posted:
        want = targets(line_original({}, r.body) or 0.0)
        if not ship_share:
            del want["shippingCost"], want["shippingVendorCost"]
        r.body.update(want)
    skipped = 0
    for line, path, body in current:
        original = line_original(line, body)
        if original is None:
            warnings.append(f"PO line {line.get('orderLineID')} has no cost; its share is not set.")
            continue
        want = targets(original)
        if not discount_share and ((fmt.number(line.get("discountMoneyValue")) or 0)
                                   or (fmt.number(line.get("discountMoneyVendorValue")) or 0)):
            want["discountMoneyValue"] = want["discountMoneyVendorValue"] = "0"
        # Only what differs from the line as it is; a price the plan already sets is always replaced by the full one.
        # Read unrounded (fmt.number rounds to 4 decimals; the shares have 5).
        have = {k: raw_number(line.get(k)) for k in want}
        if header_changes_costs:
            want["price"] = want.get("price") or price_text(original + ship_share - discount_share)
            want["discountMoneyValue"] = want.get("discountMoneyValue", "0")
            want["discountMoneyVendorValue"] = want.get("discountMoneyVendorValue", "0")
        else:
            want = {k: v for k, v in want.items() if abs(float(v) - have.get(k, 0.0)) >= 0.00001 or k in body}
        if not want:
            continue
        if fmt.integer(line.get("checkedIn")) or 0:
            skipped += 1
            continue
        if path in puts:
            puts[path].body.update(want)
        else:
            requests.append(PlannedRequest(f"PO line {line.get('orderLineID')}: shipping {unit_text(ship_share)}"
                                           + (f", discount {unit_text(discount_share)}" if discount_share else "")
                                           + f" per unit -> cost {want.get('price', line.get('price'))}",
                                           "PUT", path, want))
    if skipped:
        warnings.append(f"{skipped} line(s) already have goods added to inventory; their cost is left as it is.")


def default_price(amount: str) -> dict:
    """The Prices block for a Default price only. MSRP and Online are never sent."""
    return {"ItemPrice": [{"amount": amount, "useTypeID": "1", "useType": "Default"}]}


def item_label(item: dict) -> str:
    sku = fmt.text(item.get("customSku"))
    return f"item {item.get('itemID')} '{fmt.text(item.get('description'))}'" + (f" (SKU {sku})" if sku else " (no SKU)")


class SkuAllocator:
    """Custom SKUs for one plan: checks the ones given, picks the next free ones for the rest.

    Built from every item (archived ones too), so a SKU still on an old label is never reused.
    Picked SKUs continue after the highest 6-digit SKU in use; gaps below it are not reused.
    """

    def __init__(self, all_items: list[dict], given: list[str | None]):
        self.items_by_id = {str(i.get("itemID")): i for i in all_items}
        holders: dict[str, dict] = {}
        for i in all_items:
            if fmt.text(i.get("customSku")):
                holders.setdefault(fmt.text(i.get("customSku")), i)
        six_digit = sorted(s for s in holders if rules.CUSTOM_SKU_PATTERN.match(s))
        self._setup(holders, six_digit[-1] if six_digit else None, given)

    @classmethod
    def from_highest(cls, highest: str | None, holders: dict[str, dict], given: list[str | None]) -> "SkuAllocator":
        """Without reading every item: the highest 6-digit SKU in use, and the holders of the given SKUs.
        items_by_id is empty, so it can't check descriptions (new standalone items need the full one)."""
        self = cls.__new__(cls)
        self.items_by_id = {}
        self._setup(dict(holders), highest, given)
        return self

    def _setup(self, holders: dict[str, dict], highest: str | None, given: list[str | None]) -> None:
        self.holders = holders
        self.highest = highest
        self.next_free = int(self.highest) + 1 if self.highest else 1
        self.picked = 0
        # The SKUs given in the request are checked and set aside first, so none is picked for another item.
        given = [rules.check_custom_sku_format(sku) for sku in given if sku]
        rules.check_skus_unique_in_request(given)
        for sku in given:
            if sku in self.holders:
                raise RuleViolation(f"Refused: custom SKU {sku} is already used by {item_label(self.holders[sku])}. "
                                    "Every item gets its own SKU.")
        self.reserved = set(given)

    def take(self, given: str | None) -> str:
        """The given SKU (already checked), or the next number nobody holds or is about to get."""
        if given:
            return rules.clean(given)
        while f"{self.next_free:06d}" in self.holders or f"{self.next_free:06d}" in self.reserved:
            self.next_free += 1
        if self.next_free > 999_999:
            raise RuleViolation("Refused: the 6-digit SKU range is used up.")
        sku = f"{self.next_free:06d}"
        self.reserved.add(sku)
        self.picked += 1
        return sku

    def picked_note(self) -> str:
        if not self.picked:
            return ""
        return f" ({self.picked} picked automatically, continuing after the highest in use, {self.highest})"


class BatchReadCache:
    """The read client for one intake_invoices batch: each GET is made once and reused until clear().

    Lightspeed allows about one request a second, and every invoice's plan reads the same things (every
    item with its vendor numbers, the matrices, the SKUs in use). The dry run makes no writes, so its
    reads are shared by the whole batch; the send clears the cache after each invoice, so the next one
    sees what it created. Copies are returned, so a caller changing a record can't change the cache."""

    def __init__(self, client):
        self._client = client
        self._cache: dict[str, object] = {}

    def __getattr__(self, name):  # anything else (account_id, tokens, limiter) is the real client's
        return getattr(self._client, name)

    def _key(self, *parts) -> str:
        return json.dumps(parts, sort_keys=True, default=str)

    def get(self, path: str, params: dict | None = None) -> dict:
        key = self._key("get", path, params)
        if key not in self._cache:
            self._cache[key] = self._client.get(path, params)
        return copy.deepcopy(self._cache[key])

    def get_all(self, path: str, params: dict | None = None, max_records: int | None = None,
                record_key: str | None = None) -> tuple[list[dict], bool]:
        key = self._key("get_all", path, params, max_records, record_key)
        if key not in self._cache:
            extra = {"record_key": record_key} if record_key is not None else {}
            self._cache[key] = self._client.get_all(path, params, max_records, **extra)
        return copy.deepcopy(self._cache[key])

    def clear(self) -> None:
        self._cache.clear()


class InventoryWriter:
    def __init__(self, reader: InventoryReader, writes: WriteClient):
        self.reader = reader
        self.client = reader.client  # the GET-only read client, for lookups
        self.writes = writes
        # Batch dry run only: read every item once (shared by the batch's invoices through its read cache)
        # instead of a few targeted reads per invoice.
        self._full_reads = False

    # ---- shared steps ---------------------------------------------------------------------

    def _run(self, tool: str, dry_run: bool, confirm_code: str | None, build) -> dict:
        if not dry_run:
            self.writes.switch.require_on()  # refuse before reading anything
            if not (confirm_code or "").strip():
                raise WriteRefused(
                    f"Refused: {tool} with dry_run=false needs the confirm_code from a dry run of this exact change, "
                    "after the user has seen and approved that dry run. Nothing was sent."
                )
        plan = build()
        if len(plan.requests) > plan.max_requests:
            raise RuleViolation(f"Refused: {len(plan.requests)} requests in one call; the limit is {plan.max_requests}.")
        for r in plan.requests:
            # A path naming a record the plan creates first is checked with a stand-in ID.
            self.writes.check(tool, r.method, NEW_REF.sub("0", r.path), r.body)
        code = plan.confirm_code()
        if dry_run:
            return self._dry_run_result(plan, code)
        if confirm_code.strip() != code:
            raise WriteRefused(
                f"Refused: confirm_code '{confirm_code}' does not match this change (now '{code}'). The arguments or "
                "the data in Lightspeed changed since the dry run. Nothing was sent. Run the dry run again and show "
                "the user the new payload."
            )
        if plan.background_result is not None:
            return self._execute_in_background(plan, code)
        return self._execute(plan, code)

    def _execute_in_background(self, plan: Plan, code: str) -> dict:
        result_file = plan.background_result
        result_file.parent.mkdir(parents=True, exist_ok=True)
        result_file.write_text(json.dumps({"confirm_code": code, "status": "running", "requests": len(plan.requests),
                                           "started": datetime.now().isoformat(timespec="seconds")}, indent=1),
                               encoding="utf-8")

        def work():
            try:
                outcome = self._execute(plan, code)
                status = "finished" if outcome.get("finished") else "stopped"
            except Exception as e:  # noqa: BLE001 - recorded for the next call to read
                outcome, status = {"error": f"{type(e).__name__}: {e}"}, "error"
            result_file.write_text(json.dumps({"confirm_code": code, "status": status, "requests": len(plan.requests),
                                               "ended": datetime.now().isoformat(timespec="seconds"),
                                               "outcome": outcome}, indent=1, default=str), encoding="utf-8")

        threading.Thread(target=work, name=f"{plan.tool}-{code}", daemon=True).start()
        return {"dry_run": False, "started_in_background": True, "summary": plan.summary,
                "request_count": len(plan.requests), "confirm_code": code, "result_file": str(result_file),
                "progress": f"The write log counts each request sent under confirm code {code}. Every request sets a "
                            "value outright, so if the run is cut off (the app closed), a new dry run lists only "
                            "what is left.",
                "write_log": str(self.writes.write_log.path)}

    def _dry_run_result(self, plan: Plan, code: str) -> dict:
        writes_on = self.writes.switch.is_on()
        how = (f"Show the user the summary, any warnings and every request body above. Only if the user approves this "
               f"exact change in chat, call {plan.tool} again with the same arguments plus dry_run=false and "
               f"confirm_code=\"{code}\". An approval covers this one change only.")
        if not writes_on:
            how += " Writes are currently turned off on this computer, so that call would be refused."
        result = {
            "dry_run": True,
            "nothing_sent": "This was a dry run. Nothing was sent to Lightspeed.",
            "summary": plan.summary,
            "warnings": plan.warnings,
            "after": plan.after,
            "request_count": len(plan.requests),
            "requests": [{"does": r.label, "method": r.method, "path": self.writes.full_path(r.path), "body": r.body}
                         for r in plan.requests[:plan.shown_requests]],
            "requests_not_shown": (len(plan.requests) - plan.shown_requests
                                   if plan.shown_requests is not None and len(plan.requests) > plan.shown_requests
                                   else None),
            "confirm_code": code,
            "writes_enabled": writes_on,
            "how_to_apply": how,
        }
        return fmt.prune(result)

    def _execute(self, plan: Plan, code: str) -> dict:
        try:
            return self._send_plan(plan, code)
        finally:
            # Attribute sets, categories and vendor names are cached for minutes; a write may have changed them.
            self.reader.forget_cached()

    def _send_plan(self, plan: Plan, code: str) -> dict:
        done = []
        created: dict[str, str] = {}  # "{new:...}" name -> the ID Lightspeed gave the new record
        for index, r in enumerate(plan.requests):
            try:
                path, body = fill_in_path(r.path, created), fill_in_new_ids(r.body, created)
                sent = self.writes.send(plan.tool, r.method, path, body, code, before=r.before)
            except LightspeedError as e:
                failed = {"does": r.label, "method": r.method, "path": self.writes.full_path(r.path), "error": str(e)}
                return self._stopped(plan, done, created, failed, plan.requests[index + 1:])
            done.append({"does": r.label, "status": sent["status"], "affected_ids": sent["affected_ids"]})
            if r.creates:
                record_type = r.path.removesuffix(".json").split("/")[0]
                new_id = fmt.text(sent["record"].get(CREATED_ID_FIELDS.get(record_type, "")))
                if not new_id:
                    failed = {"does": r.label, "error": f"Lightspeed's reply had no new {record_type} ID, so nothing "
                                                        "that depends on it was sent."}
                    return self._stopped(plan, done, created, failed, plan.requests[index + 1:])
                created[r.creates] = new_id
        return fmt.prune({"dry_run": False, "finished": True, "summary": plan.summary, "done": done,
                          "created": created, "after": plan.after, "write_log": str(self.writes.write_log.path)})

    def _stopped(self, plan: Plan, done: list, created: dict, failed: dict, not_sent: list[PlannedRequest]) -> dict:
        return fmt.prune({
            "dry_run": False,
            "finished": False,
            "summary": plan.summary,
            "done": done,
            "created": created,
            "failed": failed,
            "not_sent": [p.label for p in not_sent],
            "note": "Stopped at the first failure. Requests under 'done' were made in Lightspeed; nothing after "
                    "the failure was sent. Check Lightspeed before trying anything again.",
            "write_log": str(self.writes.write_log.path),
        })

    # ---- lookups (GET only) -------------------------------------------------------------

    def _get_record(self, path: str, key: str, params: dict | None = None) -> dict | None:
        try:
            record = self.client.get(path, params).get(key)
        except ApiError as e:
            if e.status_code == 404:
                return None
            raise
        return record if isinstance(record, dict) else None

    def _all_matrices(self) -> list[dict]:
        rows, _ = self.client.get_all("ItemMatrix.json", {"archived": "true"})
        return rows

    def _known_colors(self, matrices: list[dict]) -> set[str]:
        """Every color value the store's matrices use, plus common color words."""
        colors = set(rules.COMMON_COLOR_WORDS)
        for m in matrices:
            slots = fmt.attribute_slots(self.reader.attribute_sets().get(str(m.get("itemAttributeSetID"))))
            for index, name in slots.items():
                if name.lower() == "color":
                    colors.update(fmt.matrix_attribute_values(m, index))
        return colors

    def _items_with_skus(self, skus: list[str]) -> dict[str, list[dict]]:
        """{sku: [items that already use it]} across all items, archived ones too."""
        found: dict[str, list[dict]] = {}
        if len(skus) <= 8:
            for sku in skus:  # exact-match lookups
                rows, _ = self.client.get_all("Item.json", {"customSku": sku, "archived": "true"}, max_records=10)
                found[sku] = [r for r in rows if fmt.text(r.get("customSku")) == sku]
        else:  # many SKUs: one pass over every item is fewer requests
            rows, _ = self.client.get_all("Item.json", {"archived": "true"})
            wanted = set(skus)
            for r in rows:
                sku = fmt.text(r.get("customSku"))
                if sku in wanted:
                    found.setdefault(sku, []).append(r)
        return {sku: found.get(sku, []) for sku in skus}

    def _upc_holders(self, upcs: list[str], items: list[dict] | None = None) -> dict[str, list[dict]]:
        """{upc: [items that already have it]}, archived items too (an old box may still be scanned)."""
        found: dict[str, list[dict]] = {}
        if items is None and len(upcs) <= 8:
            for upc in upcs:  # exact-match lookups
                rows, _ = self.client.get_all("Item.json", {"upc": upc, "archived": "true"}, max_records=10)
                found[upc] = [r for r in rows if fmt.text(r.get("upc")) == upc]
            return found
        if items is None:  # many UPCs: one pass over every item is fewer requests
            items, _ = self.client.get_all("Item.json", {"archived": "true"})
        wanted = set(upcs)
        for r in items:
            if fmt.text(r.get("upc")) in wanted:
                found.setdefault(fmt.text(r.get("upc")), []).append(r)
        return {upc: found.get(upc, []) for upc in upcs}

    def _check_upcs_free(self, upcs: list[tuple[str | None, str]], items: list[dict] | None = None) -> None:
        """Refuse a UPC listed twice, or already on another item. upcs: (item ID, or None for a new item; UPC)."""
        seen: set[str] = set()
        for _, upc in upcs:
            if upc in seen:
                raise RuleViolation(f"Refused: UPC {upc} is listed twice. A barcode belongs to one item.")
            seen.add(upc)
        holders = self._upc_holders([upc for _, upc in upcs], items)
        for item_id, upc in upcs:
            others = [h for h in holders[upc] if str(h.get("itemID")) != str(item_id)]
            if others:
                raise RuleViolation(f"Refused: UPC {upc} is already on {item_label(others[0])}"
                                    + (" (archived)" if fmt.flag(others[0].get("archived")) else "")
                                    + ". A barcode belongs to one item, so scanning it finds the right one.")

    def _tax_fields(self, warnings: list[str]) -> dict:
        """Taxable, with the store's tax class, like every existing matrix and item (one tax class: 1 "Item")."""
        tax_classes, _ = self.client.get_all("TaxClass.json")
        if len(tax_classes) == 1:
            return {"tax": "true", "taxClassID": str(tax_classes[0].get("taxClassID"))}
        warnings.append(f"The account has {len(tax_classes)} tax classes, so none is set; Lightspeed's default applies.")
        return {}

    def _active_vendor(self, vendor_id) -> dict:
        vendor = self._get_record(f"Vendor/{int(vendor_id)}.json", "Vendor")
        if not vendor or fmt.flag(vendor.get("archived")):
            raise RuleViolation(f"Refused: vendor {vendor_id} does not exist (or is archived).")
        return vendor

    def _active_category_path(self, category_id) -> str:
        category = self.reader.categories().get(str(int(category_id)))
        if not category or fmt.flag(category.get("archived")):
            raise RuleViolation(f"Refused: category {category_id} does not exist (or is archived).")
        path = fmt.text(category.get("fullPathName")) or ""
        rules.check_not_boys(path)
        return path

    def _standalone_item(self, entry: dict, skus: SkuAllocator, tax: dict, taken_descriptions: dict[str, dict],
                         matrices: list[dict], warnings: list[str]) -> tuple[dict, str]:
        """The POST Item.json body for one new item outside any matrix, and its description."""
        desc = rules.check_plain_description(entry.get("description"), "item description", allow_sizes=True)
        if rules.is_pants(desc):
            raise RuleViolation(f"Refused: '{desc}' is pants. Pants are stocked in their own matrices, sized by waist: "
                                "use create_matrix (garment type pants) and add_matrix_variants.")
        if desc.lower() in taken_descriptions:
            raise RuleViolation(f"Refused: {item_label(taken_descriptions[desc.lower()])} already has the description "
                                f"'{desc}'. Use that item, or describe the new one differently.")
        taken_descriptions[desc.lower()] = {"itemID": "(new)", "description": desc}
        garment = rules.garment_of(desc)
        if garment and garment.matrix_type != "MT4":
            warnings.append(f"'{desc}' looks like a {garment.name}; garments go in a matrix of their type "
                            f"({garment.matrix_type}: {' / '.join(rules.MATRIX_TYPES[garment.matrix_type])}), "
                            "with add_matrix_variants.")
        for m in matrices:
            m_desc = fmt.text(m.get("description")) or ""
            if m_desc and not fmt.flag(m.get("archived")) and desc.lower().startswith(m_desc.lower() + " "):
                warnings.append(f"'{desc}' looks like a variant of matrix {m.get('itemMatrixID')} '{m_desc}'.")
                break

        category_path = self._active_category_path(entry.get("category_id"))
        # During intake the vendor or brand may be created earlier in the same plan ("{new:vendor}").
        vendor_ref = entry.get("vendor_ref") or str(self._active_vendor(entry.get("vendor_id")).get("vendorID"))
        body: dict = {"description": desc, "itemType": "default", "categoryID": str(int(entry["category_id"])),
                      "defaultVendorID": vendor_ref, **tax}
        if entry.get("brand_ref"):
            body["manufacturerID"] = entry["brand_ref"]
        elif entry.get("manufacturer_id"):
            if not self._get_record(f"Manufacturer/{int(entry['manufacturer_id'])}.json", "Manufacturer"):
                raise RuleViolation(f"Refused: manufacturer {entry['manufacturer_id']} does not exist.")
            body["manufacturerID"] = str(int(entry["manufacturer_id"]))
        price_text, cost_text = money(entry.get("price"), "price"), money(entry.get("cost"), "cost")
        if float(price_text) <= float(cost_text):
            warnings.append(f"'{desc}': the price {price_text} is not above the cost {cost_text}.")
        body.update(customSku=skus.take(entry.get("custom_sku")), defaultCost=cost_text,
                    Prices=default_price(price_text))
        if rules.clean(entry.get("upc")):
            body["upc"] = rules.check_upc(entry["upc"])  # checked against other items by the caller
        return body, desc

    @staticmethod
    def _active_descriptions(skus: SkuAllocator) -> dict[str, dict]:
        """Lower-cased description -> active item, to refuse a second item with the same description."""
        return {(fmt.text(i.get("description")) or "").lower(): i for i in skus.items_by_id.values()
                if not fmt.flag(i.get("archived")) and fmt.text(i.get("description"))}

    def _sku_allocator(self, given: list[str | None]) -> SkuAllocator:
        """One pass over every item (archived too): who holds which SKU, and the highest in use."""
        everything, _ = self.client.get_all("Item.json", {"archived": "true"})
        allocator = SkuAllocator(everything, given)
        self._save_sku_hint(allocator.highest)
        return allocator

    def _sku_hint_path(self) -> Path | None:
        log = getattr(getattr(self.writes, "write_log", None), "path", None)
        return Path(log).parent / "sku_highest.txt" if log else None

    def _sku_hint(self) -> str | None:
        path = self._sku_hint_path()
        try:
            value = path.read_text(encoding="utf-8").strip() if path else ""
        except OSError:
            return None
        return value if rules.CUSTOM_SKU_PATTERN.match(value) else None

    def _save_sku_hint(self, highest: str | None) -> None:
        path = self._sku_hint_path()
        if path and highest and rules.CUSTOM_SKU_PATTERN.match(highest):
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(highest, encoding="utf-8")
            except OSError:
                pass  # only a shortcut; the next allocator reads every item instead

    def _sku_allocator_targeted(self, given: list[str | None]) -> SkuAllocator:
        """The same answer as _sku_allocator in a few requests. The SKU last seen as the highest is kept in
        state/sku_highest.txt; every SKU above it is read (customSku can't be sorted on, but '>' compares it as
        text, which orders 6-digit numbers correctly), so SKUs given out since are found. Without the hint,
        every item is read once."""
        hint = self._sku_hint()
        if hint is None:
            return self._sku_allocator(given)
        above, _ = self.client.get_all("Item.json", {"customSku": f">,{hint}", "archived": "true"})
        six_digit = [s for s in (fmt.text(r.get("customSku")) for r in above) if s and rules.CUSTOM_SKU_PATTERN.match(s)]
        highest = max([hint, *six_digit])
        given_skus = [rules.clean(g) for g in given if rules.clean(g)]
        holders = {sku: items[0] for sku, items in self._items_with_skus(given_skus).items() if items} \
            if given_skus else {}
        self._save_sku_hint(highest)
        return SkuAllocator.from_highest(highest, holders, given)

    def _items_by_id(self, item_ids: list[str]) -> dict[str, dict]:
        items: dict[str, dict] = {}
        for batch in batches(sorted(set(item_ids), key=int)):
            rows, _ = self.client.get_all("Item.json", {"itemID": id_filter(batch), "archived": "true",
                                                        "load_relations": relations("ItemShops", "ItemAttributes",
                                                                                    "ItemVendorNums")})
            items.update({str(r.get("itemID")): r for r in rows})
        return items

    def _vendor_name(self, vendor_id) -> str:
        return self.reader.vendor_names([str(vendor_id)]).get(str(vendor_id)) or ""

    def _open_order(self, order_id: int) -> dict:
        order = self._get_record(f"Order/{int(order_id)}.json", "Order")
        if order is None:
            raise WriteRefused(f"Refused: purchase order {order_id} was not found.")
        if fmt.flag(order.get("archived")):
            raise WriteRefused(f"Refused: purchase order {order_id} is archived.")
        if fmt.flag(order.get("complete")):
            raise WriteRefused(f"Refused: purchase order {order_id} is finished (complete). Lines can't be changed.")
        return order

    def _order_lines(self, order_id: int) -> list[dict]:
        rows, _ = self.client.get_all("OrderLine.json", {"orderID": str(int(order_id))})
        return rows

    # ---- matrix checks shared by add_matrix_variants and move_items_into_matrix --------------

    def _attribute_set(self, set_id) -> dict | None:
        """An attribute set, read fresh (not from the reader's cache), so a set made moments ago is seen."""
        return self._get_record(f"ItemAttributeSet/{int(set_id)}.json", "ItemAttributeSet")

    def _category_path(self, category_id) -> str:
        return fmt.text((self.reader.categories().get(str(category_id)) or {}).get("fullPathName")) or ""

    def _target_matrix(self, matrix_id: int) -> tuple[dict, str, rules.Garment | None, dict[int, str]]:
        """The matrix items will go into: (record, description, its garment type if known, its attribute
        names by slot). Must be active and on its garment type's matrix type (a Color-only tuxedo matrix
        is rebuilt as a new Color/Size/Fit matrix instead)."""
        matrix = self.reader._matrix_record(int(matrix_id))
        if matrix is None:
            raise RuleViolation(f"Refused: matrix {matrix_id} was not found (or can't be read).")
        if fmt.flag(matrix.get("archived")):
            raise RuleViolation(f"Refused: matrix {matrix_id} is archived.")
        matrix_desc = fmt.text(matrix.get("description")) or ""
        category_path = self._category_path(matrix.get("categoryID"))
        garment = rules.garment_of(matrix_desc, category_path)
        try:
            slots = rules.check_matrix_attribute_set(self._attribute_set(matrix.get("itemAttributeSetID")), garment)
        except RuleViolation as e:
            raise RuleViolation(f"{e} Matrix {matrix_id} '{matrix_desc}' can't take new items: build a new matrix of "
                                "the right type and move its items there (move_items_into_matrix).") from None
        rules.check_three_piece_spelling(matrix_desc)
        rules.check_not_boys(matrix_desc, category_path)
        return matrix, matrix_desc, garment, slots

    @staticmethod
    def _item_attributes(matrix: dict, values: tuple[str, str, str]) -> dict:
        """ItemAttributes for an item in this matrix: its set, and each slot that has a value."""
        attributes = {"itemAttributeSetID": str(matrix.get("itemAttributeSetID"))}
        for i, value in enumerate(values, 1):
            if value:
                attributes[f"attribute{i}"] = value
        return attributes

    def _sibling_tags(self, children: list[dict], warnings: list[str]) -> list[str]:
        """The tags every active item of a matrix shares (fabric, finish, ...): new variants take them, the way
        the draft keeps tags at the matrix level. Until a first tag write has been checked, they are only
        named in a warning, so an unconfirmed tag format can't make the new items fail."""
        active = [c for c in children if not fmt.flag(c.get("archived"))]
        if not active:
            return []
        shared = self._item_tags(active[0])
        for child in active[1:]:
            theirs = {t.lower() for t in self._item_tags(child)}
            shared = [t for t in shared if t.lower() in theirs]
        if shared and not self._tags_confirmed():
            warnings.append(f"The matrix's items all have the tags {', '.join(shared)}; new items will get them "
                            "automatically once a first tag write (set_item_tags) has been checked. Until then, tag "
                            "them with set_item_tags.")
            return []
        return shared

    @classmethod
    def _variant_body(cls, matrix: dict, matrix_desc: str, values: tuple[str, str, str], sku: str, cost_text: str,
                      price_text: str, upc: str | None = None, tags: list[str] | None = None) -> dict:
        """The POST Item.json body for a new item in a matrix: '<matrix description> <values>' (for set 5:
        color, size, fit), the given SKU, cost, Default price, UPC and tags (if any), and the matrix's
        category, vendor, manufacturer and tax."""
        attributes = cls._item_attributes(matrix, values)
        body = {
            "description": " ".join(p for p in (matrix_desc, *values) if p),
            "itemMatrixID": str(matrix.get("itemMatrixID")),
            "itemType": fmt.text(matrix.get("itemType")) or "default",
            "customSku": sku,
            "defaultCost": cost_text,
            "ItemAttributes": attributes,
            "Prices": default_price(price_text),
        }
        if upc:
            body["upc"] = upc
        if tags:
            body["Tags"] = {"tag": list(tags)}
        for key in ("categoryID", "manufacturerID", "defaultVendorID", "taxClassID"):
            if fmt.ref_id(matrix.get(key)):
                body[key] = str(matrix.get(key))
        if matrix.get("tax") not in (None, ""):
            body["tax"] = str(matrix.get("tax"))
        return body

    # ---- vendor item numbers (Lightspeed's "Vendor ID" on an item; one per vendor) -----------------
    # A vendor prints one code for a whole style and color (Renoir "201-19"), so the same number may be
    # on every size and fit, and on the suit, vest and pants cut from that fabric. Invoices are matched by
    # matrix and attribute values (intake.py), not by the number alone. The cost: Lightspeed's own
    # lookups by Vendor ID (PO import) find several items for such a number.

    def _vendor_number_holders(self, vendor_id, value: str, items: list[dict] | None = None) -> list[dict]:
        """The items (archived too) that already have this vendor number for this vendor."""
        if items is None:
            items, _ = self.client.get_all("Item.json", {
                "ItemVendorNums.value": value, "archived": "true", "load_relations": relations("ItemVendorNums")},
                max_records=20)
        return [item for item in items
                if any(str(v.get("vendorID")) == str(vendor_id) and (fmt.text(v.get("value")) or "").lower() == value.lower()
                       for v in intake.vendor_numbers(item))]

    def _check_vendor_number(self, vendor_id, value: str, item: dict | None, items: list[dict] | None = None,
                             warnings: list[str] | None = None) -> str:
        """Refuse a blank number, or a second number for one vendor on an item. With `warnings`, note the
        other items that share the number."""
        value = rules.clean(value)
        if not value:
            raise RuleViolation("Refused: a vendor number can't be blank.")
        if warnings is not None:
            others = [h for h in self._vendor_number_holders(vendor_id, value, items)
                      if item is None or str(h.get("itemID")) != str(item.get("itemID"))]
            if others:
                warnings.append(f"Vendor number '{value}' is also on {len(others)}{'+' if len(others) >= 20 else ''} "
                                f"other item(s) for this vendor, e.g. {item_label(others[0])}: a code shared by sizes, "
                                "fits or garments. Invoices are matched by matrix and color/size/fit, not by the code "
                                "alone.")
        for v in intake.vendor_numbers(item or {}):
            if str(v.get("vendorID")) == str(vendor_id) and (fmt.text(v.get("value")) or "").lower() != value.lower():
                raise RuleViolation(f"Refused: {item_label(item)} already has vendor number '{fmt.text(v.get('value'))}' "
                                    "for this vendor, and Lightspeed allows one per vendor.")
        return value

    @staticmethod
    def _vendor_numbers_body(item: dict | None, vendor_id, value: str, cost=None) -> dict:
        """ItemVendorNums for a PUT/POST: the item's existing numbers (kept as they are) plus the new one.

        Lightspeed sets a vendor number's cost to 0 when none is given, so the new one carries a cost
        (the invoice's unit cost, or the item's default cost).
        """
        kept = [{k: v.get(k) for k in ("itemVendorNumID", "vendorID", "value", "cost") if v.get(k) not in (None, "")}
                for v in intake.vendor_numbers(item or {})]
        new = {"vendorID": str(vendor_id), "value": value}
        cost = cost if cost is not None else (item or {}).get("defaultCost")
        if fmt.number(cost):
            new["cost"] = f"{round(float(cost), 2):.2f}"
        return {"ItemVendorNum": kept + [new]}

    @staticmethod
    def _manufacturer_sku(item: dict | None, number: str) -> dict:
        """Standing rule (2026-11-05): Manufacturer SKU holds the vendor's style-color code, the same code
        as the vendor number. {"manufacturerSku": number} when the item's differs, else {}."""
        if not number or (fmt.text((item or {}).get("manufacturerSku")) or "") == number:
            return {}
        return {"manufacturerSku": number}

    @staticmethod
    def _clean_values(entry: dict, what: str, slots: dict[int, str]) -> tuple[str, str, str]:
        """The entry's values for the matrix's attributes (by slot), trimmed but otherwise exactly as given
        (vendor naming). Every attribute is required: a vendor line with one unnamed fit uses Fit
        "Standard" (the draft, §2), and shoe widths are always printed."""
        values, missing, unexpected = intake.resolve_values(entry, slots)
        names = " / ".join(slots.values())
        if unexpected:
            raise RuleViolation(f"Refused: {what}: this matrix's attributes are {names}; it has no "
                                f"{', '.join(unexpected)}.")
        missing += [name for i, name in slots.items() if name.lower() == "fit" and not values[i - 1]]
        if missing:
            raise RuleViolation(f"Refused: {what} needs a {' and a '.join(m.lower() for m in missing)} "
                                f"(attributes: {names})"
                                + ("; when the vendor names no fit, use 'Standard'." if any(
                                    m.lower() == "fit" for m in missing) else "."))
        rules.check_not_three_piece(*values)
        rules.check_not_boys(*values)
        return values

    @staticmethod
    def _combo_text(values: tuple[str, str, str]) -> str:
        return " / ".join(v for v in values if v)

    def _check_matrix_values(self, matrix_id: int, matrix: dict, garment: rules.Garment | None,
                             combos: list[tuple[str, str, str]], warnings: list[str],
                             slots: dict[int, str]) -> list[dict]:
        """Refuse new sizes outside the garment type's size format (sizes the matrix already has are
        left alone), repeated combinations, combinations the matrix already has (archived items too) and
        values that differ from the matrix's only in capitals. Warn about new values. Returns the
        matrix's items (archived included)."""
        size_slot = next((i for i, n in slots.items() if n.lower() == "size"), None)
        if size_slot:
            offered = set(fmt.matrix_attribute_values(matrix, size_slot))
            rules.check_sizes(garment, [c[size_slot - 1] for c in combos if c[size_slot - 1] not in offered])
        seen = set()
        for combo in combos:
            key = tuple(v.lower() for v in combo)
            if key in seen:
                raise RuleViolation(f"Refused: {self._combo_text(combo)} is listed twice.")
            seen.add(key)

        children, _ = self.client.get_all("Item.json", {
            "itemMatrixID": str(int(matrix_id)), "archived": "true",
            "load_relations": relations("ItemAttributes", "Tags", "TagRelations")})
        existing = {}
        for c in children:
            attrs = c.get("ItemAttributes") or {}
            existing[tuple((fmt.text(attrs.get(f"attribute{i}")) or "").lower() for i in (1, 2, 3))] = c
        for combo in combos:
            child = existing.get(tuple(v.lower() for v in combo))
            if child:
                state = "an archived item" if fmt.flag(child.get("archived")) else "an item"
                raise RuleViolation(f"Refused: matrix {matrix_id} already has {state} for {self._combo_text(combo)}: "
                                    f"{item_label(child)}.")

        for index, kind in slots.items():
            kind = kind.lower()
            values = [c[index - 1] for c in combos if c[index - 1]]
            offered = fmt.matrix_attribute_values(matrix, index)
            by_lower = {o.lower(): o for o in offered}
            new = []
            for value in dict.fromkeys(values):
                if value in offered:
                    continue
                if value.lower() in by_lower:
                    raise RuleViolation(f"Refused: {kind} '{value}' differs only in capitals from the matrix's "
                                        f"existing '{by_lower[value.lower()]}'. Use the existing spelling.")
                new.append(value)
            if new:
                warnings.append(f"New {kind} value(s) for this matrix: {', '.join(new)}. Existing: "
                                f"{', '.join(offered) or 'none'}. Check the vendor's spelling.")
        return children

    # ---- 1. create a matrix --------------------------------------------------------------

    def _matrix_type_set(self, garment: rules.Garment) -> int:
        """The attribute set of a garment type's matrix type (its attribute names, in order)."""
        wanted = [n.lower() for n in rules.MATRIX_TYPES[garment.matrix_type]]
        for s in sorted(self._all_attribute_sets(), key=lambda s: int(s.get("itemAttributeSetID") or 0)):
            if not fmt.flag(s.get("archived")) and [
                    (fmt.text(s.get(f"attributeName{i}")) or "").lower() for i in (1, 2, 3)] == wanted + [""] * (
                    3 - len(wanted)):
                return int(s.get("itemAttributeSetID"))
        raise RuleViolation(
            f"Refused: {garment.name} matrices use matrix type {garment.matrix_type} "
            f"({' / '.join(rules.MATRIX_TYPES[garment.matrix_type])}), and no attribute set has those attributes "
            "yet. Create it first (create_attribute_set).")

    def create_matrix(
        self,
        description: str,
        garment_type: str,
        category_id: int,
        vendor_id: int,
        manufacturer_id: int | None = None,
        default_cost: float | None = None,
        price: float | None = None,
        dry_run: bool = True,
        confirm_code: str | None = None,
        attribute_set_id: int | None = None,
    ) -> dict:
        def build() -> Plan:
            desc = rules.check_plain_description(description, "matrix description")
            category = self.reader.categories().get(str(int(category_id)))
            if not category or fmt.flag(category.get("archived")):
                raise RuleViolation(f"Refused: category {category_id} does not exist (or is archived).")
            category_path = fmt.text(category.get("fullPathName")) or ""
            rules.check_not_boys(category_path)
            garment = rules.check_garment_type(garment_type, desc, category_path)
            set_id = attribute_set_id if attribute_set_id is not None else self._matrix_type_set(garment)
            attribute_set = self._attribute_set(set_id)
            slots = rules.check_matrix_attribute_set(attribute_set, garment)
            set_label = f"attribute set {int(set_id)} '{fmt.text(attribute_set.get('name'))}'"
            warnings: list[str] = []
            if not rules.garment_for_category(category_path):
                warnings.append(f"Category '{category_path}' doesn't say which garment type it holds; the draft puts "
                                f"each matrix in its garment type's category (§3).")

            vendor = self._get_record(f"Vendor/{int(vendor_id)}.json", "Vendor")
            if not vendor or fmt.flag(vendor.get("archived")):
                raise RuleViolation(f"Refused: vendor {vendor_id} does not exist (or is archived).")
            vendor_name = fmt.text(vendor.get("name")) or ""
            manufacturer_name = ""
            if manufacturer_id:
                manufacturer = self._get_record(f"Manufacturer/{int(manufacturer_id)}.json", "Manufacturer")
                if not manufacturer:
                    raise RuleViolation(f"Refused: manufacturer {manufacturer_id} does not exist.")
                manufacturer_name = fmt.text(manufacturer.get("name")) or ""

            matrices = self._all_matrices()
            rules.check_not_split_by_color(desc, self._known_colors(matrices), (vendor_name, manufacturer_name))
            for m in matrices:
                if (fmt.text(m.get("description")) or "").lower() == desc.lower():
                    if not fmt.flag(m.get("archived")):
                        raise RuleViolation(f"Refused: matrix {m.get('itemMatrixID')} is already called '{desc}'. "
                                            "Add variants to it instead (add_matrix_variants).")
                    warnings.append(f"Archived matrix {m.get('itemMatrixID')} has the same description.")

            body: dict = {
                "description": desc,
                "itemAttributeSetID": str(int(set_id)),
                "itemType": "default",
                "categoryID": str(int(category_id)),
                "defaultVendorID": str(int(vendor_id)),
            }
            if manufacturer_id:
                body["manufacturerID"] = str(int(manufacturer_id))
            # Taxable, with the store's tax class, like every existing matrix.
            tax_classes, _ = self.client.get_all("TaxClass.json")
            if len(tax_classes) == 1:
                body["tax"] = "true"
                body["taxClassID"] = str(tax_classes[0].get("taxClassID"))
            else:
                warnings.append(f"The account has {len(tax_classes)} tax classes, so none is set; Lightspeed's default applies.")
            cost_text = money(default_cost, "default cost") if default_cost is not None else None
            price_text = money(price, "price") if price is not None else None
            if cost_text:
                body["defaultCost"] = cost_text
            if price_text:
                body["Prices"] = default_price(price_text)
                if cost_text and float(price_text) <= float(cost_text):
                    warnings.append(f"The price {price_text} is not above the cost {cost_text}.")
            else:
                warnings.append("No price is set on the matrix. New variants always get the price you give "
                                "add_matrix_variants, never the matrix's.")

            summary = (
                f"Create a new, empty item matrix '{desc}' ({garment.name}, matrix type {garment.matrix_type}) using "
                f"{set_label} ({' / '.join(slots.values())}), in category '{category_path}', vendor '{vendor_name}'"
                + (f", manufacturer '{manufacturer_name}'" if manufacturer_name else "")
                + (f", default cost {cost_text}" if cost_text else "")
                + (f", Default price {price_text}" if price_text else ", no price")
                + ". No items are created: add them with add_matrix_variants. Each variant's values are added to the "
                  "matrix automatically when the variant is created."
            )
            return Plan("create_matrix", summary,
                        [PlannedRequest(f"create matrix '{desc}'", "POST", "ItemMatrix.json", body)], warnings)

        return self._run("create_matrix", dry_run, confirm_code, build)

    # ---- 2. add variants to a matrix -------------------------------------------------------

    def add_matrix_variants(
        self,
        matrix_id: int,
        variants: list[dict],
        price: float,
        cost: float,
        dry_run: bool = True,
        confirm_code: str | None = None,
    ) -> dict:
        return self._run("add_matrix_variants", dry_run, confirm_code,
                         lambda: self._variants_plan(matrix_id, variants, price, cost))

    def _variants_plan(self, matrix_id: int, variants: list[dict], price: float, cost: float,
                       skus_checked: bool = False) -> Plan:
        """add_matrix_variants' plan. skus_checked: the caller has already checked that every SKU is unused
        (add_variants_from_file reads every SKU above the highest it knows once, instead of per call)."""
        if True:
            if not variants:
                raise RuleViolation("Refused: give at least one variant.")
            if len(variants) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(variants)} variants; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            matrix, matrix_desc, garment, slots = self._target_matrix(matrix_id)
            price_text, cost_text = money(price, "price"), money(cost, "cost")
            warnings: list[str] = []

            cleaned = []
            for n, v in enumerate(variants, 1):
                values = self._clean_values(v, f"variant {n}", slots)
                cleaned.append((*values, rules.check_custom_sku_format(v.get("custom_sku"))))
            rules.check_skus_unique_in_request([sku for *_, sku in cleaned])
            upcs = [rules.check_upc(v["upc"]) if rules.clean(v.get("upc")) else None for v in variants]
            children = self._check_matrix_values(matrix_id, matrix, garment, [c[:3] for c in cleaned], warnings, slots)

            taken = {} if skus_checked else {
                sku: items for sku, items in self._items_with_skus([s for *_, s in cleaned]).items() if items}
            if taken:
                raise RuleViolation("Refused: custom SKU already in use: " + "; ".join(
                    f"{sku} by {item_label(items[0])}" for sku, items in taken.items()) + ". Every item gets its own SKU.")
            if any(upcs):
                self._check_upcs_free([(None, upc) for upc in upcs if upc])

            if float(price_text) <= float(cost_text):
                warnings.append(f"The price {price_text} is not above the cost {cost_text}.")
            sibling_prices = [p for p in (fmt.prices(c).get("Default") for c in children if not fmt.flag(c.get("archived")))
                              if p is not None]
            common = max(set(sibling_prices), key=sibling_prices.count) if sibling_prices else None
            if common is not None and abs(common - float(price_text)) > 0.001:
                warnings.append(f"Most items in this matrix sell at {common:.2f}; these would sell at {price_text}.")

            tags = self._sibling_tags(children, warnings)
            requests = []
            for (*values, sku), upc in zip(cleaned, upcs):
                body = self._variant_body(matrix, matrix_desc, tuple(values), sku, cost_text, price_text, upc, tags)
                requests.append(PlannedRequest(f"create '{body['description']}' (SKU {sku}"
                                               + (f", UPC {upc})" if upc else ")"), "POST", "Item.json", body))

            summary = (f"Create {len(requests)} new item(s) in matrix {matrix_id} '{matrix_desc}'"
                       + (f" ({garment.name}, sizes {rules.SIZE_FORMATS[garment.size][1]})" if garment and garment.size else "")
                       + f", each with its own custom SKU, cost {cost_text} and Default price {price_text}. "
                         "Category, vendor, manufacturer and tax come from the matrix"
                       + (f"; tags {', '.join(tags)} from its other items" if tags else "")
                       + ". Stock starts at 0. The matrix itself, its price and its other items are not changed.")
            return Plan("add_matrix_variants", summary, requests, warnings)

    # ---- 3. update an item's SKU, cost or description ---------------------------------------

    def update_item_fields(
        self,
        item_id: int,
        custom_sku: str | None = None,
        cost: float | None = None,
        description: str | None = None,
        dry_run: bool = True,
        confirm_code: str | None = None,
    ) -> dict:
        def build() -> Plan:
            if custom_sku is None and cost is None and description is None:
                raise RuleViolation("Refused: give at least one of custom_sku, cost or description.")
            item = self._get_record(f"Item/{int(item_id)}.json", "Item", {"load_relations": relations("ItemAttributes")})
            if item is None:
                raise RuleViolation(f"Refused: item {item_id} was not found.")
            body: dict = {}
            changes: list[str] = []
            warnings: list[str] = []
            if fmt.flag(item.get("archived")):
                warnings.append("This item is archived.")

            if custom_sku is not None:
                sku = rules.check_custom_sku_format(custom_sku)
                current = fmt.text(item.get("customSku"))
                if sku != current:
                    others = [i for i in self._items_with_skus([sku])[sku] if str(i.get("itemID")) != str(item.get("itemID"))]
                    if others:
                        raise RuleViolation(f"Refused: custom SKU {sku} is already used by {item_label(others[0])}. "
                                            "Every item gets its own SKU.")
                    body["customSku"] = sku
                    changes.append(f"custom SKU {current or '(none)'} -> {sku}")
                    if current:
                        warnings.append(f"This replaces the existing SKU {current}; labels printed with it will no longer scan.")

            if cost is not None:
                cost_text = money(cost, "cost")
                current = fmt.number(item.get("defaultCost"))
                if current is None or abs(current - float(cost_text)) > 0.001:
                    body["defaultCost"] = cost_text
                    changes.append(f"default cost {current if current is not None else '(none)'} -> {cost_text}")

            if description is not None:
                current = fmt.text(item.get("description"))
                # An existing boys' item may be renamed (Devon 2026-12-18); a non-boys' item can't become one.
                already_boys = bool(current and rules.BOYS_PATTERN.search(current))
                desc = rules.check_plain_description(description, "item description", allow_sizes=True,
                                                     allow_boys=already_boys)
                if desc != current:
                    body["description"] = desc
                    changes.append(f"description '{current}' -> '{desc}'")
                    if fmt.ref_id(item.get("itemMatrixID")):
                        warnings.append("This item is in a matrix, where descriptions are normally '<matrix description> "
                                        "<color> <size> <fit>'. Lightspeed may rebuild it if the matrix is edited.")

            if not body:
                raise RuleViolation(f"Refused: nothing to change; {item_label(item)} already has these values.")
            summary = (f"Change {item_label(item)}: " + "; ".join(changes) + ". Nothing else on the item changes: "
                       "prices, stock, vendor, category and matrix stay as they are.")
            if "defaultCost" in body:
                summary += (" The default cost is what new purchase-order lines start from; average cost and existing "
                            "PO lines are not changed.")
            return Plan("update_item_fields", summary,
                        [PlannedRequest(f"update item {item.get('itemID')}", "PUT", f"Item/{int(item_id)}.json", body)],
                        warnings)

        return self._run("update_item_fields", dry_run, confirm_code, build)

    # ---- 4a. add lines to a purchase order ------------------------------------------------

    def add_po_lines(self, order_id: int, lines: list[dict], dry_run: bool = True,
                     confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            if not lines:
                raise RuleViolation("Refused: give at least one line.")
            if len(lines) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(lines)} lines; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            order = self._open_order(order_id)
            existing = {str(line.get("itemID")): line for line in self._order_lines(order_id)}
            wanted = [str(int(line.get("item_id"))) for line in lines]
            if len(set(wanted)) != len(wanted):
                raise RuleViolation("Refused: the same item is listed twice. Use one line per item.")
            items = self._items_by_id(wanted)
            vendor_id = str(order.get("vendorID"))
            warnings: list[str] = []
            if fmt.date(order.get("receivedDate")):
                warnings.append("This PO is already being checked in.")

            requests, units, total = [], 0, 0.0
            for line, item_id in zip(lines, wanted):
                item = items.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                rules.check_three_piece_spelling(fmt.text(item.get("description")) or "")
                if rules.is_boys(fmt.text(item.get("description"))):  # existing items: received, never created
                    warnings.append(rules.sell_through_note(item_label(item)))
                if item_id in existing:
                    raise RuleViolation(f"Refused: {item_label(item)} is already on PO {order_id} (line "
                                        f"{existing[item_id].get('orderLineID')}). Use one line per item.")
                qty = quantity(line.get("quantity"))
                if line.get("unit_cost") is not None:
                    unit_cost = money(line.get("unit_cost"), "unit cost")
                elif (fmt.number(item.get("defaultCost")) or 0) > 0:
                    unit_cost = money(item.get("defaultCost"), "the item's default cost")
                else:
                    raise RuleViolation(f"Refused: {item_label(item)} has no default cost; give unit_cost for it.")
                if str(item.get("defaultVendorID")) != vendor_id:
                    warnings.append(f"{item_label(item)} has a different default vendor from this PO.")
                if not fmt.ref_id(item.get("itemMatrixID")):
                    warnings.append(f"{item_label(item)} is not in a matrix (a catch-all item?).")
                if not fmt.text(item.get("customSku")):
                    warnings.append(f"{item_label(item)} has no custom SKU.")
                qoh = fmt.total_qoh(item)
                if qoh is not None and qoh < 0:
                    warnings.append(f"{item_label(item)} has negative stock ({qoh}).")
                units += qty
                total += qty * float(unit_cost)
                body = {"orderID": str(int(order_id)), "itemID": item_id, "quantity": str(qty), "price": unit_cost,
                        "originalPrice": unit_cost, "numReceived": "0"}
                requests.append(PlannedRequest(f"add {qty} x {item_label(item)} at {unit_cost}", "POST", "OrderLine.json", body))

            vendor = self._vendor_name(vendor_id)
            added = len(requests)
            split_onto_lines(requests, order, self._order_lines(order_id), warnings, str(int(order_id)))
            summary = (f"Add {added} line(s), {units} unit(s), {total:.2f} at cost, to purchase order {order_id} "
                       f"(vendor '{vendor}', ref {fmt.text(order.get('refNum')) or '-'}). Nothing is received and stock "
                       "does not change. Item costs and prices are not changed. Each line's cost on the PO includes its "
                       "share of the shipping and discount.")
            return Plan("add_po_lines", summary, requests, warnings)

        return self._run("add_po_lines", dry_run, confirm_code, build)

    # ---- 4b. receive quantities on purchase-order lines ---------------------------------------

    def receive_po_lines(self, order_id: int, lines: list[dict], dry_run: bool = True,
                         confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            if not lines:
                raise RuleViolation("Refused: give at least one line.")
            order = self._open_order(order_id)
            order_lines = self._order_lines(order_id)
            by_id = {str(line.get("orderLineID")): line for line in order_lines}
            by_item: dict[str, list[dict]] = {}
            for line in order_lines:
                by_item.setdefault(str(line.get("itemID")), []).append(line)

            resolved = []
            for n, wanted in enumerate(lines, 1):
                if wanted.get("order_line_id") is not None:
                    line = by_id.get(str(int(wanted["order_line_id"])))
                    if line is None:
                        raise RuleViolation(f"Refused: line {wanted['order_line_id']} is not on purchase order {order_id}.")
                elif wanted.get("item_id") is not None:
                    matches = by_item.get(str(int(wanted["item_id"])), [])
                    if len(matches) != 1:
                        raise RuleViolation(f"Refused: item {wanted['item_id']} is on {len(matches)} lines of PO "
                                            f"{order_id}; give order_line_id instead.")
                    line = matches[0]
                else:
                    raise RuleViolation(f"Refused: entry {n} needs order_line_id or item_id.")
                resolved.append((line, quantity(wanted.get("quantity"), "quantity received")))
            line_ids = [str(line.get("orderLineID")) for line, _ in resolved]
            if len(set(line_ids)) != len(line_ids):
                raise RuleViolation("Refused: the same PO line is listed twice.")

            items = self._items_by_id([str(line.get("itemID")) for line, _ in resolved])
            warnings: list[str] = []
            requests = []
            for line, qty in resolved:
                ordered = fmt.integer(line.get("quantity")) or 0
                checked_in = fmt.integer(line.get("checkedIn")) or 0
                received = fmt.integer(line.get("numReceived")) or 0
                new_received = received + qty
                item = items.get(str(line.get("itemID"))) or {"itemID": line.get("itemID")}
                if checked_in + new_received > ordered:
                    raise RuleViolation(
                        f"Refused: line {line.get('orderLineID')} ({item_label(item)}) has {ordered} ordered, "
                        f"{checked_in} checked in and {received} received; {qty} more would be "
                        f"{checked_in + new_received}, more than ordered.")
                if not fmt.ref_id(item.get("itemMatrixID")):
                    warnings.append(f"{item_label(item)} is not in a matrix (a catch-all item?).")
                qoh = fmt.total_qoh(item)
                if qoh is not None and qoh < 0:
                    warnings.append(f"{item_label(item)} has negative stock ({qoh}).")
                requests.append(PlannedRequest(
                    f"line {line.get('orderLineID')}: received {received} -> {new_received} of {ordered} "
                    f"({item_label(item)})",
                    "PUT", f"OrderLine/{line.get('orderLineID')}.json", {"numReceived": str(new_received)}))

            summary = (f"Mark {sum(q for _, q in resolved)} unit(s) as received on {len(requests)} line(s) of purchase "
                       f"order {order_id}. numReceived is a running total, so each line gets its new total. Only "
                       "numReceived changes: quantities ordered, costs and prices stay as they are.")
            after = (f"Stock on hand does NOT change yet. Lightspeed counts these as 'received, not checked in'. To add "
                     f"them to inventory, open purchase order {order_id} in Lightspeed and finish the check-in there "
                     "('Add Received To Inventory'). Lightspeed's API has no call for that step.")
            return Plan("receive_po_lines", summary, requests, warnings, after)

        return self._run("receive_po_lines", dry_run, confirm_code, build)

    # ---- 5. move existing items into a matrix --------------------------------------------------

    def _moves_confirmed(self) -> bool:
        """Has a move ever come back done? Until one has, moves go one item per call (see below)."""
        return any(e.get("tool") == "move_items_into_matrix" and e.get("event") == "done"
                   for e in self.writes.write_log.entries())

    def move_items_into_matrix(
        self,
        matrix_id: int,
        items: list[dict],
        only_matrix_and_attributes: bool = False,
        dry_run: bool = True,
        confirm_code: str | None = None,
    ) -> dict:
        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            # The docs list itemMatrixID and ItemAttributes as item fields but never describe moving an
            # existing item into a matrix. So the first move is the real test: one item, checked afterwards.
            limit = MAX_REQUESTS_PER_CALL if self._moves_confirmed() else 1
            if len(items) > limit:
                if limit == 1:
                    raise RuleViolation(
                        "Refused: no item has been moved into a matrix through the API yet, and Lightspeed's docs "
                        "don't describe it. Move one item first, check it (get_item, compare_snapshots), then move "
                        "the rest.")
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {limit} per call.")
            matrix, matrix_desc, garment, slots = self._target_matrix(matrix_id)
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found = self._items_by_id(ids)
            warnings: list[str] = []

            moves = []
            for entry, item_id in zip(items, ids):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                current_matrix = fmt.ref_id(item.get("itemMatrixID"))
                if current_matrix == int(matrix_id):
                    raise RuleViolation(f"Refused: {item_label(item)} is already in matrix {matrix_id}.")
                rules.check_three_piece_spelling(fmt.text(item.get("description")) or "")
                rules.check_not_boys(fmt.text(item.get("description")) or "")
                moves.append((item, self._clean_values(entry, item_label(item), slots), current_matrix))
            self._check_matrix_values(matrix_id, matrix, garment, [values for _, values, _ in moves], warnings, slots)

            matrix_price = fmt.prices(matrix).get("Default")
            requests = []
            for item, values, current_matrix in moves:
                body: dict = {"itemMatrixID": str(int(matrix_id)), "ItemAttributes": self._item_attributes(matrix, values)}
                changes = [f"matrix {current_matrix or 'none'} -> {matrix_id}", self._combo_text(values)]
                if not only_matrix_and_attributes:
                    # Like the matrix's other items: its description pattern, category, manufacturer and vendor.
                    old_desc = fmt.text(item.get("description")) or ""
                    new_desc = " ".join(p for p in (matrix_desc, *values) if p)
                    if new_desc != old_desc:
                        body["description"] = new_desc
                        changes.append(f"description '{old_desc}' -> '{new_desc}'")
                    for key, label in (("categoryID", "category"), ("manufacturerID", "manufacturer"),
                                       ("defaultVendorID", "vendor")):
                        target = fmt.ref_id(matrix.get(key))
                        if target and fmt.ref_id(item.get(key)) != target:
                            body[key] = str(target)
                            changes.append(f"{label} {fmt.ref_id(item.get(key)) or 'none'} -> {target}")
                if current_matrix:
                    warnings.append(f"{item_label(item)} moves out of matrix {current_matrix}; that matrix keeps its "
                                    "other items.")
                if not fmt.text(item.get("customSku")):
                    warnings.append(f"{item_label(item)} has no custom SKU (assign_custom_skus).")
                item_price = fmt.prices(item).get("Default")
                if matrix_price is not None and item_price is not None and abs(item_price - matrix_price) > 0.001:
                    warnings.append(
                        f"{item_label(item)} sells at {item_price:.2f}, but the matrix's own Default price is "
                        f"{matrix_price:.2f}. No price is sent and the docs don't say joining a matrix changes it, "
                        "but that is unconfirmed: check the item's price afterwards.")
                requests.append(PlannedRequest(f"{item_label(item)}: " + "; ".join(changes), "PUT",
                                               f"Item/{item.get('itemID')}.json", body))

            summary = (f"Move {len(requests)} existing item(s) into matrix {matrix_id} '{matrix_desc}' (attribute set "
                       "5 Color/Size/Fit)"
                       + (", changing only the matrix and Color/Size/Fit" if only_matrix_and_attributes else
                          ", with the matrix's description pattern, category, manufacturer and vendor")
                       + ". SKUs, prices, cost and stock are not sent and stay as they are.")
            after = ("Lightspeed's docs list itemMatrixID and ItemAttributes as item fields but do not describe moving "
                     "an existing item into a matrix. After this, check the item (get_item) and compare snapshots "
                     "before moving more.")
            return Plan("move_items_into_matrix", summary, requests, warnings, after)

        return self._run("move_items_into_matrix", dry_run, confirm_code, build)

    # ---- 5b. rebuild matrix items' names ----------------------------------------------------------

    def rename_matrix_items(self, matrix_id: int, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Give a matrix's active items the name the store's pattern gives them: '<matrix description>
        <color> <size> <fit>'. A matrix description changed through the API does not rename its items
        (seen 2026-11-06, matrix 7), so this does, up to MAX_REQUESTS_PER_CALL items per approval, the
        lowest item IDs first; call again for the rest. Only the description is sent."""

        def build() -> Plan:
            matrix = self.reader._matrix_record(int(matrix_id))
            if matrix is None:
                raise RuleViolation(f"Refused: matrix {matrix_id} was not found (or can't be read).")
            if fmt.flag(matrix.get("archived")):
                raise RuleViolation(f"Refused: matrix {matrix_id} is archived.")
            matrix_desc = fmt.text(matrix.get("description")) or ""
            if not matrix_desc:
                raise RuleViolation(f"Refused: matrix {matrix_id} has no description to build names from.")
            children, _ = self.client.get_all("Item.json", {
                "itemMatrixID": str(int(matrix_id)), "load_relations": relations("ItemAttributes")})
            pending = []
            for child in sorted(children, key=lambda c: int(c.get("itemID") or 0)):
                if fmt.flag(child.get("archived")):
                    continue
                old = fmt.text(child.get("description")) or ""
                new = " ".join(p for p in (matrix_desc, *intake.attribute_values(child)) if p)
                if new != old:
                    pending.append((child, old, new))
            if not pending:
                raise RuleViolation(f"Refused: nothing to rename; every active item of matrix {matrix_id} "
                                    f"'{matrix_desc}' is already named '<matrix description> <color> <size> <fit>'.")
            batch = pending[:MAX_REQUESTS_PER_CALL]
            requests = [PlannedRequest(f"{item_label(child)}: description '{old}' -> '{new}'", "PUT",
                                       f"Item/{child.get('itemID')}.json", {"description": new})
                        for child, old, new in batch]
            warnings = []
            left = len(pending) - len(batch)
            if left:
                warnings.append(f"{left} more item(s) in this matrix still need renaming: call again after this one.")
            summary = (f"Rename {len(batch)} of the {len(pending)} active item(s) in matrix {matrix_id} '{matrix_desc}' "
                       "whose name doesn't follow '<matrix description> <color> <size> <fit>'. Only the description "
                       "is sent: attribute values, prices, cost, SKUs and stock stay as they are.")
            return Plan("rename_matrix_items", summary, requests, warnings)

        return self._run("rename_matrix_items", dry_run, confirm_code, build)

    def sync_matrix_brand(self, matrix_id: int, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Give a matrix's active items the matrix's brand (manufacturerID). update_matrix changes only the
        matrix: through the API its items keep their old brand (seen 2026-12-18, matrices 65/69), and
        reassign_items refuses matrix items. Up to MAX_REQUESTS_PER_CALL items per approval, lowest item
        IDs first; call again for the rest. Only manufacturerID is sent."""

        def build() -> Plan:
            matrix = self.reader._matrix_record(int(matrix_id))
            if matrix is None:
                raise RuleViolation(f"Refused: matrix {matrix_id} was not found (or can't be read).")
            if fmt.flag(matrix.get("archived")):
                raise RuleViolation(f"Refused: matrix {matrix_id} is archived.")
            matrix_desc = fmt.text(matrix.get("description")) or ""
            brand_id = fmt.ref_id(matrix.get("manufacturerID"))
            if not brand_id or str(brand_id) == "0":
                raise RuleViolation(f"Refused: matrix {matrix_id} '{matrix_desc}' has no brand to copy to its items.")
            brand_name = self._manufacturer_name(brand_id)
            children, _ = self.client.get_all("Item.json", {"itemMatrixID": str(int(matrix_id))})
            pending = [c for c in sorted(children, key=lambda c: int(c.get("itemID") or 0))
                       if not fmt.flag(c.get("archived")) and str(fmt.ref_id(c.get("manufacturerID")) or "0") != str(brand_id)]
            if not pending:
                raise RuleViolation(f"Refused: nothing to change; every active item of matrix {matrix_id} "
                                    f"'{matrix_desc}' already has brand {brand_id} '{brand_name}'.")
            batch = pending[:MAX_REQUESTS_PER_CALL]
            requests = [PlannedRequest(f"{item_label(c)}: brand {fmt.ref_id(c.get('manufacturerID')) or 0} -> "
                                       f"{brand_id} '{brand_name}'", "PUT", f"Item/{c.get('itemID')}.json",
                                       {"manufacturerID": str(brand_id)})
                        for c in batch]
            warnings = []
            left = len(pending) - len(batch)
            if left:
                warnings.append(f"{left} more item(s) in this matrix still need the brand: call again after this one.")
            summary = (f"Set brand {brand_id} '{brand_name}' (the matrix's) on {len(batch)} of the {len(pending)} active "
                       f"item(s) in matrix {matrix_id} '{matrix_desc}' that have another brand. Only the brand is sent: "
                       "names, attributes, prices, cost, SKUs and stock stay as they are.")
            return Plan("sync_matrix_brand", summary, requests, warnings)

        return self._run("sync_matrix_brand", dry_run, confirm_code, build)

    def _fit_renames_confirmed(self) -> bool:
        """Has a rename_fit call ever come back done? Until one has, it changes one item per call."""
        return any(e.get("tool") == "rename_fit" and e.get("event") == "done"
                   for e in self.writes.write_log.entries())

    def rename_fit(self, matrix_id: int, old_fit: str, new_fit: str, item_ids: list[int] | None = None,
                   dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Change the Fit value of a matrix's active items from old_fit to new_fit (e.g. 'New Slim' -> 'Slim'),
        the API version of renaming an attribute value in Lightspeed's matrix screen. Each item gets
        ItemAttributes with the new fit (color and size unchanged) and its rebuilt name. Refuses a fit that
        would give two active items the same color/size/fit; an archived item with that combination is only
        a warning. Up to MAX_REQUESTS_PER_CALL items per call, lowest IDs first."""

        def build() -> Plan:
            old = rules.clean(old_fit or "")
            new = rules.clean(new_fit or "")
            if not old or not new:
                raise RuleViolation("Refused: give both the current fit and the new fit.")
            if old == new:
                raise RuleViolation("Refused: the new fit is the same as the current one.")
            rules.check_not_three_piece(new)
            rules.check_not_boys(new)
            matrix = self.reader._matrix_record(int(matrix_id))
            if matrix is None:
                raise RuleViolation(f"Refused: matrix {matrix_id} was not found (or can't be read).")
            if fmt.flag(matrix.get("archived")):
                raise RuleViolation(f"Refused: matrix {matrix_id} is archived.")
            matrix_desc = fmt.text(matrix.get("description")) or ""
            set_id = fmt.ref_id(matrix.get("itemAttributeSetID"))
            attr_set = next((s for s in self._all_attribute_sets()
                             if fmt.ref_id(s.get("itemAttributeSetID")) == set_id), None)
            slots = fmt.attribute_slots(attr_set)
            fit_slot = next((i for i, n in slots.items() if n.lower() == "fit"), None)
            if fit_slot is None:
                raise RuleViolation(f"Refused: matrix {matrix_id} '{matrix_desc}' has no Fit attribute.")
            offered = fmt.matrix_attribute_values(matrix, fit_slot)
            for value in offered:
                if value != new and value.lower() == new.lower():
                    raise RuleViolation(f"Refused: fit '{new}' differs only in capitals from the matrix's "
                                        f"existing '{value}'. Use the existing spelling.")

            children, _ = self.client.get_all("Item.json", {
                "itemMatrixID": str(int(matrix_id)), "archived": "true",
                "load_relations": relations("ItemAttributes")})

            def values(item: dict) -> list[str]:
                attrs = item.get("ItemAttributes") or {}
                return [fmt.text(attrs.get(f"attribute{i}")) or "" for i in (1, 2, 3)]

            def key(vals: list[str]) -> tuple[str, ...]:
                return tuple(v.lower() for v in vals)

            active = [c for c in children if not fmt.flag(c.get("archived"))]
            wanted = None if item_ids is None else {str(int(i)) for i in item_ids}
            if wanted is not None:
                if not wanted:
                    raise RuleViolation("Refused: item_ids is empty; leave it out to change every item with the fit.")
                if len(wanted) != len(item_ids):
                    raise RuleViolation("Refused: the same item is listed twice.")
                by_id = {str(c.get("itemID")): c for c in children}
                for item_id in sorted(wanted, key=int):
                    item = by_id.get(item_id)
                    if item is None:
                        raise RuleViolation(f"Refused: item {item_id} is not in matrix {matrix_id}.")
                    if fmt.flag(item.get("archived")):
                        raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                    if values(item)[fit_slot - 1] != old:
                        raise RuleViolation(f"Refused: {item_label(item)} has fit "
                                            f"'{values(item)[fit_slot - 1]}', not '{old}'.")
            pending = sorted((c for c in active if values(c)[fit_slot - 1] == old
                              and (wanted is None or str(c.get("itemID")) in wanted)),
                             key=lambda c: int(c.get("itemID") or 0))
            if not pending:
                raise RuleViolation(f"Refused: no active item of matrix {matrix_id} '{matrix_desc}' has fit '{old}'.")

            warnings: list[str] = []
            existing = {}
            for c in children:
                existing.setdefault(key(values(c)), []).append(c)
            for item in pending:
                target = values(item)
                target[fit_slot - 1] = new
                for other in existing.get(key(target), []):
                    if fmt.flag(other.get("archived")):
                        continue
                    raise RuleViolation(
                        f"Refused: {item_label(item)} would become {' / '.join(v for v in target if v)}, which "
                        f"{item_label(other)} already is. Merge the two first (move its PO lines, settle its stock, "
                        "archive it).")
            archived_twins = sum(
                1 for item in pending
                if any(fmt.flag(o.get("archived")) for o in existing.get(
                    key([new if i == fit_slot - 1 else v for i, v in enumerate(values(item))]), [])))
            if archived_twins:
                warnings.append(f"{archived_twins} item(s) get the same color/size/fit as an archived item of this "
                                "matrix. Archived items stay archived; this only matters if one is unarchived.")

            limit = MAX_REQUESTS_PER_CALL if self._fit_renames_confirmed() else 1
            batch = pending[:limit]
            requests = []
            for item in batch:
                vals = values(item)
                vals[fit_slot - 1] = new
                attributes = {"itemAttributeSetID": str(set_id)}
                for i, value in enumerate(vals, 1):
                    if value:
                        attributes[f"attribute{i}"] = value
                body = {"ItemAttributes": attributes}
                name = " ".join(p for p in (matrix_desc, *vals) if p)
                if name != (fmt.text(item.get("description")) or ""):
                    body["description"] = name
                requests.append(PlannedRequest(
                    f"{item_label(item)}: fit '{old}' -> '{new}', name -> '{name}'", "PUT",
                    f"Item/{item.get('itemID')}.json", body))
            left = len(pending) - len(batch)
            if left:
                warnings.append(f"{left} more item(s) with fit '{old}' remain: call again after this one."
                                + (" No fit rename has been checked yet, so this first call changes one item; check "
                                   "it (get_item) before the rest." if limit == 1 else ""))
            summary = (f"Change the fit of {len(batch)} of the {len(pending)} active item(s) in matrix {matrix_id} "
                       f"'{matrix_desc}' from '{old}' to '{new}', and rebuild their names. Only ItemAttributes "
                       "(color and size unchanged) and the name are sent: SKUs, prices, cost, stock and PO lines "
                       "stay as they are.")
            after = (f"Lightspeed keeps the matrix's list of fit values by itself; '{old}' may stay listed on the "
                     "matrix screen with no items until Lightspeed drops it.")
            return Plan("rename_fit", summary, requests, warnings, after)

        return self._run("rename_fit", dry_run, confirm_code, build)

    # ---- 6. give items without a SKU their own one ---------------------------------------------

    def assign_custom_skus(self, items: list[dict], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            if len(items) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")

            skus = self._sku_allocator([entry.get("custom_sku") for entry in items])
            requests = []
            for entry, item_id in zip(items, ids):
                item = skus.items_by_id.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                if fmt.text(item.get("customSku")):
                    raise RuleViolation(f"Refused: {item_label(item)} already has a SKU. This tool only fills in "
                                        "missing ones; update_item_fields changes an existing SKU.")
                sku = skus.take(entry.get("custom_sku"))
                requests.append(PlannedRequest(f"{item_label(item)} -> SKU {sku}", "PUT", f"Item/{item_id}.json",
                                               {"customSku": sku}))

            summary = (f"Give {len(requests)} item(s) their own custom SKU{skus.picked_note()}. Only customSku is "
                       "sent: nothing else on the items changes. Each SKU is checked against every item, archived "
                       "ones included.")
            return Plan("assign_custom_skus", summary, requests)

        return self._run("assign_custom_skus", dry_run, confirm_code, build)

    # ---- 7. archive one item ---------------------------------------------------------------------

    ARCHIVE_WARNING = ("Lightspeed's docs show an archived item's type becoming non_inventory and its tax false. "
                       "Unarchiving (archived=false) is possible but may not restore those, so each item's current "
                       "values are saved in the write log.")

    def _open_orders_by_item(self, item_ids: list[str]) -> dict[str, list[str]]:
        """{item ID: the unfinished, unarchived purchase orders it is on}."""
        lines: list[dict] = []
        for batch in batches(sorted(set(item_ids), key=int)):
            rows, _ = self.client.get_all("OrderLine.json", {"itemID": id_filter(batch)})
            lines += rows
        order_ids = sorted({str(line.get("orderID")) for line in lines if fmt.ref_id(line.get("orderID"))}, key=int)
        open_ids: set[str] = set()
        for batch in batches(order_ids):
            orders, _ = self.client.get_all("Order.json", {"orderID": id_filter(batch), "archived": "true"})
            open_ids |= {str(o.get("orderID")) for o in orders
                         if not fmt.flag(o.get("complete")) and not fmt.flag(o.get("archived"))}
        found: dict[str, list[str]] = {}
        for line in lines:
            order_id = str(line.get("orderID"))
            if order_id in open_ids and order_id not in found.setdefault(str(line.get("itemID")), []):
                found[str(line.get("itemID"))].append(order_id)
        return found

    @staticmethod
    def _archive_request(item: dict, open_orders: list[str]) -> tuple[PlannedRequest, dict]:
        """The DELETE that archives one item, and its stock by shop. Refuses an archived item, one with any
        stock (Lightspeed: "If you archive an item with inventory, the inventory will be zeroed out." That
        can't be undone), and one on an open purchase order."""
        if fmt.flag(item.get("archived")):
            raise RuleViolation(f"Refused: {item_label(item)} is already archived.")
        stock = {str(s.get("shopID")): fmt.integer(s.get("qoh")) or 0
                 for s in fmt.as_list((item.get("ItemShops") or {}).get("ItemShop"))}
        if any(stock.values()):
            raise RuleViolation(
                f"Refused: {item_label(item)} has stock {fmt.total_qoh(item)}. Archiving zeroes an item's stock in "
                "Lightspeed, and that can't be undone. Only items with stock exactly 0 are archived here: settle "
                "the stock first (adjust_stock with set_to 0, or an inventory count), or archive it by hand in "
                "Lightspeed if that is really intended.")
        if open_orders:
            raise RuleViolation(f"Refused: {item_label(item)} is on open purchase order(s) "
                                f"{', '.join(open_orders)}. Finish those or take the item off them first.")
        before = {k: item.get(k) for k in (
            "itemID", "description", "customSku", "itemType", "tax", "taxClassID", "categoryID", "manufacturerID",
            "defaultVendorID", "itemMatrixID", "defaultCost", "archived", "ItemAttributes", "Prices")
            if item.get(k) is not None}
        return (PlannedRequest(f"archive {item_label(item)}", "DELETE", f"Item/{item.get('itemID')}.json", None,
                               before=before), stock)

    def archive_item(self, item_id: int, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            item = self._get_record(f"Item/{int(item_id)}.json", "Item",
                                    {"load_relations": relations("ItemShops", "ItemAttributes")})
            if item is None:
                raise RuleViolation(f"Refused: item {item_id} was not found.")
            request, stock = self._archive_request(item, self._open_orders_by_item([str(int(item_id))]).get(
                str(int(item_id)), []))
            warnings = [self.ARCHIVE_WARNING]
            matrix_id = fmt.ref_id(item.get("itemMatrixID"))
            if matrix_id:
                warnings.append(f"The item is in matrix {matrix_id}; the matrix and its other items are not touched.")
            summary = (f"Archive {item_label(item)}. Its stock is 0, so no stock is lost, and it is on no open PO. "
                       "Lightspeed hides archived items from sales and searches. Only this one item is archived, "
                       "never a matrix.")
            return Plan("archive_item", summary, [request], warnings,
                        basis={"itemID": item.get("itemID"), "timeStamp": item.get("timeStamp"), "stock": stock})

        return self._run("archive_item", dry_run, confirm_code, build)

    def _archives_confirmed(self) -> bool:
        """Has an archive ever come back done? Until one has, archive_items takes one item per call."""
        return any(e.get("tool") in ("archive_item", "archive_items") and e.get("event") == "done"
                   for e in self.writes.write_log.entries())

    def archive_items(self, item_ids: list[int], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """archive_item for many items in one approval (the migration's old placeholders and legacy items),
        each with the same checks. Never a matrix."""

        def build() -> Plan:
            if not item_ids:
                raise RuleViolation("Refused: give at least one item.")
            first = not self._archives_confirmed()
            limit = 1 if first else MAX_REQUESTS_PER_CALL
            if len(item_ids) > limit:
                raise RuleViolation(
                    f"Refused: {len(item_ids)} items; the limit is {limit} per call"
                    + (". Until one archive has been done and checked, it is one item per call." if first else "."))
            ids = [str(int(i)) for i in item_ids]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found = self._items_by_id(ids)
            missing = [i for i in ids if i not in found]
            if missing:
                raise RuleViolation(f"Refused: item(s) {', '.join(missing)} not found.")
            open_orders = self._open_orders_by_item(ids)
            requests, basis = [], {}
            for item_id in ids:
                item = found[item_id]
                request, stock = self._archive_request(item, open_orders.get(item_id, []))
                requests.append(request)
                basis[item_id] = {"timeStamp": item.get("timeStamp"), "stock": stock}
            warnings = [self.ARCHIVE_WARNING]
            in_matrices = sorted({fmt.ref_id(found[i].get("itemMatrixID")) for i in ids} - {None})
            if in_matrices:
                warnings.append(f"Some items are in matrices ({', '.join(map(str, in_matrices))}); the matrices and "
                                "their other items are not touched.")
            summary = (f"Archive {len(requests)} item(s), as listed. Each has stock 0, so no stock is lost, and is on "
                       "no open PO. Lightspeed hides archived items from sales and searches; their sales history "
                       "stays. Items only, never a matrix.")
            after = None
            if first:
                after = ("This is the first archive through the API. Take a snapshot before (take_snapshot) and compare "
                         "after (compare_snapshots) to check what Lightspeed changed on the item.")
            return Plan("archive_items", summary, requests, warnings, after, basis={"items": basis})

        return self._run("archive_items", dry_run, confirm_code, build)

    # ---- 8. create items outside any matrix -------------------------------------------------------

    def create_items(self, items: list[dict], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            if len(items) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            warnings: list[str] = []
            skus = self._sku_allocator([entry.get("custom_sku") for entry in items])
            taken = self._active_descriptions(skus)
            tax, matrices = self._tax_fields(warnings), self._all_matrices()
            requests = []
            for entry in items:
                body, desc = self._standalone_item(entry, skus, tax, taken, matrices, warnings)
                requests.append(PlannedRequest(f"create '{desc}' (SKU {body['customSku']}, cost {body['defaultCost']}, "
                                               f"price {body['Prices']['ItemPrice'][0]['amount']})", "POST",
                                               "Item.json", body))
            upcs = [r.body["upc"] for r in requests if r.body.get("upc")]
            if upcs:
                self._check_upcs_free([(None, upc) for upc in upcs], list(skus.items_by_id.values()))
            summary = (f"Create {len(requests)} new item(s) outside any matrix, each with its own custom SKU"
                       f"{skus.picked_note()}, the cost and Default price given, and the store's tax class. Stock "
                       "starts at 0.")
            return Plan("create_items", summary, requests, warnings)

        return self._run("create_items", dry_run, confirm_code, build)

    # ---- 9. purchase orders: create, remove unreceived lines ------------------------------------

    # How a PO's shipping reaches its items' costs (Lightspeed's Order.shippingCostMethod). The store's POs
    # spread it evenly by quantity (decided 2026-11-05); Lightspeed's own default for a PO made through the
    # API is "total" (not applied to items), so every new PO sets it.
    # The PO's discount the same way (Order.discountMethod): split evenly by quantity (Devon, 2026-12-16). Every new
    # PO sets both.
    SHIPPING_SPLITS = {"evenly": "split evenly onto the items by quantity", "total": "not applied to items"}
    DEFAULT_SHIPPING_SPLIT = "evenly"
    DEFAULT_DISCOUNT_SPLIT = "evenly"

    @classmethod
    def _shipping_split(cls, value, what: str = "shipping_split") -> str:
        key = (rules.clean(value) or "").lower()
        if key not in cls.SHIPPING_SPLITS:
            raise RuleViolation(f"Refused: {what} must be one of {', '.join(cls.SHIPPING_SPLITS)} "
                                f"(evenly = split onto the items by quantity; total = not applied to items).")
        return key

    def _single_shop(self) -> str:
        """The store's one shop ID (a PO needs it)."""
        shops = [s for s in sorted(self.reader.shop_names(), key=lambda s: int(s) if s.isdigit() else 0) if s != "0"]
        if len(shops) != 1:
            raise RuleViolation(f"Refused: the account has {len(shops)} shops readable; this tool expects exactly one.")
        return shops[0]

    @staticmethod
    def _order_costs(ship_cost, other_cost, incidentals: list[dict] | None,
                     order: dict | None = None) -> tuple[dict, list[str]]:
        """A PO's cost fields, from either the two totals or labeled incidentals (whose breakdown also goes in
        the PO's stockInstructions, the note its receiving staff see), and summary parts. For a new PO (no
        `order`) both costs are always sent; for an existing one only what changes. Every cost is netted into
        Shipping (see incidental_totals); Other is 0 and any discount on the PO is cleared."""
        fields: dict = {}
        if incidentals:
            if ship_cost is not None or other_cost is not None:
                raise RuleViolation("Refused: give either ship_cost / other_cost or incidentals, not both.")
            ship_text, other_text, _, note = incidental_totals(incidentals)
            fields = {"shipCost": ship_text, "otherCost": other_text,
                      "stockInstructions": with_incidentals_note(fmt.text((order or {}).get("stockInstructions")), note)}
        else:
            other = 0.0 if other_cost in (None, "") else float(signed_money(other_cost, "other cost"))
            if order is not None and (ship_cost is not None or other_cost is not None):
                itemized = [e for e in note_entries(order) if e[2] != "shipping"]
                if itemized and (ship_cost is None or other_cost is None):
                    raise RuleViolation("Refused: this PO's charges are itemized (" + ", ".join(e[0] for e in itemized)
                                        + "); give them all as incidentals.")
            if order is None or ship_cost is not None or other_cost is not None:
                base = (float(money_or_zero(ship_cost, "shipping cost")) if ship_cost is not None or order is None
                        else (fmt.number(order.get("shipCost")) or 0) - other_folded(order))
                net = round(base + other, 2)
                if net < 0:
                    raise RuleViolation("Refused: the other costs bring the shipping below zero, and Lightspeed does "
                                        "not take a PO discount through the API. Enter it in Lightspeed.")
                fields["shipCost"] = f"{net:.2f}"
                fields["otherCost"] = "0.00"
        if order is None:
            parts = [f"shipping {fields['shipCost']}", f"other costs {fields['otherCost']}"]
            return fields, parts + ([fields["stockInstructions"]] if "stockInstructions" in fields else [])
        changed, parts = {}, []
        for key, label in (("shipCost", "shipping"), ("otherCost", "other costs")):
            if key in fields and abs(float(fields[key]) - (fmt.number(order.get(key)) or 0)) > 0.001:
                changed[key] = fields[key]
                parts.append(f"{label} {fmt.number(order.get(key)) or 0:.2f} -> {fields[key]}")
        if fields and discount_set(order):
            changed.update(NO_DISCOUNT)
            parts.append("discount cleared (credits are netted into shipping)")
        if "stockInstructions" in fields and fields["stockInstructions"] != (fmt.text(order.get("stockInstructions")) or ""):
            changed["stockInstructions"] = fields["stockInstructions"]
            parts.append(fields["stockInstructions"].splitlines()[-1])
        return changed, parts

    def _new_order(self, vendor_id, ref_num, ship_cost=None, other_cost=None,
                   incidentals: list[dict] | None = None) -> tuple[dict, str, list[str]]:
        """The POST Order.json body for a new, empty PO; the vendor's name; summary parts."""
        vendor = self._active_vendor(vendor_id)
        ref = rules.clean(ref_num)
        if not ref:
            raise RuleViolation("Refused: give the invoice or order number (ref_num), so the PO can be found later and "
                                "the same invoice can't be entered twice.")
        # The same vendor + reference already on a PO (any status, archived too) means it was entered before.
        same, _ = self.client.get_all("Order.json", {"vendorID": str(vendor.get("vendorID")), "refNum": ref,
                                                     "archived": "true"})
        same = [o for o in same if (fmt.text(o.get("refNum")) or "").lower() == ref.lower()]
        if same:
            raise RuleViolation(f"Refused: {fmt.text(vendor.get('name'))} reference {ref} is already purchase order "
                                f"{same[0].get('orderID')}. Use that PO instead of making a second one.")
        costs, parts = self._order_costs(ship_cost, other_cost, incidentals)
        body = {"vendorID": str(vendor.get("vendorID")), "shopID": self._single_shop(), "refNum": ref, **costs,
                "shippingCostMethod": self.DEFAULT_SHIPPING_SPLIT, "discountMethod": self.DEFAULT_DISCOUNT_SPLIT}
        parts = parts + [f"shipping and discount {self.SHIPPING_SPLITS[self.DEFAULT_SHIPPING_SPLIT]}"]
        return body, fmt.text(vendor.get("name")) or "", parts

    def create_purchase_order(self, vendor_id: int, ref_num: str, ship_cost: float | None = None,
                              other_cost: float | None = None, dry_run: bool = True,
                              confirm_code: str | None = None, incidentals: list[dict] | None = None) -> dict:
        def build() -> Plan:
            body, vendor_name, parts = self._new_order(vendor_id, ref_num, ship_cost, other_cost, incidentals)
            summary = (f"Create a new, empty purchase order for {vendor_name}, reference {body['refNum']}, "
                       f"{', '.join(parts)}. Add its lines with add_po_lines. Lightspeed only lets a PO be marked "
                       "ordered or received once it has lines.")
            return Plan("create_purchase_order", summary,
                        [PlannedRequest(f"create PO for {vendor_name}, ref {body['refNum']}", "POST", "Order.json", body)])

        return self._run("create_purchase_order", dry_run, confirm_code, build)

    def remove_po_lines(self, order_id: int, order_line_ids: list[int], dry_run: bool = True,
                        confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            if not order_line_ids:
                raise RuleViolation("Refused: give at least one order_line_id.")
            wanted = [str(int(i)) for i in order_line_ids]
            if len(set(wanted)) != len(wanted):
                raise RuleViolation("Refused: the same PO line is listed twice.")
            order = self._open_order(order_id)
            lines = {str(line.get("orderLineID")): line for line in self._order_lines(order_id)}
            items = self._items_by_id([str(lines[w].get("itemID")) for w in wanted if w in lines])
            requests = []
            for line_id in wanted:
                line = lines.get(line_id)
                if line is None:
                    raise RuleViolation(f"Refused: line {line_id} is not on purchase order {order_id}.")
                item = items.get(str(line.get("itemID"))) or {"itemID": line.get("itemID")}
                received, checked_in = fmt.integer(line.get("numReceived")) or 0, fmt.integer(line.get("checkedIn")) or 0
                if received or checked_in:
                    raise RuleViolation(f"Refused: line {line_id} ({item_label(item)}) has {received} received and "
                                        f"{checked_in} checked in. Only lines with nothing received can be removed.")
                before = {k: line.get(k) for k in ("orderLineID", "orderID", "itemID", "quantity", "price",
                                                   "originalPrice", "numReceived", "checkedIn")}
                requests.append(PlannedRequest(f"remove line {line_id}: {fmt.integer(line.get('quantity'))} x "
                                               f"{item_label(item)} at {line.get('price')}", "DELETE",
                                               f"OrderLine/{line_id}.json", None, before=before))
            warnings = ["Lightspeed deletes PO lines for good; each line's values are saved in the write log."]
            split_onto_lines(requests, order, list(lines.values()), warnings, str(int(order_id)))
            if len(wanted) == len(lines):
                warnings.append(f"This removes every line; purchase order {order_id} would be left empty.")
            summary = (f"Remove {len(requests)} line(s) with nothing received from purchase order {order_id}. The "
                       "items themselves, their stock and other lines are not touched.")
            return Plan("remove_po_lines", summary, requests, warnings,
                        basis={line_id: lines[line_id].get("timeStamp") for line_id in wanted})

        return self._run("remove_po_lines", dry_run, confirm_code, build)

    def move_po_lines(self, order_id: int, moves: list[dict], dry_run: bool = True,
                      confirm_code: str | None = None) -> dict:
        """Point PO lines at another item: the line was entered on the wrong item (e.g. a catch-all).

        Lightspeed can't change a line's item, so each move is three requests, in this order:
        1. the old line's numReceived back to 0 (only if something was received),
        2. a new line for the new item with the old line's quantity, costs and received count,
        3. the old line deleted.
        That order keeps a partial failure safe: received units are never on two lines at once.
        Lines with anything checked in are refused: that stock is already counted (checkedIn is
        not writable through the API, so it can't be moved).
        """
        def build() -> Plan:
            if not moves:
                raise RuleViolation("Refused: give at least one line to move.")
            if len(moves) > MAX_REQUESTS_PER_CALL // 3:
                raise RuleViolation(f"Refused: {len(moves)} moves; the limit is {MAX_REQUESTS_PER_CALL // 3} per call "
                                    "(each move is up to three requests).")
            order = self._open_order(order_id)
            lines = {str(line.get("orderLineID")): line for line in self._order_lines(order_id)}
            wanted = [(str(int(m.get("order_line_id"))), str(int(m.get("item_id")))) for m in moves]
            line_ids = [w for w, _ in wanted]
            if len(set(line_ids)) != len(line_ids):
                raise RuleViolation("Refused: the same PO line is listed twice.")
            for line_id in line_ids:
                if line_id not in lines:
                    raise RuleViolation(f"Refused: line {line_id} is not on purchase order {order_id}.")
            new_ids = [i for _, i in wanted]
            if len(set(new_ids)) != len(new_ids):
                raise RuleViolation("Refused: the same new item is listed twice. Use one line per item.")
            items = self._items_by_id(list({*new_ids, *(str(lines[w].get("itemID")) for w in line_ids)}))
            # items that stay on the PO after the moves (lines being moved away don't count)
            staying = {str(line.get("itemID")): line for lid, line in lines.items() if lid not in line_ids}
            vendor_id = str(order.get("vendorID"))
            warnings: list[str] = []
            requests: list[PlannedRequest] = []
            units = received_units = 0
            for line_id, new_id in wanted:
                line = lines[line_id]
                old = items.get(str(line.get("itemID"))) or {"itemID": line.get("itemID")}
                new = items.get(new_id)
                if new is None:
                    raise RuleViolation(f"Refused: item {new_id} was not found.")
                if str(line.get("itemID")) == new_id:
                    raise RuleViolation(f"Refused: line {line_id} is already on {item_label(new)}.")
                if fmt.flag(new.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(new)} is archived.")
                rules.check_three_piece_spelling(fmt.text(new.get("description")) or "")
                if rules.is_boys(fmt.text(new.get("description"))):
                    warnings.append(rules.sell_through_note(item_label(new)))
                if new_id in staying:
                    raise RuleViolation(f"Refused: {item_label(new)} is already on PO {order_id} (line "
                                        f"{staying[new_id].get('orderLineID')}). Use one line per item.")
                checked_in = fmt.integer(line.get("checkedIn")) or 0
                if checked_in:
                    raise RuleViolation(f"Refused: line {line_id} ({item_label(old)}) has {checked_in} checked in. "
                                        "Stock already added to inventory can't be moved to another item.")
                received = fmt.integer(line.get("numReceived")) or 0
                qty = fmt.integer(line.get("quantity")) or 0
                if str(new.get("defaultVendorID")) != vendor_id:
                    warnings.append(f"{item_label(new)} has a different default vendor from this PO.")
                if not fmt.text(new.get("customSku")):
                    warnings.append(f"{item_label(new)} has no custom SKU.")
                units += qty
                received_units += received
                if received:
                    requests.append(PlannedRequest(
                        f"line {line_id}: received {received} -> 0, so the units are never on two lines",
                        "PUT", f"OrderLine/{line_id}.json", {"numReceived": "0"}))
                body = {"orderID": str(int(order_id)), "itemID": new_id, "quantity": str(qty),
                        "price": fmt.text(line.get("price")) or "0",
                        "originalPrice": fmt.text(line.get("originalPrice")) or fmt.text(line.get("price")) or "0",
                        "numReceived": str(received)}
                for key in ("shippingCost", "shippingVendorCost", "discountMoneyValue", "discountMoneyVendorValue"):
                    if fmt.number(line.get(key)):
                        body[key] = fmt.text(line.get(key))
                requests.append(PlannedRequest(
                    f"new line: {qty} x {item_label(new)} at {body['price']}, {received} received "
                    f"(was line {line_id}, {item_label(old)})", "POST", "OrderLine.json", body))
                before = {k: line.get(k) for k in ("orderLineID", "orderID", "itemID", "quantity", "price",
                                                   "originalPrice", "numReceived", "checkedIn", "shippingCost",
                                                   "discountMoneyValue")}
                requests.append(PlannedRequest(f"remove line {line_id}: {qty} x {item_label(old)}", "DELETE",
                                               f"OrderLine/{line_id}.json", None, before=before))
            if fmt.date(order.get("receivedDate")):
                warnings.append("This PO is already being checked in; nothing on the moved lines is checked in yet.")
            warnings.append("Lightspeed deletes PO lines for good; each old line's values are saved in the write log.")
            summary = (f"Move {len(wanted)} line(s), {units} unit(s) ({received_units} received, not checked in) on "
                       f"purchase order {order_id} (vendor '{self._vendor_name(vendor_id)}') to other items. Each new "
                       "line keeps the old line's quantity, unit cost, shipping/discount share and received count, so "
                       "the PO's totals don't change. Stock doesn't change: nothing here is checked in.")
            return Plan("move_po_lines", summary, requests, warnings,
                        basis={line_id: lines[line_id].get("timeStamp") for line_id in line_ids})

        return self._run("move_po_lines", dry_run, confirm_code, build)

    def _ref_taken(self, vendor_id, ref: str, except_order=None) -> dict | None:
        """Another PO (any status, archived too) for this vendor with this reference number."""
        rows, _ = self.client.get_all("Order.json", {"vendorID": str(vendor_id), "refNum": ref, "archived": "true"})
        return next((o for o in rows if (fmt.text(o.get("refNum")) or "").lower() == ref.lower()
                     and str(o.get("orderID")) != str(except_order)), None)

    def update_purchase_order(self, order_id: int, ref_num: str | None = None, ship_cost: float | None = None,
                              other_cost: float | None = None, ordered_date: str | None = None,
                              received_date: str | None = None, dry_run: bool = True,
                              confirm_code: str | None = None, incidentals: list[dict] | None = None,
                              shipping_split: str | None = None, discount_split: str | None = None) -> dict:
        def build() -> Plan:
            order = self._open_order(order_id)
            body: dict = {}
            changes: list[str] = []
            warnings: list[str] = []
            if ref_num is not None:
                ref = rules.clean(ref_num)
                if not ref:
                    raise RuleViolation("Refused: the reference number can't be blank.")
                if ref != fmt.text(order.get("refNum")):
                    other = self._ref_taken(order.get("vendorID"), ref, except_order=order_id)
                    if other:
                        raise RuleViolation(f"Refused: reference {ref} is already purchase order {other.get('orderID')} "
                                            "for this vendor.")
                    body["refNum"] = ref
                    changes.append(f"reference {fmt.text(order.get('refNum')) or '-'} -> {ref}")
            costs, cost_changes = self._order_costs(ship_cost, other_cost, incidentals, order)
            body.update(costs)
            changes += cost_changes
            for value, key, what, label in ((shipping_split, "shippingCostMethod", "shipping_split", "shipping"),
                                            (discount_split, "discountMethod", "discount_split", "discount")):
                if value is None:
                    continue
                split = self._shipping_split(value, what)
                current = (fmt.text(order.get(key)) or "").lower()
                if split != current:
                    body[key] = split
                    changes.append(f"{label} {self.SHIPPING_SPLITS.get(current, current or 'unset')} -> "
                                   f"{self.SHIPPING_SPLITS[split]}")
                    if (not any("new split" in w for w in warnings)
                            and any(fmt.integer(line.get("checkedIn")) for line in self._order_lines(order_id))):
                        warnings.append("Some of this PO is already added to inventory; the new split does not "
                                        "change the cost of what was already checked in.")
            for value, key, label in ((ordered_date, "orderedDate", "ordered date (status Ordered)"),
                                      (received_date, "receivedDate", "received date (status Check In)")):
                if value is not None:
                    day = iso_date(value, label)
                    if (fmt.date(order.get(key)) or "")[:10] != day:
                        body[key] = day
                        changes.append(f"{label} {(fmt.date(order.get(key)) or 'none')[:10]} -> {day}")
            if not body:
                raise RuleViolation(f"Refused: nothing to change on purchase order {order_id}.")
            if ("orderedDate" in body or "receivedDate" in body) and not self._order_lines(order_id):
                raise RuleViolation(f"Refused: purchase order {order_id} has no lines yet, and Lightspeed only lets a "
                                    "PO be marked ordered or received once it has lines.")
            if "receivedDate" in body:
                warnings.append("A received date puts the PO in Check In. Stock still changes only when someone "
                                "clicks Add Received To Inventory on it in Lightspeed.")
            requests = [PlannedRequest(f"update PO {order_id}", "PUT", f"Order/{int(order_id)}.json", body)]
            split_onto_lines(requests, {**order, **body}, self._order_lines(order_id), warnings, str(int(order_id)))
            summary = (f"Change purchase order {order_id}: " + "; ".join(changes) + ". "
                       + (f"{len(requests) - 1} line(s) get their new share of the shipping and discount. "
                          if len(requests) > 1 else "")
                       + "It is not marked finished (that stays a click in Lightspeed).")
            return Plan("update_purchase_order", summary, requests, warnings, max_requests=1 + MAX_REQUESTS_PER_CALL * 3)

        return self._run("update_purchase_order", dry_run, confirm_code, build)

    MAX_SPLIT_ORDERS = 600

    def split_po_costs(self, order_ids: list[int], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Every line of these unfinished POs gets its per-unit share of the PO's shipping and discount (split evenly
        by quantity), and each PO's shipping and discount split is set to evenly."""
        def build() -> Plan:
            ids = [str(int(i)) for i in order_ids or []]
            if not ids:
                raise RuleViolation("Refused: give at least one order_id.")
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same purchase order is listed twice.")
            if len(ids) > self.MAX_SPLIT_ORDERS:
                raise RuleViolation(f"Refused: {len(ids)} purchase orders; the limit is {self.MAX_SPLIT_ORDERS} per call.")
            by_id: dict[str, dict] = {}
            lines_by_order: dict[str, list[dict]] = {}
            for start in range(0, len(ids), 100):
                chunk = "IN,[" + ",".join(ids[start:start + 100]) + "]"
                orders, _ = self.client.get_all("Order.json", {"orderID": chunk, "archived": "true"})
                by_id.update({str(o.get("orderID")): o for o in orders})
                rows, _ = self.client.get_all("OrderLine.json", {"orderID": chunk})
                for line in rows:
                    lines_by_order.setdefault(str(line.get("orderID")), []).append(line)
            requests: list[PlannedRequest] = []
            warnings: list[str] = []
            table, untouched = [], []
            for oid in ids:
                order = by_id.get(oid)
                if order is None:
                    raise RuleViolation(f"Refused: purchase order {oid} was not found.")
                if fmt.flag(order.get("archived")) or fmt.flag(order.get("complete")):
                    raise RuleViolation(f"Refused: purchase order {oid} is finished or archived.")
                header = {}
                if (fmt.text(order.get("shippingCostMethod")) or "").lower() != self.DEFAULT_SHIPPING_SPLIT:
                    header["shippingCostMethod"] = self.DEFAULT_SHIPPING_SPLIT
                if (fmt.text(order.get("discountMethod")) or "").lower() != self.DEFAULT_DISCOUNT_SPLIT:
                    header["discountMethod"] = self.DEFAULT_DISCOUNT_SPLIT
                if fmt.text(order.get("discountIsPercent")) == "true" and fmt.number(order.get("discountPercentValue")):
                    warnings.append(f"PO {oid} has a percentage discount; set it as a money amount to split it.")
                folded = fold_other_costs(order)
                header.update(folded)
                these: list[PlannedRequest] = []
                lines = lines_by_order.get(oid, [])
                moved = self._move_size_upcharges(order, {**order, **header}, lines, these, warnings)
                if moved:
                    header.update(moved)
                if header:
                    these.insert(0, None)  # the header goes first; filled in below
                    label = f"PO {oid}: " + ", ".join(
                        ([f"shipping {fmt.number(order.get('shipCost')) or 0:.2f} -> {header['shipCost']} (other "
                          f"{fmt.number(order.get('otherCost')) or 0:.2f} and credits netted in)"] if "shipCost" in folded else [])
                        + (["discount cleared"] if "discount" in folded else [])
                        + ([f"size upcharge moved onto the large sizes' cost, shipping -> {moved['shipCost']}"]
                           if moved else [])
                        + (["split evenly by quantity"] if {"shippingCostMethod", "discountMethod"} & set(header) else []))
                    these[0] = PlannedRequest(label, "PUT", f"Order/{oid}.json", header)
                po_warnings: list[str] = []
                split_onto_lines(these, {**order, **header}, lines, po_warnings, oid)
                warnings += [f"PO {oid}: {w}" for w in po_warnings]
                if not these:
                    untouched.append(oid)
                    continue
                units = sum(fmt.integer(line.get("quantity")) or 0 for line in lines)
                ship_share, discount_share = po_unit_shares({**order, **header}, units)
                table.append(f"PO {oid} ({fmt.text(order.get('refNum')) or '-'}): {units} unit(s), shipping "
                             f"{fmt.number(order.get('shipCost')) or 0:.2f} = {unit_text(ship_share)}/unit"
                             + (f", discount {unit_text(discount_share)}/unit" if discount_share else "")
                             + f", {sum(1 for r in these if r.path.startswith('OrderLine/'))} line(s)"
                             + (f", shipping {fmt.number(order.get('shipCost')) or 0:.2f} -> {folded['shipCost']}"
                                if "shipCost" in folded else "")
                             + (", discount cleared" if "discount" in folded else "")
                             + (", size upcharge onto the large sizes" if moved else "")
                             + (", split set to evenly" if {"shippingCostMethod", "discountMethod"} & set(header) else ""))
                requests += these
            if not requests:
                raise RuleViolation("Refused: nothing to change: every line of these POs already carries its share.")
            summary = (f"Split shipping and discount evenly by quantity onto the lines of {len(table)} purchase "
                       f"order(s): each line's cost on the PO becomes its unit cost plus its share of the shipping, less "
                       f"its share of the discount. Unit costs, quantities, items and stock are not touched. "
                       + " | ".join(table)
                       + (f" | Already split, unchanged: {', '.join(untouched)}." if untouched else ""))
            return Plan("split_po_costs", summary, requests, warnings,
                        after="Stock and item costs change only when Add Received To Inventory is clicked on each PO.",
                        max_requests=8000, shown_requests=12,
                        background_result=(self.writes.write_log.path.parent / f"split_po_costs result.json"
                                           if len(requests) > 40 else None))

        return self._run("split_po_costs", dry_run, confirm_code, build)

    def _move_size_upcharges(self, order: dict, after: dict, lines: list[dict], requests: list,
                             warnings: list[str]) -> dict:
        """For a PO whose vendor has a size schedule and whose breakdown still has the charge in Shipping: put it on
        the large sizes' line costs (PUTs appended to `requests`) and return the header fields (Shipping less the
        charge, the breakdown marking it 'sizes'). {} if nothing moves."""
        vid = str(order.get("vendorID"))
        if vid not in SIZE_UPCHARGES:
            return {}
        entries = note_entries(order)
        pending = [{"label": label, "amount": amount, "kind": ""} for label, amount, kind in entries
                   if kind == "other" and SIZE_UPCHARGES[vid][0].search(label)]
        if not pending:
            return {}
        items = self._items_by_id([str(line.get("itemID")) for line in lines])
        sized = [(str(line.get("orderLineID")), size_of(fmt.text((items.get(str(line.get("itemID"))) or {}).get("description"))),
                  fmt.integer(line.get("quantity")) or 0) for line in lines]
        _, extras, notes = allocate_size_upcharges(vid, pending, sized, refuse=False)
        warnings += [f"PO {order.get('orderID')}: {n}" for n in notes if "Left split" in n]
        if not extras:
            return {}
        moved_total = round(sum(extras[str(line.get("orderLineID"))] * (fmt.integer(line.get("quantity")) or 0)
                                for line in lines if str(line.get("orderLineID")) in extras), 2)
        if (fmt.integer(next((l.get("checkedIn") for l in lines if str(l.get("orderLineID")) in extras), 0)) or 0):
            warnings.append(f"PO {order.get('orderID')}: a large size is already added to inventory; not moved.")
            return {}
        for line in lines:
            key = str(line.get("orderLineID"))
            if key in extras:
                original = line_original(line) or 0.0
                requests.append(PlannedRequest(f"PO line {key}: size upcharge {extras[key]:.2f} a pair onto its cost",
                                               "PUT", f"OrderLine/{key}.json",
                                               {"originalPrice": price_text(original + extras[key])}))
        parts = [f"{label} {amount:.2f}" + (" (sizes)" if any(p["label"] == label for p in pending) else
                                            f" ({kind})" if kind != "other" else "")
                 for label, amount, kind in entries]
        ship = (fmt.number(after.get("shipCost")) or 0.0) - moved_total
        return {"shipCost": f"{round(ship, 2):.2f}",
                "stockInstructions": with_incidentals_note(fmt.text(order.get("stockInstructions")),
                                                           INCIDENTALS_PREFIX + "; ".join(parts))}

    def update_po_lines(self, order_id: int, lines: list[dict], dry_run: bool = True,
                        confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            if not lines:
                raise RuleViolation("Refused: give at least one line.")
            order = self._open_order(order_id)
            on_po = {str(line.get("orderLineID")): line for line in self._order_lines(order_id)}
            wanted = [str(int(entry.get("order_line_id"))) for entry in lines]
            if len(set(wanted)) != len(wanted):
                raise RuleViolation("Refused: the same PO line is listed twice.")
            items = self._items_by_id([str(on_po[w].get("itemID")) for w in wanted if w in on_po])
            requests = []
            for entry, line_id in zip(lines, wanted):
                line = on_po.get(line_id)
                if line is None:
                    raise RuleViolation(f"Refused: line {line_id} is not on purchase order {order_id}.")
                item = items.get(str(line.get("itemID"))) or {"itemID": line.get("itemID")}
                ordered = fmt.integer(line.get("quantity")) or 0
                received = fmt.integer(line.get("numReceived")) or 0
                checked_in = fmt.integer(line.get("checkedIn")) or 0
                body, changes = {}, []
                if entry.get("quantity") is not None:
                    qty = quantity(entry["quantity"])
                    if qty < received + checked_in:
                        raise RuleViolation(f"Refused: line {line_id} ({item_label(item)}) already has {received} "
                                            f"received and {checked_in} checked in; it can't be lowered to {qty}.")
                    if qty != ordered:
                        body["quantity"] = str(qty)
                        changes.append(f"quantity {ordered} -> {qty}")
                if entry.get("unit_cost") is not None:
                    cost = money(entry["unit_cost"], "unit cost")
                    if abs(float(cost) - (fmt.number(line.get("originalPrice") or line.get("price")) or 0)) > 0.001:
                        if checked_in:
                            raise RuleViolation(f"Refused: line {line_id} ({item_label(item)}) has {checked_in} already "
                                                "added to inventory at its current cost; its cost can't change now.")
                        body.update(price=cost, originalPrice=cost)
                        changes.append(f"unit cost {line.get('originalPrice')} -> {cost}")
                if body:
                    requests.append(PlannedRequest(f"line {line_id} ({item_label(item)}): " + "; ".join(changes), "PUT",
                                                   f"OrderLine/{line_id}.json", body))
            if not requests:
                raise RuleViolation("Refused: nothing to change on these lines.")
            changed = len(requests)
            warnings: list[str] = []
            split_onto_lines(requests, order, list(on_po.values()), warnings, str(int(order_id)))
            summary = (f"Change {changed} line(s) of purchase order {order_id}: quantities ordered and/or unit "
                       "costs only. Received quantities, items and stock are not touched. Every line's cost on the PO "
                       "is set to its unit cost plus its share of the shipping, less its share of the discount"
                       + (f" ({len(requests) - changed} other line(s) re-split)." if len(requests) > changed else "."))
            return Plan("update_po_lines", summary, requests, warnings)

        return self._run("update_po_lines", dry_run, confirm_code, build)

    def set_vendor_numbers(self, vendor_id: int, items: list[dict], dry_run: bool = True,
                           confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            if len(items) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            vendor = self._active_vendor(vendor_id)
            ids = [str(int(entry.get("item_id"))) for entry in items]
            numbers = [rules.clean(entry.get("vendor_number")) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found = self._items_by_id(ids)
            requests, warnings = [], []
            noted: set[str] = set()  # each shared number is noted once, not once per item
            for item_id, number in zip(ids, numbers):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                number = self._check_vendor_number(vendor_id, number, item,
                                                   warnings=None if number.lower() in noted else warnings)
                noted.add(number.lower())
                mfr = self._manufacturer_sku(item, number)
                # A different number for this vendor was refused above, so a match here is the same number:
                # only the Manufacturer SKU (standing rule) is filled in, if it differs.
                has_number = any(str(v.get("vendorID")) == str(vendor_id) for v in intake.vendor_numbers(item))
                if has_number and not mfr:
                    raise RuleViolation(f"Refused: {item_label(item)} already has vendor number and Manufacturer SKU "
                                        f"{number}; nothing to change.")
                old_mfr = fmt.text(item.get("manufacturerSku"))
                if old_mfr and old_mfr != number:
                    warnings.append(f"{item_label(item)}: Manufacturer SKU {old_mfr} is replaced by {number}.")
                if has_number:
                    requests.append(PlannedRequest(f"{item_label(item)}: Manufacturer SKU {number} (vendor number "
                                                   "already saved)", "PUT", f"Item/{item_id}.json", mfr))
                else:
                    requests.append(PlannedRequest(f"{item_label(item)}: vendor number and Manufacturer SKU {number}",
                                                   "PUT", f"Item/{item_id}.json",
                                                   {"ItemVendorNums": self._vendor_numbers_body(item, vendor_id, number),
                                                    **mfr}))
            summary = (f"Save {fmt.text(vendor.get('name'))}'s own item number on {len(requests)} item(s) (Lightspeed's "
                       "Vendor ID field), so their invoices match these items, and the same code as Manufacturer SKU. Any "
                       "vendor numbers the items already have are sent back unchanged; an item that already has this "
                       "number only gets its Manufacturer SKU. Nothing else on the items changes.")
            return Plan("set_vendor_numbers", summary, requests, warnings)

        return self._run("set_vendor_numbers", dry_run, confirm_code, build)

    # ---- 10. an invoice or packing slip: one plan, one approval -------------------------------------

    def intake_invoice(
        self,
        vendor_id: int | None,
        invoice_number: str,
        lines: list[dict],
        invoice_date: str | None = None,
        ship_cost: float | None = None,
        other_cost: float | None = None,
        order_id: int | None = None,
        mark_received: bool = True,
        save_vendor_numbers: bool = True,
        dry_run: bool = True,
        confirm_code: str | None = None,
        new_vendor: dict | None = None,
        allow_similar_names: bool = False,
        incidentals: list[dict] | None = None,
        replace: bool = False,
        _plan_only: bool = False,
    ) -> dict:
        """See intake.py for how lines are matched. The plan, in order: a new vendor and brands if the
        document has them, the PO (new, or the one given, with the document's shipping and other costs),
        new items, vendor numbers and default costs, PO lines with what arrived, and the PO's dates
        (ordered = the invoice date, received = today, which puts it in Check In). Every item on the
        invoice ends with the invoice's unit cost as its default cost (standing rule, 2026-11-05)."""

        def build() -> Plan:
            # A Weyco size upcharge rebinds the incidentals (its kind becomes 'sizes'); a second build (the send
            # after the dry run) finds the same kinds and comes to the same result.
            nonlocal incidentals
            if not lines:
                raise RuleViolation("Refused: give the invoice's lines.")
            if len(lines) > MAX_INVOICE_LINES:
                raise RuleViolation(f"Refused: {len(lines)} lines; the limit is {MAX_INVOICE_LINES} per invoice.")
            if (vendor_id is None) == (new_vendor is None):
                raise RuleViolation("Refused: give vendor_id for an existing vendor, or new_vendor for one Lightspeed "
                                    "doesn't have yet (not both).")
            if replace and (order_id is None or not mark_received):
                raise RuleViolation("Refused: replace re-enters a document onto the PO it was entered on: it needs "
                                    "order_id and mark_received=true.")
            warnings: list[str] = []
            requests: list[PlannedRequest] = []

            # 0. A vendor or brands Lightspeed doesn't have yet are created first, in the same plan.
            if new_vendor is not None:
                if order_id is not None:
                    raise RuleViolation("Refused: an existing purchase order can't belong to a new vendor.")
                vendor_name = self._check_new_name("vendor", new_vendor.get("name"), allow_similar_names, warnings,
                                                   option="allow_similar_names")
                vendor_body = {"name": vendor_name}
                if rules.clean(new_vendor.get("account_number")):
                    vendor_body["accountNumber"] = rules.clean(new_vendor.get("account_number"))
                requests.append(PlannedRequest(f"create vendor '{vendor_name}'", "POST", "Vendor.json", vendor_body,
                                               creates="vendor"))
                vendor_ref = new_ref("vendor")
            else:
                vendor = self._active_vendor(vendor_id)
                vendor_name, vendor_ref = fmt.text(vendor.get("name")) or "", str(vendor.get("vendorID"))
            brand_refs: dict[str, str] = {}  # brand name key -> "{new:brand:N}"
            brand_names = [rules.clean((line.get("new_item") or {}).get("new_brand")) for line in lines]
            if any(brand_names):
                existing_brands = self._existing_names("brand")
                for name in dict.fromkeys(n for n in brand_names if n):
                    brand = self._check_new_name("brand", name, allow_similar_names, warnings, existing_brands,
                                                 option="allow_similar_names")
                    if rules.name_key(brand) in brand_refs:
                        continue
                    label = f"brand:{len(brand_refs) + 1}"
                    requests.append(PlannedRequest(f"create brand '{brand}'", "POST", "Manufacturer.json",
                                                   {"name": brand}, creates=label))
                    brand_refs[rules.name_key(brand)] = new_ref(label)

            matcher = intake.InvoiceMatcher(self.reader, full=self._full_reads)
            matches = matcher.match(vendor_ref, lines)
            unresolved = [m for m in matches if m.status == "unresolved"]
            if unresolved:
                raise RuleViolation("Refused: some lines don't match an item yet. " + " ".join(
                    f"Line {m.number}: {m.reason}" for m in unresolved[:10]) + " match_invoice_lines lists candidates.")
            invoice_day = iso_date(invoice_date, "invoice date") if invoice_date else None
            size_extras: dict = {}
            if incidentals and vendor_id is not None:
                sized = []
                for m in matches:
                    size = (size_of(m.values[1]) if m.status == "new_variant" and len(m.values) > 1
                            else size_of(fmt.text((m.item or {}).get("description"))) if m.item else None)
                    if not m.line.get("free"):  # a size upcharge goes on paid lines only
                        sized.append((m.number, size, int(m.line.get("quantity") or 0)))
                incidentals, size_extras, size_notes = allocate_size_upcharges(vendor_id, incidentals, sized, refuse=True)
                warnings += size_notes

            # 1. The purchase order.
            if order_id is not None:
                order = self._open_order(order_id)
                if str(order.get("vendorID")) != vendor_ref:
                    raise RuleViolation(f"Refused: purchase order {order_id} is for another vendor.")
                order_ref, on_po = str(int(order_id)), self._order_lines(order_id)
                ref = rules.clean(invoice_number)
                if ref and ref.lower() != (fmt.text(order.get("refNum")) or "").lower():
                    warnings.append(f"PO {order_id}'s reference is {fmt.text(order.get('refNum')) or 'blank'}; this "
                                    f"document's number is {ref}.")
                po_text = f"purchase order {order_id}"
            else:
                if new_vendor is not None:  # a new vendor has no POs yet, so its reference can't be taken
                    ref = rules.clean(invoice_number)
                    if not ref:
                        raise RuleViolation("Refused: give the invoice or order number (invoice_number).")
                    costs, parts = self._order_costs(ship_cost, other_cost, incidentals)
                    body = {"vendorID": vendor_ref, "shopID": self._single_shop(), "refNum": ref, **costs,
                            "shippingCostMethod": self.DEFAULT_SHIPPING_SPLIT, "discountMethod": self.DEFAULT_DISCOUNT_SPLIT}
                else:
                    body, _, parts = self._new_order(vendor_id, invoice_number, ship_cost, other_cost, incidentals)
                requests.append(PlannedRequest(f"create a PO for {vendor_name}, ref {body['refNum']} ({', '.join(parts)})",
                                               "POST", "Order.json", body, creates="order"))
                order, order_ref, on_po = {}, new_ref("order"), []
                po_text = f"the new purchase order (ref {body['refNum']})"

            # 2. Each item once per invoice.
            seen: dict[tuple, int] = {}
            for m in matches:
                if m.status == "existing":
                    key = ("item", str(m.item.get("itemID")))
                elif m.status == "new_variant":
                    key = ("variant", str(m.matrix.get("itemMatrixID")), *(v.lower() for v in m.values))
                else:
                    key = ("new", rules.clean((m.line.get("new_item") or {}).get("description")).lower())
                if key in seen:
                    raise RuleViolation(f"Refused: lines {seen[key]} and {m.number} are the same item. Combine them "
                                        "into one line.")
                seen[key] = m.number

            # 3. New items: variants (checked per matrix, like add_matrix_variants) and standalone items.
            new_matches = [m for m in matches if m.status != "existing"]
            given_skus = [m.line.get("custom_sku") or (m.line.get("new_item") or {}).get("custom_sku")
                          for m in new_matches]
            if not new_matches:  # nothing is created, so no SKU is picked or checked
                skus = SkuAllocator([], [])
            elif self._full_reads or any(m.status == "new_item" for m in matches):  # descriptions are checked too
                skus = self._sku_allocator(given_skus)
            else:
                skus = self._sku_allocator_targeted(given_skus)
            matrix_info: dict[str, tuple[dict, str, list[str]]] = {}  # matrix, description, tags new items take
            for mid in dict.fromkeys(str(m.matrix.get("itemMatrixID")) for m in matches if m.status == "new_variant"):
                matrix, matrix_desc, garment, slots = self._target_matrix(mid)
                group = [m for m in matches if m.status == "new_variant" and str(m.matrix.get("itemMatrixID")) == mid]
                # m.values are already by slot; color/size/fit stand for slots 1/2/3 in any set.
                combos = [self._clean_values({"color": m.values[0], "size": m.values[1], "fit": m.values[2]},
                                             f"line {m.number}", slots) for m in group]
                children = self._check_matrix_values(mid, matrix, garment, combos, warnings, slots)
                matrix_info[mid] = (matrix, matrix_desc, self._sibling_tags(children, warnings))
            tax = self._tax_fields(warnings) if any(m.status == "new_item" for m in matches) else {}
            taken_desc = self._active_descriptions(skus)
            matrices = self._all_matrices() if any(m.status == "new_item" for m in matches) else []

            item_refs: dict[int, str] = {}
            costs: dict[int, tuple[int, str]] = {}
            numbers_saved = costs_updated = 0
            for m in matches:
                qty = quantity(m.line.get("quantity"), f"line {m.number} quantity")
                cost = line_cost(m.line, f"line {m.number} unit cost")
                costs[m.number] = (qty, cost)
                free = bool(m.line.get("free"))
                # A free line's items keep (or, when new, get) a real default cost; only the PO line is 0.
                item_cost = cost
                number = rules.clean(m.line.get("vendor_number"))
                save_number = False
                if save_vendor_numbers and number and not m.vendor_number_known:
                    try:
                        self._check_vendor_number(vendor_ref, number, m.item, matcher.items)
                        save_number = True
                    except RuleViolation as e:
                        warnings.append(f"Line {m.number}: vendor number not saved. {str(e).removeprefix('Refused: ')}")
                upc = rules.clean(m.line.get("upc"))
                if m.status == "new_variant":
                    matrix, matrix_desc, tags = matrix_info[str(m.matrix.get("itemMatrixID"))]
                    if free:
                        if not fmt.number(matrix.get("defaultCost")):
                            raise RuleViolation(f"Refused: line {m.number} is free and a new item in matrix "
                                                f"{matrix.get('itemMatrixID')} '{matrix_desc}', which has no default "
                                                "cost to give it. Set the matrix's default cost first.")
                        item_cost = money(matrix.get("defaultCost"), "the matrix's default cost")
                        warnings.append(f"Line {m.number}: free; the new item gets the matrix's default cost "
                                        f"{item_cost}, and its PO line is 0.00.")
                    if m.line.get("price") is None:
                        raise RuleViolation(f"Refused: line {m.number} is a new item in matrix "
                                            f"{matrix.get('itemMatrixID')} '{matrix_desc}': give its selling price.")
                    body = self._variant_body(matrix, matrix_desc, m.values, skus.take(m.line.get("custom_sku")), item_cost,
                                              money(m.line["price"], f"line {m.number} price"),
                                              rules.check_upc(upc) if upc else None, tags)
                elif m.status == "new_item":
                    if free:
                        raise RuleViolation(f"Refused: line {m.number} is free and a new item, which would get no "
                                            "default cost. Create the item first (create_items, with its usual "
                                            "cost), then enter the line as free.")
                    entry = {**m.line["new_item"], "cost": m.line.get("unit_cost"), "vendor_ref": vendor_ref}
                    entry["custom_sku"] = entry.get("custom_sku") or m.line.get("custom_sku")
                    entry["upc"] = entry.get("upc") or upc
                    if rules.clean(entry.get("new_brand")):
                        entry["brand_ref"] = brand_refs[rules.name_key(entry["new_brand"])]
                    body, _ = self._standalone_item(entry, skus, tax, taken_desc, matrices, warnings)
                else:
                    item = m.item
                    desc = fmt.text(item.get("description")) or ""
                    rules.check_three_piece_spelling(desc)
                    if rules.is_boys(desc):  # existing items: received, never created
                        warnings.append(f"Line {m.number}: " + rules.sell_through_note(item_label(item)))
                    item_refs[m.number] = str(item.get("itemID"))
                    has = fmt.text(item.get("upc"))
                    if upc and not has:
                        warnings.append(f"Line {m.number}: {item_label(item)} has no UPC; set_upcs can save {upc}.")
                    elif upc and has != upc.replace(" ", "").replace("-", ""):
                        warnings.append(f"Line {m.number}: the document's UPC {upc} differs from {item_label(item)}'s "
                                        f"{has}. Check the box.")
                    # Standing rule (docs/inventory-structure.md §11.2): the default cost follows the latest
                    # invoice. One PUT carries it with the vendor number when both change.
                    item_body, item_changes = {}, []
                    current_cost = fmt.number(item.get("defaultCost"))
                    if free:
                        warnings.append(f"Line {m.number}: free; {item_label(item)} keeps its default cost "
                                        f"{item.get('defaultCost') or '(none)'} and its PO line is 0.00. Checked in, "
                                        "these units lower the item's average cost.")
                    elif current_cost is None or abs(current_cost - float(cost)) > 0.001:
                        item_body["defaultCost"] = cost
                        item_changes.append(f"default cost {item.get('defaultCost') or '(none)'} -> {cost}")
                        costs_updated += 1
                    if save_number:
                        numbers_saved += 1
                        item_body["ItemVendorNums"] = self._vendor_numbers_body(item, vendor_ref, number,
                                                                                None if free else cost)
                        item_changes.append(f"save vendor number {number}")
                    # Standing rule: Manufacturer SKU = the vendor's style-color code.
                    if number and self._manufacturer_sku(item, number):
                        old_mfr = fmt.text(item.get("manufacturerSku"))
                        item_body["manufacturerSku"] = number
                        item_changes.append(f"Manufacturer SKU {old_mfr or '(none)'} -> {number}")
                    if item_body:
                        requests.append(PlannedRequest(
                            f"line {m.number}: {item_label(item)}: " + "; ".join(item_changes), "PUT",
                            f"Item/{item.get('itemID')}.json", item_body))
                    if not fmt.text(item.get("customSku")):
                        warnings.append(f"Line {m.number}: {item_label(item)} has no custom SKU (assign_custom_skus).")
                    if not fmt.ref_id(item.get("itemMatrixID")):
                        warnings.append(f"Line {m.number}: {item_label(item)} is not in a matrix (a catch-all item?).")
                    qoh = fmt.total_qoh(item)
                    if qoh is not None and qoh < 0:
                        warnings.append(f"Line {m.number}: {item_label(item)} has negative stock ({qoh}); after check-in "
                                        f"it would be {qoh + qty}.")
                    continue
                if save_number:
                    numbers_saved += 1
                    body["ItemVendorNums"] = self._vendor_numbers_body(None, vendor_ref, number, item_cost)
                if number:
                    body["manufacturerSku"] = number  # standing rule: the vendor's style-color code
                name = f"item:{m.number}"
                requests.append(PlannedRequest(
                    f"line {m.number}: create '{body['description']}' (SKU {body['customSku']}, cost {item_cost}, price "
                    f"{body['Prices']['ItemPrice'][0]['amount']})", "POST", "Item.json", body, creates=name))
                item_refs[m.number] = new_ref(name)
            new_upcs = [r.body["upc"] for r in requests if r.path == "Item.json" and r.body.get("upc")]
            if new_upcs:
                self._check_upcs_free([(None, u) for u in new_upcs], matcher.items if matcher.full else None)

            # 4. The PO lines: what arrived, at the invoice's unit cost.
            units, total = 0, 0.0
            for m in matches:
                qty, cost = costs[m.number]
                if m.number in size_extras:  # the vendor's size upcharge is on this line's cost (not the item's default)
                    cost = money(float(cost) + size_extras[m.number], f"line {m.number} cost with its size upcharge")
                units += qty
                total += qty * float(cost)
                item_ref = item_refs[m.number]
                existing = [line for line in on_po if str(line.get("itemID")) == item_ref]
                if len(existing) > 1:
                    raise RuleViolation(f"Refused: line {m.number}'s item is on {len(existing)} lines of {po_text}.")
                if existing and replace:
                    # The document is the PO's whole content: the line becomes exactly what the document says.
                    line = existing[0]
                    ordered = fmt.integer(line.get("quantity")) or 0
                    received = fmt.integer(line.get("numReceived")) or 0
                    if fmt.integer(line.get("checkedIn")) or 0:
                        raise RuleViolation(f"Refused: PO line {line.get('orderLineID')} ({item_label(m.item)}) has "
                                            "goods checked in; a PO that has been checked in is not re-entered.")
                    body, changes = {}, []
                    if ordered != qty:
                        body["quantity"] = str(qty)
                        changes.append(f"ordered {ordered} -> {qty}")
                    if received != qty:
                        body["numReceived"] = str(qty)
                        changes.append(f"received {received} -> {qty}")
                    if abs(float(cost) - (fmt.number(line.get("originalPrice") or line.get("price")) or 0)) > 0.001:
                        body.update(price=cost, originalPrice=cost)
                        changes.append(f"unit cost {line.get('originalPrice')} -> {cost}")
                    if body:
                        requests.append(PlannedRequest(f"line {m.number}: PO line {line.get('orderLineID')}: "
                                                       + "; ".join(changes), "PUT",
                                                       f"OrderLine/{line.get('orderLineID')}.json", body))
                elif existing:
                    line = existing[0]
                    ordered = fmt.integer(line.get("quantity")) or 0
                    received = fmt.integer(line.get("numReceived")) or 0
                    checked_in = fmt.integer(line.get("checkedIn")) or 0
                    body, changes = {}, []
                    if mark_received:
                        body["numReceived"] = str(received + qty)
                        changes.append(f"received {received} -> {received + qty}")
                        if checked_in + received + qty > ordered:
                            body["quantity"] = str(checked_in + received + qty)
                            changes.append(f"ordered {ordered} -> {checked_in + received + qty}")
                            warnings.append(f"Line {m.number}: more arrived than was ordered on PO line "
                                            f"{line.get('orderLineID')}; its quantity is raised to match.")
                    if abs(float(cost) - (fmt.number(line.get("originalPrice") or line.get("price")) or 0)) > 0.001:
                        if checked_in:
                            warnings.append(f"Line {m.number}: the invoice cost {cost} differs from the PO's "
                                            f"{line.get('originalPrice')}, but some were already checked in; not changed.")
                        else:
                            body.update(price=cost, originalPrice=cost)
                            changes.append(f"unit cost {line.get('originalPrice')} -> {cost}")
                    if body:
                        requests.append(PlannedRequest(f"line {m.number}: PO line {line.get('orderLineID')}: "
                                                       + "; ".join(changes), "PUT",
                                                       f"OrderLine/{line.get('orderLineID')}.json", body))
                else:
                    requests.append(PlannedRequest(
                        f"line {m.number}: add {qty} x " + (item_label(m.item) if m.item else f"new item {item_ref}")
                        + f" at {cost}" + (" (free)" if m.line.get("free") else "")
                        + (", received" if mark_received else ""), "POST", "OrderLine.json",
                        {"orderID": order_ref, "itemID": item_ref, "quantity": str(qty), "price": cost,
                         "originalPrice": cost, "numReceived": str(qty) if mark_received else "0"}))
            if replace:  # lines the document no longer has are removed (their values go to the write log)
                invoiced = set(item_refs.values())
                gone = [line for line in on_po if str(line.get("itemID")) not in invoiced]
                gone_items = self._items_by_id([str(line.get("itemID")) for line in gone]) if gone else {}
                for line in gone:
                    item = gone_items.get(str(line.get("itemID"))) or {"itemID": line.get("itemID")}
                    if fmt.integer(line.get("checkedIn")) or 0:
                        raise RuleViolation(f"Refused: PO line {line.get('orderLineID')} ({item_label(item)}) has goods "
                                            "checked in; a PO that has been checked in is not re-entered.")
                    before = {k: line.get(k) for k in ("orderLineID", "orderID", "itemID", "quantity", "price",
                                                       "originalPrice", "numReceived", "checkedIn")}
                    requests.append(PlannedRequest(f"remove PO line {line.get('orderLineID')}: "
                                                   f"{fmt.integer(line.get('quantity'))} x {item_label(item)} at "
                                                   f"{line.get('price')} (not on the document now)", "DELETE",
                                                   f"OrderLine/{line.get('orderLineID')}.json", None, before=before))
                if gone:
                    warnings.append(f"{len(gone)} line(s) on {po_text} are removed: the document no longer has them. "
                                    "Lightspeed deletes PO lines for good; their values are saved in the write log.")
            elif order_id is not None:
                invoiced = set(item_refs.values())
                missing = [line for line in on_po if str(line.get("itemID")) not in invoiced
                           and (fmt.integer(line.get("quantity")) or 0) > (fmt.integer(line.get("checkedIn")) or 0)
                           + (fmt.integer(line.get("numReceived")) or 0)]
                if missing:
                    warnings.append(f"{len(missing)} line(s) on {po_text} are not on this document (still to come?).")

            # 5. The PO's own fields: costs on an existing PO, ordered date, Check In.
            header: dict = {}
            if order_id is not None:
                header, _ = self._order_costs(ship_cost, other_cost, incidentals, order)
            if invoice_day and not fmt.date(order.get("orderedDate")):
                header["orderedDate"] = invoice_day
            if mark_received and not fmt.date(order.get("receivedDate")):
                header["receivedDate"] = date.today().isoformat()
            if header:
                requests.append(PlannedRequest(f"{po_text}: " + ", ".join(f"{k} {v}" for k, v in header.items()), "PUT",
                                               f"Order/{order_ref}.json", header))
            new_order_body = next((r.body for r in requests if r.method == "POST" and r.path == "Order.json"), {})
            split_onto_lines(requests, {**order, **new_order_body, **header}, on_po, warnings, order_ref)

            counts = {s: sum(1 for m in matches if m.status == s) for s in ("existing", "new_variant", "new_item")}
            created_first = ([f"the new vendor '{vendor_name}'"] if new_vendor is not None else []) + (
                [f"{len(brand_refs)} new brand(s)"] if brand_refs else [])
            summary = (("Creates " + " and ".join(created_first) + " first. " if created_first else "")
                       + f"{vendor_name} document {rules.clean(invoice_number) or '-'}: {len(matches)} line(s), {units} "
                       f"unit(s), {total:.2f} at cost, on {po_text}. Existing items: {counts['existing']}; new items in "
                       f"a matrix: {counts['new_variant']}; new items outside a matrix: {counts['new_item']}"
                       f"{skus.picked_note()}; vendor numbers saved: {numbers_saved}; default costs set to the invoice cost: "
                       f"{costs_updated}. "
                       + ("Every line is marked received. " if mark_received else "Nothing is marked received. ")
                       + "Prices of existing items are not touched.")
            after = (f"Stock does NOT change yet. In Lightspeed, open {po_text}: it is in Check In with the received "
                     "quantities filled in. Check them against the goods, click Add Received To Inventory, then "
                     "Finished. Lightspeed's API has no call for that step. Shipping is spread onto the lines by the "
                     "PO's own setting." if mark_received else
                     f"Nothing is received. When the goods arrive, run this again with mark_received=true for {po_text}.")
            return Plan("intake_invoice", summary, requests, warnings, after, max_requests=4 * MAX_INVOICE_LINES)

        if _plan_only:  # intake_invoices: the plan itself, built against Lightspeed as it is now
            return build()
        return self._run("intake_invoice", dry_run, confirm_code, build)

    # ---- 10b. many invoices from a file, one approval -------------------------------------------------

    @staticmethod
    def _intake_file(path: str) -> tuple[list[dict], str]:
        file = Path(path)
        if file.suffix.lower() != ".json" or not file.is_file():
            raise RuleViolation(f"Refused: {path} is not a .json file on this computer.")
        raw = file.read_bytes()
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise RuleViolation(f"Refused: {path} is not valid JSON ({e}).") from None
        if not isinstance(data, list) or not data or not all(isinstance(d, dict) for d in data):
            raise RuleViolation("Refused: the file must hold a list of invoices, each an object of intake_invoice's "
                                "arguments.")
        for number, invoice in enumerate(data, 1):
            extra = sorted(set(invoice) - INTAKE_FILE_KEYS)
            if extra:
                raise RuleViolation(f"Refused: invoice {number} in the file has fields intake_invoices doesn't take: "
                                    f"{', '.join(extra)}. New vendors go through intake_invoice.")
            if invoice.get("vendor_id") is None or not rules.clean(invoice.get("invoice_number")):
                raise RuleViolation(f"Refused: invoice {number} in the file needs vendor_id and invoice_number.")
            if not isinstance(invoice.get("lines"), list) or not invoice["lines"]:
                raise RuleViolation(f"Refused: invoice {number} in the file has no lines.")
            if any(isinstance(line, dict) and rules.clean((line.get("new_item") or {}).get("new_brand"))
                   for line in invoice["lines"]):
                raise RuleViolation(f"Refused: invoice {number} in the file creates a brand (new_brand). Create the "
                                    "brand first (create_brand) and use its manufacturer_id.")
        return data, hashlib.sha256(raw).hexdigest()

    def _intake_signature(self, plan: Plan) -> dict:
        """What an invoice's plan does, independent of whether its items exist yet: the new PO, the PO's
        header, and each line as (item name, quantity, cost, received). An item another invoice in the same
        batch creates first is 'new' at the dry run and 'existing' when this invoice is sent; its name is the
        same either way, so the signature is too."""
        new_names = {r.creates: fmt.text((r.body or {}).get("description")) for r in plan.requests
                     if r.method == "POST" and r.path == "Item.json" and r.creates}
        line_bodies = [r.body for r in plan.requests if r.method == "POST" and r.path == "OrderLine.json"]
        existing = [str(b.get("itemID")) for b in line_bodies if not NEW_REF.fullmatch(str(b.get("itemID")))]
        names = {k: fmt.text(v.get("description")) for k, v in self._items_by_id(existing).items()} if existing else {}
        lines = []
        for body in line_bodies:
            ref = str(body.get("itemID"))
            m = NEW_REF.fullmatch(ref)
            lines.append([new_names.get(m.group(1)) if m else names.get(ref, f"item {ref}"), body.get("quantity"),
                          body.get("price"), body.get("numReceived")])
        edits = sorted(([r.method, r.path, r.body] for r in plan.requests
                        if r.path.startswith("OrderLine/") and r.method in ("PUT", "DELETE")),
                       key=lambda x: json.dumps(x, default=str))
        return {"order": [r.body for r in plan.requests if r.method == "POST" and r.path == "Order.json"],
                "header": [r.body for r in plan.requests if r.method == "PUT" and r.path.startswith("Order/")],
                "lines": sorted(lines, key=lambda x: json.dumps(x, default=str)),
                "edits": edits,
                "new_items": sorted(n for n in new_names.values() if n)}

    @staticmethod
    def _signature_core(sig: dict) -> dict:
        return {k: sig.get(k) for k in ("order", "header", "lines", "edits")}

    def _intake_batch(self, data: list[dict], first: int, count: int) -> list[dict]:
        chosen = data[first - 1:first - 1 + count]
        if first < 1 or not chosen:
            raise RuleViolation(f"Refused: the file has {len(data)} invoice(s); nothing at position {first}.")
        entries, problems = [], []
        for number, invoice in enumerate(chosen, first):
            ref = rules.clean(invoice.get("invoice_number"))
            if invoice.get("order_id") is not None:  # re-entered onto its own PO: the PO must carry this number
                order = self._get_record(f"Order/{int(invoice['order_id'])}.json", "Order") or {}
                if (fmt.text(order.get("refNum")) or "").lower() != ref.lower():
                    problems.append(f"#{number} ({ref}): purchase order {invoice['order_id']} has reference "
                                    f"{fmt.text(order.get('refNum')) or 'blank'}, not {ref}.")
                    continue
                taken = None
            else:
                taken = self._ref_taken(invoice["vendor_id"], ref)
            if taken:
                entries.append({"n": number, "invoice": ref, "skip": f"already purchase order {taken.get('orderID')}"})
                continue
            try:
                plan = self.intake_invoice(**invoice, _plan_only=True)
            except RuleViolation as e:
                problems.append(f"#{number} ({ref}): {e}")
                continue
            if len(plan.requests) > plan.max_requests:
                problems.append(f"#{number} ({ref}): {len(plan.requests)} requests; the limit is {plan.max_requests}.")
                continue
            for r in plan.requests:
                self.writes.check("intake_invoice", r.method, NEW_REF.sub("0", r.path), r.body)
            invoice_lines = invoice.get("lines") or []
            entries.append({"n": number, "invoice": ref, "date": invoice.get("invoice_date"), "plan": plan,
                            "sig": self._intake_signature(plan), "line_count": len(invoice_lines),
                            "units": sum(int(line.get("quantity") or 0) for line in invoice_lines),
                            "cost": sum(int(line.get("quantity") or 0) * float(line.get("unit_cost") or 0)
                                        for line in invoice_lines)})
        if problems:
            raise RuleViolation("Refused: some invoices can't be entered as they are. " + " ".join(problems[:10])
                                + (f" ({len(problems) - 10} more)" if len(problems) > 10 else ""))
        return entries

    @staticmethod
    def _batch_code(digest: str, first: int, count: int, entries: list[dict]) -> str:
        canonical = json.dumps(["intake_invoices", digest, first, count,
                                [[e["invoice"], e.get("skip"),
                                  InventoryWriter._signature_core(e["sig"]) if "sig" in e else None] for e in entries]],
                               sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:10]

    def intake_invoices(self, path: str, first: int = 1, count: int = 20, dry_run: bool = True,
                        confirm_code: str | None = None, normalize=None) -> dict:
        """intake_invoice for many invoices from a JSON file, in one approval. The dry run builds every
        invoice's plan against Lightspeed as it is now, writes all of them to a plan file beside the
        input, and returns a short summary per invoice and one confirm code. Invoices whose reference
        is already a PO for the vendor are skipped. When sent, each invoice's plan is rebuilt just
        before it goes (items an earlier invoice created are now existing), checked to do the same
        thing as at the dry run, and sent; it stops at the first difference or failure. Progress goes
        to a result file beside the input as well as the write log."""
        if not dry_run:
            self.writes.switch.require_on()
            if not (confirm_code or "").strip():
                raise WriteRefused("Refused: intake_invoices with dry_run=false needs the confirm_code from a dry run "
                                   "of this exact batch, after the user has approved it. Nothing was sent.")
        if not 1 <= int(count) <= MAX_BATCH_INVOICES:
            raise RuleViolation(f"Refused: count must be 1 to {MAX_BATCH_INVOICES}.")
        data, digest = self._intake_file(path)
        if normalize is not None:  # the server checks each invoice's lines as intake_invoice's own arguments
            try:
                data = [normalize(invoice) for invoice in data]
            except ValueError as e:
                raise RuleViolation(f"Refused: the file has an invoice intake_invoice wouldn't take: {e}") from None
        last = int(first) + len(data[int(first) - 1:int(first) - 1 + int(count)]) - 1
        stem = Path(path).with_suffix("")
        plan_file, result_file = Path(f"{stem} plan {first}-{last}.json"), Path(f"{stem} result {first}-{last}.json")
        cache = BatchReadCache(self.client)
        batch = InventoryWriter(InventoryReader(cache), self.writes)  # its own reads; the shared writer is untouched
        batch._full_reads = bool(dry_run)  # the send plans each invoice afresh with targeted reads
        if not dry_run:
            # The dry run's plan file holds what each invoice was checked to do. The code is rebuilt from it, so
            # an edited plan file, an edited invoice file or a different range doesn't match the approval.
            entries = self._approved_entries(plan_file, digest, int(first), int(count), confirm_code.strip())
            return batch._batch_send(data, entries, confirm_code.strip(), result_file, cache)
        # A long batch outlasts the chat's wait, so what the chat would see is also written to files.
        refused_file = Path(f"{stem} refused {first}-{last}.json")
        try:
            entries = batch._intake_batch(data, int(first), int(count))
        except RuleViolation as e:
            refused_file.write_text(json.dumps({"refused": str(e), "at": datetime.now().isoformat(timespec="seconds")},
                                               indent=1, ensure_ascii=False), encoding="utf-8")
            raise
        refused_file.unlink(missing_ok=True)
        code = self._batch_code(digest, int(first), int(count), entries)
        return self._batch_dry_run(entries, code, plan_file, path, digest, int(first), int(count))

    def _approved_entries(self, plan_file: Path, digest: str, first: int, count: int, code: str) -> list[dict]:
        def refuse(why: str):
            raise WriteRefused(f"Refused: {why} Nothing was sent. Run the dry run again and show the user the new "
                               "summary.")
        try:
            saved = json.loads(plan_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            refuse(f"there is no readable dry-run plan file for this batch ({plan_file.name}).")
        if saved.get("confirm_code") != code:
            refuse(f"confirm_code '{code}' is not the one in this batch's plan file ('{saved.get('confirm_code')}').")
        entries = saved.get("entries")
        if saved.get("file_sha256") != digest or not isinstance(entries, list):
            refuse("the invoice file changed since the dry run.")
        if self._batch_code(digest, first, count, entries) != code:
            refuse("the plan file doesn't match its confirm code.")
        return entries

    def _batch_dry_run(self, entries: list[dict], code: str, plan_file: Path, path: str, digest: str, first: int,
                       count: int) -> dict:
        detail, rows, new_items = [], [], {}
        for e in entries:
            if "skip" in e:
                rows.append({"n": e["n"], "invoice": e["invoice"], "skipped": e["skip"]})
                continue
            plan, sig = e["plan"], e["sig"]
            units, cost = e["units"], e["cost"]  # the document's own lines (a re-entry edits PO lines instead)
            for name in sig["new_items"]:
                new_items.setdefault(name, e["invoice"])
            rows.append(fmt.prune({"n": e["n"], "invoice": e["invoice"], "date": e["date"], "lines": e["line_count"],
                                   "units": units, "cost": round(cost, 2), "requests": len(plan.requests),
                                   "new_items": len(sig["new_items"]), "warnings": plan.warnings}))
            detail.append({"n": e["n"], "invoice": e["invoice"], "summary": plan.summary, "warnings": plan.warnings,
                           "requests": [{"does": r.label, "method": r.method, "path": r.path, "body": r.body}
                                        for r in plan.requests]})
        writes_on = self.writes.switch.is_on()
        sent = [r for r in rows if "skipped" not in r]
        result = fmt.prune({
            "dry_run": True,
            "nothing_sent": "This was a dry run. Nothing was sent to Lightspeed.",
            "summary": (f"Enter {len(sent)} invoice(s) from {path} as purchase orders in Check In "
                        f"({sum(r['units'] for r in sent)} unit(s), {sum(r['cost'] for r in sent):.2f} at cost, "
                        f"{sum(r['requests'] for r in sent)} request(s)); {len(rows) - len(sent)} skipped. "
                        f"{len(new_items)} new item(s) in all, each created once by the first invoice that has it."),
            "invoices": rows,
            "new_items": sorted(new_items)[:30] + ([f"... {len(new_items) - 30} more in the plan file"]
                                                   if len(new_items) > 30 else []),
            "plan_file": str(plan_file),
            "confirm_code": code,
            "writes_enabled": writes_on,
            "how_to_apply": ("Show the user the summary, the per-invoice rows and warnings, and where the plan file is. "
                             "Only if the user approves this batch in chat, call intake_invoices again with the same "
                             f"arguments plus dry_run=false and confirm_code=\"{code}\". The send can take minutes; "
                             "follow it in the result file or the write log."
                             + ("" if writes_on else " Writes are currently turned off on this computer.")),
        })
        saved_entries = [{k: e[k] for k in ("n", "invoice", "skip", "sig") if k in e} for e in entries]
        plan_file.write_text(json.dumps({"confirm_code": code, "file_sha256": digest, "first": first, "count": count,
                                         "entries": saved_entries, "result": result, "invoices": detail},
                                        indent=1, ensure_ascii=False, default=str), encoding="utf-8")
        return result

    def _batch_send(self, data: list[dict], entries: list[dict], code: str, result_file: Path,
                    cache: BatchReadCache | None = None) -> dict:
        results = []

        def save(finished: bool, note: str | None = None) -> dict:
            out = fmt.prune({"dry_run": False, "finished": finished, "batch_confirm_code": code, "invoices": results,
                             "note": note, "result_file": str(result_file),
                             "write_log": str(self.writes.write_log.path),
                             "after": "Stock does NOT change yet. Each PO is in Check In: check it against the goods, "
                                      "click Add Received To Inventory, then Finished."})
            result_file.write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
            return out

        try:
            for e in entries:
                if "skip" in e:
                    results.append({"n": e["n"], "invoice": e["invoice"], "skipped": e["skip"]})
                    continue
                invoice = data[e["n"] - 1]
                if cache is not None:
                    cache.clear()  # this invoice is planned against Lightspeed as it is now
                try:
                    plan = self.intake_invoice(**invoice, _plan_only=True)
                    if len(plan.requests) > plan.max_requests:
                        raise RuleViolation(f"{len(plan.requests)} requests; the limit is {plan.max_requests}.")
                except Exception as error:  # noqa: BLE001 - recorded, then the batch stops
                    results.append({"n": e["n"], "invoice": e["invoice"],
                                    "stopped": f"its plan could not be rebuilt; not sent: {error}"})
                    return save(False, "Stopped before this invoice; invoices above it were entered.")
                if self._signature_core(self._intake_signature(plan)) != self._signature_core(e["sig"]):
                    results.append({"n": e["n"], "invoice": e["invoice"], "stopped": "its plan changed since the dry "
                                    "run (other than items created earlier in this batch); not sent"})
                    return save(False, "Stopped before this invoice; invoices above it were entered.")
                for r in plan.requests:
                    self.writes.check("intake_invoice", r.method, NEW_REF.sub("0", r.path), r.body)
                try:
                    out = self._send_plan(plan, plan.confirm_code())
                except Exception as error:  # noqa: BLE001 - recorded, then the batch stops
                    results.append({"n": e["n"], "invoice": e["invoice"], "failed": str(error)})
                    return save(False, "Stopped at an error while sending this invoice; check its PO in Lightspeed.")
                row = {"n": e["n"], "invoice": e["invoice"], "finished": out.get("finished"),
                       "order_id": (out.get("created") or {}).get("order"), "requests": len(out.get("done") or [])}
                if not out.get("finished"):
                    row["failed"] = out.get("failed")
                    results.append(row)
                    return save(False, "Stopped at the first failure; check this invoice's PO in Lightspeed.")
                results.append(row)
                save(False, "Still sending...")
                self.reader.forget_cached()  # the next invoice sees what this one created
            return save(True)
        finally:
            self.reader.forget_cached()

    # ---- 10b. many new variants from a file ---------------------------------------------------------

    def _variants_file(self, path: str) -> tuple[list[dict], str]:
        file = Path(path)
        if file.suffix.lower() != ".json" or not file.is_file():
            raise RuleViolation(f"Refused: {path} is not a .json file on this computer.")
        raw = file.read_bytes()
        try:
            data = json.loads(raw)
        except ValueError as e:
            raise RuleViolation(f"Refused: {path} is not valid JSON ({e}).") from None
        if not isinstance(data, list) or not data or not all(isinstance(d, dict) for d in data):
            raise RuleViolation("Refused: the file must hold a list of groups, each {matrix_id, price, cost, variants}.")
        for n, g in enumerate(data, 1):
            extra = sorted(set(g) - {"matrix_id", "price", "cost", "variants"})
            if extra or g.get("matrix_id") is None or not isinstance(g.get("variants"), list) or not g["variants"]:
                raise RuleViolation(f"Refused: group {n} needs matrix_id, price, cost and a list of variants"
                                    + (f" (and has unknown fields {', '.join(extra)})" if extra else "") + ".")
            for v in g["variants"]:
                if not isinstance(v, dict) or set(v) - {"color", "size", "fit", "custom_sku", "upc", "values"}:
                    raise RuleViolation(f"Refused: group {n} has a variant that isn't "
                                        "{color, size, fit, custom_sku?, upc?}.")
        return data, hashlib.sha256(raw).hexdigest()

    def _variants_chunks(self, data: list[dict], progress=None) -> tuple[list[dict], list[str], dict]:
        """The file's groups as calls of at most MAX_REQUESTS_PER_CALL new variants, without the combinations
        each matrix already has (so a dry run after a partly sent file plans only the rest), each variant with
        its SKU (given, or the next free one). Returns (chunks, warnings, counts)."""
        chunks, warnings = [], []
        counts = {"listed": 0, "already_there": 0, "new": 0}
        seen: set[tuple] = set()
        pending: list[tuple[dict, list[dict]]] = []
        for n, g in enumerate(data, 1):
            if progress:
                progress(f"reading group {n} of {len(data)}")
            mid = int(g["matrix_id"])
            matrix, _, _, slots = self._target_matrix(mid)
            children, _ = self.client.get_all("Item.json", {
                "itemMatrixID": str(mid), "archived": "true",
                "load_relations": relations("ItemAttributes", "Tags", "TagRelations")})
            have = {tuple(v.lower() for v in intake.attribute_values(c)) for c in children}
            keep = []
            for v in g["variants"]:
                counts["listed"] += 1
                values, missing, unexpected = intake.resolve_values(v, slots)
                if missing or unexpected:
                    raise RuleViolation(f"Refused: group {n} (matrix {mid}) has a variant without "
                                        f"{', '.join(missing or unexpected)}.")
                key = tuple(x.lower() for x in values)
                if (mid, key) in seen:
                    raise RuleViolation(f"Refused: matrix {mid} {' / '.join(values)} is listed twice in the file.")
                seen.add((mid, key))
                if key in have:
                    counts["already_there"] += 1
                    continue
                keep.append(v)
            if keep:
                pending.append((g, keep))
        given = [rules.clean(v.get("custom_sku")) for _, vs in pending for v in vs if rules.clean(v.get("custom_sku"))]
        if given:
            raise RuleViolation("Refused: leave custom_sku out of the file; the tool picks the next free SKUs "
                                "(so they can be checked in one read).")
        skus = self._sku_allocator_targeted([])
        for g, keep in pending:
            for start in range(0, len(keep), MAX_REQUESTS_PER_CALL):
                part = [{**v, "custom_sku": skus.take(None)} for v in keep[start:start + MAX_REQUESTS_PER_CALL]]
                chunks.append({"matrix_id": int(g["matrix_id"]), "price": g["price"], "cost": g["cost"],
                               "variants": part})
                counts["new"] += len(part)
        return chunks, warnings, counts

    def _variants_skus_free(self, skus: list[str]) -> None:
        """Every SKU above the lowest one given, read once: refuse any of ours already on an item."""
        if not skus:
            return
        low = f"{int(min(skus)) - 1:06d}"
        rows, _ = self.client.get_all("Item.json", {"customSku": f">,{low}", "archived": "true"})
        wanted = set(skus)
        taken = [r for r in rows if fmt.text(r.get("customSku")) in wanted]
        if taken:
            raise RuleViolation("Refused: custom SKU already in use: " + "; ".join(
                f"{fmt.text(r.get('customSku'))} by {item_label(r)}" for r in taken[:5]) + ". Run the dry run again.")

    @staticmethod
    def _variants_code(digest: str, codes: list[str]) -> str:
        canonical = json.dumps(["add_variants_from_file", digest, codes], separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:10]

    def add_variants_from_file(self, path: str, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """add_matrix_variants for a whole file of groups, in one approval. The dry run leaves out
        combinations a matrix already has, gives every new variant the next free SKU, builds each call's plan
        (the same checks as add_matrix_variants), writes them to '{file} plan.json' and returns a summary per
        matrix and one confirm code. The send reads the plan file, rebuilds each call just before it goes
        (it must do exactly what the dry run showed), sends it and records progress in '{file} result.json';
        it stops at the first difference or failure. A dry run after a partial send plans only the rest."""
        if not dry_run:
            self.writes.switch.require_on()
            if not (confirm_code or "").strip():
                raise WriteRefused("Refused: add_variants_from_file with dry_run=false needs the confirm_code from a "
                                   "dry run of this file, after the user has approved it. Nothing was sent.")
        data, digest = self._variants_file(path)
        stem = Path(path).with_suffix("")
        plan_file, result_file = Path(f"{stem} plan.json"), Path(f"{stem} result.json")
        if not dry_run:
            return self._variants_send(plan_file, result_file, digest, confirm_code.strip())
        # A long dry run outlasts the chat's wait: progress, and a refusal, are written to files too.
        progress_file, refused_file = Path(f"{stem} progress.json"), Path(f"{stem} refused.json")
        batch = InventoryWriter(InventoryReader(BatchReadCache(self.client)), self.writes)  # reads made once

        def progress(note: str) -> None:
            try:
                progress_file.write_text(json.dumps({"at": datetime.now().isoformat(timespec="seconds"),
                                                     "doing": note}), encoding="utf-8")
            except OSError:
                pass
        try:
            result = batch._variants_dry_run(data, digest, plan_file, progress)
        except RuleViolation as e:
            refused_file.write_text(json.dumps({"refused": str(e), "at": datetime.now().isoformat(timespec="seconds")},
                                               indent=1, ensure_ascii=False), encoding="utf-8")
            raise
        refused_file.unlink(missing_ok=True)
        progress_file.unlink(missing_ok=True)
        return result

    def _variants_dry_run(self, data: list[dict], digest: str, plan_file: Path, progress) -> dict:
        chunks, warnings, counts = self._variants_chunks(data, progress)
        progress("checking the new SKUs are free")
        self._variants_skus_free([v["custom_sku"] for c in chunks for v in c["variants"]])
        plans, rows = [], {}
        for n, c in enumerate(chunks, 1):
            progress(f"checking call {n} of {len(chunks)}")
            plan = self._variants_plan(c["matrix_id"], c["variants"], c["price"], c["cost"], skus_checked=True)
            plans.append(plan)
            row = rows.setdefault(c["matrix_id"], {"matrix_id": c["matrix_id"], "new": 0, "calls": 0,
                                                   "skus": [], "warnings": []})
            row["new"] += len(c["variants"])
            row["calls"] += 1
            row["skus"] += [v["custom_sku"] for v in c["variants"]]
            for w in plan.warnings:
                if w not in row["warnings"]:
                    row["warnings"].append(w)
        codes = [p.confirm_code() for p in plans]
        code = self._variants_code(digest, codes)
        matrices = []
        for row in rows.values():
            skus = row.pop("skus")
            row["skus"] = f"{skus[0]}-{skus[-1]}" if skus else None
            matrices.append(fmt.prune(row))
        writes_on = self.writes.switch.is_on()
        result = fmt.prune({
            "dry_run": True, "nothing_sent": "This was a dry run. Nothing was sent to Lightspeed.",
            "summary": (f"Create {counts['new']} new item(s) in {len(rows)} matrix(es), in {len(chunks)} call(s) of at "
                        f"most {MAX_REQUESTS_PER_CALL}. {counts['already_there']} of the {counts['listed']} listed "
                        "combinations already exist and are left out. Stock starts at 0; existing items and the "
                        "matrices are not changed."),
            "matrices": matrices, "warnings": warnings, "plan_file": str(plan_file), "confirm_code": code,
            "writes_enabled": writes_on,
            "how_to_apply": ("Show the user the summary and the per-matrix rows and warnings. Only if the user approves, "
                             f"call add_variants_from_file again with dry_run=false and confirm_code=\"{code}\". The "
                             "send can take a long time (about 1 s per item); follow it in the result file."),
        })
        plan_file.write_text(json.dumps({
            "confirm_code": code, "file_sha256": digest, "chunks": chunks, "codes": codes, "result": result,
            "requests": [[{"does": r.label, "body": r.body} for r in p.requests] for p in plans]},
            indent=1, ensure_ascii=False, default=str), encoding="utf-8")
        return result

    def _variants_send(self, plan_file: Path, result_file: Path, digest: str, code: str) -> dict:
        def refuse(why: str):
            raise WriteRefused(f"Refused: {why} Nothing was sent. Run the dry run again and show the user the new "
                               "summary.")
        try:
            saved = json.loads(plan_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            refuse(f"there is no readable dry-run plan file ({plan_file.name}).")
        if saved.get("confirm_code") != code:
            refuse(f"confirm_code '{code}' is not the one in the plan file ('{saved.get('confirm_code')}').")
        if saved.get("file_sha256") != digest:
            refuse("the variants file changed since the dry run.")
        chunks, codes = saved.get("chunks") or [], saved.get("codes") or []
        if self._variants_code(digest, codes) != code or len(chunks) != len(codes):
            refuse("the plan file doesn't match its confirm code.")
        results: list[dict] = []

        def save(finished: bool, note: str | None = None) -> dict:
            out = fmt.prune({"dry_run": False, "finished": finished, "confirm_code": code, "calls": results,
                             "created": sum(r.get("created", 0) for r in results), "note": note,
                             "result_file": str(result_file), "write_log": str(self.writes.write_log.path)})
            result_file.write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
            return out

        try:
            for n, (c, expected) in enumerate(zip(chunks, codes), 1):
                row = {"n": n, "matrix_id": c["matrix_id"], "variants": len(c["variants"])}
                try:
                    self._variants_skus_free([v["custom_sku"] for v in c["variants"]])
                    plan = self._variants_plan(c["matrix_id"], c["variants"], c["price"], c["cost"], skus_checked=True)
                except Exception as error:  # noqa: BLE001 - recorded, then the send stops
                    results.append({**row, "stopped": f"its plan could not be rebuilt; not sent: {error}"})
                    return save(False, "Stopped before this call; calls above it were sent.")
                if plan.confirm_code() != expected:
                    results.append({**row, "stopped": "it changed since the dry run; not sent"})
                    return save(False, "Stopped before this call; calls above it were sent.")
                for r in plan.requests:
                    self.writes.check("add_matrix_variants", r.method, NEW_REF.sub("0", r.path), r.body)
                try:
                    out = self._send_plan(plan, expected)
                except Exception as error:  # noqa: BLE001
                    results.append({**row, "failed": str(error)})
                    return save(False, "Stopped at an error in this call; check the write log.")
                row["created"] = len(out.get("done") or [])
                if not out.get("finished"):
                    results.append({**row, "failed": out.get("failed")})
                    return save(False, "Stopped at the first failure; a dry run now plans only what is left.")
                results.append(row)
                save(False, "Still sending...")
            return save(True)
        finally:
            self.reader.forget_cached()

    # ---- 11. update an existing matrix ----------------------------------------------------------------

    def update_matrix(
        self,
        matrix_id: int,
        description: str | None = None,
        category_id: int | None = None,
        manufacturer_id: int | None = None,
        vendor_id: int | None = None,
        default_cost: float | None = None,
        price: float | None = None,
        dry_run: bool = True,
        confirm_code: str | None = None,
    ) -> dict:
        """Lightspeed's Retail help splits a matrix's fields in two ("Creating matrixes"): Shared values
        (description, category, brand, vendor) are applied to every item in the matrix when it is saved,
        and Default values (price, cost) are only used for new items or the "Reset Items To Defaults"
        button. That split is not documented for the API, so the dry run spells out what each change
        would reach if it did cascade."""

        def build() -> Plan:
            matrix = self.reader._matrix_record(int(matrix_id))
            if matrix is None:
                raise RuleViolation(f"Refused: matrix {matrix_id} was not found (or can't be read).")
            if fmt.flag(matrix.get("archived")):
                raise RuleViolation(f"Refused: matrix {matrix_id} is archived.")
            current_desc = fmt.text(matrix.get("description")) or ""
            children, _ = self.client.get_all("Item.json", {
                "itemMatrixID": str(int(matrix_id)), "load_relations": relations("ItemAttributes")})
            n = len(children)
            body: dict = {}
            changes: list[str] = []
            warnings: list[str] = []

            # The matrix's garment type: what its (new) category holds, or failing that its description.
            new_category = category_id if category_id is not None else matrix.get("categoryID")
            category_path = self._category_path(int(new_category)) if fmt.ref_id(new_category) else ""
            if category_id is not None and str(int(category_id)) != str(matrix.get("categoryID")):
                held = rules.garment_for_category(self._active_category_path(category_id))
                if held:
                    try:
                        rules.check_matrix_attribute_set(self._attribute_set(matrix.get("itemAttributeSetID")), held)
                    except RuleViolation as e:
                        raise RuleViolation(f"{e} Category '{category_path}' holds {held.name} matrices, so this "
                                            "matrix can't move there.") from None
            if description is not None and rules.clean(description) != current_desc:
                desc = rules.check_plain_description(description, "matrix description")
                garment = rules.garment_of(desc, category_path)
                if garment is None:
                    raise RuleViolation(f"Refused: the matrix description '{desc}' doesn't say what garment it is "
                                        f"(e.g. '{desc} Suit'). Matrices are split by garment type.")
                if not rules.names_garment(garment, desc):
                    raise RuleViolation(f"Refused: the matrix is in category '{category_path}', which holds "
                                        f"{garment.name} matrices, so its description names the garment (one of: "
                                        f"{', '.join(garment.words)}), e.g. '{desc} {garment.words[0].title()}'.")
                matrices = self._all_matrices()
                names = [self._vendor_name(matrix.get("defaultVendorID"))]
                if fmt.ref_id(matrix.get("manufacturerID")):
                    m = self._get_record(f"Manufacturer/{matrix.get('manufacturerID')}.json", "Manufacturer") or {}
                    names.append(fmt.text(m.get("name")) or "")
                rules.check_not_split_by_color(desc, self._known_colors(matrices), names)
                for other in matrices:
                    if (str(other.get("itemMatrixID")) != str(matrix_id) and not fmt.flag(other.get("archived"))
                            and (fmt.text(other.get("description")) or "").lower() == desc.lower()):
                        raise RuleViolation(f"Refused: matrix {other.get('itemMatrixID')} is already called '{desc}'.")
                if desc != current_desc and not children:
                    body["description"] = desc
                    changes.append(f"description '{current_desc}' -> '{desc}'")
                    warnings.append("The matrix has no items, so no item is renamed.")
                elif desc != current_desc:
                    body["description"] = desc
                    changes.append(f"description '{current_desc}' -> '{desc}'")
                    examples = []
                    for child in children[:3]:
                        new_child = " ".join(p for p in (desc, *intake.attribute_values(child)) if p)
                        examples.append(f"'{fmt.text(child.get('description'))}' -> '{new_child}'")
                    custom = [c for c in children if fmt.text(c.get("description")) != " ".join(
                        p for p in (current_desc, *intake.attribute_values(c)) if p)]
                    warnings.append(f"Through the API, Lightspeed does not rename the matrix's {n} item(s) (seen "
                                    "2026-11-06): they keep their names until rename_matrix_items gives them "
                                    f"'<description> <color> <size> <fit>', e.g. " + "; ".join(examples) + "."
                                    + (f" {len(custom)} of them have a description that doesn't follow the pattern "
                                       "today." if custom else ""))

            for value, key, label, check in (
                    (category_id, "categoryID", "category", lambda v: self._active_category_path(v)),
                    (manufacturer_id, "manufacturerID", "brand (manufacturer)", self._manufacturer_name),
                    (vendor_id, "defaultVendorID", "vendor", lambda v: fmt.text(self._active_vendor(v).get("name")))):
                if value is None or str(int(value)) == str(matrix.get(key)):
                    continue
                name = check(value)
                body[key] = str(int(value))
                changes.append(f"{label} {matrix.get(key)} -> {int(value)} ({name})")
                differ = sum(1 for c in children if str(c.get(key)) != str(int(value)))
                warnings.append(f"Lightspeed applies the matrix's {label} to all {n} item(s); {differ} of them have a "
                                "different one today.")

            if default_cost is not None:
                cost = money(default_cost, "default cost")
                if abs(float(cost) - (fmt.number(matrix.get("defaultCost")) or 0)) > 0.001:
                    body["defaultCost"] = cost
                    changes.append(f"default cost {matrix.get('defaultCost')} -> {cost}")
            if price is not None:
                new_price = money(price, "price")
                levels = fmt.as_list((matrix.get("Prices") or {}).get("ItemPrice"))
                if abs(float(new_price) - (fmt.prices(matrix).get("Default") or 0)) > 0.001:
                    # Every level is sent back, only Default changed: an empty or missing level could blank it.
                    kept = [{k: p.get(k) for k in ("amount", "useTypeID", "useType")} for p in levels
                            if str(p.get("useTypeID")) != "1"]
                    body["Prices"] = {"ItemPrice": [{"amount": new_price, "useTypeID": "1", "useType": "Default"},
                                                    *kept]}
                    changes.append(f"Default price {fmt.prices(matrix).get('Default')} -> {new_price}")
            if "defaultCost" in body or "Prices" in body:
                # Every value sent, beside what the items hold today: a cascade would set all of them, not only
                # the one asked for.
                sent = [(fmt.text(p.get("useType")) or f"useType{p.get('useTypeID')}", fmt.number(p.get("amount")),
                         lambda c, t=fmt.text(p.get("useType")): fmt.prices(c).get(t))
                        for p in (body.get("Prices") or {}).get("ItemPrice", [])]
                if "defaultCost" in body:
                    sent.append(("default cost", fmt.number(body["defaultCost"]),
                                 lambda c: fmt.number(c.get("defaultCost"))))
                parts = []
                for label, value, held in sent:
                    today: dict[float | None, int] = {}
                    for c in children:
                        v = held(c)
                        today[v] = today.get(v, 0) + 1
                    differ = sum(count for v, count in today.items() if v is None or abs(v - (value or 0)) > 0.001)
                    spread = ", ".join(f"{count} at {v:.2f}" if v is not None else f"{count} with none"
                                       for v, count in sorted(today.items(), key=lambda s: -s[1]))
                    parts.append(f"{label} {value or 0:.2f} ({differ} of {n} differ today: {spread or 'no items'})")
                warnings.append("Lightspeed's help describes a matrix's prices and cost as defaults for new items "
                                "(existing items keep their own unless someone clicks Reset Items To Defaults). This "
                                "isn't documented for the API. If it did reach the items, they would get every value "
                                "sent, not only the one changed: " + "; ".join(parts) + "."
                                + (" Every price level is sent, because one left out might be blanked on the matrix."
                                   if "Prices" in body else ""))
            if not body:
                raise RuleViolation(f"Refused: nothing to change on matrix {matrix_id}.")

            summary = (f"Change matrix {matrix_id} '{current_desc}' ({n} active item(s)): " + "; ".join(changes) + ". "
                       "Its attribute set, attribute values and items' SKUs, stock and own prices are not sent.")
            after = ("Take a snapshot before (take_snapshot) and compare after (compare_snapshots): it shows exactly "
                     "which items Lightspeed changed. This is the first matrix update, so what Lightspeed does to the "
                     "items is still to be confirmed.")
            return Plan("update_matrix", summary,
                        [PlannedRequest(f"update matrix {matrix_id}", "PUT", f"ItemMatrix/{int(matrix_id)}.json", body)],
                        warnings, after,
                        basis={"timeStamp": matrix.get("timeStamp"), "items": n})

        return self._run("update_matrix", dry_run, confirm_code, build)

    # ---- 12. new vendors and brands ---------------------------------------------------------------

    def _existing_names(self, kind: str) -> list[dict]:
        """Every vendor (archived too) or brand, as {"id", "name", "archived"}."""
        if kind == "vendor":
            rows, _ = self.client.get_all("Vendor.json", {"archived": "true"})
            return [{"id": r.get("vendorID"), "name": fmt.text(r.get("name")) or "", "archived": fmt.flag(r.get("archived"))}
                    for r in rows]
        rows, _ = self.client.get_all("Manufacturer.json")
        return [{"id": r.get("manufacturerID"), "name": fmt.text(r.get("name")) or "", "archived": False} for r in rows]

    def _check_new_name(self, kind: str, name, allow_similar: bool, warnings: list[str],
                        existing: list[dict] | None = None, option: str = "allow_similar_name") -> str:
        """Refuse a name that a vendor or brand already has; refuse a near-match unless allowed."""
        name = rules.check_record_name(name, kind)
        same, similar = rules.same_and_similar_names(name, self._existing_names(kind) if existing is None else existing)
        if same:
            record = same[0]
            raise RuleViolation(f"Refused: {kind} {record['id']} is already called '{record['name']}'"
                                + (" (archived: unarchive it in Lightspeed instead)." if record["archived"] else ". Use it."))
        listed = ", ".join(f"'{r['name']}' ({kind} {r['id']}{', archived' if r['archived'] else ''})" for r in similar)
        if similar and not allow_similar:
            raise RuleViolation(f"Refused: '{name}' looks like an existing {kind}: {listed}. If it really is a different "
                                f"{kind}, ask again with {option}=true.")
        if similar:
            warnings.append(f"Similar existing {kind}(s): {listed}. Created anyway, as asked.")
        return name

    def create_vendor(self, name: str, account_number: str | None = None, allow_similar_name: bool = False,
                      dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            warnings: list[str] = []
            vendor_name = self._check_new_name("vendor", name, allow_similar_name, warnings)
            body = {"name": vendor_name}
            if rules.clean(account_number):
                body["accountNumber"] = rules.clean(account_number)
            summary = (f"Create the vendor '{vendor_name}'" + (f", account number {body['accountNumber']}"
                                                               if "accountNumber" in body else "")
                       + ". Only the name (and account number) are sent; Lightspeed's other vendor settings keep their "
                         "defaults. Its name is kept exactly as given.")
            return Plan("create_vendor", summary,
                        [PlannedRequest(f"create vendor '{vendor_name}'", "POST", "Vendor.json", body)], warnings)

        return self._run("create_vendor", dry_run, confirm_code, build)

    def create_brand(self, name: str, allow_similar_name: bool = False, dry_run: bool = True,
                     confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            warnings: list[str] = []
            brand = self._check_new_name("brand", name, allow_similar_name, warnings)
            warnings.append("Lightspeed can't delete a brand once it exists (it can only be renamed).")
            summary = (f"Create the brand '{brand}' (Lightspeed's Manufacturer). Only its name is sent, exactly as "
                       "given.")
            return Plan("create_brand", summary,
                        [PlannedRequest(f"create brand '{brand}'", "POST", "Manufacturer.json", {"name": brand})], warnings)

        return self._run("create_brand", dry_run, confirm_code, build)

    def _manufacturer_name(self, manufacturer_id) -> str:
        record = self._get_record(f"Manufacturer/{int(manufacturer_id)}.json", "Manufacturer")
        if record is None:
            raise RuleViolation(f"Refused: manufacturer {manufacturer_id} does not exist.")
        return fmt.text(record.get("name")) or ""

    # ---- 13. item prices -------------------------------------------------------------------------------

    PRICE_LEVELS = (("default", "1", "Default"), ("msrp", "2", "MSRP"), ("online", "3", "Online"))

    def update_item_prices(self, items: list[dict], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """The only tool that changes an existing item's prices: each change is asked for explicitly."""

        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            if len(items) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found = self._items_by_id(ids)
            requests, warnings = [], []
            for entry, item_id in zip(items, ids):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                current = {str(p.get("useTypeID")): p for p in fmt.as_list((item.get("Prices") or {}).get("ItemPrice"))}
                levels, changes = [], []
                for key, type_id, use_type in self.PRICE_LEVELS:
                    old = fmt.number((current.get(type_id) or {}).get("amount"))
                    new_value = entry.get(key)
                    if new_value is None:
                        amount = (current.get(type_id) or {}).get("amount")
                        if amount is not None:  # unchanged, but sent back so no level can be blanked
                            levels.append({"amount": str(amount), "useTypeID": type_id, "useType": use_type})
                        continue
                    amount = money(new_value, f"{use_type} price") if key == "default" else money_or_zero(
                        new_value, f"{use_type} price")
                    levels.append({"amount": amount, "useTypeID": type_id, "useType": use_type})
                    if old is None or abs(old - float(amount)) > 0.001:
                        changes.append(f"{use_type} {old if old is not None else '(none)'} -> {amount}")
                if not changes:
                    raise RuleViolation(f"Refused: nothing to change on {item_label(item)}'s prices.")
                new = {p["useType"]: float(p["amount"]) for p in levels}
                cost = fmt.number(item.get("defaultCost")) or 0
                if new.get("Default", 0) <= cost:
                    warnings.append(f"{item_label(item)}: Default price {new.get('Default'):.2f} is not above its cost "
                                    f"{cost:.2f}.")
                if new.get("MSRP") and new.get("MSRP") < new.get("Default", 0):
                    warnings.append(f"{item_label(item)}: MSRP {new['MSRP']:.2f} is below the Default price.")
                if fmt.ref_id(item.get("itemMatrixID")):
                    warnings.append(f"{item_label(item)} is in matrix {item.get('itemMatrixID')}; only this item's own "
                                    "prices change, not the matrix or its other items.")
                requests.append(PlannedRequest(f"{item_label(item)}: " + "; ".join(changes), "PUT",
                                               f"Item/{item_id}.json", {"Prices": {"ItemPrice": levels}}))
            summary = (f"Change the prices of {len(requests)} item(s) as listed. Each item's three price levels are "
                       "sent together; levels not asked for are sent back unchanged. Nothing else on the items changes.")
            return Plan("update_item_prices", summary, requests, warnings)

        return self._run("update_item_prices", dry_run, confirm_code, build)

    def update_item_costs(self, items: list[dict], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Many items' default costs in one approval (standing rule: default cost follows the latest invoice).
        The cost on the item's vendor number for its default vendor follows too, so purchase orders use it;
        the item's other vendor numbers are sent back unchanged."""

        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            if len(items) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found = self._items_by_id(ids)
            requests, warnings = [], []
            for entry, item_id in zip(items, ids):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                cost = money(entry.get("cost"), "cost")
                body: dict = {}
                changes: list[str] = []
                old = fmt.number(item.get("defaultCost"))
                if old is None or abs(old - float(cost)) > 0.001:
                    body["defaultCost"] = cost
                    changes.append(f"default cost {old if old is not None else '(none)'} -> {cost}")
                vendor_id = fmt.ref_id(item.get("defaultVendorID"))
                nums = intake.vendor_numbers(item)
                kept, vendor_changed = [], False
                for v in nums:
                    record = {k: v.get(k) for k in ("itemVendorNumID", "vendorID", "value", "cost") if v.get(k) not in (None, "")}
                    if vendor_id and str(v.get("vendorID")) == str(vendor_id):
                        old_v = fmt.number(v.get("cost"))
                        if old_v is None or abs(old_v - float(cost)) > 0.001:
                            record["cost"] = cost
                            vendor_changed = True
                            changes.append(f"vendor number {fmt.text(v.get('value'))} cost "
                                           f"{old_v if old_v is not None else '(none)'} -> {cost}")
                    kept.append(record)
                if vendor_changed:
                    body["ItemVendorNums"] = {"ItemVendorNum": kept}
                if not body:
                    raise RuleViolation(f"Refused: {item_label(item)} already costs {cost}; nothing to change.")
                price = fmt.number(fmt.prices(item).get("Default"))
                if price is not None and price <= float(cost):
                    warnings.append(f"{item_label(item)}: cost {cost} is not below its Default price {price:.2f}.")
                requests.append(PlannedRequest(f"{item_label(item)}: " + "; ".join(changes), "PUT",
                                               f"Item/{item_id}.json", body))
            summary = (f"Set the default cost of {len(requests)} item(s) as listed, and the cost on each item's vendor "
                       "number for its default vendor. Other vendor numbers are sent back unchanged. Prices, stock and "
                       "everything else on the items stay as they are.")
            return Plan("update_item_costs", summary, requests, warnings)

        return self._run("update_item_costs", dry_run, confirm_code, build)

    # ---- 14. reorder point and level ---------------------------------------------------------------------

    def set_reorder_levels(self, items: list[dict], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """reorder_point: order more when stock falls to this. reorder_level: order up to this many."""

        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            if len(items) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            shop = self._single_shop()
            found = self._items_by_id(ids)
            requests, warnings = [], []
            for entry, item_id in zip(items, ids):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                row = next((s for s in fmt.as_list((item.get("ItemShops") or {}).get("ItemShop"))
                            if str(s.get("shopID")) == shop), None)
                if row is None or not fmt.ref_id(row.get("itemShopID")):
                    raise RuleViolation(f"Refused: {item_label(item)} has no stock row for shop {shop}.")
                record, changes = {}, []
                for key, field_name, label in (("reorder_point", "reorderPoint", "reorder point"),
                                               ("reorder_level", "reorderLevel", "reorder level")):
                    if entry.get(key) is None:
                        continue
                    try:
                        value = int(entry[key])
                    except (TypeError, ValueError):
                        raise RuleViolation(f"Refused: {label} '{entry[key]}' is not a whole number.") from None
                    if value < 0 or value != float(entry[key]):
                        raise RuleViolation(f"Refused: {label} must be a whole number of 0 or more.")
                    old = fmt.integer(row.get(field_name)) or 0
                    if value != old:
                        record[field_name] = str(value)
                        changes.append(f"{label} {old} -> {value}")
                if not changes:
                    raise RuleViolation(f"Refused: nothing to change on {item_label(item)}'s reorder settings.")
                point = int(record.get("reorderPoint", fmt.integer(row.get("reorderPoint")) or 0))
                level = int(record.get("reorderLevel", fmt.integer(row.get("reorderLevel")) or 0))
                if level and level < point:
                    warnings.append(f"{item_label(item)}: reorder level {level} is below its reorder point {point}.")
                requests.append(PlannedRequest(f"{item_label(item)}: " + "; ".join(changes), "PUT",
                                               f"ItemShop/{row.get('itemShopID')}.json", record))
            summary = (f"Set the reorder point and/or level of {len(requests)} item(s) for shop {shop}, through "
                       "Lightspeed's ItemShop endpoint, which only updates those two settings. Stock on hand is never "
                       "sent.")
            return Plan("set_reorder_levels", summary, requests, warnings)

        return self._run("set_reorder_levels", dry_run, confirm_code, build)

    # ---- 15. archive a purchase order --------------------------------------------------------------------

    def archive_purchase_order(self, order_id: int, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            order = self._get_record(f"Order/{int(order_id)}.json", "Order")
            if order is None:
                raise RuleViolation(f"Refused: purchase order {order_id} was not found.")
            if fmt.flag(order.get("archived")):
                raise RuleViolation(f"Refused: purchase order {order_id} is already archived.")
            lines = self._order_lines(order_id)
            touched = [line for line in lines if (fmt.integer(line.get("numReceived")) or 0)
                       or (fmt.integer(line.get("checkedIn")) or 0)]
            if touched:
                raise RuleViolation(f"Refused: purchase order {order_id} has {len(touched)} line(s) with goods received "
                                    "or checked in. Only POs where nothing arrived are archived here; finish this one "
                                    "in Lightspeed instead.")
            if fmt.flag(order.get("complete")):
                raise RuleViolation(f"Refused: purchase order {order_id} is finished; it doesn't need archiving.")
            vendor = self._vendor_name(order.get("vendorID"))
            ordered = sum(fmt.integer(line.get("quantity")) or 0 for line in lines)
            before = {"order": {k: order.get(k) for k in ("orderID", "vendorID", "refNum", "orderedDate", "createTime",
                                                         "shipCost", "otherCost", "complete") if order.get(k) is not None},
                      "lines": [{k: line.get(k) for k in ("orderLineID", "itemID", "quantity", "price", "originalPrice")}
                                for line in lines]}
            summary = (f"Archive purchase order {order_id} ({vendor}, ref {fmt.text(order.get('refNum')) or '-'}, created "
                       f"{(fmt.date(order.get('createTime')) or '?')[:10]}): {len(lines)} line(s), {ordered} unit(s) "
                       "ordered, nothing received. Lightspeed archives a PO on DELETE (it is not erased). Items and "
                       "stock are not touched.")
            warnings = ["Its lines and values are saved in the write log first."]
            return Plan("archive_purchase_order", summary,
                        [PlannedRequest(f"archive PO {order_id}", "DELETE", f"Order/{int(order_id)}.json", None,
                                        before=before)],
                        warnings, basis={"timeStamp": order.get("timeStamp"), "lines": len(lines)})

        return self._run("archive_purchase_order", dry_run, confirm_code, build)

    # ---- 16. correct a vendor number ----------------------------------------------------------------------

    def correct_vendor_numbers(self, vendor_id: int, items: list[dict], dry_run: bool = True,
                               confirm_code: str | None = None) -> dict:
        """Change the value of a vendor number an item already has for this vendor (its ID and cost are kept).
        Removing one isn't documented by Lightspeed, so it isn't offered."""

        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            vendor = self._active_vendor(vendor_id)
            ids = [str(int(entry.get("item_id"))) for entry in items]
            numbers = [rules.clean(entry.get("vendor_number")) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found = self._items_by_id(ids)
            requests = []
            for item_id, number in zip(ids, numbers):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                current = [v for v in intake.vendor_numbers(item) if str(v.get("vendorID")) == str(vendor_id)]
                if not current:
                    raise RuleViolation(f"Refused: {item_label(item)} has no vendor number for this vendor; "
                                        "set_vendor_numbers adds one.")
                old = fmt.text(current[0].get("value")) or ""
                if not number:
                    raise RuleViolation("Refused: a vendor number can't be blank (removing one isn't supported).")
                if number.lower() == old.lower() and number == old:
                    raise RuleViolation(f"Refused: {item_label(item)} already has vendor number {number}.")
                records = []
                for v in intake.vendor_numbers(item):
                    record = {k: v.get(k) for k in ("itemVendorNumID", "vendorID", "value", "cost")
                              if v.get(k) not in (None, "")}
                    if v is current[0]:
                        record["value"] = number
                    records.append(record)
                requests.append(PlannedRequest(f"{item_label(item)}: vendor number '{old}' -> '{number}' (also Manufacturer SKU)",
                                               "PUT", f"Item/{item_id}.json",
                                               {"ItemVendorNums": {"ItemVendorNum": records},
                                                **self._manufacturer_sku(item, number)}))
            summary = (f"Correct {fmt.text(vendor.get('name'))}'s vendor number on {len(requests)} item(s). The number "
                       "keeps its record ID and cost; the items' other vendor numbers are sent back unchanged.")
            return Plan("correct_vendor_numbers", summary, requests,
                        ["Changing an existing vendor number isn't documented by Lightspeed: check the first one "
                         "afterwards (get_item) before correcting more."])

        return self._run("correct_vendor_numbers", dry_run, confirm_code, build)

    def clear_vendor_numbers(self, vendor_id: int, item_ids: list[int], dry_run: bool = True,
                             confirm_code: str | None = None) -> dict:
        """Blank the vendor number an item has for this vendor (and its Manufacturer SKU when that is the same
        code). Lightspeed doesn't document deleting an ItemVendorNum, so the record keeps its ID and cost and
        gets an empty value; the PO screen's Vendor ID column then shows nothing."""

        def build() -> Plan:
            if not item_ids:
                raise RuleViolation("Refused: give at least one item.")
            vendor = self._active_vendor(vendor_id)
            ids = [str(int(i)) for i in item_ids]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found = self._items_by_id(ids)
            requests = []
            for item_id in ids:
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                current = [v for v in intake.vendor_numbers(item)
                           if str(v.get("vendorID")) == str(vendor_id) and fmt.text(v.get("value"))]
                if not current:
                    raise RuleViolation(f"Refused: {item_label(item)} has no vendor number for this vendor.")
                old = fmt.text(current[0].get("value")) or ""
                records = []
                for v in intake.vendor_numbers(item):
                    record = {k: v.get(k) for k in ("itemVendorNumID", "vendorID", "value", "cost")
                              if v.get(k) not in (None, "")}
                    if v is current[0]:
                        record["value"] = ""
                    records.append(record)
                body: dict = {"ItemVendorNums": {"ItemVendorNum": records}}
                msku = fmt.text(item.get("manufacturerSku")) or ""
                also = ""
                if msku and msku == old:
                    body["manufacturerSku"] = ""
                    also = " and Manufacturer SKU"
                requests.append(PlannedRequest(f"{item_label(item)}: clear vendor number '{old}'{also}",
                                               "PUT", f"Item/{item_id}.json", body))
            summary = (f"Clear {fmt.text(vendor.get('name'))}'s vendor number on {len(requests)} item(s) (and the "
                       "Manufacturer SKU where it is the same code). The items' other vendor numbers are sent back "
                       "unchanged; nothing else on the items changes.")
            return Plan("clear_vendor_numbers", summary, requests,
                        ["Removing a vendor number isn't documented by Lightspeed; this sends an empty value. Check "
                         "the first one afterwards (get_item) before clearing more."])

        return self._run("clear_vendor_numbers", dry_run, confirm_code, build)

    # ---- 17. vendors: rename / account number, archive -------------------------------------------------------

    def update_vendor(self, vendor_id: int, name: str | None = None, account_number: str | None = None,
                      allow_similar_name: bool = False, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            vendor = self._active_vendor(vendor_id)
            current_name = fmt.text(vendor.get("name")) or ""
            body, changes, warnings = {}, [], []
            if name is not None and rules.clean(name) != current_name:
                others = [r for r in self._existing_names("vendor") if str(r["id"]) != str(vendor_id)]
                new_name = self._check_new_name("vendor", name, allow_similar_name, warnings, others)
                body["name"] = new_name
                changes.append(f"name '{current_name}' -> '{new_name}'")
                warnings.append("Every item, PO and return that uses this vendor shows the new name.")
            if account_number is not None and rules.clean(account_number) != (fmt.text(vendor.get("accountNumber")) or ""):
                body["accountNumber"] = rules.clean(account_number)
                changes.append(f"account number '{fmt.text(vendor.get('accountNumber')) or ''}' -> "
                               f"'{body['accountNumber']}'")
            if not body:
                raise RuleViolation(f"Refused: nothing to change on vendor {vendor_id}.")
            summary = f"Change vendor {vendor_id} '{current_name}': " + "; ".join(changes) + ". Nothing else is sent."
            return Plan("update_vendor", summary,
                        [PlannedRequest(f"update vendor {vendor_id}", "PUT", f"Vendor/{int(vendor_id)}.json", body)],
                        warnings)

        return self._run("update_vendor", dry_run, confirm_code, build)

    def archive_vendor(self, vendor_id: int, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            vendor = self._active_vendor(vendor_id)
            items, _ = self.client.get_all("Item.json", {"defaultVendorID": str(int(vendor_id))}, max_records=5)
            if items:
                raise RuleViolation(f"Refused: active items still have vendor {vendor_id} as their default vendor (e.g. "
                                    f"{item_label(items[0])}). Move them to another vendor first.")
            orders, _ = self.client.get_all("Order.json", {"vendorID": str(int(vendor_id)), "complete": "false"},
                                            max_records=5)
            if orders:
                raise RuleViolation(f"Refused: vendor {vendor_id} has unfinished purchase order(s), e.g. "
                                    f"{orders[0].get('orderID')}. Finish or archive them first.")
            before = {k: vendor.get(k) for k in ("vendorID", "name", "accountNumber", "priceLevel", "updatePrice",
                                                 "updateCost", "updateDescription", "shareSellThrough")
                      if vendor.get(k) is not None}
            summary = (f"Archive vendor {vendor_id} '{fmt.text(vendor.get('name'))}'. No active item uses it as default "
                       "vendor and it has no unfinished PO. Lightspeed archives a vendor on DELETE (it is not erased); "
                       "its past POs and returns keep it.")
            return Plan("archive_vendor", summary,
                        [PlannedRequest(f"archive vendor {vendor_id}", "DELETE", f"Vendor/{int(vendor_id)}.json", None,
                                        before=before)],
                        ["Unarchiving a vendor isn't documented for the API; it may need doing in Lightspeed."],
                        basis={"timeStamp": vendor.get("timeStamp")})

        return self._run("archive_vendor", dry_run, confirm_code, build)

    def archive_vendors(self, vendor_ids: list[int], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """archive_vendor for many vendors in one approval (e.g. a supplier directory imported into the vendor
        list), with the same checks, read in batches: each vendor must exist and be active, be the default
        vendor of no active item or matrix, and have no unfinished purchase order."""

        def build() -> Plan:
            if not vendor_ids:
                raise RuleViolation("Refused: give at least one vendor.")
            if len(vendor_ids) > MAX_VENDOR_ARCHIVES_PER_CALL:
                raise RuleViolation(f"Refused: {len(vendor_ids)} vendors; the limit is "
                                    f"{MAX_VENDOR_ARCHIVES_PER_CALL} per call.")
            ids = [str(int(v)) for v in vendor_ids]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same vendor is listed twice.")
            vendors: dict[str, dict] = {}
            in_use: dict[str, str] = {}  # vendor -> why it can't be archived
            for batch in batches(sorted(ids, key=int)):
                rows, _ = self.client.get_all("Vendor.json", {"vendorID": id_filter(batch), "archived": "true"})
                vendors.update({str(r.get("vendorID")): r for r in rows})
                items, _ = self.client.get_all("Item.json", {"defaultVendorID": id_filter(batch)})
                for it in items:
                    in_use.setdefault(str(it.get("defaultVendorID")), f"default vendor of {item_label(it)}")
                orders, _ = self.client.get_all("Order.json", {"vendorID": id_filter(batch), "complete": "false"})
                for o in orders:
                    in_use.setdefault(str(o.get("vendorID")), f"unfinished purchase order {o.get('orderID')}")
            for m in self._all_matrices():
                if not fmt.flag(m.get("archived")):
                    in_use.setdefault(str(m.get("defaultVendorID")),
                                      f"default vendor of matrix {m.get('itemMatrixID')} '{fmt.text(m.get('description'))}'")
            missing = [i for i in ids if i not in vendors or fmt.flag(vendors[i].get("archived"))]
            if missing:
                raise RuleViolation(f"Refused: vendor(s) {', '.join(missing)} do not exist (or are archived).")
            blocked = [f"{i} '{fmt.text(vendors[i].get('name'))}' ({in_use[i]})" for i in ids if i in in_use]
            if blocked:
                raise RuleViolation("Refused: still in use, move or finish these first: " + "; ".join(blocked[:10])
                                    + (f" and {len(blocked) - 10} more" if len(blocked) > 10 else "") + ".")
            requests, basis = [], {}
            for i in ids:
                vendor = vendors[i]
                before = {k: vendor.get(k) for k in ("vendorID", "name", "accountNumber", "priceLevel", "updatePrice",
                                                     "updateCost", "updateDescription", "shareSellThrough")
                          if vendor.get(k) is not None}
                requests.append(PlannedRequest(f"archive vendor {i} '{fmt.text(vendor.get('name'))}'", "DELETE",
                                               f"Vendor/{i}.json", None, before=before))
                basis[i] = vendor.get("timeStamp")
            names = ", ".join(f"{i} {fmt.text(vendors[i].get('name'))}" for i in ids[:15])
            summary = (f"Archive {len(requests)} vendor(s): {names}" + (f" and {len(ids) - 15} more" if len(ids) > 15
                                                                         else "")
                       + ". None is the default vendor of an active item or matrix, and none has an unfinished PO. "
                       "Lightspeed archives a vendor on DELETE (it is not erased); past POs and returns keep it.")
            return Plan("archive_vendors", summary, requests,
                        ["Unarchiving a vendor isn't documented for the API; it may need doing in Lightspeed."],
                        basis={"vendors": basis}, max_requests=MAX_VENDOR_ARCHIVES_PER_CALL, shown_requests=12,
                        background_result=(self.writes.write_log.path.parent / "archive_vendors result.json"
                                           if len(requests) > 40 else None))

        return self._run("archive_vendors", dry_run, confirm_code, build)

    # ---- 18. rename a brand ------------------------------------------------------------------------------------

    def rename_brand(self, manufacturer_id: int, name: str, allow_similar_name: bool = False, dry_run: bool = True,
                     confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            record = self._get_record(f"Manufacturer/{int(manufacturer_id)}.json", "Manufacturer")
            if record is None:
                raise RuleViolation(f"Refused: brand {manufacturer_id} does not exist.")
            current = fmt.text(record.get("name")) or ""
            if rules.clean(name) == current:
                raise RuleViolation(f"Refused: brand {manufacturer_id} is already called '{current}'.")
            warnings: list[str] = []
            others = [r for r in self._existing_names("brand") if str(r["id"]) != str(manufacturer_id)]
            new_name = self._check_new_name("brand", name, allow_similar_name, warnings, others)
            items, _ = self.client.get_all("Item.json", {"manufacturerID": str(int(manufacturer_id)), "archived": "true"})
            warnings.append(f"{len(items)} item(s) (archived included) and any matrix with this brand show the new name.")
            summary = f"Rename brand {manufacturer_id} '{current}' -> '{new_name}'. Only the name is sent."
            return Plan("rename_brand", summary,
                        [PlannedRequest(f"rename brand {manufacturer_id}", "PUT",
                                        f"Manufacturer/{int(manufacturer_id)}.json", {"name": new_name})], warnings)

        return self._run("rename_brand", dry_run, confirm_code, build)

    # ---- 19. categories: create, rename, delete ------------------------------------------------------------------

    def _category(self, category_id) -> dict:
        category = self.reader.categories().get(str(int(category_id)))
        if not category:
            raise RuleViolation(f"Refused: category {category_id} does not exist.")
        return category

    def _check_category_name(self, name, parent_id: str, except_id: str | None = None) -> str:
        """A plain name, not used by a sibling (same parent), ignoring case. '/' would break the path."""
        name = rules.check_record_name(name, "category")
        if "/" in name:
            raise RuleViolation("Refused: a category name can't contain '/' (Lightspeed uses it between levels).")
        rules.check_not_boys(name)
        for cid, c in self.reader.categories().items():
            if (str(c.get("parentID") or "0") == parent_id and cid != except_id
                    and (fmt.text(c.get("name")) or "").lower() == name.lower()):
                raise RuleViolation(f"Refused: category {cid} '{fmt.text(c.get('fullPathName'))}' already has this name "
                                    "at that level.")
        return name

    def create_category(self, name: str, parent_id: int | None = None, dry_run: bool = True,
                        confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            parent = str(int(parent_id)) if parent_id else "0"
            parent_path = fmt.text(self._category(parent).get("fullPathName")) if parent != "0" else ""
            new_name = self._check_category_name(name, parent)
            path = f"{parent_path}/{new_name}" if parent_path else new_name
            summary = f"Create the category '{path}'" + (f" under '{parent_path}'." if parent_path else " (top level).")
            return Plan("create_category", summary,
                        [PlannedRequest(f"create category '{path}'", "POST", "Category.json",
                                        {"name": new_name, "fullPathName": path, "parentID": parent})])

        return self._run("create_category", dry_run, confirm_code, build)

    def rename_category(self, category_id: int, name: str, dry_run: bool = True,
                        confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            category = self._category(category_id)
            cid = str(int(category_id))
            children = [c for c in self.reader.categories().values() if str(c.get("parentID")) == cid]
            if children:
                raise RuleViolation(f"Refused: category {cid} has {len(children)} subcategories. Lightspeed doesn't say "
                                    "whether their paths follow a rename, so only categories without subcategories "
                                    "are renamed here.")
            parent = str(category.get("parentID") or "0")
            new_name = self._check_category_name(name, parent, except_id=cid)
            if new_name == fmt.text(category.get("name")):
                raise RuleViolation(f"Refused: category {cid} is already called '{new_name}'.")
            old_path = fmt.text(category.get("fullPathName")) or ""
            path = (old_path.rsplit("/", 1)[0] + "/" + new_name) if "/" in old_path else new_name
            items, _ = self.client.get_all("Item.json", {"categoryID": cid, "archived": "true"})
            summary = (f"Rename category {cid} '{old_path}' -> '{path}'. Its {len(items)} item(s) stay in it and show "
                       "the new name.")
            return Plan("rename_category", summary,
                        [PlannedRequest(f"rename category {cid}", "PUT", f"Category/{cid}.json",
                                        {"name": new_name, "fullPathName": path})])

        return self._run("rename_category", dry_run, confirm_code, build)

    def delete_category(self, category_id: int, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            category = self._category(category_id)
            cid = str(int(category_id))
            children = [c for c in self.reader.categories().values() if str(c.get("parentID")) == cid]
            if children:
                raise RuleViolation(f"Refused: category {cid} has subcategories; Lightspeed won't delete it.")
            items, _ = self.client.get_all("Item.json", {"categoryID": cid, "archived": "true"}, max_records=5)
            if items:
                raise RuleViolation(f"Refused: category {cid} still has items (archived ones count too), e.g. "
                                    f"{item_label(items[0])}. Lightspeed doesn't say where they would end up.")
            matrices, _ = self.client.get_all("ItemMatrix.json", {"categoryID": cid, "archived": "true"}, max_records=5)
            if matrices:
                raise RuleViolation(f"Refused: matrix {matrices[0].get('itemMatrixID')} uses category {cid}.")
            path = fmt.text(category.get("fullPathName")) or ""
            before = {k: category.get(k) for k in ("categoryID", "name", "fullPathName", "parentID")}
            summary = f"Delete the empty category {cid} '{path}' (no items, matrices or subcategories)."
            return Plan("delete_category", summary,
                        [PlannedRequest(f"delete category {cid} '{path}'", "DELETE", f"Category/{cid}.json", None,
                                        before=before)],
                        ["Lightspeed deletes a category for good; its name and place are saved in the write log."])

        return self._run("delete_category", dry_run, confirm_code, build)

    # ---- 20. inventory counts (reconciling stays a click in Lightspeed) -------------------------------------------

    def create_inventory_count(self, name: str | None, items: list[dict], count_id: int | None = None,
                               dry_run: bool = True, confirm_code: str | None = None, replace_existing: bool = False,
                               remove_item_ids: list[int] | None = None, sheet: str | None = None) -> dict:
        """Lightspeed's count flow: create the count, add each counted item with its quantity, then
        reconcile. Stock only changes on reconcile, and that is never sent from here.

        replace_existing: an item already in the count gets its entry set to the new total (PUT), and any
        further entries for it are deleted, instead of a refusal (a recount). remove_item_ids: take items
        out of the count (DELETE their entries). sheet: the entries come from a count sheet; items already
        in the count at the same quantity are skipped and the next 100 are entered, so calling again with
        the count_id carries on until the sheet is in."""

        def build() -> Plan:
            removing = [str(int(i)) for i in (remove_item_ids or [])]
            if not items and not removing:
                raise RuleViolation("Refused: give at least one counted item." if sheet is None else
                                    "Refused: the sheet has no counted rows (fill in the 'counted' column).")
            if removing and count_id is None:
                raise RuleViolation("Refused: remove_item_ids needs the count_id they are in.")
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice. Lightspeed adds repeated entries "
                                    "together, so give each item once with its total.")
            both = set(ids) & set(removing)
            if both:
                raise RuleViolation(f"Refused: item(s) {', '.join(sorted(both))} are both counted and removed.")
            if sheet is None and len(ids) + len(removing) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(ids) + len(removing)} items; the limit is "
                                    f"{MAX_REQUESTS_PER_CALL} per call.")
            requests: list[PlannedRequest] = []
            entries: dict[str, list[dict]] = {}  # item -> its entries already in the count
            if count_id is not None:
                count = self._get_record(f"InventoryCount/{int(count_id)}.json", "InventoryCount")
                if count is None or fmt.flag(count.get("archived")):
                    raise RuleViolation(f"Refused: inventory count {count_id} was not found (or is archived).")
                # Live values: awaiting_reconciliation, reconciliation_success, reconciliation_done.
                if (fmt.text(count.get("reconcileStatus")) or "awaiting_reconciliation") != "awaiting_reconciliation":
                    raise RuleViolation(f"Refused: inventory count {count_id} is already reconciled "
                                        f"({count.get('reconcileStatus')}); start a new count instead.")
                already, _ = self.client.get_all("InventoryCountItem.json", {"inventoryCountID": str(int(count_id))})
                for row in sorted(already, key=lambda r: fmt.integer(r.get("inventoryCountItemID")) or 0):
                    entries.setdefault(str(row.get("itemID")), []).append(row)
                count_ref, count_text = str(int(count_id)), f"inventory count {count_id}"
            else:
                count_name = rules.check_record_name(name, "inventory count")
                requests.append(PlannedRequest(f"create inventory count '{count_name}'", "POST", "InventoryCount.json",
                                               {"name": count_name, "shopID": self._single_shop()}, creates="count"))
                count_ref, count_text = new_ref("count"), f"the new inventory count '{count_name}'"

            def entered(item_id: str) -> int:
                return sum(fmt.integer(r.get("qty")) or 0 for r in entries.get(item_id, []))

            counted: dict[str, int] = {}
            for entry, item_id in zip(items, ids):
                try:
                    qty = int(entry.get("counted"))
                except (TypeError, ValueError):
                    raise RuleViolation(f"Refused: the count for item {item_id} is not a whole number.") from None
                if qty < 0 or qty != float(entry.get("counted")):
                    raise RuleViolation(f"Refused: the count for item {item_id} must be a whole number of 0 or more.")
                counted[item_id] = qty
            skipped = left = 0
            if sheet is not None:
                # Resume a sheet: rows already in the count at the same total are done.
                todo = [i for i in ids if not (i in entries and entered(i) == counted[i])]
                skipped = len(ids) - len(todo)
                room = MAX_REQUESTS_PER_CALL - len(removing)
                todo, left = todo[:room], max(0, len(todo) - room)
                if not todo and not removing:
                    raise RuleViolation(f"Nothing to enter: all {len(ids)} counted rows of the sheet are already in "
                                        f"{count_text} at the same quantities. Check the differences with "
                                        "inventory_counts, then reconcile in Lightspeed.")
                ids = todo
            again = [i for i in ids if i in entries]
            if again and not replace_existing:
                raise RuleViolation(f"Refused: item(s) {', '.join(again)} are already in count {count_id}; another "
                                    "entry would be added to the first. To correct a recount, call again with "
                                    "replace_existing=true (the entry is set to the new total).")
            found = self._items_by_id(ids + removing)
            lines, basis = [], {}
            change = 0
            for item_id in ids:
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                qty, qoh = counted[item_id], fmt.total_qoh(item) or 0
                change += qty - qoh
                existing = entries.get(item_id, [])
                if existing:
                    first, extra = existing[0], existing[1:]
                    was = entered(item_id)
                    basis[item_id] = [[str(r.get("inventoryCountItemID")), str(r.get("qty"))] for r in existing]
                    lines.append(f"{item_label(item)}: on hand {qoh}, recounted {qty} (was entered as {was}) "
                                 f"({qty - qoh:+d})")
                    if was == qty and not extra:
                        raise RuleViolation(f"Refused: {item_label(item)} is already in count {count_id} at {qty}.")
                    requests.append(PlannedRequest(
                        f"recount {item_label(item)}: entry {was} -> {qty} (on hand now {qoh})", "PUT",
                        f"InventoryCountItem/{int(first.get('inventoryCountItemID'))}.json",
                        {"qty": str(qty), "employeeID": COUNT_EMPLOYEE_ID}, before=dict(first)))
                    for row in extra:
                        requests.append(PlannedRequest(
                            f"drop {item_label(item)}'s extra entry of {row.get('qty')}", "DELETE",
                            f"InventoryCountItem/{int(row.get('inventoryCountItemID'))}.json", None, before=dict(row)))
                else:
                    lines.append(f"{item_label(item)}: on hand {qoh}, counted {qty} ({qty - qoh:+d})")
                    requests.append(PlannedRequest(f"count {qty} x {item_label(item)} (on hand now {qoh})", "POST",
                                                   "InventoryCountItem.json",
                                                   {"inventoryCountID": count_ref, "itemID": item_id, "qty": str(qty),
                                                    "employeeID": COUNT_EMPLOYEE_ID}))
            for item_id in removing:
                existing = entries.get(item_id)
                if not existing:
                    raise RuleViolation(f"Refused: item {item_id} is not in count {count_id}.")
                item = found.get(item_id) or {"itemID": item_id}
                basis[item_id] = [[str(r.get("inventoryCountItemID")), str(r.get("qty"))] for r in existing]
                lines.append(f"{item_label(item)}: taken out of the count (was entered as {entered(item_id)}); "
                             "reconciling leaves its stock alone")
                for row in existing:
                    requests.append(PlannedRequest(
                        f"remove {item_label(item)}'s entry of {row.get('qty')} from the count", "DELETE",
                        f"InventoryCountItem/{int(row.get('inventoryCountItemID'))}.json", None, before=dict(row)))
            summary = (f"Record {len(ids)} counted item(s) on {count_text} (employee {COUNT_EMPLOYEE_ID})"
                       + (f" and take {len(removing)} item(s) out of it" if removing else "")
                       + f". If reconciled as is, these items' stock would change by {change:+d} unit(s) in total. "
                         "Nothing changes stock now.")
            if sheet is not None:
                summary += (f" From sheet {sheet}: {skipped} row(s) already in the count were skipped"
                            + (f"; {left} more row(s) remain, so call again with this count's ID (count_id) and the "
                               "same sheet after this one." if left else "; this finishes the sheet."))
            after = ("Stock does NOT change until the count is reconciled. In Lightspeed (Inventory > Inventory Counts), "
                     "open the count, check the differences, and reconcile it there. Only items in the count are "
                     "adjusted. Reconcile soon after counting: a sale between counting and reconciling is taken off "
                     "the counted quantity. Reconciling can't be undone except by adjusting each item.")
            # A new count plus 100 entries; a recount of an item entered more than once also drops its repeats.
            return Plan("create_inventory_count", summary, requests, lines, after, basis=basis or None,
                        max_requests=2 * MAX_REQUESTS_PER_CALL + 1)

        return self._run("create_inventory_count", dry_run, confirm_code, build)

    # ---- 21. attribute sets (matrix types) ----------------------------------------------------------------

    ATTRIBUTE_SET_DOCS_WARNING = (
        "Lightspeed's docs for attribute sets are contradictory: they list reading as the only allowed action, say a "
        "set's name may only be one of the built-in ones ('Color/Size', 'Size', 'Color', '3 Attributes') although "
        "their own example and this store's set 5 'Color/Size/Fit' differ, and name a permission "
        "(employee:inventory_base) that isn't on the scopes page. Lightspeed may refuse this; if it does, nothing "
        "changes.")

    def _all_attribute_sets(self) -> list[dict]:
        rows, _ = self.client.get_all("ItemAttributeSet.json", {"archived": "true"})
        return rows

    def create_attribute_set(self, name: str, attribute_names: list[str], dry_run: bool = True,
                             confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            set_name = rules.check_record_name(name, "attribute set")
            names = rules.check_attribute_names(attribute_names)
            for s in self._all_attribute_sets():
                if (fmt.text(s.get("name")) or "").lower() == set_name.lower():
                    raise RuleViolation(f"Refused: attribute set {s.get('itemAttributeSetID')} is already called "
                                        f"'{set_name}'.")
                theirs = [n.lower() for n in fmt.attribute_slots(s).values()]
                if theirs == [n.lower() for n in names]:
                    raise RuleViolation(f"Refused: attribute set {s.get('itemAttributeSetID')} '{s.get('name')}' already "
                                        f"has these attributes ({' / '.join(names)}). Use it.")
            body = {"name": set_name, **{f"attributeName{i}": n for i, n in enumerate(names, 1)}}
            types = [t for t, wanted in rules.MATRIX_TYPES.items() if [n.lower() for n in wanted] == [
                n.lower() for n in names]]
            summary = (f"Create the attribute set '{set_name}' with attributes {' / '.join(names)}. "
                       + (f"It is matrix type {types[0]}: create_matrix uses it for "
                          + ", ".join(g.name for g in rules.GARMENTS.values() if g.matrix_type == types[0]) + "."
                          if types else "It matches none of the draft's matrix types (MT1-MT4), so no garment type's "
                                        "matrices use it."))
            return Plan("create_attribute_set", summary,
                        [PlannedRequest(f"create attribute set '{set_name}'", "POST", "ItemAttributeSet.json", body)],
                        [self.ATTRIBUTE_SET_DOCS_WARNING])

        return self._run("create_attribute_set", dry_run, confirm_code, build)

    def update_attribute_set(self, attribute_set_id: int, name: str | None = None,
                             attribute_names: list[str] | None = None, dry_run: bool = True,
                             confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            set_id = str(int(attribute_set_id))
            current = self._attribute_set(set_id)
            if current is None:
                raise RuleViolation(f"Refused: attribute set {set_id} does not exist.")
            if str(current.get("system")).lower() == "true":
                raise RuleViolation(f"Refused: attribute set {set_id} '{current.get('name')}' is one of Lightspeed's "
                                    "built-in sets; those aren't changed.")
            if fmt.flag(current.get("archived")):
                raise RuleViolation(f"Refused: attribute set {set_id} is archived.")
            in_use = [m for m in self._all_matrices() if str(m.get("itemAttributeSetID")) == set_id]
            body: dict = {}
            changes: list[str] = []
            warnings: list[str] = [self.ATTRIBUTE_SET_DOCS_WARNING]

            if name is not None and rules.clean(name) != fmt.text(current.get("name")):
                new_name = rules.check_record_name(name, "attribute set")
                for s in self._all_attribute_sets():
                    if str(s.get("itemAttributeSetID")) != set_id and (fmt.text(s.get("name")) or "").lower() == new_name.lower():
                        raise RuleViolation(f"Refused: attribute set {s.get('itemAttributeSetID')} is already called "
                                            f"'{new_name}'.")
                body["name"] = new_name
                changes.append(f"name '{current.get('name')}' -> '{new_name}'")

            if attribute_names is not None:
                names = rules.check_attribute_names(attribute_names)
                old = {i: fmt.text(current.get(f"attributeName{i}")) or "" for i in (1, 2, 3)}
                new = {i: names[i - 1] if i <= len(names) else "" for i in (1, 2, 3)}
                if in_use:
                    for i in (1, 2, 3):
                        if old[i] and not new[i]:
                            raise RuleViolation(
                                f"Refused: matrices use this set, so its attribute '{old[i]}' can't be removed (after "
                                "an attribute is removed, Lightspeed is reported to refuse updates to the items).")
                        if old[i].lower() == "color" and new[i].lower() != "color":
                            raise RuleViolation("Refused: Color must stay in its slot while matrices use this set.")
                        moved = [j for j in (1, 2, 3) if j != i and old[j] and new[i].lower() == old[j].lower()]
                        if moved:
                            raise RuleViolation(
                                f"Refused: '{new[i]}' would move from attribute {moved[0]} to attribute {i}. Every item "
                                "keeps its values in the same slots, so they would be shown under the wrong names.")
                        if new[i] and not old[i]:
                            warnings.append(f"Adds attribute {i} '{new[i]}': existing items have no value for it (how "
                                            "Lightspeed shows that isn't documented).")
                for i in (1, 2, 3):
                    if new[i] != old[i]:
                        body[f"attributeName{i}"] = new[i]
                        changes.append(f"attribute {i} '{old[i] or '-'}' -> '{new[i] or '-'}'")

            if not body:
                raise RuleViolation(f"Refused: nothing to change on attribute set {set_id}.")
            if in_use and any(k.startswith("attributeName") for k in body):
                warnings.append("Every matrix on this set shows the new attribute names, with their items' values "
                                "unchanged: " + ", ".join(f"{m.get('itemMatrixID')} '{fmt.text(m.get('description'))}'"
                                                          + (" (archived)" if fmt.flag(m.get("archived")) else "")
                                                          for m in in_use) + ".")
            if any(k.startswith("attributeName") for k in body):
                before = [n.lower() for n in fmt.attribute_slots(current).values()]
                was = [t for t, wanted in rules.MATRIX_TYPES.items() if [n.lower() for n in wanted] == before]
                if was:
                    warnings.append(f"This set is matrix type {was[0]} ({' / '.join(rules.MATRIX_TYPES[was[0]])}). "
                                    "The tools find a garment type's set by these attribute names, so after the rename "
                                    "it no longer counts as that matrix type, and sizes are checked on the attribute "
                                    "called 'Size'.")
            summary = (f"Change attribute set {set_id} '{current.get('name')}': " + "; ".join(changes)
                       + f". {len(in_use)} matrix(es) use it. Items' values are not sent.")
            return Plan("update_attribute_set", summary,
                        [PlannedRequest(f"update attribute set {set_id}", "PUT", f"ItemAttributeSet/{set_id}.json",
                                        body)],
                        warnings, basis={"timeStamp": current.get("timeStamp"), "matrices": len(in_use)})

        return self._run("update_attribute_set", dry_run, confirm_code, build)

    # ---- 22. an item's vendor, brand and category (items not in a matrix) -------------------------------------

    def reassign_items(self, items: list[dict], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Give items another default vendor, brand and/or category, e.g. to move them off a duplicate vendor
        record or a misspelled brand. Only items outside a matrix: a matrix sets these for all of its items."""

        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            if len(items) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found = self._items_by_id(ids)
            names: dict[tuple[str, str], str] = {}  # (field, id) -> name, each looked up once

            def name_of(key: str, value) -> str:
                if (key, value) not in names:
                    names[key, value] = {
                        "defaultVendorID": lambda v: fmt.text(self._active_vendor(v).get("name")) or "",
                        "manufacturerID": lambda v: "no brand" if v == "0" else self._manufacturer_name(v),
                        "categoryID": self._active_category_path}[key](value)
                return names[key, value]

            requests, warnings = [], []
            for entry, item_id in zip(items, ids):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                matrix_id = fmt.ref_id(item.get("itemMatrixID"))
                if matrix_id:
                    raise RuleViolation(f"Refused: {item_label(item)} is in matrix {matrix_id}, which sets the vendor, "
                                        "brand and category of all its items. Use update_matrix for the whole matrix.")
                body, changes = {}, []
                for arg, key, label in (("vendor_id", "defaultVendorID", "vendor"),
                                        ("manufacturer_id", "manufacturerID", "brand"),
                                        ("category_id", "categoryID", "category")):
                    if entry.get(arg) is None:
                        continue
                    new = str(int(entry[arg]))
                    if new == "0" and key != "manufacturerID":
                        raise RuleViolation(f"Refused: an item must keep a {label}; 0 only clears the brand.")
                    old = str(fmt.ref_id(item.get(key)) or 0)
                    if new == old:
                        continue
                    body[key] = new
                    changes.append(f"{label} {old if old != '0' else '(none)'} -> {new} ({name_of(key, new)})")
                if not body:
                    raise RuleViolation(f"Refused: nothing to change on {item_label(item)}.")
                if "defaultVendorID" in body:
                    old_vendor = str(fmt.ref_id(item.get("defaultVendorID")) or 0)
                    kept = [fmt.text(v.get("value")) for v in intake.vendor_numbers(item)
                            if str(v.get("vendorID")) == old_vendor]
                    if kept:
                        warnings.append(f"{item_label(item)}: its vendor number {kept[0]} stays filed under the old "
                                        "vendor; set_vendor_numbers adds one for the new vendor.")
                requests.append(PlannedRequest(f"{item_label(item)}: " + "; ".join(changes), "PUT",
                                               f"Item/{item_id}.json", body))
            summary = (f"Change the vendor, brand and/or category of {len(requests)} item(s) not in a matrix, as listed. "
                       "Only those fields are sent: prices, cost, stock, SKUs and vendor numbers stay as they are. Past "
                       "purchase orders and sales keep the vendor they had.")
            return Plan("reassign_items", summary, requests, warnings)

        return self._run("reassign_items", dry_run, confirm_code, build)

    # ---- 23. UPCs (the barcode number on a box or tag) ---------------------------------------------------------

    def set_upcs(self, items: list[dict], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Save the barcode number from items' boxes or tags (shoes), so scanning it finds the item and
        invoices that print it match by it."""

        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            if len(items) > MAX_REQUESTS_PER_CALL:
                raise RuleViolation(f"Refused: {len(items)} items; the limit is {MAX_REQUESTS_PER_CALL} per call.")
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            upcs = [rules.check_upc(entry.get("upc")) for entry in items]
            found = self._items_by_id(ids)
            requests, warnings = [], []
            for item_id, upc in zip(ids, upcs):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                old = fmt.text(item.get("upc"))
                if old == upc:
                    raise RuleViolation(f"Refused: {item_label(item)} already has UPC {upc}.")
                if old:
                    warnings.append(f"{item_label(item)}: replaces UPC {old}; a box printed with it will no longer "
                                    "scan as this item.")
                requests.append(PlannedRequest(f"{item_label(item)}: UPC {upc}", "PUT", f"Item/{item_id}.json",
                                               {"upc": upc}))
            self._check_upcs_free(list(zip(ids, upcs)))
            summary = (f"Save the UPC on {len(requests)} item(s), as listed. Only the UPC is sent; each one is on no "
                       "other item (archived ones included) and passes its check digit.")
            return Plan("set_upcs", summary, requests, warnings)

        return self._run("set_upcs", dry_run, confirm_code, build)

    # ---- 24. move a category under another parent ----------------------------------------------------------

    def move_category(self, category_id: int, parent_id: int | None, dry_run: bool = True,
                      confirm_code: str | None = None) -> dict:
        """Lightspeed's Category docs list parentID among the fields an update takes, and its Retail help
        moves a category by changing its Parent. Whether the API also rewrites the full path names of
        subcategories isn't documented, so only categories without subcategories are moved: a branch is
        rebuilt by creating the new parent and moving the leaves into it."""

        def build() -> Plan:
            category = self._category(category_id)
            cid = str(int(category_id))
            if fmt.flag(category.get("archived")):
                raise RuleViolation(f"Refused: category {cid} is archived.")
            children = [c for c in self.reader.categories().values() if str(c.get("parentID")) == cid]
            if children:
                raise RuleViolation(f"Refused: category {cid} has {len(children)} subcategories. Lightspeed doesn't say "
                                    "whether their paths follow a move, so only categories without subcategories are "
                                    "moved: create the new parent (create_category) and move the subcategories one "
                                    "by one, then delete the empty old one.")
            parent = str(int(parent_id)) if parent_id else "0"
            if parent == cid:
                raise RuleViolation("Refused: a category can't go under itself.")
            if parent == str(category.get("parentID") or "0"):
                raise RuleViolation(f"Refused: category {cid} is already there.")
            parent_path = ""
            if parent != "0":
                parent_record = self._category(parent)
                if fmt.flag(parent_record.get("archived")):
                    raise RuleViolation(f"Refused: category {parent} is archived.")
                parent_path = fmt.text(parent_record.get("fullPathName")) or ""
            name = fmt.text(category.get("name")) or ""
            self._check_category_name(name, parent, except_id=cid)  # no sibling there with the same name
            old_path = fmt.text(category.get("fullPathName")) or ""
            path = f"{parent_path}/{name}" if parent_path else name
            items, _ = self.client.get_all("Item.json", {"categoryID": cid, "archived": "true"})
            matrices, _ = self.client.get_all("ItemMatrix.json", {"categoryID": cid, "archived": "true"})
            summary = (f"Move category {cid} '{old_path}' -> '{path}'" + (" (top level)" if parent == "0" else "")
                       + f". Its {len(items)} item(s) and {len(matrices)} matrix(es) stay in it, so they move with it. "
                         "Only its parent and path are sent; its name stays.")
            after = None
            if not any(e.get("tool") == "move_category" and e.get("event") == "done"
                       for e in self.writes.write_log.entries()):
                after = ("This is the first category move through the API. Take a snapshot before (take_snapshot) and "
                         "compare after (compare_snapshots) to check the category's path and that its items kept it.")
            return Plan("move_category", summary,
                        [PlannedRequest(f"move category {cid} " + (f"under '{parent_path}'" if parent_path
                                                                   else "to the top level"), "PUT",
                                        f"Category/{cid}.json", {"parentID": parent, "fullPathName": path})],
                        after=after, basis={"timeStamp": category.get("timeStamp")})

        return self._run("move_category", dry_run, confirm_code, build)

    # ---- 25. change stock on hand directly -----------------------------------------------------------------
    # Lightspeed's Item update takes the shop's stock row (ItemShops: its itemShopID and a new qoh). The
    # qoh is the new quantity itself, not a change, so each plan reads the stock now and works the new
    # number out; the stock it read is part of the confirm code, so a sale between the dry run and the
    # approval makes the code stale instead of being overwritten. Not in Lightspeed's current endpoint
    # docs (their developer forum and Cost control help describe it): see NOTES.md.

    MAX_STOCK_ITEMS = 20

    def _stock_changes_confirmed(self) -> bool:
        """Has a stock change ever come back done? Until one has, one item per call."""
        return any(e.get("tool") == "adjust_stock" and e.get("event") == "done"
                   for e in self.writes.write_log.entries())

    def adjust_stock(self, items: list[dict], reason: str, dry_run: bool = True,
                     confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            why = rules.clean(reason)
            if len(why) < 5:
                raise RuleViolation("Refused: say why the stock changes (e.g. 'Broke suit: pants sold alone, leftover "
                                    "jacket to Caravelli Sport Coat 42R'). It is kept in the write log.")
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            first = not self._stock_changes_confirmed()
            limit = 1 if first else self.MAX_STOCK_ITEMS
            if len(items) > limit:
                raise RuleViolation(
                    f"Refused: {len(items)} items; the limit is {limit} per call"
                    + (". Until one stock change has been done and checked (how Lightspeed records it and what it "
                       "does to cost), it is one item per call." if first else "."))
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            shop = self._single_shop()
            found = self._items_by_id(ids)
            requests, warnings = [], []
            read: dict[str, int] = {}
            added = False
            for entry, item_id in zip(items, ids):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                row = next((s for s in fmt.as_list((item.get("ItemShops") or {}).get("ItemShop"))
                            if str(s.get("shopID")) == shop), None)
                if row is None or not fmt.ref_id(row.get("itemShopID")):
                    raise RuleViolation(f"Refused: {item_label(item)} has no stock row for shop {shop}.")
                current = fmt.integer(row.get("qoh")) or 0
                change, set_to = entry.get("change"), entry.get("set_to")
                if (change is None) == (set_to is None):
                    raise RuleViolation(f"Refused: for {item_label(item)} give either change (e.g. -1) or set_to "
                                        "(e.g. 0), not both.")
                if set_to is not None:
                    try:
                        new = int(set_to)
                    except (TypeError, ValueError):
                        raise RuleViolation(f"Refused: set_to '{set_to}' is not a whole number.") from None
                    if new != float(set_to) or not 0 <= new <= MAX_LINE_QUANTITY:
                        raise RuleViolation(f"Refused: set_to must be a whole number from 0 to {MAX_LINE_QUANTITY}.")
                else:
                    try:
                        delta = int(change)
                    except (TypeError, ValueError):
                        raise RuleViolation(f"Refused: change '{change}' is not a whole number.") from None
                    if delta != float(change) or delta == 0 or abs(delta) > MAX_LINE_QUANTITY:
                        raise RuleViolation(f"Refused: change must be a whole number other than 0, at most "
                                            f"{MAX_LINE_QUANTITY} either way.")
                    new = current + delta
                if new == current:
                    raise RuleViolation(f"Refused: {item_label(item)} already has stock {current}.")
                delta = new - current
                added = added or delta > 0
                if new < 0:
                    warnings.append(f"{item_label(item)}: stock would be {new}, still negative.")
                if abs(delta) > 100:
                    warnings.append(f"{item_label(item)}: a change of {delta:+d} units. Check the number.")
                read[item_id] = current
                requests.append(PlannedRequest(
                    f"{item_label(item)}: stock {current} -> {new} ({delta:+d})", "PUT", f"Item/{item_id}.json",
                    {"ItemShops": {"ItemShop": [{"itemShopID": str(row.get("itemShopID")), "qoh": str(new)}]}},
                    before={"itemID": item_id, "itemShopID": str(row.get("itemShopID")), "shopID": shop,
                            "qoh": str(current), "reason": why}))
            warnings.append("No purchase order or inventory count is recorded: the item's stock history shows a change "
                            "made through the API. The reason is kept in this computer's write log.")
            if added:
                warnings.append("Stock added this way gets its cost from Lightspeed's Cost control setting (the item's "
                                "default cost or its average cost), not from an invoice. Goods bought from a vendor go "
                                "through a purchase order instead (intake_invoice).")
            summary = (f"Change the stock on hand of {len(requests)} item(s) in shop {shop}, as listed. Reason: {why}. "
                       "Lightspeed takes the new quantity itself, so each is worked out from the stock read now; if "
                       "anything sells before the approval, this dry run no longer matches and is refused. Only the "
                       "stock row's quantity is sent.")
            after = None
            if first:
                after = ("This is the first stock change through the API. Take a snapshot before (take_snapshot); "
                         "afterwards compare (compare_snapshots) and look at the item's stock history "
                         "(get_stock_history) to see how Lightspeed recorded it and what it did to cost.")
            return Plan("adjust_stock", summary, requests, warnings, after, basis={"shop": shop, "stock": read})

        return self._run("adjust_stock", dry_run, confirm_code, build)

    # ---- 26. tags on items ------------------------------------------------------------------------------
    # Tags hold what a category can't: fabric, finish, construction ("wool", "super-150s", "non-iron",
    # "half-canvas"). Lightspeed's current Item docs list tags only as a relation (TagRelations) and
    # show no way to write them; the request here is the older API's form, an item update with
    # {"Tags": {"tag": [...]}} holding the item's whole tag list. Sending the whole list (tags kept +
    # added) gives the same result whether Lightspeed replaces the list or adds to it. Unconfirmed
    # until a first write is checked: see NOTES.md.

    TAG_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

    @staticmethod
    def _item_tags(item: dict) -> list[str]:
        """An item's tags as read with load_relations Tags ({"tag": [...]}) or TagRelations."""
        found: list[str] = []
        legacy = item.get("Tags")
        for tag in fmt.as_list(legacy.get("tag") if isinstance(legacy, dict) else None):
            if fmt.text(tag) and fmt.text(tag) not in found:
                found.append(fmt.text(tag))
        linked = item.get("TagRelations")
        for relation in fmt.as_list(linked.get("TagRelation") if isinstance(linked, dict) else None):
            name = fmt.text(((relation or {}).get("Tag") or {}).get("name"))
            if name and name not in found:
                found.append(name)
        return found

    def _check_tag(self, tag) -> str:
        """Store tags are lowercase words joined by hyphens, so 'Wool' and 'wool' never become two tags."""
        text = rules.clean(tag)
        if not self.TAG_PATTERN.fullmatch(text):
            suggestion = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
            raise RuleViolation(f"Refused: tag '{tag}' should be lowercase words joined by hyphens"
                                + (f", e.g. '{suggestion}'." if suggestion else "."))
        return text

    def _tags_confirmed(self) -> bool:
        return any(e.get("tool") == "set_item_tags" and e.get("event") == "done"
                   for e in self.writes.write_log.entries())

    def set_item_tags(self, items: list[dict], dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            if not items:
                raise RuleViolation("Refused: give at least one item.")
            first = not self._tags_confirmed()
            limit = 1 if first else MAX_REQUESTS_PER_CALL
            if len(items) > limit:
                raise RuleViolation(
                    f"Refused: {len(items)} items; the limit is {limit} per call"
                    + (". Lightspeed's docs don't show how tags are written, so until a first tag write has been "
                       "done and checked it is one item per call." if first else "."))
            ids = [str(int(entry.get("item_id"))) for entry in items]
            if len(set(ids)) != len(ids):
                raise RuleViolation("Refused: the same item is listed twice.")
            found: dict[str, dict] = {}
            for batch in batches(sorted(set(ids), key=int)):
                rows, _ = self.client.get_all("Item.json", {"itemID": id_filter(batch), "archived": "true",
                                                            "load_relations": relations("Tags", "TagRelations")})
                found.update({str(r.get("itemID")): r for r in rows})
            requests, warnings = [], []
            for entry, item_id in zip(items, ids):
                item = found.get(item_id)
                if item is None:
                    raise RuleViolation(f"Refused: item {item_id} was not found.")
                if fmt.flag(item.get("archived")):
                    raise RuleViolation(f"Refused: {item_label(item)} is archived.")
                add = [self._check_tag(t) for t in entry.get("add") or []]
                remove = [rules.clean(t).lower() for t in entry.get("remove") or []]
                if set(add) & set(remove):
                    raise RuleViolation(f"Refused: {item_label(item)}: a tag can't be added and removed at once.")
                current = self._item_tags(item)
                missing = [t for t in remove if t not in {c.lower() for c in current}]
                if missing:
                    raise RuleViolation(f"Refused: {item_label(item)} has no tag {', '.join(missing)} "
                                        f"(its tags: {', '.join(current) or 'none'}).")
                kept = [t for t in current if t.lower() not in remove]
                new = kept + [t for t in add if t not in {k.lower() for k in kept}]
                if new == current:
                    raise RuleViolation(f"Refused: nothing to change on {item_label(item)}'s tags.")
                changes = [f"+{t}" for t in new if t not in current] + [f"-{t}" for t in current if t not in new]
                requests.append(PlannedRequest(f"{item_label(item)}: tags {', '.join(new) or '(none)'} "
                                               f"({' '.join(changes)})", "PUT", f"Item/{item_id}.json",
                                               {"Tags": {"tag": new}}, before={"itemID": item_id, "tags": current}))
            warnings.append("Lightspeed's current docs don't show how tags are written; this uses the older API's "
                            "form ({\"Tags\": {\"tag\": [...]}}, the item's whole tag list). If Lightspeed refuses it, "
                            "nothing changes." if first else
                            "Each item's whole tag list is sent: the tags it keeps and the new ones.")
            scopes = info.token_summary(self.writes.tokens.store).get("scopes")
            if isinstance(scopes, list) and scopes and "employee:tags" not in scopes:
                warnings.append("This computer's Lightspeed login doesn't have the employee:tags permission yet, so "
                                "Lightspeed may refuse it: re-run bootstrap.py first (server_info lists the login's "
                                "permissions).")
            summary = (f"Set the tags of {len(requests)} item(s) as listed. Only the tags are sent; the items' tags "
                       "before are kept in the write log.")
            after = None
            if first:
                after = ("This is the first tag write. Afterwards check the item (api_get Item/<id>.json with "
                         "load_relations [\"Tags\",\"TagRelations\"]) to see that the tags are there.")
            return Plan("set_item_tags", summary, requests, warnings, after,
                        basis={"tags": {i: self._item_tags(found[i]) for i in ids}})

        return self._run("set_item_tags", dry_run, confirm_code, build)

    # ---- 20. store discounts, markdowns and the discountable flag (2026-12-19) ------------------------------
    #
    # Store discounts are Lightspeed's Discount records: a name and either a percent or a dollar amount off,
    # picked by the cashier at checkout. Lightspeed R-Series has no sale-price field on an item: the item's
    # price levels are Default, MSRP and Online, and extra price levels (PriceLevel) answer 403 to this login
    # and apply by customer type, not by date. So a markdown here lowers the item's Default price and keeps
    # the price it had before in state/markdowns.json, so end_markdown can put it back.

    MAX_DISCOUNT_NAME = 255

    def _discounts(self, include_archived: bool = True) -> list[dict]:
        params = {"archived": "true"} if include_archived else {}
        rows, _ = self.client.get_all("Discount.json", params)
        return rows

    @staticmethod
    def _discount_view(d: dict) -> dict:
        percent = fmt.number(d.get("discountPercent")) or 0
        amount = fmt.number(d.get("discountAmount")) or 0
        kind = f"{round(percent * 100, 2):g}% off" if percent else (f"${amount:.2f} off" if amount else "nothing off")
        return fmt.prune({"discount_id": fmt.integer(d.get("discountID")), "name": fmt.text(d.get("name")),
                          "takes": kind, "percent": round(percent * 100, 4) if percent else None,
                          "amount": amount or None, "require_customer": fmt.flag(d.get("requireCustomer")),
                          "archived": fmt.flag(d.get("archived")) or None, "updated": fmt.text(d.get("timeStamp"))})

    def list_discounts(self, include_archived: bool = False) -> dict:
        rows = self._discounts(include_archived)
        return {"count": len(rows), "discounts": [self._discount_view(d) for d in
                                                  sorted(rows, key=lambda d: int(d.get("discountID") or 0))],
                "note": "Store discounts are chosen by the cashier at checkout in Lightspeed; they don't change "
                        "item prices. Markdowns (lower Default prices) are list_markdowns."}

    @staticmethod
    def _discount_value(percent, amount) -> tuple[str, str, str]:
        """(discountPercent, discountAmount, words) for exactly one of percent (e.g. 20 = 20%) or amount."""
        if (percent is None) == (amount is None):
            raise RuleViolation("Refused: give exactly one of percent (e.g. 20 for 20% off) or amount (dollars off).")
        if percent is not None:
            try:
                p = float(percent)
            except (TypeError, ValueError):
                raise RuleViolation(f"Refused: percent '{percent}' is not a number.") from None
            if not math.isfinite(p) or p <= 0 or p > 100:
                raise RuleViolation(f"Refused: percent must be more than 0 and at most 100 (got {percent}).")
            if 0 < p < 1:
                raise RuleViolation(f"Refused: percent {percent} is under 1%. Give the percent itself, e.g. 20 for 20% "
                                    "off, not 0.2.")
            return f"{round(p / 100, 4):g}", "0", f"{p:g}% off"
        value = money(amount, "amount")
        return "0", value, f"${value} off"

    def _check_discount_name(self, name, discounts: list[dict], except_id: str | None = None) -> str:
        clean = rules.clean(name or "")
        if not clean:
            raise RuleViolation("Refused: a discount needs a name (cashiers pick it by name at checkout).")
        if len(clean) > self.MAX_DISCOUNT_NAME:
            raise RuleViolation(f"Refused: the name is {len(clean)} characters; the limit is {self.MAX_DISCOUNT_NAME}.")
        for d in discounts:
            if fmt.flag(d.get("archived")) or str(d.get("discountID")) == str(except_id):
                continue
            if (fmt.text(d.get("name")) or "").lower() == clean.lower():
                raise RuleViolation(f"Refused: discount {d.get('discountID')} is already called '{d.get('name')}'.")
        return clean

    def create_discount(self, name: str, percent: float | None = None, amount: float | None = None,
                        require_customer: bool = False, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            discounts = self._discounts()
            clean = self._check_discount_name(name, discounts)
            pct, amt, words = self._discount_value(percent, amount)
            body = {"name": clean, "discountPercent": pct, "discountAmount": amt,
                    "requireCustomer": "true" if require_customer else "false"}
            warnings = []
            same = [d for d in discounts if not fmt.flag(d.get("archived"))
                    and (fmt.number(d.get("discountPercent")) or 0) == float(pct)
                    and (fmt.number(d.get("discountAmount")) or 0) == float(amt)]
            if same:
                warnings.append(f"Discount {same[0].get('discountID')} '{same[0].get('name')}' already takes {words}.")
            if amt != "0":
                warnings.append(f"A dollar discount takes ${amt} off whatever it is applied to at checkout; Lightspeed "
                                "doesn't tie it to an item or a price.")
            summary = (f"Create store discount '{clean}': {words}"
                       + (", customer required" if require_customer else "")
                       + ". Cashiers can pick it at checkout as soon as it exists. No item prices change.")
            return Plan("create_discount", summary,
                        [PlannedRequest(f"new discount '{clean}' ({words})", "POST", "Discount.json", body,
                                        creates="discount")], warnings)

        return self._run("create_discount", dry_run, confirm_code, build)

    def _discount(self, discount_id) -> dict:
        wanted = str(int(discount_id))
        for d in self._discounts():
            if str(d.get("discountID")) == wanted:
                return d
        raise RuleViolation(f"Refused: discount {discount_id} was not found.")

    def update_discount(self, discount_id: int, name: str | None = None, percent: float | None = None,
                        amount: float | None = None, require_customer: bool | None = None, dry_run: bool = True,
                        confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            current = self._discount(discount_id)
            if fmt.flag(current.get("archived")):
                raise RuleViolation(f"Refused: discount {discount_id} '{current.get('name')}' is archived.")
            body, changes = {}, []
            if name is not None:
                clean = self._check_discount_name(name, self._discounts(), except_id=str(int(discount_id)))
                if clean != fmt.text(current.get("name")):
                    body["name"] = clean
                    changes.append(f"name '{current.get('name')}' -> '{clean}'")
            if percent is not None or amount is not None:
                pct, amt, words = self._discount_value(percent, amount)
                old = self._discount_view(current)["takes"]
                if (fmt.number(current.get("discountPercent")) or 0) != float(pct) \
                        or (fmt.number(current.get("discountAmount")) or 0) != float(amt):
                    body.update({"discountPercent": pct, "discountAmount": amt})
                    changes.append(f"{old} -> {words}")
            if require_customer is not None and require_customer != bool(fmt.flag(current.get("requireCustomer"))):
                body["requireCustomer"] = "true" if require_customer else "false"
                changes.append(f"customer required {'yes' if require_customer else 'no'}")
            if not body:
                raise RuleViolation(f"Refused: nothing to change on discount {discount_id} '{current.get('name')}'.")
            summary = (f"Change store discount {discount_id} '{current.get('name')}': " + "; ".join(changes)
                       + ". Only these fields are sent. Sales already made keep the discount they got.")
            return Plan("update_discount", summary,
                        [PlannedRequest(f"discount {discount_id}: " + "; ".join(changes), "PUT",
                                        f"Discount/{int(discount_id)}.json", body,
                                        before=self._discount_view(current))])

        return self._run("update_discount", dry_run, confirm_code, build)

    def archive_discount(self, discount_id: int, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        def build() -> Plan:
            current = self._discount(discount_id)
            if fmt.flag(current.get("archived")):
                raise RuleViolation(f"Refused: discount {discount_id} '{current.get('name')}' is already archived.")
            view = self._discount_view(current)
            summary = (f"Archive store discount {discount_id} '{view.get('name')}' ({view['takes']}): cashiers can no "
                       "longer pick it. Past sales keep it. Lightspeed archives on DELETE (not yet seen live for "
                       "discounts; check the discount afterwards with list_discounts include_archived=true).")
            return Plan("archive_discount", summary,
                        [PlannedRequest(f"archive discount {discount_id} '{view.get('name')}'", "DELETE",
                                        f"Discount/{int(discount_id)}.json", None, before=view)])

        return self._run("archive_discount", dry_run, confirm_code, build)

    # ---- markdowns: a lower Default price, with the price before kept so it can be put back --------------

    def _markdowns_path(self) -> Path:
        return Path(self.writes.write_log.path).parent / "markdowns.json"

    def _markdowns(self) -> dict[str, dict]:
        try:
            data = json.loads(self._markdowns_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_markdowns(self, data: dict[str, dict]) -> None:
        path = self._markdowns_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
        tmp.replace(path)

    def _target_items(self, item_ids: list[int] | None, matrix_id: int | None) -> tuple[list[dict], str]:
        """Active items named by ID, or a matrix's active items (lowest IDs first), and words for the summary."""
        if (not item_ids) == (matrix_id is None):
            raise RuleViolation("Refused: give either item_ids or matrix_id (not both).")
        if matrix_id is not None:
            matrix = self.reader._matrix_record(int(matrix_id))
            if matrix is None:
                raise RuleViolation(f"Refused: matrix {matrix_id} was not found (or can't be read).")
            children, _ = self.client.get_all("Item.json", {"itemMatrixID": str(int(matrix_id))})
            active = sorted((c for c in children if not fmt.flag(c.get("archived"))),
                            key=lambda c: int(c.get("itemID") or 0))
            if not active:
                raise RuleViolation(f"Refused: matrix {matrix_id} has no active items.")
            return active, f"matrix {matrix_id} '{fmt.text(matrix.get('description')) or ''}'"
        ids = [str(int(i)) for i in item_ids]
        if len(set(ids)) != len(ids):
            raise RuleViolation("Refused: the same item is listed twice.")
        found = self._items_by_id(ids)
        items = []
        for item_id in ids:
            item = found.get(item_id)
            if item is None:
                raise RuleViolation(f"Refused: item {item_id} was not found.")
            if fmt.flag(item.get("archived")):
                raise RuleViolation(f"Refused: {item_label(item)} is archived.")
            items.append(item)
        return items, f"{len(items)} item(s)"

    @staticmethod
    def _levels_with_default(item: dict, new_default: str) -> list[dict]:
        """All of the item's price levels, Default replaced: no level is ever blanked."""
        current = {str(p.get("useTypeID")): p for p in fmt.as_list((item.get("Prices") or {}).get("ItemPrice"))}
        levels = [{"amount": new_default, "useTypeID": "1", "useType": "Default"}]
        for _, type_id, use_type in InventoryWriter.PRICE_LEVELS[1:]:
            amount = (current.get(type_id) or {}).get("amount")
            if amount is not None:
                levels.append({"amount": str(amount), "useTypeID": type_id, "useType": use_type})
        return levels

    @staticmethod
    def _markdown_price(original: float, percent_off: float | None, price: float | None, end_in_95: bool) -> str:
        if percent_off is not None:
            p = float(percent_off)
            if not math.isfinite(p) or p <= 0 or p >= 100:
                raise RuleViolation(f"Refused: percent_off must be more than 0 and under 100 (got {percent_off}).")
            value = original * (1 - p / 100)
        else:
            value = float(money(price, "price"))
        if end_in_95:
            value = math.floor(value + 0.05) - 0.05  # down to the nearest .95 (419.97 -> 419.95, 419.90 -> 418.95)
            if value <= 0:
                raise RuleViolation("Refused: rounding to .95 leaves no price.")
        return f"{round(value, 2):.2f}"

    def markdown_items(self, item_ids: list[int] | None = None, matrix_id: int | None = None,
                       percent_off: float | None = None, price: float | None = None, end_in_95: bool = False,
                       allow_below_cost: bool = False, dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Lower items' Default price. percent_off is taken from the price before any markdown (the one kept in
        markdowns.json), so a second markdown of 40% replaces a first of 30% instead of compounding."""
        planned: list[tuple[str, str, str, str]] = []  # (item_id, original, new price, label), in request order

        def build() -> Plan:
            planned.clear()
            if (percent_off is None) == (price is None):
                raise RuleViolation("Refused: give exactly one of percent_off or price.")
            items, scope = self._target_items(item_ids, matrix_id)
            saved = self._markdowns()
            requests, warnings, below_cost, already = [], [], [], 0
            for item in items:
                item_id = str(item.get("itemID"))
                current = fmt.prices(item).get("Default")
                if current is None or current <= 0:
                    warnings.append(f"{item_label(item)} has no Default price; skipped.")
                    continue
                original = float(saved[item_id]["original"]) if item_id in saved else float(current)
                new = self._markdown_price(original, percent_off, price, end_in_95)
                if abs(float(new) - float(current)) < 0.005:
                    already += 1
                    continue
                if float(new) >= original:
                    raise RuleViolation(f"Refused: {item_label(item)}: {new} is not below its price before markdown "
                                        f"{original:.2f}. To raise a price use update_item_prices; to undo a markdown "
                                        "use end_markdown.")
                cost = fmt.number(item.get("defaultCost")) or 0
                if float(new) <= cost:
                    below_cost.append(f"{item_label(item)} ({new} vs cost {cost:.2f})")
                off = round((1 - float(new) / original) * 100, 1)
                label = (f"{item_label(item)}: Default {current:.2f} -> {new} ({off:g}% under {original:.2f})")
                requests.append(PlannedRequest(label, "PUT", f"Item/{item_id}.json",
                                               {"Prices": {"ItemPrice": self._levels_with_default(item, new)}},
                                               before={"itemID": item_id, "Prices": item.get("Prices")}))
                planned.append((item_id, f"{original:.2f}", new, item_label(item)))
            if below_cost and not allow_below_cost:
                raise RuleViolation("Refused: these would sell at or below cost: " + "; ".join(below_cost[:10])
                                    + (f" and {len(below_cost) - 10} more" if len(below_cost) > 10 else "")
                                    + ". Pass allow_below_cost=true if that is intended.")
            if below_cost:
                warnings.append(f"{len(below_cost)} item(s) will sell at or below cost (allowed): "
                                + "; ".join(below_cost[:5]))
            if not requests:
                raise RuleViolation(f"Refused: nothing to change; every item in {scope} is already at that price"
                                    + (f" ({already})." if already else "."))
            left = len(requests) - MAX_REQUESTS_PER_CALL
            if left > 0:
                warnings.append(f"{left} more item(s) still need the markdown: call again after this one (items "
                                "already at the new price are skipped).")
                del requests[MAX_REQUESTS_PER_CALL:]
                del planned[MAX_REQUESTS_PER_CALL:]
            if matrix_id is not None:
                warnings.append("Only the items' prices change. The matrix's own Default price stays as it is, so a "
                                "variant added later gets the full price.")
            if already:
                warnings.append(f"{already} item(s) already at that price were left out.")
            how = f"{percent_off:g}% off the price before markdown" if percent_off is not None else f"{price:.2f}"
            summary = (f"Mark down {len(requests)} item(s) in {scope} to {how}"
                       + (", rounded down to .95" if end_in_95 else "")
                       + ". Only the Default price changes (MSRP and Online are sent back as they are). The price "
                         "before markdown is kept on this computer (markdowns.json) so end_markdown can restore it. "
                         "Store discounts at checkout still apply on top unless the item is set not discountable.")
            return Plan("markdown_items", summary, requests, warnings,
                        basis={"originals": {p[0]: p[1] for p in planned}})

        result = self._run("markdown_items", dry_run, confirm_code, build)
        if not result.get("dry_run"):
            done = len(result.get("done") or [])
            saved = self._markdowns()
            when = datetime.now().isoformat(timespec="seconds")
            for item_id, original, new, label in planned[:done]:
                entry = saved.get(item_id) or {"original": original, "since": when}
                entry.update({"markdown": new, "item": label, "updated": when})
                saved[item_id] = entry
            if done:
                self._save_markdowns(saved)
        return result

    def end_markdown(self, item_ids: list[int] | None = None, matrix_id: int | None = None, all_items: bool = False,
                     dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Put marked-down items back to the Default price they had before markdown_items lowered it."""
        planned: list[str] = []

        def build() -> Plan:
            planned.clear()
            saved = self._markdowns()
            if all_items:
                if item_ids or matrix_id is not None:
                    raise RuleViolation("Refused: all_items=true takes no item_ids or matrix_id.")
                if not saved:
                    raise RuleViolation("Refused: no items are marked down (markdowns.json is empty).")
                found = self._items_by_id(list(saved))
                items, scope = [found[i] for i in sorted(saved, key=int) if i in found], "every marked-down item"
            else:
                items, scope = self._target_items(item_ids, matrix_id)
            requests, warnings, not_marked = [], [], []
            for item in items:
                item_id = str(item.get("itemID"))
                entry = saved.get(item_id)
                if entry is None:
                    not_marked.append(item_label(item))
                    continue
                if fmt.flag(item.get("archived")):
                    warnings.append(f"{item_label(item)} is archived; its markdown record is kept, price untouched.")
                    continue
                current = fmt.prices(item).get("Default")
                if current is None or abs(current - float(entry["markdown"])) > 0.005:
                    warnings.append(f"{item_label(item)}: Default is {current} now, not the markdown price "
                                    f"{entry['markdown']}, so someone changed it since; left alone (its markdown "
                                    "record is kept).")
                    continue
                original = money(entry["original"], "price before markdown")
                requests.append(PlannedRequest(f"{item_label(item)}: Default {current:.2f} -> {original} (back to "
                                               "before markdown)", "PUT", f"Item/{item_id}.json",
                                               {"Prices": {"ItemPrice": self._levels_with_default(item, original)}},
                                               before={"itemID": item_id, "Prices": item.get("Prices")}))
                planned.append(item_id)
            if not_marked and matrix_id is None and not all_items:
                raise RuleViolation("Refused: not marked down by markdown_items: " + "; ".join(not_marked[:10]) + ".")
            if not requests:
                raise RuleViolation(f"Refused: nothing to restore in {scope}.")
            left = len(requests) - MAX_REQUESTS_PER_CALL
            if left > 0:
                warnings.append(f"{left} more item(s) still to restore: call again after this one.")
                del requests[MAX_REQUESTS_PER_CALL:]
                del planned[MAX_REQUESTS_PER_CALL:]
            summary = (f"End the markdown on {len(requests)} item(s) in {scope}: each Default price goes back to what "
                       "it was before markdown_items. MSRP and Online are sent back as they are.")
            return Plan("end_markdown", summary, requests, warnings,
                        basis={"originals": {i: saved[i]["original"] for i in planned}})

        result = self._run("end_markdown", dry_run, confirm_code, build)
        if not result.get("dry_run"):
            done = len(result.get("done") or [])
            if done:
                saved = self._markdowns()
                for item_id in planned[:done]:
                    saved.pop(item_id, None)
                self._save_markdowns(saved)
        return result

    def list_markdowns(self) -> dict:
        saved = self._markdowns()
        rows = [{"item_id": int(i), "item": e.get("item"), "price_before": e.get("original"),
                 "markdown_price": e.get("markdown"), "since": e.get("since")}
                for i, e in sorted(saved.items(), key=lambda kv: int(kv[0]))]
        return {"count": len(rows), "markdowns": rows, "file": str(self._markdowns_path()),
                "note": "Kept on this computer by markdown_items; end_markdown restores the price before. A price "
                        "changed in Lightspeed since isn't reflected here until end_markdown checks it."}

    # ---- the discountable flag ------------------------------------------------------------------------

    def set_discountable(self, discountable: bool, item_ids: list[int] | None = None, matrix_id: int | None = None,
                         dry_run: bool = True, confirm_code: str | None = None) -> dict:
        """Whether store discounts can be applied to items at checkout. Only `discountable` is sent."""

        def build() -> Plan:
            items, scope = self._target_items(item_ids, matrix_id)
            value = "true" if discountable else "false"
            pending = [i for i in items if bool(fmt.flag(i.get("discountable"))) != bool(discountable)
                       or i.get("discountable") in (None, "")]
            if not pending:
                raise RuleViolation(f"Refused: nothing to change; every item in {scope} is already "
                                    f"{'discountable' if discountable else 'not discountable'}.")
            batch = pending[:MAX_REQUESTS_PER_CALL]
            requests = [PlannedRequest(f"{item_label(i)}: discountable {fmt.text(i.get('discountable')) or '?'} -> "
                                       f"{value}", "PUT", f"Item/{i.get('itemID')}.json", {"discountable": value})
                        for i in batch]
            warnings = []
            if len(pending) > len(batch):
                warnings.append(f"{len(pending) - len(batch)} more item(s) still to change: call again after this one.")
            if len(items) > len(pending):
                warnings.append(f"{len(items) - len(pending)} item(s) already had that setting and were left out.")
            summary = (f"Set {len(batch)} item(s) in {scope} to "
                       + ("discountable: store discounts can be applied to them at checkout."
                          if discountable else "not discountable: store discounts at checkout skip them.")
                       + " Only that flag is sent.")
            return Plan("set_discountable", summary, requests, warnings)

        return self._run("set_discountable", dry_run, confirm_code, build)
