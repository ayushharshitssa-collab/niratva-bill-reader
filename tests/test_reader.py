"""Made-up bills only. Run: python -m unittest discover -s tests"""
import importlib.util
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import niratva_bill_reader as nbr
from niratva_bill_reader import extractor

SELLER, BUYER = "08AAACX0000A1ZB", "08AAAFY0000D1ZY"  # fictional, valid check digits


def pdf(rows, size=(595, 842)):
    """A one-page digital PDF. rows: [(x, y from top, text)]"""
    esc = lambda t: t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    body = "BT /F1 11 Tf " + " ".join(f"1 0 0 1 {x} {size[1] - y} Tm ({esc(t)}) Tj" for x, y, t in rows) + " ET"
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {size[0]} {size[1]}] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            f"<< /Length {len(body)} >>\nstream\n{body}\nendstream", "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, pos = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        pos.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode() + b"".join(f"{p:010d} 00000 n \n".encode() for p in pos)
    return out + f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()


def bill(total="11,800.00", cgst=True):
    tax = [("CGST @ 9%", "900.00"), ("SGST @ 9%", "900.00")] if cgst else [("IGST @ 18%", "1,800.00")]
    rows = [(230, 40, "TAX INVOICE"), (40, 70, "SAMPLE TRADERS PVT LTD"), (40, 90, f"GSTIN: {SELLER}"),
            (40, 120, "Invoice No: ST/26/0042"), (330, 120, "Invoice Date: 12-10-2026"),
            (40, 150, "Bill To: EXAMPLE FOODS LLP"), (40, 170, f"GSTIN: {BUYER}"), (40, 200, "HSN Code: 8544")]
    y = 300
    for lab, amt in [("Taxable Value", "10,000.00"), *tax, ("Total Amount", total)]:
        rows.append((300, y, lab))
        rows.append((460, y, amt))
        y += 22
    return pdf(rows)


def values(r):
    return {k: v["value"] for k, v in r["fields"].items()}


class Gstin(unittest.TestCase):
    def test_check_digit(self):
        self.assertTrue(nbr.gstin_valid(SELLER))
        self.assertFalse(nbr.gstin_valid(SELLER[:-1] + "A"))

    def test_ocr_slip_is_repaired_only_when_the_check_digit_agrees(self):
        self.assertIn(SELLER, nbr.find_gstins("GSTIN O8AAACX0000A1ZB"))


class DigitalBill(unittest.TestCase):
    def test_fields(self):
        r = nbr.process(bill(), "bill.pdf", None, BUYER, own_name="Example Foods LLP")
        v = values(r)
        self.assertEqual(r["route"], "digital text")
        self.assertEqual(v["supplier_gstin"], SELLER)
        self.assertEqual(v["buyer_gstin"], BUYER)
        self.assertEqual(v["invoice_no"], "ST/26/0042")
        self.assertEqual(v["invoice_date"], "2026-10-12")
        self.assertEqual((v["taxable"], v["cgst"], v["sgst"], v["total"]), (10000, 900, 900, 11800))
        self.assertIn("SAMPLE TRADERS", v["supplier_name"].upper())
        self.assertFalse([c for c in r["checks"] if c["level"] == "fail"])

    def test_igst_inside_one_state_is_flagged(self):
        r = nbr.process(bill(cgst=False), "bill.pdf", None, BUYER)
        self.assertIn("tax_type", [c["code"] for c in r["checks"] if c["level"] == "fail"])

    def test_wrong_total_is_not_passed(self):
        r = nbr.process(bill(total="12,900.00"), "bill.pdf", None, BUYER)
        self.assertEqual(r["status"], "Needs review")

    def test_read_bill_from_disk(self):
        with tempfile.TemporaryDirectory() as t:
            f = Path(t) / "bill.pdf"
            f.write_bytes(bill())
            self.assertEqual(values(nbr.read_bill(f, BUYER))["total"], 11800)


class BillOfEntry(unittest.TestCase):
    def test_importer_is_not_the_seller(self):
        W = extractor.Word
        page = extractor.Page([W("EXAMPLE FOODS PRIVATE LIMITED", 10, 10, 200, 20), W("SAMPLE OVERSEAS CO., LTD.", 10, 40, 200, 50)], 595, 842, "pdf-text")
        self.assertEqual(extractor.extract_boe([page], "Example Foods Pvt Ltd")["supplier_name"].value, "SAMPLE OVERSEAS CO., LTD.")


class Errors(unittest.TestCase):
    def test_empty_and_damaged_files(self):
        for data in (b"", b"%PDF-1.4 broken"):
            with self.assertRaises(nbr.Unreadable):
                nbr.process(data, "x.pdf", None)


@unittest.skipUnless(importlib.util.find_spec("rapidocr"), "rapidocr is not installed")
class ScannedBill(unittest.TestCase):
    def test_image_goes_through_ocr(self):
        import pypdfium2
        img = pypdfium2.PdfDocument(bill())[0].render(scale=2.5).to_pil().convert("RGB")
        b = io.BytesIO()
        img.save(b, "PNG")
        r = nbr.process(b.getvalue(), "bill.png", nbr.Ocr(), BUYER)
        v = values(r)
        self.assertEqual(r["route"], "OCR")
        self.assertEqual((v["supplier_gstin"], v["taxable"], v["total"]), (SELLER, 10000, 11800))


if __name__ == "__main__":
    unittest.main()
