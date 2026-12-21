"""Excel export and the window. Made-up bills only."""
import sys
import tempfile
import time
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_reader import BUYER, SELLER, bill, nbr
from niratva_bill_reader import __main__ as cli
from niratva_bill_reader import app
from niratva_bill_reader.excel import write_excel


def sheet(path, name="Bills"):
    from openpyxl import load_workbook
    rows = list(load_workbook(path)[name].iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


class Folder(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = Path(t.name)


class Excel(Folder):
    def test_bill_boe_and_unread_file(self):
        good = {"file": "a/good.pdf", **nbr.process(bill(), "good.pdf", None, BUYER, own_name="Example Foods LLP")}
        wrong = {"file": "wrong.pdf", **nbr.process(bill(total="12,900.00"), "wrong.pdf", None, BUYER)}
        boe = {"file": "boe.pdf", "doc_type": "bill_of_entry", "status": "Checked", "checks": [],
               "fields": {"be_no": {"value": "1234567"}, "be_date": {"value": "2026-10-12"}, "total_duty": {"value": 500.0}}}
        out = self.dir / "out.xlsx"
        write_excel([good, wrong, boe, {"file": "bad.pdf", "error": "The PDF is damaged"}], out)
        a, b, c = sheet(out)
        self.assertEqual((a["File"], a["Supplier GSTIN"], a["Bill no"], a["Bill date"]), ("good.pdf", SELLER, "ST/26/0042", datetime(2026, 10, 12)))
        self.assertEqual((a["Taxable value"], a["CGST"], a["SGST"], a["Total"], a["Status"]), (10000, 900, 900, 11800, "Checked"))
        self.assertEqual(b["Status"], "Needs review")
        self.assertTrue(b["What to check"])
        self.assertEqual((c["Status"], c["What to check"]), ("Could not read", "The PDF is damaged"))
        self.assertEqual((sheet(out, "Bills of Entry")[0]["BE no"], sheet(out, "Bills of Entry")[0]["Total duty"]), ("1234567", 500))

    def test_text_from_a_bill_is_not_a_formula(self):
        from openpyxl import load_workbook
        out = self.dir / "out.xlsx"
        write_excel([{"file": "=x.pdf", "status": "Checked", "checks": [], "fields": {"supplier_name": {"value": "=1+1"}}}], out)
        ws = load_workbook(out)["Bills"]
        self.assertEqual([(ws.cell(2, c).value, ws.cell(2, c).data_type) for c in (1, 2)], [("=x.pdf", "s"), ("=1+1", "s")])

    def test_command_line(self):
        f, out = self.dir / "bill.pdf", self.dir / "out.xlsx"
        f.write_bytes(bill())
        with mock.patch.object(sys, "argv", ["x", str(f), "--gstin", BUYER, "--excel", str(out)]), mock.patch("builtins.print"):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(sheet(out)[0]["Total"], 11800)


class Words(unittest.TestCase):
    def test_money_and_dates(self):
        self.assertEqual([app.money(v) for v in (0, 999, 1000, 100000, 1234567.5, -45000, None)],
                         ["0.00", "999.00", "1,000.00", "1,00,000.00", "12,34,567.50", "-45,000.00", ""])
        self.assertEqual((app.show_date("2026-10-12"), app.show_date(None)), ("12-10-2026", ""))


class Window(Folder):
    def setUp(self):
        super().setUp()
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"no display: {exc}")
        self.root.withdraw()
        self.app = app.App(self.root, self.dir / "settings.json")
        self.addCleanup(lambda: self.app.closing or self.app.close())

    def wait(self):
        end = time.time() + 60
        while self.app.waiting and time.time() < end:
            self.root.update()
            time.sleep(0.02)
        self.assertFalse(self.app.waiting)

    def file(self, name, data):
        f = self.dir / name
        f.write_bytes(data)
        return str(f)

    def test_read_show_save_remove(self):
        a = self.app
        a.gstin.set(BUYER.lower())
        files = [self.file("good.pdf", bill()), self.file("wrong.pdf", bill(total="12,900.00")), self.file("bad.pdf", b"%PDF-1.4 broken")]
        a.add(files + files[:1])  # the same file twice is read once
        self.wait()
        rows = a.table.get_children()
        self.assertEqual([a.table.set(r, "status") for r in rows], ["Checked", "Needs review", "Could not read"])
        self.assertEqual([a.table.set(rows[0], c) for c in ("no", "date", "taxable", "gst", "total")],
                         ["ST/26/0042", "12-10-2026", "10,000.00", "1,800.00", "11,800.00"])
        a.table.selection_set(rows[2])
        self.root.update()
        self.assertIn("damaged", a.details.get("1.0", "end"))
        self.assertTrue(a.save_to(self.dir / "out.xlsx"))
        self.assertEqual(len(sheet(self.dir / "out.xlsx")), 3)
        a.remove()
        self.root.update()
        self.assertEqual(len(a.results), 2)
        with mock.patch.object(app, "write_excel", side_effect=PermissionError), mock.patch.object(app.messagebox, "showerror") as err:
            self.assertFalse(a.save_to(self.dir / "out.xlsx"))
            err.assert_called_once()

    def test_wrong_own_gstin_is_refused(self):
        self.app.gstin.set(BUYER[:-1] + "A")
        with mock.patch.object(app.messagebox, "showwarning") as warn:
            self.app.add([self.file("good.pdf", bill())])
            warn.assert_called_once()
        self.assertFalse(self.app.paths)

    def test_own_details_are_remembered(self):
        self.app.gstin.set(BUYER)
        self.app.name.set("Example Foods LLP")
        self.app.close()
        root = tk.Tk()
        root.withdraw()
        again = app.App(root, self.dir / "settings.json")
        self.assertEqual((again.gstin.get(), again.name.get()), (BUYER, "Example Foods LLP"))
        again.close()


if __name__ == "__main__":
    unittest.main()
