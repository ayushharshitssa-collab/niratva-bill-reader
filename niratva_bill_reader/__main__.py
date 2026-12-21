"""python -m niratva_bill_reader bill.pdf [--gstin ...] [--name ...] [--json] [--excel out.xlsx]"""
from __future__ import annotations

import argparse
import json
import sys

from . import Unreadable, read_bill


def main() -> int:
    ap = argparse.ArgumentParser(prog="niratva-bill-reader", description="Read Indian GST bills on this computer.")
    ap.add_argument("files", nargs="+")
    ap.add_argument("--gstin", help="your company's GSTIN")
    ap.add_argument("--name", help="your company's name")
    ap.add_argument("--json", action="store_true", help="print everything as JSON")
    ap.add_argument("--excel", metavar="FILE", help="also save all bills to one Excel workbook")
    a = ap.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    results, bad = [], 0
    for f in a.files:
        try:
            r = read_bill(f, a.gstin, a.name)
        except (Unreadable, OSError) as exc:
            bad += 1
            results.append({"file": f, "error": str(exc)})
            if not a.json:
                print(f"{f}: {exc}", file=sys.stderr)
            continue
        results.append({"file": f, **r})
        if not a.json:
            print(f"\n{f}  [{r['doc_label']} | {r['route']} | {r['status']}]")
            for k, v in r["fields"].items():
                print(f"  {k:<20} {v['value']}")
            for c in r["checks"]:
                print(f"  [{c['level'].upper():4}] {c['message']}")
    if a.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    if a.excel:
        from .excel import write_excel
        write_excel(results, a.excel)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
