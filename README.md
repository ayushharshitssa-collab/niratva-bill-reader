# Niratva Bill Reader

Reads Indian GST bills on your own computer and checks that the figures add up.

It takes a PDF, scan or phone photo of a tax invoice, e-invoice or import Bill of Entry and returns the supplier,
GSTINs, invoice number, date, HSN/SAC, taxable value, CGST / SGST / IGST and total. No document is uploaded anywhere.

## Windows app

Download the `windows.zip` file from the [releases page](https://github.com/ayushharshitssa-collab/niratva-bill-reader/releases),
extract it and open `Niratva Bill Reader.exe`. Python is not needed. Add your bills, check the highlighted ones, and save
them all to one Excel file. The app is not code-signed, so Windows may show a warning the first time.

## Install with Python

Python 3.10 or later. From a copy of this repository:

```
pip install .
```

The OCR library may download its model files the first time a scan is read. After that it works offline.

## Use

```
niratva-bill-reader bill.pdf --gstin 08AAAFY0000D1ZY --name "Example Foods LLP"
niratva-bill-reader bill.pdf --json
niratva-bill-reader bill1.pdf bill2.jpg --excel bills.xlsx
niratva-bill-reader-app
```

```python
from niratva_bill_reader import read_bill

r = read_bill("bill.pdf", own_gstin="08AAAFY0000D1ZY", own_name="Example Foods LLP")
print(r["fields"]["total"]["value"], r["status"])
for c in r["checks"]:
    print(c["level"], c["message"])
```

Give your own GSTIN and name when you know them, so the reader does not take your company for the supplier.

## How it works

1. **Digital PDF:** the PDF's own text is read with its position on the page. No OCR is used.
2. **Scan or photo:** a photo is flattened and turned upright, then read by RapidOCR on your computer.
3. **Fields:** a value is found by its label and its position beside or below that label.
4. **Arithmetic:** taxable value x rate must give the GST, and taxable value + GST must give the total. This also
   corrects some OCR mistakes.
5. **GSTIN:** a misread GSTIN is repaired only when the repaired number passes the check digit.

Each field has a `value` and a confidence, `conf`. `status` is `Checked` when every check passes, otherwise `Needs review`.

The app keeps only your own GSTIN and company name, in `.niratva-bill-reader.json` in your user folder.

## Limits

- Early version. Compare the figures with the bill before you book or file anything.
- Handwritten bills can work, but expect more mistakes.
- A scanned page can take from a few seconds to a couple of minutes, depending on the computer.
- It reads bill totals, not every line item.
- It gives no tax advice.

## Tests

```
python -m unittest discover -s tests -v
```

All test bills are made up. **Never attach a real bill to an issue.** Make a sample with invented names and numbers.

## Licence

MIT. See [LICENSE](LICENSE). The libraries it installs have their own licences.
