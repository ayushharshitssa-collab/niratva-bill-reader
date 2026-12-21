"""Write read bills to one Excel workbook."""
from __future__ import annotations

from datetime import date
from pathlib import Path

BILL_COLUMNS = [
    ("Supplier", "supplier_name"), ("Supplier GSTIN", "supplier_gstin"), ("Buyer GSTIN", "buyer_gstin"),
    ("Bill no", "invoice_no"), ("Bill date", "invoice_date"), ("Description", "item_description"), ("HSN/SAC", "hsn_sac"),
    ("Place of supply", "place_of_supply"), ("Reverse charge", "reverse_charge"), ("GST rate %", "gst_rate"),
    ("Taxable value", "taxable"), ("CGST", "cgst"), ("SGST", "sgst"), ("IGST", "igst"), ("Cess", "cess"),
    ("Round off", "round_off"), ("TDS", "tds"), ("Total", "total"), ("Composition", "composition"), ("IRN", "irn"), ("Ack no", "ack_no"),
]
BOE_COLUMNS = [
    ("Overseas supplier", "supplier_name"), ("Supplier invoice no", "supplier_invoice_no"), ("Country", "country_of_origin"),
    ("BE no", "be_no"), ("BE date", "be_date"), ("Port code", "port_code"), ("Importer GSTIN", "importer_gstin"), ("IEC", "iec"),
    ("Assessable value", "assessable_value"), ("BCD", "bcd"), ("SWS", "sws"), ("IGST", "igst"), ("Comp. cess", "comp_cess"),
    ("Total duty", "total_duty"), ("Total amount", "total_amount"),
]


def to_check(result: dict) -> str:
    """The checks that did not pass, in words."""
    return "; ".join(c["message"] for c in result.get("checks", []) if c["level"] != "ok")


def _put(ws, row: int, col: int, value, key: str = "") -> None:
    cell = ws.cell(row, col)
    if key.endswith("_date") and isinstance(value, str):
        try:
            value = date.fromisoformat(value)
        except ValueError:
            pass
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"  # text from a bill is never run as a formula
    elif isinstance(value, date):
        cell.number_format = "dd-mm-yyyy"
    elif isinstance(value, float) or key in ("taxable", "total"):
        cell.number_format = "#,##0.00"


def _sheet(wb, title: str, columns, results) -> None:
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    ws = wb.create_sheet(title)
    heads = ["File", *(h for h, _ in columns), "Status", "What to check"]
    for c, h in enumerate(heads, 1):
        cell = ws.cell(1, c, h)
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1F4E79")
    for n, r in enumerate(results, 2):
        _put(ws, n, 1, Path(r["file"]).name)
        for c, (_, key) in enumerate(columns, 2):
            _put(ws, n, c, r.get("fields", {}).get(key, {}).get("value"), key)
        _put(ws, n, len(heads) - 1, r.get("status", "Could not read"))
        _put(ws, n, len(heads), r.get("error") or to_check(r))
        ws.cell(n, len(heads)).alignment = Alignment(wrap_text=True, vertical="top")
        if r.get("status") != "Checked":
            ws.cell(n, len(heads) - 1).fill = PatternFill("solid", fgColor="FFE699")
    for c, h in enumerate(heads, 1):
        longest = max([len(h)] + [len(str(ws.cell(n, c).value or "")) for n in range(2, ws.max_row + 1)])
        ws.column_dimensions[get_column_letter(c)].width = 70 if h == "What to check" else min(longest + 3, 40)
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions


def write_excel(results: list[dict], path) -> None:
    """results: what read_bill returns, each with a "file" key; or {"file": ..., "error": ...}."""
    from openpyxl import Workbook

    wb = Workbook()
    wb.remove(wb.active)
    boe = [r for r in results if r.get("doc_type") == "bill_of_entry"]
    bills = [r for r in results if r.get("doc_type") != "bill_of_entry"]
    if bills or not boe:
        _sheet(wb, "Bills", BILL_COLUMNS, bills)
    if boe:
        _sheet(wb, "Bills of Entry", BOE_COLUMNS, boe)
    wb.save(path)
