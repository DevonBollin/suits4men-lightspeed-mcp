"""MCP server for Claude Desktop: tools for the Suits 4 Men Lightspeed account.

Claude Desktop starts this file over stdio (see README.md). Do not print() in
here: stdout carries the MCP protocol. Logging goes to stderr, which Claude
Desktop saves in its MCP logs (%APPDATA%\\Claude\\logs\\mcp-server-lightspeed.log).

The read tools' logic lives in lightspeed_mcp/reader.py and only ever sends
GET. The five write tools' logic lives in lightspeed_mcp/writer.py: they
default to dry runs, and a real write needs the master write switch
(lightspeed_mcp/write_path.py) plus the confirm code of an approved dry run.
This file only describes the tools for Claude and turns results into compact JSON text.
"""

from __future__ import annotations

import inspect
import json
import logging
import sys
import threading
from pathlib import Path
from typing import Annotated

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field, ValidationError

from lightspeed_mcp import counts, info, intake, labels, snapshots
from lightspeed_mcp import sales_months as sales_months_module
from lightspeed_mcp.client import LightspeedClient, make_http
from lightspeed_mcp.errors import LightspeedError, NotBootstrappedError
from lightspeed_mcp.reader import PO_STATUSES, InventoryReader
from lightspeed_mcp.secret_store import SecretStore
from lightspeed_mcp.tokens import TokenManager
from lightspeed_mcp.write_path import WriteClient, WriteLog, WriteSwitch, direct_stock_changes, write_log_report
from lightspeed_mcp.writer import InventoryWriter

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx logs every request URL at INFO; keep the log about our own events.
logging.getLogger("httpx").setLevel(logging.WARNING)

mcp = MCPServer(
    "suits4men-lightspeed",
    instructions=(
        "Access to the Suits 4 Men Lightspeed Retail (R-Series) account: items, item matrices, attribute sets, "
        "vendors, manufacturers, categories, purchase orders, stock and stock history, sales history, inventory "
        "counts, special orders, vendor returns and vendor catalogs. Results are trimmed JSON with IDs; long lists "
        "come as {columns, rows} tables. Use api_get for any field the other tools leave out. The read tools and "
        "api_get can never change anything. The write tools (matrices, items, SKUs, UPCs, vendor numbers, purchase "
        "orders and their lines, invoice intake, categories, stock changes, archiving one item) default to dry "
        "runs that send nothing. "
        "For an invoice or packing slip: match_invoice_lines, then intake_invoice. Matrices can never be "
        "archived. Never make a "
        "real write unless the user, in this chat, has approved that exact dry run; an approval covers one write "
        "only. Real writes are refused while the store owner has writes turned off. suggest_custom_skus gives "
        "unused SKUs, show_write_log lists what has been written, and take_snapshot / compare_snapshots save and "
        "compare a read-only copy of the inventory data (good before and after a real write). sales_report covers a "
        "year or more of sales a month at a time. For counting a section: count_sheet, read_count_sheet, "
        "create_inventory_count, settle_section. For relabeling: queue_labels and label_queue (a CSV for the label "
        "printer; the API can't print labels)."
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
# Tells Claude Desktop these tools can change data (even though they default to dry runs).
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=True)
# take_snapshot only reads Lightspeed, but it adds files to backups/ on this computer.
LOCAL_FILES = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)

_reader: InventoryReader | None = None
_reader_lock = threading.Lock()
_writer: InventoryWriter | None = None
_writer_lock = threading.Lock()
_snapshots: snapshots.SnapshotRunner | None = None
_snapshots_lock = threading.Lock()


def reader() -> InventoryReader:
    """Build the client on first use, so the server starts even before bootstrap.py has run."""
    global _reader
    with _reader_lock:
        if _reader is None:
            store = SecretStore()
            app = store.load_app()
            if app is None or not app.account_id:
                raise NotBootstrappedError("This computer has not been connected to Lightspeed yet.")
            tokens = TokenManager(store, make_http())
            _reader = InventoryReader(LightspeedClient(app.account_id, tokens))
        return _reader


def writer() -> InventoryWriter:
    """The write tools' logic. Its WriteClient shares the read client's tokens and rate limiter."""
    global _writer
    read = reader()
    with _writer_lock:
        if _writer is None:
            client = read.client
            _writer = InventoryWriter(read, WriteClient(client.account_id, client.tokens, client.limiter))
        return _writer


def snapshot_runner() -> snapshots.SnapshotRunner:
    """Takes snapshots in the background with the GET-only read client."""
    global _snapshots
    read = reader()
    with _snapshots_lock:
        if _snapshots is None:
            _snapshots = snapshots.SnapshotRunner(read.client)
        return _snapshots


def local():
    """For tools that only look at files on this computer: no Lightspeed client needed."""
    return None


def run(call, logic=reader) -> str:
    """Run one tool call; return compact JSON, or raise ToolError with a readable message."""
    try:
        result = call(logic())
    except (LightspeedError, ValueError) as e:
        raise ToolError(str(e)) from e
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def tool(fn):
    return mcp.tool(annotations=READ_ONLY, structured_output=False)(fn)


# Appended to every write tool's description.
WRITE_STEPS = """
How every write tool works:
1. Call it with dry_run=true (the default). Nothing is sent. It returns the exact method, path and JSON body of
   each request, a plain-language summary, warnings, and a confirm_code.
2. Show the user the summary, the warnings and the request bodies, and ask whether to make this change.
3. Only if the user approves in this chat, call the tool again with the same arguments, dry_run=false and that
   confirm_code. An approval covers that one change only. If anything changed in between, the code no longer
   matches and the call is refused: run the dry run again.
Real writes are refused while the store owner has writes turned off on this computer; say so and stop. The
store's rules (the owner's draft inventory structure: each garment type has one matrix type, MT1 Color/Size/Fit
for tailored clothing and dress and tux shirts, MT2 Color/Size/Width for shoes, MT3 Color/Size for garments
without a fit, MT4 Color for one-size accessories; a matrix sits in its garment type's category and its
description names the garment; matrices by garment type, never color; vendor naming kept as is, Fit 'Standard'
when the vendor names none; sizes in the store's format: 40R, waist only for pants, '15.5 34/35' for shirts,
10.5 for shoes, S-6XL otherwise; a 3pc bought as one SKU is one item in its line's '{Line} 3pc Suit' matrix
(spelled '3pc'); no boys' items; plain descriptions; one unique 6-digit custom SKU
per item) are enforced: a refusal says which rule.
"""


def write_tool(fn):
    description = inspect.cleandoc(fn.__doc__ or "") + "\n" + WRITE_STEPS
    return mcp.tool(annotations=WRITES, description=description, structured_output=False)(fn)


DryRun = Annotated[bool, Field(description="True (default): only show what would be sent. False: send it, which needs "
                                           "confirm_code and the user's approval of the dry run.")]
ConfirmCode = Annotated[str | None, Field(description="With dry_run=false: the confirm_code from the approved dry run.")]


# ---- items ------------------------------------------------------------------------


@tool
def search_items(
    description: Annotated[str | None, Field(description="Words in the item description, in this order, case-insensitive. 'navy slim' finds 'Navy Super 120s Slim Suit'.")] = None,
    upc: Annotated[str | None, Field(description="UPC. Exact match; use % as a wildcard, e.g. '0123%'.")] = None,
    custom_sku: Annotated[str | None, Field(description="Custom SKU. Exact match; % is a wildcard.")] = None,
    manufacturer_sku: Annotated[str | None, Field(description="Manufacturer SKU (vendor style code). Exact match; % is a wildcard.")] = None,
    vendor: Annotated[str | None, Field(description="Default vendor: a vendor ID, or part of the vendor name.")] = None,
    category: Annotated[str | None, Field(description="A category ID or part of its path; subcategories are included.")] = None,
    include_archived: Annotated[bool, Field(description="Also return archived items.")] = False,
    limit: Annotated[int, Field(description="Maximum items to return (1-500).")] = 50,
) -> str:
    """Find items. Filters combine with AND; give at least one.

    Each result has item_id, description, SKUs (custom_sku/upc/manufacturer_sku are
    shown as null when blank), matrix_id, attribute values (e.g. Color/Size/Fit),
    vendor, category_id, total quantity on hand, default price and default cost.
    Use get_item for full detail or get_matrix for a whole matrix.
    """
    return run(lambda r: r.search_items(description, upc, custom_sku, manufacturer_sku, vendor, category,
                                        include_archived, limit))


@tool
def get_item(
    item_id: Annotated[int | None, Field(description="Lightspeed itemID.")] = None,
    sku: Annotated[str | None, Field(description="Instead of item_id: a custom SKU, UPC, EAN, manufacturer SKU or system SKU.")] = None,
) -> str:
    """Full detail for one item: SKUs, matrix, attribute set and values, vendor and vendor
    item numbers, category, manufacturer, cost, prices, and stock per shop (qoh, reorder
    point/level, average cost)."""
    return run(lambda r: r.get_item(item_id, sku))


@tool
def get_matrix(
    matrix_id: Annotated[int, Field(description="Lightspeed itemMatrixID (search_items returns it as matrix_id).")],
    attribute_value: Annotated[str | None, Field(description="Only list children with this exact attribute value, e.g. 'Black', '42R' or 'Slim'.")] = None,
    in_stock_only: Annotated[bool, Field(description="Only list children with quantity on hand above 0.")] = False,
    include_archived: Annotated[bool, Field(description="Also include archived child items.")] = False,
) -> str:
    """An item matrix: its attribute set, the attribute values in use, counts (children,
    children missing a custom SKU, total quantity on hand), and the child items as a table
    (columns + rows) with SKUs, attribute values, quantity on hand, price and default cost.
    The counts always cover the whole matrix; the filters only narrow the table."""
    return run(lambda r: r.get_matrix(matrix_id, attribute_value, in_stock_only, include_archived))


@tool
def list_attribute_sets(
    include_archived: Annotated[bool, Field(description="Include archived attribute sets.")] = False,
) -> str:
    """Attribute sets (the matrix types, e.g. Color/Size/Fit) with their attribute names."""
    return run(lambda r: r.list_attribute_sets(include_archived))


# ---- vendors and categories ---------------------------------------------------------------


@tool
def list_vendors(
    name_contains: Annotated[str | None, Field(description="Only vendors whose name contains these words, in order.")] = None,
    include_archived: Annotated[bool, Field(description="Include archived vendors.")] = False,
    limit: Annotated[int, Field(description="Maximum vendors to return (1-1000).")] = 200,
) -> str:
    """Vendors with vendor_id, name and account number, sorted by name. The account has
    several hundred vendors, so pass name_contains when looking for one."""
    return run(lambda r: r.list_vendors(name_contains, include_archived, limit))


@tool
def list_categories(
    name_contains: Annotated[str | None, Field(description="Only categories whose full path contains this text.")] = None,
    include_archived: Annotated[bool, Field(description="Include archived categories.")] = False,
) -> str:
    """The category tree: category_id, name, full path, parent_id and depth, sorted by path."""
    return run(lambda r: r.list_categories(name_contains, include_archived))


# ---- purchase orders ------------------------------------------------------------------------


@tool
def list_purchase_orders(
    vendor: Annotated[str | None, Field(description="A vendor ID or part of the vendor name.")] = None,
    status: Annotated[str, Field(description=f"One of: {', '.join(PO_STATUSES)}. 'not_finished' = anything not completed.")] = "all",
    limit: Annotated[int, Field(description="Maximum purchase orders to return (1-200), newest first.")] = 25,
) -> str:
    """Purchase orders, newest first: order_id, status, vendor, reference number, dates and total quantity."""
    return run(lambda r: r.list_purchase_orders(vendor, status, limit))


@tool
def get_purchase_order(
    order_id: Annotated[int, Field(description="Lightspeed orderID.")],
) -> str:
    """One purchase order with every line: item, SKUs, quantity ordered, quantity checked in,
    unit cost and line total, plus order totals."""
    return run(lambda r: r.get_purchase_order(order_id))


# ---- matrices and manufacturers ---------------------------------------------------------------


@tool
def search_matrices(
    description: Annotated[str | None, Field(description="Words in the matrix description, in order, e.g. 'caravelli'.")] = None,
    vendor: Annotated[str | None, Field(description="Default vendor: an ID or part of the name.")] = None,
    category: Annotated[str | None, Field(description="A category ID or part of its path; subcategories included.")] = None,
    attribute_set_id: Annotated[int | None, Field(description="Only matrices using this attribute set (5 = Color/Size/Fit).")] = None,
    include_archived: Annotated[bool, Field(description="Also return archived matrices.")] = False,
    limit: Annotated[int, Field(description="Maximum matrices to return (1-500).")] = 50,
) -> str:
    """Find item matrices: matrix_id, description, attribute set, vendor, category, default
    price and cost. Use get_matrix for a matrix's child items."""
    return run(lambda r: r.search_matrices(description, vendor, category, attribute_set_id, include_archived, limit))


@tool
def list_manufacturers(
    name_contains: Annotated[str | None, Field(description="Only manufacturers whose name contains these words.")] = None,
    limit: Annotated[int, Field(description="Maximum to return (1-1000).")] = 200,
) -> str:
    """Manufacturers (brands, e.g. Caravelli), with manufacturer_id. Vendors are who the store buys from."""
    return run(lambda r: r.list_manufacturers(name_contains, limit))


# ---- stock and sales history --------------------------------------------------------------------


@tool
def get_stock_history(
    item_id: Annotated[int | None, Field(description="One item.")] = None,
    sku: Annotated[str | None, Field(description="Or one item by custom SKU, UPC, EAN, manufacturer or system SKU.")] = None,
    matrix_id: Annotated[int | None, Field(description="Or every child of a matrix.")] = None,
    days: Annotated[int, Field(description="How far back to look (1-180 days).")] = 30,
    limit: Annotated[int, Field(description="Maximum log entries (or, store-wide, items) to list.")] = 100,
) -> str:
    """Every change to quantity on hand (sales, PO check-ins, counts, returns, manual
    adjustments, negative-stock auto-fixes), newest first, with a summary by reason and how
    many changes pushed stock negative. With no item, SKU or matrix: a store-wide summary and
    the items that went negative most often. A change made with adjust_stock carries its reason
    (from this computer's write log) as a note. Reads the whole store's log for the period
    (about 1,300 entries per 30 days), so long periods take a while."""
    return run(lambda r: r.get_stock_history(item_id, sku, matrix_id, days, limit,
                                             direct_stock_changes(WriteLog())))


@tool
def get_sales_history(
    item_id: Annotated[int | None, Field(description="One item.")] = None,
    sku: Annotated[str | None, Field(description="Or one item by custom SKU, UPC, EAN, manufacturer or system SKU.")] = None,
    matrix_id: Annotated[int | None, Field(description="Or every child of a matrix (adds units by Color/Size/Fit).")] = None,
    days: Annotated[int, Field(description="How far back to look (1-365 days).")] = 90,
    limit: Annotated[int, Field(description="Maximum items to list.")] = 50,
) -> str:
    """Units sold, units returned, net sales (after discounts, before tax) and cost of goods
    from completed sales. For a matrix, also net units by each attribute value (which colors,
    sizes and fits sell). With no item, SKU or matrix: the store's top sellers. Rows include
    current quantity on hand for comparison."""
    return run(lambda r: r.get_sales_history(item_id, sku, matrix_id, days, limit))


@tool
def find_stock_issues(
    category: Annotated[str | None, Field(description="Only items in this category (ID or path text); subcategories included.")] = None,
    vendor: Annotated[str | None, Field(description="Only items from this default vendor (ID or name).")] = None,
    matrix_id: Annotated[int | None, Field(description="Only children of this matrix.")] = None,
    limit_per_issue: Annotated[int, Field(description="Items listed per issue (counts always cover everything).")] = 25,
) -> str:
    """Scan active items for problems: negative stock, missing custom SKU, duplicate custom SKU,
    at or below reorder point, no default cost, no price, and items not in any matrix."""
    return run(lambda r: r.find_stock_issues(category, vendor, matrix_id, limit_per_issue))


# ---- counts, special orders, vendor returns, catalogs -------------------------------------------


@tool
def inventory_counts(
    count_id: Annotated[int | None, Field(description="One count to open. Leave empty to list counts, newest first.")] = None,
    only_differences: Annotated[bool, Field(description="With count_id: list only items where counted differs from expected.")] = True,
    include_archived: Annotated[bool, Field(description="When listing: include archived counts.")] = False,
    limit: Annotated[int, Field(description="When listing: maximum counts (1-200).")] = 25,
) -> str:
    """Inventory counts. Without count_id: the list (name, date, reconcile status). With
    count_id: every counted item with expected vs counted quantity and the difference."""
    return run(lambda r: r.inventory_counts(count_id, only_differences, include_archived, limit))


@tool
def list_special_orders(
    status: Annotated[str, Field(description="open, completed or all.")] = "open",
    limit: Annotated[int, Field(description="Maximum to return (1-200), newest first.")] = 25,
) -> str:
    """Customer special orders: item, quantity, status, whether the customer was contacted,
    customer_id, and the PO line ordering it (order_line_id)."""
    return run(lambda r: r.list_special_orders(status, limit))


@tool
def vendor_returns(
    vendor_return_id: Annotated[int | None, Field(description="One return to open. Leave empty to list returns, newest first.")] = None,
    vendor: Annotated[str | None, Field(description="When listing: a vendor ID or part of the name.")] = None,
    status: Annotated[str | None, Field(description="When listing: e.g. open, sent, done.")] = None,
    limit: Annotated[int, Field(description="When listing: maximum returns (1-200).")] = 25,
) -> str:
    """Returns to vendors (RMAs). Without an ID: the list with status, vendor, dates and totals.
    With vendor_return_id: each returned item with quantity, cost and reason (e.g. Defective)."""
    return run(lambda r: r.vendor_returns(vendor_return_id, vendor, status, limit))


@tool
def search_vendor_catalog(
    upc: Annotated[str | None, Field(description="Exact UPC.")] = None,
    ean: Annotated[str | None, Field(description="Exact EAN.")] = None,
    vendor_number: Annotated[str | None, Field(description="Exact vendor part number / style code.")] = None,
    manufacturer_number: Annotated[str | None, Field(description="Exact manufacturer part number.")] = None,
    limit: Annotated[int, Field(description="Maximum to return (1-100).")] = 25,
) -> str:
    """Look up items in the vendor catalogs Lightspeed provides (not yet in this store's
    inventory): brand, description, color, size, numbers, cost and MSRP. Exact matches only;
    text search over the catalogs is too slow on Lightspeed's side."""
    return run(lambda r: r.search_vendor_catalog(upc, ean, vendor_number, manufacturer_number, limit))


# ---- escape hatch ---------------------------------------------------------------------------


@tool
def api_get(
    path: Annotated[str, Field(description="Path under this account, e.g. 'Item.json', 'Item/123.json', 'ItemMatrix.json'.")],
    params: Annotated[dict[str, str] | None, Field(description='Query parameters, e.g. {"description": "~,%navy%", "load_relations": "[\\"ItemShops\\"]", "limit": "10"}.')] = None,
    all_pages: Annotated[bool, Field(description="Follow pagination and return all records (up to max_records).")] = False,
    max_records: Annotated[int, Field(description="With all_pages: stop after this many records (1-1000).")] = 200,
) -> str:
    """Read-only GET of any Lightspeed V3 endpoint for this account that the login's scopes
    allow, returning Lightspeed's raw (untrimmed) JSON. For anything the other tools do not
    cover: inventory, sales and sale lines, payments (load_relations ["SalePayments",
    "SalePayments.PaymentType"]), registers, customers, employees, discounts. GET only: it
    cannot change anything. Endpoints outside the scopes answer 403. Filter syntax:
    field=value, field=~,%text% (like), field=IN,[1,2], field=>,5. See
    developers.lightspeedhq.com/retail."""
    return run(lambda r: r.api_get(path, params, all_pages, max_records))


# ---- SKUs, the write log, snapshots ---------------------------------------------------------


@tool
def suggest_custom_skus(
    count: Annotated[int, Field(description="How many SKUs to suggest (1-200).")] = 10,
) -> str:
    """The next unused 6-digit custom SKUs, continuing after the highest SKU in use (archived
    items included, so old numbers are never reused). Also the number of active items without
    a SKU. Suggestions are not reserved; the write tools check again before using one."""
    return run(lambda r: r.suggest_custom_skus(count))


AttributeValues = Annotated[dict[str, str] | None, Field(
    description="Values by the matrix's attribute names, e.g. {'Color': 'White', 'Neck': '15.5', 'Sleeve': '32/33'}. "
                "For a Color/Size/Fit matrix, color/size/fit can be used instead.")]


class NewItemDetails(BaseModel):
    description: Annotated[str, Field(description="Plain-language description, sizes allowed, no vendor codes, e.g. 'Dress Shirt White 15.5 32/33'.")]
    category_id: Annotated[int, Field(description="Category (list_categories).")]
    price: Annotated[float, Field(description="Default selling price.")]
    custom_sku: Annotated[str | None, Field(description="6-digit SKU as text; empty = the next free one.")] = None
    manufacturer_id: Annotated[int | None, Field(description="Brand (list_manufacturers).")] = None
    upc: Annotated[str | None, Field(description="The barcode number on its box or tag (11-14 digits), if any.")] = None


class InvoiceNewItem(NewItemDetails):
    new_brand: Annotated[str | None, Field(description="Instead of manufacturer_id: a brand Lightspeed doesn't have yet (created in the same plan).")] = None


class NewVendor(BaseModel):
    name: Annotated[str, Field(description="The vendor's name, exactly as the vendor writes it.")]
    account_number: Annotated[str | None, Field(description="The store's account number with the vendor.")] = None


class InvoiceLine(BaseModel):
    quantity: Annotated[int, Field(description="Units on this line (that arrived, for a packing slip).")]
    unit_cost: Annotated[float, Field(description="Unit cost on the invoice. 0 only with free=true.")]
    free: Annotated[bool, Field(description="The document shows this line at no charge ($0.00, N/C): its PO line is 0.00 and the item's default cost is left alone. Without it a cost of 0 is refused as a likely misread.")] = False
    item_id: Annotated[int | None, Field(description="The item, when already known.")] = None
    upc: Annotated[str | None, Field(description="The barcode number printed for this line (shoe boxes), if any: matches the item that has it, and goes on a new item.")] = None
    vendor_number: Annotated[str | None, Field(description="The vendor's style / item number as printed.")] = None
    matrix_id: Annotated[int | None, Field(description="For an item in a matrix (suit, tux, vest, pants, or a shirt/shoe matrix): the matrix.")] = None
    color: Annotated[str | None, Field(description="With matrix_id: color exactly as the vendor names it.")] = None
    size: Annotated[str | None, Field(description="With matrix_id: size in the store's format, e.g. '42R'; pants: waist only; shirts '15.5 34/35'; shoes '10.5'.")] = None
    fit: Annotated[str | None, Field(description="With matrix_id: fit as the vendor names it.")] = None
    values: AttributeValues = None
    description: Annotated[str | None, Field(description="The invoice's own text for the line (helps suggest matches).")] = None
    price: Annotated[float | None, Field(description="For a matrix variant that doesn't exist yet: its selling price.")] = None
    custom_sku: Annotated[str | None, Field(description="For a new item: its 6-digit SKU; empty = the next free one.")] = None
    new_item: Annotated[InvoiceNewItem | None, Field(description="For a new item outside any matrix (shirts, ties, ...).")] = None


@tool
def match_invoice_lines(
    lines: Annotated[list[InvoiceLine], Field(description="The document's lines, as read from it.")],
    vendor_id: Annotated[int | None, Field(description="The vendor the document is from (list_vendors); empty for a vendor Lightspeed doesn't have yet.")] = None,
) -> str:
    """Before an intake: match each invoice / packing-slip line to the store's items. Each line comes
    back as existing (with the item), new_variant (a matrix gains a color/size/fit), new_item, or
    unresolved (with the reason and candidate items by description). Read-only."""
    return run(lambda r: intake.match_report(intake.InvoiceMatcher(r).match(vendor_id, [l.model_dump() for l in lines])))


@tool
def server_info() -> str:
    """What is running on this computer: the server's version (git branch and commit), the computer's
    name, the Lightspeed account, the login's permissions and expiry, whether writes are turned on,
    how many writes were logged, and the newest snapshot. Local only; never shows a token."""
    return run(lambda _: info.server_info(SecretStore(), WriteSwitch(), WriteLog()), local)


@tool
def show_write_log(
    limit: Annotated[int, Field(description="Maximum writes to list, newest first (1-500).")] = 20,
) -> str:
    """Whether writes to Lightspeed are turned on, and every write this computer has sent: when,
    which tool, method, path, the JSON payload, the outcome (done / failed / unknown), HTTP status
    and the IDs it affected. Reads the local log only."""
    return run(lambda _: write_log_report(WriteSwitch(), WriteLog(), limit), local)


@mcp.tool(annotations=LOCAL_FILES, structured_output=False)
def take_snapshot() -> str:
    """Start a snapshot of the store's inventory data: every item (stock, prices, costs, SKUs,
    attributes), matrix, attribute set, category, manufacturer, vendor, tax class, purchase order,
    PO line and receipt, saved as JSON under backups/ on this computer. GET only: it changes
    nothing in Lightspeed. Runs in the background (about 75 seconds) and returns at once; use
    compare_snapshots to see when it is complete. Good before and after any real write."""
    return run(lambda _: snapshot_runner().start(), local)


@tool
def compare_snapshots(
    older: Annotated[str | None, Field(description="Older snapshot name, e.g. '2026-10-26_202204'. Leave both empty for the two newest.")] = None,
    newer: Annotated[str | None, Field(description="Newer snapshot name.")] = None,
    record_type: Annotated[str | None, Field(description="Only this record type, e.g. 'Item', 'ItemMatrix', 'OrderLine'.")] = None,
    limit: Annotated[int, Field(description="Records listed per type (1-200); counts always cover everything.")] = 20,
) -> str:
    """List snapshots (newest first, with complete / running / failed), and compare two: records
    added, removed and changed, with each changed field's old and new value. Changes from normal
    store activity (sales change stock and timestamps) show up too. Reads local files only."""
    return run(lambda _: snapshots.compare_report(older, newer, record_type, limit), local)


# ---- write tools (dry run by default) --------------------------------------------------------


class Variant(BaseModel):
    custom_sku: Annotated[str, Field(description="A new, unused 6-digit custom SKU, as text so leading zeros stay, e.g. '013471'.")]
    color: Annotated[str | None, Field(description="Color exactly as the vendor names it, e.g. 'Midnight Blue'. Sent as given, never re-cased.")] = None
    size: Annotated[str | None, Field(description="Size in the store's format: '42R' for suits, jackets and vests; pants the waist alone, e.g. '34'; shirts '15.5 34/35'; shoes '10.5'; others S-6XL.")] = None
    fit: Annotated[str | None, Field(description="Fit exactly as the vendor names it, e.g. 'Slim'; 'Standard' when the vendor names none.")] = None
    values: AttributeValues = None
    upc: Annotated[str | None, Field(description="The barcode number on its box or tag (11-14 digits), if any.")] = None


class NewPoLine(BaseModel):
    item_id: Annotated[int, Field(description="The item to order.")]
    quantity: Annotated[int, Field(description="Units to order.")]
    unit_cost: Annotated[float | None, Field(description="Unit cost on this PO. Default: the item's default cost.")] = None


class MoveItem(BaseModel):
    item_id: Annotated[int, Field(description="The existing item to put into the matrix.")]
    color: Annotated[str | None, Field(description="Its color, exactly as the vendor names it.")] = None
    size: Annotated[str | None, Field(description="Its size in the store's format, e.g. '58L'. Pants: waist only.")] = None
    fit: Annotated[str | None, Field(description="Its fit, exactly as the vendor names it; 'Standard' when the vendor names none.")] = None
    values: AttributeValues = None


class SkuAssignment(BaseModel):
    item_id: Annotated[int, Field(description="An item that has no custom SKU yet.")]
    custom_sku: Annotated[str | None, Field(description="A 6-digit SKU as text. Leave empty to take the next free one.")] = None


class Receipt(BaseModel):
    quantity: Annotated[int, Field(description="Units that arrived now (added to what the line already shows as received).")]
    order_line_id: Annotated[int | None, Field(description="The PO line (get_purchase_order lists order_line_id).")] = None
    item_id: Annotated[int | None, Field(description="Instead of order_line_id: the item, if it is on one line of the PO.")] = None


@write_tool
def create_matrix(
    description: Annotated[str, Field(description="Plain-language matrix description naming the garment type, no vendor codes or colors, e.g. 'Giorgio Fiorelli Vest'.")],
    garment_type: Annotated[str, Field(description="The draft's garment type: suit (2-piece), tuxedo, tux jacket, sport coat, vest (suit or tux vest), topcoat, jacket (outerwear), casual vest, pants (dress), casual pants (and denim), dress shirt, tux shirt, sweater, shoes, belt, accessory; '3pc suit' for a line's 3pc matrix (Suits/Suit, e.g. 'Caravelli 3pc Suit').")],
    category_id: Annotated[int, Field(description="Category for the matrix (list_categories), e.g. 83 Suits/Suit.")],
    vendor_id: Annotated[int, Field(description="Default vendor (list_vendors).")],
    manufacturer_id: Annotated[int | None, Field(description="Manufacturer / brand (list_manufacturers).")] = None,
    default_cost: Annotated[float | None, Field(description="The matrix's default cost.")] = None,
    price: Annotated[float | None, Field(description="The matrix's Default selling price. Left unset unless given.")] = None,
    attribute_set_id: Annotated[int | None, Field(description="Leave empty: the set of the garment type's matrix type is used (MT1 set 5 Color/Size/Fit, MT2 the store's Color/Size/Width, MT3 built-in Color/Size, MT4 built-in Color). A set given must be that one.")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Create a new, empty item matrix for one vendor line and garment type (the owner's draft, §4).
    The garment type decides the matrix type and so the attribute set: MT1 Color/Size/Fit (suits,
    tuxedos, tux jackets, sport coats, suit and tux vests, topcoats, dress pants, dress and tux
    shirts), MT2 Color/Size/Width (shoes; create that set first), MT3 Color/Size (outerwear jackets,
    casual vests, casual pants and denim, sweaters, belts), MT4 Color (accessories). The category
    must be the one that holds that garment type when it holds one (e.g. Suits/Tuxedos holds
    tuxedos). Description: '{Brand} {Line} {Garment}', e.g. 'Mantoni Wool Suit'; shoes
    '{Brand} {Style}', e.g. 'Stacy Adams Dickinson'. Values are added later by add_matrix_variants.
    Refuses a description with a vendor code or a color, a boys' matrix, 3-piece spelled other than '3pc', or a
    description that is already used."""
    return run(lambda w: w.create_matrix(description, garment_type, category_id, vendor_id, manufacturer_id,
                                         default_cost, price, dry_run, confirm_code, attribute_set_id), writer)


@write_tool
def create_attribute_set(
    name: Annotated[str, Field(description="The set's name, e.g. 'Color/Neck/Sleeve'.")],
    attribute_names: Annotated[list[str], Field(description="1 to 3 attribute names in order, one of them 'Color', e.g. ['Color', 'Neck', 'Sleeve'].")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Create an attribute set (a matrix type: the 1-3 dimensions its items differ by) for garments
    the store needs, e.g. shoes by Color / Size / Width (matrix type MT2 in the draft).
    Every set has Color. Refuses a name or a list of attributes another set already has.
    Lightspeed's docs on writing sets are contradictory, so the first one may be refused."""
    return run(lambda w: w.create_attribute_set(name, attribute_names, dry_run, confirm_code), writer)


@write_tool
def update_attribute_set(
    attribute_set_id: Annotated[int, Field(description="A store-made attribute set (not one of Lightspeed's built-in 1-4).")],
    name: Annotated[str | None, Field(description="New name.")] = None,
    attribute_names: Annotated[list[str] | None, Field(description="All 1-3 attribute names, in order, as they should be.")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Rename an attribute set or its attributes, or add an attribute. While matrices use the set,
    refuses removing an attribute, moving Color, and swapping attribute names between slots (items'
    values would show under the wrong names); the dry run lists every matrix a rename reaches.
    Lightspeed's built-in sets are never changed."""
    return run(lambda w: w.update_attribute_set(attribute_set_id, name, attribute_names, dry_run, confirm_code),
               writer)


@write_tool
def add_matrix_variants(
    matrix_id: Annotated[int, Field(description="The matrix to add items to (on its garment type's matrix type).")],
    variants: Annotated[list[Variant], Field(description="The new items: color, size, fit and custom SKU each (max 100).")],
    price: Annotated[float, Field(description="Default selling price for every new item (not the matrix's own price).")],
    cost: Annotated[float, Field(description="Default cost for every new item.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Add new child items (variants) to a matrix: one item per combination of its attributes
    (Color/Size/Fit, or Color/Size/Width for shoes, ...), each with its own new custom SKU, the given
    price and cost, and the matrix's category, vendor, manufacturer and tax. Descriptions are
    '<matrix description> <values>'. Stock starts at 0. Never changes the matrix or its existing
    items. Refuses duplicate SKUs or variants, a matrix not on its garment type's matrix type (a
    Color-only tuxedo matrix is rebuilt instead), new sizes outside the garment type's size format,
    a blank fit ('Standard' when the vendor names none), and 3-piece or boys' values. Warns about new
    spellings and prices that differ from the matrix's other items."""
    return run(lambda w: w.add_matrix_variants(matrix_id, [v.model_dump() for v in variants], price, cost,
                                               dry_run, confirm_code), writer)


@write_tool
def update_item_fields(
    item_id: Annotated[int, Field(description="The item to change.")],
    custom_sku: Annotated[str | None, Field(description="New 6-digit custom SKU (must be unused).")] = None,
    cost: Annotated[float | None, Field(description="New default cost.")] = None,
    description: Annotated[str | None, Field(description="New plain-language description (no vendor codes).")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Change an item's custom SKU, default cost and/or description. Only the fields given (and
    actually different) are sent. Prices, stock and everything else are never touched."""
    return run(lambda w: w.update_item_fields(item_id, custom_sku, cost, description, dry_run, confirm_code), writer)


@write_tool
def add_po_lines(
    order_id: Annotated[int, Field(description="An open (not finished) purchase order.")],
    lines: Annotated[list[NewPoLine], Field(description="Items, quantities and optional unit costs (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Add lines to an open purchase order: one line per item. Refuses items already on the PO,
    archived items, and boys' items. Warns about catch-all items not in a matrix, items
    without a custom SKU, negative stock, and items from another vendor. Receives nothing."""
    return run(lambda w: w.add_po_lines(order_id, [line.model_dump() for line in lines], dry_run, confirm_code), writer)


@write_tool
def receive_po_lines(
    order_id: Annotated[int, Field(description="An open (not finished) purchase order.")],
    lines: Annotated[list[Receipt], Field(description="What arrived: order_line_id (or item_id) and quantity per line.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Record goods received against purchase-order lines (sets each line's numReceived to its
    new running total). Refuses receiving more than was ordered. Stock on hand does not change
    until someone finishes the check-in in Lightspeed ('Add Received To Inventory' on the PO):
    Lightspeed's API has no call for that step. Tell the user so."""
    return run(lambda w: w.receive_po_lines(order_id, [line.model_dump() for line in lines], dry_run, confirm_code),
               writer)


@write_tool
def move_items_into_matrix(
    matrix_id: Annotated[int, Field(description="The matrix to put the items in (on its garment type's matrix type).")],
    items: Annotated[list[MoveItem], Field(description="Existing items and their color, size and fit (max 100; one until a first move has been checked).")],
    only_matrix_and_attributes: Annotated[bool, Field(description="True: change only the matrix and the attribute values. False (default): also give each item the matrix's description pattern, category, manufacturer and vendor.")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Put existing items (not in a matrix, or in another one, e.g. a Color-only matrix) into a
    matrix, with their values (color, size and fit for a Color/Size/Fit matrix). Never sends prices,
    cost, SKUs or stock. Refuses a combination the matrix already has, spellings that differ from the
    matrix's only in capitals, sizes outside the garment type's format, a blank fit, and 3-piece or
    boys' items. Lightspeed's docs don't
    describe moving existing items, so until one move has been done and checked, it moves one
    item per call."""
    return run(lambda w: w.move_items_into_matrix(matrix_id, [i.model_dump() for i in items],
                                                  only_matrix_and_attributes, dry_run, confirm_code), writer)


@write_tool
def rename_matrix_items(
    matrix_id: Annotated[int, Field(description="The matrix whose items' names to rebuild.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Rebuild the names of a matrix's active items as '<matrix description> <color> <size> <fit>',
    e.g. after update_matrix changed the description (through the API, Lightspeed renames only the
    matrix, not its items). Up to 100 items per call, lowest item IDs first; call again for the rest.
    Only the description is sent; attribute values, prices, cost, SKUs and stock stay as they are."""
    return run(lambda w: w.rename_matrix_items(matrix_id, dry_run, confirm_code), writer)


@write_tool
def sync_matrix_brand(
    matrix_id: Annotated[int, Field(description="The matrix whose items should take its brand.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Give a matrix's active items the matrix's brand, e.g. after update_matrix changed the matrix's
    brand (through the API, Lightspeed changes only the matrix, not its items; reassign_items refuses
    matrix items). Up to 100 items per call, lowest item IDs first; call again for the rest. Only the
    brand (manufacturerID) is sent."""
    return run(lambda w: w.sync_matrix_brand(matrix_id, dry_run, confirm_code), writer)


@write_tool
def rename_fit(
    matrix_id: Annotated[int, Field(description="The matrix whose items' fit to change.")],
    old_fit: Annotated[str, Field(description="The fit to replace, exactly as on the items, e.g. 'New Slim'.")],
    new_fit: Annotated[str, Field(description="The new fit, e.g. 'Slim'.")],
    item_ids: Annotated[list[int] | None, Field(description="Only these items (default: every active item with old_fit).")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Change the Fit of a matrix's active items (e.g. 'New Slim' or 'Euro Slim' -> 'Slim'), like renaming
    a fit value on Lightspeed's matrix screen: each item keeps its color, size, SKU, prices, cost, stock and
    PO lines, and gets the new fit and its rebuilt name. Refuses a change that would give two active items
    the same color/size/fit (merge those first). Up to 100 items per call, lowest IDs first; until a first
    one has been checked, one item per call."""
    return run(lambda w: w.rename_fit(matrix_id, old_fit, new_fit, item_ids, dry_run, confirm_code), writer)


@write_tool
def assign_custom_skus(
    items: Annotated[list[SkuAssignment], Field(description="Items without a SKU, each with a SKU or none to take the next free one (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Give items that have no custom SKU their own one, many in one approval. SKUs left empty are
    picked automatically, continuing after the highest SKU in use. Only customSku is sent.
    Refuses items that already have a SKU (update_item_fields changes those), archived items,
    and SKUs that are taken (archived items included) or not 6 digits."""
    return run(lambda w: w.assign_custom_skus([i.model_dump() for i in items], dry_run, confirm_code), writer)


@write_tool
def archive_item(
    item_id: Annotated[int, Field(description="The one item to archive.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Archive one item (Lightspeed archives items rather than deleting them). Only items with
    stock exactly 0 that are on no open purchase order: archiving zeroes stock in Lightspeed,
    and that can't be undone. One item per call. Matrices can never be archived with this
    server; that stays manual in Lightspeed. The item's values are saved in the write log first."""
    return run(lambda w: w.archive_item(item_id, dry_run, confirm_code), writer)


@write_tool
def archive_items(
    item_ids: Annotated[list[int], Field(description="The items to archive (max 100; one until a first archive has been checked).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Archive many items in one approval, e.g. old placeholders and legacy items after their stock
    is settled. Each item gets archive_item's checks: stock exactly 0 (adjust_stock with set_to 0
    first) and on no open purchase order; any item that fails refuses the whole call. Items only:
    matrices can never be archived with this server. Each item's values are saved in the write log."""
    return run(lambda w: w.archive_items(item_ids, dry_run, confirm_code), writer)


class NewItem(NewItemDetails):
    vendor_id: Annotated[int, Field(description="Default vendor (list_vendors).")]
    cost: Annotated[float, Field(description="Default cost.")]


@write_tool
def create_items(
    items: Annotated[list[NewItem], Field(description="The new items (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Create items outside any matrix (shirts, ties, shoes, accessories), each with its own custom
    SKU (the next free one unless given), cost, Default price and the store's tax class. Refuses
    pants (they go in a pants matrix), boys' items, vendor codes in the description, and
    a description an active item already has. Warns about suits, tuxedos and vests, which usually
    belong in a matrix."""
    return run(lambda w: w.create_items([i.model_dump() for i in items], dry_run, confirm_code), writer)


class Incidental(BaseModel):
    label: Annotated[str, Field(description="What the charge is, as on the document, e.g. 'Freight', 'Handling', 'Hangers', 'Credit'.")]
    amount: Annotated[float, Field(description="The amount; negative for a discount or credit.")]
    kind: Annotated[str | None, Field(description="'shipping', 'discount', 'other' or 'sizes'. Every cost reaches the items' cost (Devon 2026-12-16): charges and credits of every kind are netted into the PO's Shipping, which is split evenly by quantity (Lightspeed takes no PO discount through the API); Other and Discount stay 0 and the breakdown stays in the PO note. 'sizes': a vendor's size upcharge (Weyco 'Large Size Charges': 14 $2.50, 15-16 $3.00 a pair) put on the large sizes' line cost instead; found by label for that vendor, refused if the sizes don't add up (give kind 'other' to spread it). Empty: 'discount' when the label says discount, allowance or rebate; 'shipping' when it says freight, shipping, delivery or postage; else 'other'.")] = None


Incidentals = Annotated[list[Incidental] | None, Field(description="Instead of ship_cost / other_cost: the document's extra charges one by one (freight, handling, hangers, fees, credits). They are added up into the PO's Shipping and Other cost, and the breakdown is kept on the PO (its stock instructions).")]


@write_tool
def create_purchase_order(
    vendor_id: Annotated[int, Field(description="The vendor (list_vendors).")],
    ref_num: Annotated[str, Field(description="The vendor's invoice or order number.")],
    ship_cost: Annotated[float | None, Field(description="Shipping on the invoice.")] = None,
    other_cost: Annotated[float | None, Field(description="Other charges on the invoice (negative = a discount).")] = None,
    incidentals: Incidentals = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Create a new, empty purchase order. Refuses a reference number this vendor already has on a PO
    (so one invoice can't be entered twice). Lines are added with add_po_lines; for a whole invoice,
    intake_invoice does everything in one approval."""
    return run(lambda w: w.create_purchase_order(vendor_id, ref_num, ship_cost, other_cost, dry_run, confirm_code,
                                                 [i.model_dump() for i in incidentals or []]), writer)


@write_tool
def update_purchase_order(
    order_id: Annotated[int, Field(description="An unfinished purchase order.")],
    ref_num: Annotated[str | None, Field(description="New reference number.")] = None,
    ship_cost: Annotated[float | None, Field(description="New shipping cost.")] = None,
    other_cost: Annotated[float | None, Field(description="New other costs (negative = a discount).")] = None,
    ordered_date: Annotated[str | None, Field(description="YYYY-MM-DD; puts the PO in Ordered.")] = None,
    received_date: Annotated[str | None, Field(description="YYYY-MM-DD; puts the PO in Check In.")] = None,
    incidentals: Incidentals = None,
    shipping_split: Annotated[str | None, Field(description="How the PO's shipping reaches item costs: 'evenly' "
                                                "(split onto the items by quantity, the store's setting) or 'total' "
                                                "(not applied to items). Set it before check-in.")] = None,
    discount_split: Annotated[str | None, Field(description="How the PO's discount reaches item costs: 'evenly' "
                                                "(split onto the items by quantity, the store's setting) or 'total' "
                                                "(not applied to items). Set it before check-in.")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Change a PO's reference, shipping or other costs (or its itemized incidentals, which replace the
    breakdown kept on it, a discount among them going to the PO's Discount), how its shipping and discount are
    split onto item costs, or its ordered / received date
    (which move it to Ordered / Check In; Lightspeed needs at least one line for that). Never marks it
    finished: that and Add Received To Inventory stay clicks in Lightspeed. New POs (create_purchase_order,
    intake_invoice) are always created with shipping and discount split evenly by quantity."""
    return run(lambda w: w.update_purchase_order(order_id, ref_num, ship_cost, other_cost, ordered_date,
                                                 received_date, dry_run, confirm_code,
                                                 [i.model_dump() for i in incidentals or []], shipping_split,
                                                 discount_split), writer)


class PoLineEdit(BaseModel):
    order_line_id: Annotated[int, Field(description="The PO line (get_purchase_order lists them).")]
    quantity: Annotated[int | None, Field(description="New quantity ordered.")] = None
    unit_cost: Annotated[float | None, Field(description="New unit cost.")] = None


@write_tool
def split_po_costs(
    order_ids: Annotated[list[int], Field(description="Unfinished purchase orders (at most 600 per call). A plan of more than 40 requests is sent in the background: the reply returns at once and the outcome goes to state/split_po_costs result.json.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Spread each PO's shipping and discount onto its lines, evenly by quantity, the way Lightspeed's own
    'Split evenly based on item quantity' does when it is switched on in the web app: each line's cost on
    the PO becomes its unit cost plus shipping / total units, less discount / total units, and the PO's
    split settings become evenly. Needed because Lightspeed does not compute the shares for POs and lines
    written through the API. Lines with goods already added to inventory are left as they are. Every other
    PO tool (intake, add/update/remove lines, update_purchase_order) now writes the shares itself."""
    return run(lambda w: w.split_po_costs(order_ids, dry_run, confirm_code), writer)


@write_tool
def update_po_lines(
    order_id: Annotated[int, Field(description="An unfinished purchase order.")],
    lines: Annotated[list[PoLineEdit], Field(description="Lines and their new quantity and/or unit cost.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Change PO lines' quantity ordered and/or unit cost. Refuses lowering a quantity below what was
    already received, and changing the cost of a line some of which was already added to inventory."""
    return run(lambda w: w.update_po_lines(order_id, [l.model_dump() for l in lines], dry_run, confirm_code), writer)


@write_tool
def remove_po_lines(
    order_id: Annotated[int, Field(description="An unfinished purchase order.")],
    order_line_ids: Annotated[list[int], Field(description="The lines to remove.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Remove PO lines that have nothing received or checked in. Lightspeed deletes PO lines for good,
    so each line's values are saved in the write log first."""
    return run(lambda w: w.remove_po_lines(order_id, order_line_ids, dry_run, confirm_code), writer)


class PoLineMove(BaseModel):
    order_line_id: Annotated[int, Field(description="The PO line to move (get_purchase_order lists them).")]
    item_id: Annotated[int, Field(description="The item the line should be on instead.")]


@write_tool
def move_po_lines(
    order_id: Annotated[int, Field(description="An unfinished purchase order.")],
    moves: Annotated[list[PoLineMove], Field(description="Lines and the item each should be on (max 33 per call).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Move PO lines to another item, e.g. a line entered on a catch-all item that belongs on its own
    item or matrix variant. Lightspeed can't change a line's item, so each move sets the old line's
    received count to 0, adds a line for the new item with the same quantity, unit cost, shipping and
    discount share and received count, then deletes the old line (its values go to the write log).
    PO totals and stock don't change. Refuses lines with anything checked in (that stock is already
    in inventory), items already on the PO, and archived items."""
    return run(lambda w: w.move_po_lines(order_id, [m.model_dump() for m in moves], dry_run, confirm_code), writer)


class VendorNumber(BaseModel):
    item_id: Annotated[int, Field(description="The item.")]
    vendor_number: Annotated[str, Field(description="The vendor's own number or style code for this item, as printed on its invoices.")]


@write_tool
def set_vendor_numbers(
    vendor_id: Annotated[int, Field(description="The vendor whose numbers these are.")],
    items: Annotated[list[VendorNumber], Field(description="Items and their vendor numbers (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Save a vendor's own item number on items (Lightspeed's Vendor ID field, one per vendor per
    item), so that vendor's invoices match them. The same number may go on many items: vendors print
    one code for a style and color (e.g. Renoir '201-19') across every size and fit, and across the
    suit, vest and pants of one fabric; invoices are then matched by matrix and color/size/fit. Warns
    when a number is already on other items. Existing vendor numbers are kept. The same code also goes in
    Manufacturer SKU; an item that already has this number only gets its Manufacturer SKU filled in."""
    return run(lambda w: w.set_vendor_numbers(vendor_id, [i.model_dump() for i in items], dry_run, confirm_code),
               writer)


@write_tool
def intake_invoice(
    invoice_number: Annotated[str, Field(description="The document's invoice / order number (the PO's reference).")],
    lines: Annotated[list[InvoiceLine], Field(description="Every line on the document (max 100).")],
    vendor_id: Annotated[int | None, Field(description="The vendor on the document (list_vendors), if Lightspeed has it.")] = None,
    new_vendor: Annotated[NewVendor | None, Field(description="Instead of vendor_id: a vendor Lightspeed doesn't have yet (created in the same plan). Check list_vendors first.")] = None,
    allow_similar_names: Annotated[bool, Field(description="Only after the user confirms it: create a new vendor or brand even though an existing one has a similar name.")] = False,
    invoice_date: Annotated[str | None, Field(description="YYYY-MM-DD, the document's date (the PO's ordered date).")] = None,
    ship_cost: Annotated[float | None, Field(description="Shipping on the document.")] = None,
    other_cost: Annotated[float | None, Field(description="Other charges on the document (negative = a discount).")] = None,
    incidentals: Incidentals = None,
    order_id: Annotated[int | None, Field(description="An existing unfinished PO this document belongs to; empty = create one.")] = None,
    mark_received: Annotated[bool, Field(description="True (default): the goods are here; mark each line received and put the PO in Check In.")] = True,
    save_vendor_numbers: Annotated[bool, Field(description="Save each line's vendor number on its item, unless the item already has one for this vendor. Shared style codes are saved on every item they're printed for.")] = True,
    replace: Annotated[bool, Field(description="Only with order_id, to correct a document already entered on that PO (nothing checked in yet): the PO's lines become exactly the document's (quantity and received = the line's quantity), and PO lines the document no longer has are removed.")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Enter a whole invoice or packing slip in one approval. Read the document, call
    match_invoice_lines first and resolve every line, then call this. The plan: create the PO (or use
    order_id; a reference already used for this vendor is refused), create missing items (variants
    in a matrix with their price, or standalone items), save vendor numbers, set each existing item's
    default cost to the invoice's unit cost (standing rule), add or update the PO lines at that cost
    with what was received, and set the PO's ordered date and Check In.
    The document's extra charges (freight, handling, hangers, credits) go in incidentals, one by one.
    Stock changes only when the user clicks Add Received To Inventory on the PO in Lightspeed (no API
    call exists for it): always tell them. A vendor (new_vendor) or brand (new_item.new_brand) that
    Lightspeed doesn't have yet is created first in the same plan; exact duplicates are refused, and
    near-matches too unless the user confirms (allow_similar_names)."""
    return run(lambda w: w.intake_invoice(vendor_id, invoice_number, [l.model_dump() for l in lines], invoice_date,
                                          ship_cost, other_cost, order_id, mark_received, save_vendor_numbers,
                                          dry_run, confirm_code,
                                          new_vendor.model_dump() if new_vendor else None, allow_similar_names,
                                          [i.model_dump() for i in incidentals or []], replace),
               writer)


def _invoice_from_file(invoice: dict) -> dict:
    """One invoice of an intake_invoices file, checked the way intake_invoice checks its arguments."""
    out = dict(invoice)
    try:
        out["lines"] = [InvoiceLine.model_validate(line).model_dump() for line in invoice.get("lines") or []]
        out["incidentals"] = [Incidental.model_validate(i).model_dump() for i in invoice.get("incidentals") or []]
    except ValidationError as e:
        raise ValueError(f"invoice {invoice.get('invoice_number')}: {e.errors()[0].get('loc')} "
                         f"{e.errors()[0].get('msg')}") from None
    return out


@write_tool
def intake_invoices(
    file: Annotated[str, Field(description="Full path on this computer of a .json file: a list of invoices, each an object of intake_invoice's arguments (vendor_id, invoice_number, invoice_date, lines, ship_cost, other_cost, incidentals, mark_received, save_vendor_numbers, and order_id with replace to correct an entered PO).")],
    first: Annotated[int, Field(description="Position in the file of the first invoice in this batch (1 = the first).")] = 1,
    count: Annotated[int, Field(description="Invoices in this batch (1-25).")] = 20,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Enter many prepared invoices in one approval: intake_invoice for each invoice in a batch of a JSON
    file. The dry run builds every invoice's plan, writes the full plan (every request body) to
    '{file} plan {first}-{last}.json' beside the file, and returns one short row per invoice (lines,
    units, cost, requests, new items, warnings) and one confirm code. Invoices whose number is already a
    PO for the vendor are skipped. A variant several invoices need is created once, by the first. When
    sent, each invoice's plan is rebuilt just before it goes and must do the same as at the dry run;
    the send stops at the first difference or failure. Progress goes to '{file} result {first}-{last}.json'
    and the write log (each invoice logged as intake_invoice). New vendors, new brands and existing POs
    go through intake_invoice. An invoice may carry order_id with replace=true to correct the PO it was already
    entered on (see intake_invoice). Stock changes only when the user clicks Add Received To Inventory."""
    return run(lambda w: w.intake_invoices(file, first, count, dry_run, confirm_code, _invoice_from_file), writer)


@write_tool
def add_variants_from_file(
    file: Annotated[str, Field(description="Full path on this computer of a .json file: a list of groups, each {matrix_id, price, cost, variants: [{color, size, fit}]} (no custom_sku: the tool picks the next free ones).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Add many new variants to matrices in one approval: add_matrix_variants for every group in a JSON
    file, split into calls of at most 100. Combinations a matrix already has are left out (so a dry run
    after a partial send plans only the rest); every new item gets the next free custom SKU. The dry run
    runs add_matrix_variants' checks on every call, writes all request bodies to '{file} plan.json' beside
    the file, and returns one row per matrix (new items, calls, SKU range, warnings) and one confirm code.
    When sent, each call is rebuilt just before it goes and must match the dry run; progress goes to
    '{file} result.json' and the write log. About 1 second per item."""
    return run(lambda w: w.add_variants_from_file(file, dry_run, confirm_code), writer)


@write_tool
def create_vendor(
    name: Annotated[str, Field(description="The vendor's name, exactly as the vendor writes it.")],
    account_number: Annotated[str | None, Field(description="The store's account number with the vendor.")] = None,
    allow_similar_name: Annotated[bool, Field(description="Only after the user confirms it: create it even though an existing vendor has a similar name.")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Create a vendor Lightspeed doesn't have yet (name and account number only). Refuses a name an
    existing vendor already has (ignoring case, punctuation and Inc/LLC/Ltd; archived vendors
    included), and a near-match (e.g. a typo of an existing name) unless the user confirms it is a
    different company. For an invoice from a new vendor, intake_invoice can create it in the same plan."""
    return run(lambda w: w.create_vendor(name, account_number, allow_similar_name, dry_run, confirm_code), writer)


@write_tool
def create_brand(
    name: Annotated[str, Field(description="The brand's name, exactly as the brand writes it.")],
    allow_similar_name: Annotated[bool, Field(description="Only after the user confirms it: create it even though an existing brand has a similar name.")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Create a brand (Lightspeed's Manufacturer) it doesn't have yet. Refuses a name an existing brand
    already has, and a near-match (e.g. 'Tommmy Hilfiger' next to 'Tommy Hilfiger') unless the user
    confirms it is a different brand. Lightspeed can't delete a brand afterwards."""
    return run(lambda w: w.create_brand(name, allow_similar_name, dry_run, confirm_code), writer)


class PriceChange(BaseModel):
    item_id: Annotated[int, Field(description="The item.")]
    default: Annotated[float | None, Field(description="New Default (selling) price.")] = None
    msrp: Annotated[float | None, Field(description="New MSRP.")] = None
    online: Annotated[float | None, Field(description="New Online price (0 allowed).")] = None


@write_tool
def update_item_prices(
    items: Annotated[list[PriceChange], Field(description="Items and the price levels to change (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Change existing items' prices: Default, MSRP and/or Online. The only tool that changes an
    existing item's prices, so every price change is explicit. Levels not given are sent back
    unchanged. Only that item changes, never its matrix or the matrix's other items. Warns when the
    Default price is not above cost or MSRP is below Default."""
    return run(lambda w: w.update_item_prices([i.model_dump() for i in items], dry_run, confirm_code), writer)


class CostChange(BaseModel):
    item_id: Annotated[int, Field(description="The item.")]
    cost: Annotated[float, Field(description="New default cost (the latest invoice's unit cost).")]


@write_tool
def update_item_costs(
    items: Annotated[list[CostChange], Field(description="Items and their new default costs (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Change many items' default costs in one approval (standing rule: default cost follows the latest
    invoice). The cost on each item's vendor number for its default vendor is set to the same amount, so
    purchase orders use it; other vendor numbers are kept. Refuses an item already at that cost. Prices,
    stock and everything else are never touched."""
    return run(lambda w: w.update_item_costs([i.model_dump() for i in items], dry_run, confirm_code), writer)


class ReorderSetting(BaseModel):
    item_id: Annotated[int, Field(description="The item.")]
    reorder_point: Annotated[int | None, Field(description="Order more when stock falls to this.")] = None
    reorder_level: Annotated[int | None, Field(description="Order up to this many.")] = None


@write_tool
def set_reorder_levels(
    items: Annotated[list[ReorderSetting], Field(description="Items and their reorder point and/or level (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Set items' reorder point (order when stock falls to it) and reorder level (order up to it) for
    the store's shop. Only those two settings are sent; stock on hand can never be sent."""
    return run(lambda w: w.set_reorder_levels([i.model_dump() for i in items], dry_run, confirm_code), writer)


@write_tool
def archive_purchase_order(
    order_id: Annotated[int, Field(description="An unfinished purchase order where nothing was received.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Archive one purchase order that never got anywhere (Lightspeed archives a PO rather than
    erasing it). Refuses a PO with anything received or checked in, and a finished one. The PO
    and its lines are saved in the write log first."""
    return run(lambda w: w.archive_purchase_order(order_id, dry_run, confirm_code), writer)


@write_tool
def correct_vendor_numbers(
    vendor_id: Annotated[int, Field(description="The vendor whose numbers these are.")],
    items: Annotated[list[VendorNumber], Field(description="Items and their corrected vendor number.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Correct a vendor number an item already has for this vendor (e.g. a typo). Its record and cost
    are kept. Removing a vendor number isn't supported (Lightspeed doesn't document how)."""
    return run(lambda w: w.correct_vendor_numbers(vendor_id, [i.model_dump() for i in items], dry_run, confirm_code),
               writer)


@write_tool
def clear_vendor_numbers(
    vendor_id: Annotated[int, Field(description="The vendor whose numbers to clear.")],
    item_ids: Annotated[list[int], Field(description="Items whose vendor number for this vendor should be blank.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Clear the vendor number (Vendor ID) an item has for this vendor, and its Manufacturer SKU when that
    is the same code, e.g. on a generic item that has no single vendor code. Other vendors' numbers are kept."""
    return run(lambda w: w.clear_vendor_numbers(vendor_id, item_ids, dry_run, confirm_code), writer)


@write_tool
def update_vendor(
    vendor_id: Annotated[int, Field(description="The vendor.")],
    name: Annotated[str | None, Field(description="New name, exactly as the vendor writes it.")] = None,
    account_number: Annotated[str | None, Field(description="New account number with the vendor.")] = None,
    allow_similar_name: Annotated[bool, Field(description="Only after the user confirms it: allow a name like another vendor's.")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Rename a vendor and/or change the store's account number with it. Refuses a name another
    vendor has (and a near-match unless confirmed)."""
    return run(lambda w: w.update_vendor(vendor_id, name, account_number, allow_similar_name, dry_run, confirm_code),
               writer)


@write_tool
def archive_vendor(
    vendor_id: Annotated[int, Field(description="The vendor to archive.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Archive a vendor the store no longer uses (Lightspeed archives rather than erases). Refuses one
    that is still the default vendor of an active item, or has an unfinished purchase order."""
    return run(lambda w: w.archive_vendor(vendor_id, dry_run, confirm_code), writer)


@write_tool
def archive_vendors(
    vendor_ids: Annotated[list[int], Field(description="The vendors to archive (at most 700 per call).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """archive_vendor for many vendors in one approval, e.g. a supplier directory that was imported into
    the vendor list. Same checks, read in batches: refuses the whole call if any vendor is archived or
    missing, is the default vendor of an active item or matrix, or has an unfinished purchase order. A plan
    of more than 40 vendors is sent in the background: the reply returns at once and the outcome goes to
    state/archive_vendors result.json (progress in the write log). About 1.6 seconds per vendor."""
    return run(lambda w: w.archive_vendors(vendor_ids, dry_run, confirm_code), writer)


@write_tool
def rename_brand(
    manufacturer_id: Annotated[int, Field(description="The brand (list_manufacturers).")],
    name: Annotated[str, Field(description="Its new name.")],
    allow_similar_name: Annotated[bool, Field(description="Only after the user confirms it: allow a name like another brand's.")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Rename a brand (e.g. fix a typo). Refuses a name another brand has, and a near-match unless
    confirmed. Every item with this brand shows the new name. Brands can't be deleted."""
    return run(lambda w: w.rename_brand(manufacturer_id, name, allow_similar_name, dry_run, confirm_code), writer)


@write_tool
def create_category(
    name: Annotated[str, Field(description="The new category's name (no '/').")],
    parent_id: Annotated[int | None, Field(description="The category it goes under (list_categories); empty for top level.")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Create a category, at the top level or under another one. Refuses a name a sibling already has."""
    return run(lambda w: w.create_category(name, parent_id, dry_run, confirm_code), writer)


@write_tool
def rename_category(
    category_id: Annotated[int, Field(description="The category.")],
    name: Annotated[str, Field(description="Its new name (no '/').")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Rename a category that has no subcategories (whether Lightspeed updates subcategories' paths
    isn't documented). Its items stay in it."""
    return run(lambda w: w.rename_category(category_id, name, dry_run, confirm_code), writer)


@write_tool
def delete_category(
    category_id: Annotated[int, Field(description="An empty category.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Delete an empty category: no items (archived ones included), no matrices, no subcategories.
    Lightspeed deletes categories for good; its name and place are saved in the write log first."""
    return run(lambda w: w.delete_category(category_id, dry_run, confirm_code), writer)


@write_tool
def move_category(
    category_id: Annotated[int, Field(description="The category to move (one without subcategories).")],
    parent_id: Annotated[int | None, Field(description="The category it goes under (list_categories); empty for top level.")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Move a category under another parent, or to the top level, e.g. Suits/Tuxedos under a new
    Tuxedos department. Its items and matrices stay in it and move with it; its name stays (use
    rename_category). Only categories without subcategories: to move a branch, create the new parent
    and move the subcategories one by one, then delete the empty old parent. Refuses a name a
    category under the new parent already has."""
    return run(lambda w: w.move_category(category_id, parent_id, dry_run, confirm_code), writer)


class StockChange(BaseModel):
    item_id: Annotated[int, Field(description="The item.")]
    change: Annotated[int | None, Field(description="Units to add (+) or take off (-), e.g. -1 on the suit and +1 on the leftover pants when a suit is broken.")] = None
    set_to: Annotated[int | None, Field(description="Instead of change: the exact quantity on hand, e.g. 0 to settle an old placeholder before archiving it, or a counted quantity.")] = None


@write_tool
def adjust_stock(
    items: Annotated[list[StockChange], Field(description="Items and their stock change (max 20; one until a first change has been checked).")],
    reason: Annotated[str, Field(description="Why, in a sentence (kept in the write log), e.g. 'Broke suit 1644: pants sold alone'.")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """The direct path, for one-off stock corrections: add or take off units on an item or a few
    (e.g. 'Belt (Standard) -2, found damaged'), set one item to a quantity, break a suit (suit -1, the
    leftover piece +1 in its separates matrix), or settle an old placeholder to 0 before archiving it.
    For a hard count of a section or the store, use create_inventory_count (the count path) so the
    changes show under Inventory Counts; the user and Claude pick whichever fits. The dry run shows each
    item's stock now -> new; the reason is kept in this computer's write log (show_write_log).
    Lightspeed's inventory log can't take a note through the API: these show in the item's history as
    BusinessProcessAddInventory / BusinessProcessRemoveInventory, and get_stock_history matches them to
    the reason. Lightspeed takes the new quantity itself, so if anything sells between the dry run and
    the approval, the call is refused: run the dry run again. No PO is recorded and added stock gets its
    cost from Lightspeed's Cost control setting, so goods bought from a vendor go through intake_invoice."""
    return run(lambda w: w.adjust_stock([i.model_dump() for i in items], reason, dry_run, confirm_code), writer)


class TagChange(BaseModel):
    item_id: Annotated[int, Field(description="The item.")]
    add: Annotated[list[str] | None, Field(description="Tags to add: lowercase words joined by hyphens, e.g. ['wool', 'super-150s', 'half-canvas'].")] = None
    remove: Annotated[list[str] | None, Field(description="Tags to take off.")] = None


@write_tool
def set_item_tags(
    items: Annotated[list[TagChange], Field(description="Items and the tags to add or remove (max 100; one until a first tag write has been checked).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Add or remove tags on items: fabric, finish, construction, season (e.g. 'wool', 'super-150s',
    'non-iron', 'stretch', 'half-canvas'), which categories don't hold. Tags are lowercase words
    joined by hyphens. Each item's whole tag list is sent (kept + added). Lightspeed's current docs
    don't show how tags are written, so this uses the older API's form, one item per call until a
    first tag write has been done and checked; it needs the login's employee:tags permission
    (server_info lists them). For a matrix, tag each of its items."""
    return run(lambda w: w.set_item_tags([i.model_dump() for i in items], dry_run, confirm_code), writer)


# ---- store discounts, markdowns, discountable -------------------------------------------------------


@tool
def list_discounts(
    include_archived: Annotated[bool, Field(description="Also list archived discounts.")] = False,
) -> str:
    """The store discounts cashiers pick at checkout (Lightspeed's Discount records): ID, name, percent
    or dollar amount off, and whether a customer is required. These don't change item prices; for
    lowered item prices see list_markdowns."""
    return run(lambda w: w.list_discounts(include_archived), writer)


@write_tool
def create_discount(
    name: Annotated[str, Field(description="The name cashiers pick at checkout, e.g. 'Holiday 20%'. Must be unique among active discounts.")],
    percent: Annotated[float | None, Field(description="Percent off, e.g. 20 for 20% (1-100). Give this or amount.")] = None,
    amount: Annotated[float | None, Field(description="Dollars off, e.g. 25. Give this or percent.")] = None,
    require_customer: Annotated[bool, Field(description="Only usable on a sale with a customer attached.")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Create a store discount (percent or dollar amount off) that cashiers can pick at checkout. It
    is live for every register as soon as it exists. Items set not discountable (set_discountable)
    can't take it. Item prices don't change."""
    return run(lambda w: w.create_discount(name, percent, amount, require_customer, dry_run, confirm_code), writer)


@write_tool
def update_discount(
    discount_id: Annotated[int, Field(description="The discount (list_discounts).")],
    name: Annotated[str | None, Field(description="New name.")] = None,
    percent: Annotated[float | None, Field(description="New percent off (e.g. 20); replaces a dollar amount.")] = None,
    amount: Annotated[float | None, Field(description="New dollars off; replaces a percent.")] = None,
    require_customer: Annotated[bool | None, Field(description="Whether a customer is required.")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Change a store discount's name, percent or dollar amount, or customer requirement. Only the
    changed fields are sent; past sales keep what they got."""
    return run(lambda w: w.update_discount(discount_id, name, percent, amount, require_customer, dry_run,
                                           confirm_code), writer)


@write_tool
def archive_discount(
    discount_id: Annotated[int, Field(description="The discount (list_discounts).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Archive a store discount so cashiers can no longer pick it (Lightspeed archives on DELETE;
    past sales keep it)."""
    return run(lambda w: w.archive_discount(discount_id, dry_run, confirm_code), writer)


@write_tool
def markdown_items(
    item_ids: Annotated[list[int] | None, Field(description="Items to mark down. Give this or matrix_id.")] = None,
    matrix_id: Annotated[int | None, Field(description="Mark down every active item in this matrix (100 per call; call again for the rest).")] = None,
    percent_off: Annotated[float | None, Field(description="Percent off the price before markdown, e.g. 30. Give this or price.")] = None,
    price: Annotated[float | None, Field(description="The new Default price for every item listed. Give this or percent_off.")] = None,
    end_in_95: Annotated[bool, Field(description="Round each new price down to the nearest .95 (e.g. 419.97 -> 419.95, 419.90 -> 418.95).")] = False,
    allow_below_cost: Annotated[bool, Field(description="Allow prices at or below the item's cost (refused otherwise).")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Mark items down: lower their Default (selling) price. Lightspeed R-Series has no sale-price field,
    so the Default price itself changes; the price before markdown is kept on this computer so
    end_markdown can put it back. percent_off always counts from the price before markdown (40% after
    30% is 40% off the original, not compounded). MSRP and Online are sent back unchanged. Refuses
    prices at or below cost unless allow_below_cost. The matrix's own price is not changed."""
    return run(lambda w: w.markdown_items(item_ids, matrix_id, percent_off, price, end_in_95, allow_below_cost,
                                          dry_run, confirm_code), writer)


@write_tool
def end_markdown(
    item_ids: Annotated[list[int] | None, Field(description="Marked-down items to restore.")] = None,
    matrix_id: Annotated[int | None, Field(description="Restore every marked-down item in this matrix.")] = None,
    all_items: Annotated[bool, Field(description="Restore every item markdown_items has marked down.")] = False,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """End a markdown: put items' Default price back to what it was before markdown_items lowered it.
    An item whose price was changed some other way since is left alone and reported."""
    return run(lambda w: w.end_markdown(item_ids, matrix_id, all_items, dry_run, confirm_code), writer)


@tool
def list_markdowns() -> str:
    """Items currently marked down by markdown_items: price before, markdown price, since when. Read
    from this computer's record (no Lightspeed call)."""
    return run(lambda w: w.list_markdowns(), writer)


@write_tool
def set_discountable(
    discountable: Annotated[bool, Field(description="True: store discounts can be applied at checkout. False: they can't.")],
    item_ids: Annotated[list[int] | None, Field(description="Items to change. Give this or matrix_id.")] = None,
    matrix_id: Annotated[int | None, Field(description="Every active item in this matrix (100 per call).")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Set whether store discounts can be applied to items at checkout (Lightspeed's Discountable
    box), e.g. to keep a sale discount off already-marked-down or net-priced items. Only that flag is
    sent; items already set that way are skipped."""
    return run(lambda w: w.set_discountable(discountable, item_ids, matrix_id, dry_run, confirm_code), writer)


class CountedItem(BaseModel):
    item_id: Annotated[int, Field(description="The item counted.")]
    counted: Annotated[int, Field(description="How many were counted (0 or more).")]


@write_tool
def create_inventory_count(
    items: Annotated[list[CountedItem] | None, Field(description="Each counted item once, with its total (max 100). Leave empty with sheet.")] = None,
    name: Annotated[str | None, Field(description="Name for a new count, e.g. 'Neck ties 2026-10-27'.")] = None,
    count_id: Annotated[int | None, Field(description="Instead of name: add to this count (not yet reconciled).")] = None,
    sheet: Annotated[str | None, Field(description="Instead of items: a filled-in count sheet (the path count_sheet gave, or a file name in count_sheets/). Enters up to 100 rows per call; call again with the count_id to carry on.")] = None,
    replace_existing: Annotated[bool, Field(description="With count_id: an item already in the count gets its entry set to the new total (a recount) instead of a refusal.")] = False,
    remove_item_ids: Annotated[list[int] | None, Field(description="With count_id: take these items out of the count (entered by mistake).")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """The count path, for hard counts of the store (a section, a wall, a whole category): record an
    inventory count in Lightspeed with each item's counted quantity, so the stock changes show under
    Inventory Counts with expected vs counted when the user reconciles. Create a count (name) or add to
    one awaiting reconciliation (count_id); from a list of items or straight from a filled-in count
    sheet. replace_existing corrects a recount; remove_item_ids takes out an item entered by mistake.
    The dry run shows on hand vs counted per item and the net change. Stock changes ONLY when the user
    reconciles the count in Lightspeed; this server never reconciles. Tell the user, and to reconcile
    soon after counting (a sale in between is taken off the counted quantity). inventory_counts shows the
    differences afterwards. For a one-off correction of an item or two (+/- a few), adjust_stock is the
    other path."""
    entries = [i.model_dump() for i in items] if items else []
    sheet_label = None
    if sheet:
        if entries:
            raise ToolError("Give either items or sheet, not both.")
        read = counts.read_count_sheet(sheet)
        if read.get("problems"):
            raise ToolError("Refused: fix these rows on the sheet first: " + "; ".join(read["problems"]))
        entries = [e for chunk in read["entries"] for e in chunk]
        sheet_label = Path(read["file"]).name
    return run(lambda w: w.create_inventory_count(name, entries, count_id, dry_run, confirm_code, replace_existing,
                                                  remove_item_ids, sheet_label), writer)


@write_tool
def update_matrix(
    matrix_id: Annotated[int, Field(description="The matrix to change.")],
    description: Annotated[str | None, Field(description="New plain-language description naming the garment type (renames every item in the matrix).")] = None,
    category_id: Annotated[int | None, Field(description="New category (applies to every item).")] = None,
    manufacturer_id: Annotated[int | None, Field(description="New brand (applies to every item).")] = None,
    vendor_id: Annotated[int | None, Field(description="New default vendor (applies to every item).")] = None,
    default_cost: Annotated[float | None, Field(description="New default cost for new items.")] = None,
    price: Annotated[float | None, Field(description="New Default price for new items (other price levels kept).")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Change an existing matrix. Lightspeed applies description, category, brand and vendor to every
    item in the matrix (the dry run shows how many change and previews renamed items); price and
    default cost are defaults for new items. Never changes the attribute set or attribute values, and
    never archives (archiving a matrix stays manual). Only fields that actually change are sent."""
    return run(lambda w: w.update_matrix(matrix_id, description, category_id, manufacturer_id, vendor_id,
                                         default_cost, price, dry_run, confirm_code), writer)


class Reassignment(BaseModel):
    item_id: Annotated[int, Field(description="An item that is not in a matrix.")]
    vendor_id: Annotated[int | None, Field(description="New default vendor (list_vendors).")] = None
    manufacturer_id: Annotated[int | None, Field(description="New brand (list_manufacturers); 0 clears the brand.")] = None
    category_id: Annotated[int | None, Field(description="New category (list_categories).")] = None


@write_tool
def reassign_items(
    items: Annotated[list[Reassignment], Field(description="Items and their new vendor, brand and/or category (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Give items that are not in a matrix another default vendor, brand and/or category, e.g. to move
    items off a duplicate or disabled vendor record, a misspelled brand, or an old category. Only those
    fields are sent. Refuses items in a matrix (update_matrix changes a whole matrix) and archived items.
    Warns when an item's vendor number stays filed under the old vendor."""
    return run(lambda w: w.reassign_items([i.model_dump() for i in items], dry_run, confirm_code), writer)


class UpcEntry(BaseModel):
    item_id: Annotated[int, Field(description="The item.")]
    upc: Annotated[str, Field(description="The barcode number under the barcode on its box or tag (11-14 digits).")]


@write_tool
def set_upcs(
    items: Annotated[list[UpcEntry], Field(description="Items and their UPCs (max 100).")],
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Save the barcode number (UPC) from items' boxes or tags, e.g. shoes per size and width, so
    scanning the box finds the item and invoices printing the UPC match it. Only the UPC is sent.
    Refuses a UPC that isn't 11-14 digits, fails its check digit (a misread digit), or is already on
    another item (archived ones included). Warns when it replaces an item's UPC. New items get their
    UPC when created (add_matrix_variants, create_items, intake_invoice)."""
    return run(lambda w: w.set_upcs([i.model_dump() for i in items], dry_run, confirm_code), writer)


# ---- sales by month, count sheets, settling a section, the label queue ------------------------------------

_sales_months = None
_labels = None
_extras_lock = threading.Lock()


def sales_months() -> sales_months_module.SalesMonths:
    global _sales_months
    read = reader()
    with _extras_lock:
        if _sales_months is None:
            _sales_months = sales_months_module.SalesMonths(read.client)
        return _sales_months


def label_queue_store() -> labels.LabelQueue:
    global _labels
    read = reader()
    with _extras_lock:
        if _labels is None:
            _labels = labels.LabelQueue(read)
        return _labels


@mcp.tool(annotations=LOCAL_FILES, structured_output=False)
def sales_report(
    months: Annotated[int, Field(description="Whole months back from now (1-36), e.g. 12 for a year.")] = 12,
    group_by: Annotated[str, Field(description="vendor, matrix, category, brand, item or month.")] = "vendor",
    include_current_month: Annotated[bool, Field(description="Also the current month to date.")] = True,
    vendor: Annotated[str | None, Field(description="Only items from this default vendor (ID or name).")] = None,
    category: Annotated[str | None, Field(description="Only items in this category (ID or path text); subcategories included.")] = None,
    matrix_id: Annotated[int | None, Field(description="Only children of this matrix.")] = None,
    limit: Annotated[int, Field(description="Maximum rows (1-500), biggest net sales first.")] = 50,
) -> str:
    """Sales over whole months, for periods get_sales_history can't fetch in one call (a year or
    more): units sold and returned, net sales (after discounts, before tax), cost of goods and
    margin, grouped by vendor, matrix, category, brand, item or month, with on hand, sell-through %
    and months of supply. Reads one month of completed sales at a time and saves each finished month
    on this computer (state/sales_months), so a month is fetched once. If a call runs out of time it
    returns complete=false with the months still to fetch: call again with the same arguments until
    complete=true. On hand comes from the newest snapshot (take_snapshot). GET only."""
    return run(lambda r: sales_months_module.sales_report(r, sales_months(), months, group_by,
                                                          include_current_month, vendor, category, matrix_id, limit))


@mcp.tool(annotations=LOCAL_FILES, structured_output=False)
def count_sheet(
    name: Annotated[str, Field(description="The sheet's name, e.g. 'Caravelli suits'. The date is added.")],
    category: Annotated[str | None, Field(description="Section by category (ID or path text); subcategories included.")] = None,
    vendor: Annotated[str | None, Field(description="Section by default vendor (ID or name); with category, both must match.")] = None,
    matrix_ids: Annotated[list[int] | None, Field(description="Also every item of these matrices.")] = None,
    item_ids: Annotated[list[int] | None, Field(description="Also these items.")] = None,
    include_zero: Annotated[bool, Field(description="List items with 0 on hand too (so every color/size/fit has a line to count into).")] = True,
) -> str:
    """Write a count sheet (CSV, opens in Excel) for one section of the store: every active item,
    grouped by matrix and sorted by color, size (40S, 40R, 40L, 42R...) and fit, with on hand and a
    blank 'counted' column, and the section's (OLD) items that still have stock listed last to be
    relabeled. Saved under count_sheets/ in the project folder; returns the path and totals by
    group. Read-only in Lightspeed. Next: read_count_sheet, create_inventory_count, reconcile in
    Lightspeed, settle_section."""
    return run(lambda r: counts.count_sheet(r, name, category, vendor, matrix_ids, item_ids, include_zero))


@tool
def read_count_sheet(
    path: Annotated[str, Field(description="The filled-in sheet: the path count_sheet gave, or a file name in count_sheets/.")],
) -> str:
    """Read a filled-in count sheet back: every row with a number in 'counted' becomes an entry
    for create_inventory_count, in chunks of 100 (enter the first with a name, the rest with its
    count_id). Flags rows that aren't whole numbers, items listed twice, and OLD items counted
    with stock. Reads the local file only."""
    return run(lambda _: counts.read_count_sheet(path), local)


@write_tool
def settle_section(
    count_id: Annotated[int, Field(description="The section's inventory count (inventory_counts lists them).")],
    category: Annotated[str | None, Field(description="The section by category (ID or path text), as on its count sheet.")] = None,
    vendor: Annotated[str | None, Field(description="The section by default vendor (ID or name).")] = None,
    item_ids: Annotated[list[int] | None, Field(description="Also settle these items, OLD in name or not (e.g. brand generics being replaced).")] = None,
    dry_run: DryRun = True,
    confirm_code: ConfirmCode = None,
) -> str:
    """Settle a counted section's (OLD) items, in two steps on the section's inventory count.
    Before the count is reconciled: add every OLD item that still has stock to the count at 0, so
    reconciling in Lightspeed takes their stock off as part of the count (no direct stock change);
    the dry run checks the section's total (on hand now vs counted on the new items). After the
    count is reconciled: archive the OLD items it settled at 0 (each with archive_item's checks:
    stock 0, on no open PO). Up to 100 items per call. It never reconciles: that stays in
    Lightspeed. Never a matrix."""
    return run(lambda w: counts.settle_section(w, count_id, category, vendor, item_ids, dry_run, confirm_code), writer)


class LabelLine(BaseModel):
    item_id: Annotated[int, Field(description="The item.")]
    quantity: Annotated[int, Field(description="How many labels.")] = 1


@mcp.tool(annotations=LOCAL_FILES, structured_output=False)
def queue_labels(
    order_id: Annotated[int | None, Field(description="A purchase order: label its lines.")] = None,
    count_id: Annotated[int | None, Field(description="Or an inventory count: one label per counted piece (relabeling).")] = None,
    matrix_id: Annotated[int | None, Field(description="Or a matrix: one label per piece on hand.")] = None,
    items: Annotated[list[LabelLine] | None, Field(description="Or items with how many labels each.")] = None,
    quantity_from: Annotated[str, Field(description="For a PO: 'received' (checked in + received, default) or 'ordered'.")] = "received",
    name: Annotated[str | None, Field(description="For items: a name for this batch, e.g. 'Shirt wall'.")] = None,
    replace: Annotated[bool, Field(description="Queue a source again that is already queued or was exported before.")] = False,
) -> str:
    """Add items to the relabeling queue on this computer: from one purchase order, inventory
    count, matrix, or a list of items. OLD and archived items are skipped (their labels are being
    replaced). The same PO, count or matrix is never queued twice unless replace=true. Lightspeed's
    API can't print labels; label_queue exports the queue to a CSV for the label printer."""
    return run(lambda _: label_queue_store().add(order_id, count_id, matrix_id,
                                                 [i.model_dump() for i in items] if items else None,
                                                 quantity_from, name, replace))


@mcp.tool(annotations=LOCAL_FILES, structured_output=False)
def label_queue(
    action: Annotated[str, Field(description="show, export, remove (one source) or clear (everything queued).")] = "show",
    source: Annotated[str | None, Field(description="With remove: the source as 'show' lists it, e.g. 'PO 1391 (received)'.")] = None,
    one_row_per_label: Annotated[bool, Field(description="With export: repeat each item's row once per label (for software without a copies column).")] = False,
) -> str:
    """The relabeling queue. show: what is queued, by source, and recent exports. export: add up
    every queued source per item and write labels/labels_<date>.csv in the project folder (barcode =
    custom SKU, description, brand, color, size, fit, price, quantity), for DYMO Connect,
    ZebraDesigner or a mail merge, then move those sources to the history. remove / clear: take
    sources off the queue. Local files only; prices and SKUs are read fresh from Lightspeed."""
    action = (action or "show").strip().lower()
    if action == "show":
        return run(lambda _: label_queue_store().show())
    if action == "export":
        return run(lambda _: label_queue_store().export(one_row_per_label))
    if action in ("remove", "clear"):
        return run(lambda _: label_queue_store().remove(source, everything=action == "clear"))
    raise ToolError("action must be show, export, remove or clear.")


if __name__ == "__main__":
    mcp.run()  # stdio
