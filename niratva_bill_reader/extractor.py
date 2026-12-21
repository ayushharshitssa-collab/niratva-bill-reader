"""Niratva Bill Reader - document reading and field extraction.

One pipeline for every input:
  1. load_document(): PDF text layer where the page has one (exact, no OCR risk), otherwise
     render + OCR (RapidOCR). Images are OCR'd. Every page becomes a list of words with
     their position on the page.
  2. classify(): tax invoice / e-invoice / bill of entry / credit note / debit note /
     utility bill / travel / unknown.
  3. extract(): fields for that document type, found by label AND position (a value
     under or beside its label), the way pdfplumber-style extractors work.
  4. audit(): GSTIN checksum, totals, CGST+SGST vs IGST by state, BOE duty arithmetic.

Every field carries where it came from and how sure we are; anything unsure is flagged
for review instead of guessed.
"""
from __future__ import annotations

import io
import re
import statistics
from dataclasses import dataclass, field, asdict
from typing import Any

# ----------------------------------------------------------------------------- words
@dataclass
class Word:
    t: str
    x0: float
    y0: float  # top
    x1: float
    y1: float  # bottom
    c: float = 1.0  # confidence (1.0 for PDF text)

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def h(self) -> float:
        return max(1.0, self.y1 - self.y0)


@dataclass
class Page:
    words: list[Word]
    width: float
    height: float
    source: str  # "pdf-text" | "ocr"
    angle: int = 0

    def lines(self) -> list[list[Word]]:
        """Words grouped into visual rows, left to right."""
        if not self.words:
            return []
        med = statistics.median(w.h for w in self.words)
        rows: list[list[Word]] = []
        for w in sorted(self.words, key=lambda w: (w.cy, w.x0)):
            if rows and abs(w.cy - statistics.mean(x.cy for x in rows[-1])) <= med * 0.55:
                rows[-1].append(w)
            else:
                rows.append([w])
        return [sorted(r, key=lambda w: w.x0) for r in rows]

    def text(self) -> str:
        return "\n".join("  ".join(w.t for w in r) for r in self.lines())


NOISE = {"O", "OP", "0P", "o"}  # watermark fragments on ICEGATE copies


def _pdf_runs(tp, H: float) -> list[Word]:
    """Text runs built from single characters: a run is the characters on one baseline with
    no wide gap between them. pdfium's own rectangles split letter-spaced prints
    ('SAMPLE TRA D ERS INDIA PRIV AT ATE') and overlap; characters do neither."""
    n = tp.count_chars()
    if n <= 0:
        return []
    full = tp.get_text_range(0, n)
    if len(full) != n:  # surrogate pairs shift the index: fall back to rectangles
        raise ValueError("char index mismatch")
    runs: list[Word] = []
    cur, box, last = [], None, None  # chars, [x0,y0,x1,y1], last glyph box
    spaced = False  # a space character came before this glyph
    def flush():
        nonlocal cur, box
        t = re.sub(r"\s+", " ", "".join(cur)).strip()
        if t and t not in NOISE and box:
            runs.append(Word(t, box[0], H - box[3], box[2], H - box[1]))
        cur, box = [], None
    for i in range(n):
        ch = full[i]
        if ch in "\r\n":
            flush(); last = None
            continue
        if ch.isspace() or ch == "\x00":
            spaced = True
            continue
        l, b, r, t = tp.get_charbox(i, loose=True)
        h = max(t - b, 1.0)
        if last is not None:
            ll, lb, lr, lt = last
            same_line = abs((b + t) / 2 - (lb + lt) / 2) <= max(h, lt - lb) * 0.5
            gap = l - lr
            # a space plus a wide gap is a new column; letter-spaced prints have wide gaps
            # inside words but no space character there
            if not same_line or gap < -h * 2 or gap > h * 1.0 or (spaced and gap > h * 0.55):
                flush()
            elif spaced and cur:
                cur.append(" ")
        spaced = False
        cur.append(ch)
        box = [l, b, r, t] if box is None else [min(box[0], l), min(box[1], b), max(box[2], r), max(box[3], t)]
        last = (l, b, r, t)
    flush()
    return runs


def _pdf_rects(tp, H: float) -> list[Word]:
    words: list[Word] = []
    for k in range(tp.count_rects()):
        l, b, r, t = tp.get_rect(k)
        txt = tp.get_text_bounded(l, b, r, t)
        # one rect can hold several visual lines when the PDF overlays text; keep the first meaningful
        parts = [p.strip() for p in re.split(r"[\r\n]+", txt) if p.strip()]
        if not parts:
            continue
        txt = parts[-1] if len(parts) > 1 and parts[0] in NOISE else " ".join(parts)
        if txt in NOISE:
            continue
        words.append(Word(txt, l, H - t, r, H - b))
    return words


class Unreadable(ValueError):
    """The file is not a document we can open; the message is meant for the user."""


class Cancelled(Exception):
    """The user stopped this scan; checked between pages."""


def _check(cancel):
    if cancel and cancel():
        raise Cancelled()


def _pdf_pages(data: bytes, ocr, cancel=None, progress=None, enough=None) -> list[Page]:
    """Digital pages are read at once. Scanned pages cost seconds each on OCR, so they are read in the order
    page 1, last page, then the middle - and `enough(pages)` may stop early once the document is complete
    (the middle pages of a bill are usually annexures, challans, measurement sheets)."""
    import pypdfium2 as pdfium  # type: ignore
    if not data:
        raise Unreadable("The file is empty (0 bytes) - download or copy it again.")
    try:
        pdf = pdfium.PdfDocument(data)
    except Exception as exc:
        if "password" in str(exc).lower():
            raise Unreadable("The PDF is password-protected - open it once and save/print a copy without the password.")
        raise Unreadable("The PDF is damaged or incomplete - download it again from the portal/mail.")
    n = len(pdf)
    got: dict[int, Page] = {}
    scanned = []
    for i in range(n):
        _check(cancel)
        page = pdf[i]
        W, H = page.get_size()
        tp = page.get_textpage()
        try:
            words = _pdf_runs(tp, H)
        except Exception:
            words = _pdf_rects(tp, H)
        if sum(len(w.t) for w in words) >= 40:
            got[i] = Page(words, W, H, "pdf-text")
        else:
            scanned.append(i)
    todo = scanned[:1] + scanned[-1:] * (len(scanned) > 1) + scanned[1:-1]
    so_far = lambda: [got[k] for k in sorted(got)]
    total, done = len(todo), 0
    while todo:
        _check(cancel)
        text_now = "\n".join(p.text() for p in so_far()) if got else ""
        is_boe = bool(got) and classify(text_now) == "bill_of_entry"
        if is_boe:
            todo.sort()  # a Bill of Entry keeps page order: its figures are on pages 1-2
        i = todo[0]
        # Bill of Entry: pages 3+ are item and duty-rate pages. Bill: complete already -> the rest is annexures.
        # page 1 and the last page are always read (totals sit on the last page); only middle pages may be skipped
        if (is_boe and i >= 2) or (not is_boe and enough and done >= 2 and enough(so_far())):
            for k in todo:
                Wk, Hk = pdf[k].get_size()
                got[k] = Page([], Wk, Hk, "ocr-skipped")
            break
        todo.pop(0)
        done += 1
        if progress:
            progress(done, total)
        page = pdf[i]
        # ~180 dpi: lower lost BE numbers and duty figures on real ICEGATE scans
        scale = float(__import__("os").environ.get("BILLREADER_RENDER_SCALE", "2.5"))
        got[i] = _ocr_page(page.render(scale=scale).to_pil(), ocr, scale)
    return so_far()


def _ocr_page(img, ocr, scale: float = 1.0) -> Page:
    if ocr is None or not getattr(ocr, "available", False):
        return Page([], img.width / scale, img.height / scale, "ocr-unavailable")
    # a strip far wider/taller than a page cannot be resized for the detector: pad it to a page shape
    from PIL import Image  # type: ignore
    if max(img.size) > 12 * min(img.size) or min(img.size) < 32:
        side = max(max(img.size) // 4, 64)
        pad = Image.new("RGB", (max(img.width, side), max(img.height, side)), "white")
        pad.paste(img, (0, 0))
        img = pad
        if max(img.size) > 2600:
            f = 2600 / max(img.size)
            img, scale = img.resize((max(int(img.width * f), 1), max(int(img.height * f), 1))), scale * f
    try:
        res, angle = ocr.recognize_image(img)
    except Exception:
        return Page([], img.width / scale, img.height / scale, "ocr-failed")
    words: list[Word] = []
    boxes = list(res.boxes) if res.boxes is not None else []
    for box, t, s in zip(boxes, list(res.txts or []), list(res.scores or [])):
        xs = [float(p[0]) / scale for p in box]
        ys = [float(p[1]) / scale for p in box]
        t = t.strip()
        if t and t not in NOISE:
            words.append(Word(t, min(xs), min(ys), max(xs), max(ys), float(s)))
    w, h = (img.width, img.height) if angle in (0, 180) else (img.height, img.width)
    return Page(words, w / scale, h / scale, "ocr", angle)


def straighten_photo(img):
    """A phone photo of a bill: find the paper's four corners, warp it flat and upright
    (like a document-scanner app), so the rows of the bill are level for OCR and for the
    table reader. Returns the image unchanged when no clear page outline is found
    (a screenshot, a flat scan, or a page that fills the frame)."""
    try:
        import cv2  # comes with rapidocr
        import numpy as np
    except Exception:
        return img
    from PIL import Image
    a = np.asarray(img.convert("RGB"))
    h, w = a.shape[:2]
    k = 900 / max(h, w)
    small = cv2.resize(a, (max(1, int(w * k)), max(1, int(h * k)))) if k < 1 else a.copy()
    k = min(k, 1.0)
    g = cv2.cvtColor(small, cv2.COLOR_RGB2GRAY)
    g = cv2.GaussianBlur(g, (5, 5), 0)
    edges = cv2.Canny(g, 40, 120)
    edges = cv2.dilate(edges, np.ones((3, 3), np.uint8), iterations=2)
    cnts, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    area = small.shape[0] * small.shape[1]
    quad = None
    for c in sorted(cnts, key=cv2.contourArea, reverse=True)[:6]:
        if cv2.contourArea(c) < 0.25 * area:
            break
        approx = cv2.approxPolyDP(c, 0.02 * cv2.arcLength(c, True), True)
        if len(approx) == 4 and cv2.isContourConvex(approx):
            quad = approx.reshape(4, 2).astype("float32") / k
            break
    if quad is None:
        return img
    # order corners: top-left, top-right, bottom-right, bottom-left
    s, d = quad.sum(1), np.diff(quad, axis=1).ravel()
    tl, br, tr, bl = quad[s.argmin()], quad[s.argmax()], quad[d.argmin()], quad[d.argmax()]
    W = int(max(np.linalg.norm(br - bl), np.linalg.norm(tr - tl)))
    H = int(max(np.linalg.norm(tr - br), np.linalg.norm(tl - bl)))
    if W < 300 or H < 300:
        return img
    # a quad that is already the whole frame is a scan or screenshot: nothing to fix
    if W > 0.97 * w and H > 0.97 * h:
        return img
    M = cv2.getPerspectiveTransform(np.array([tl, tr, br, bl], "float32"), np.array([[0, 0], [W - 1, 0], [W - 1, H - 1], [0, H - 1]], "float32"))
    flat = cv2.warpPerspective(a, M, (W, H), flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
    return Image.fromarray(flat)


def load_document(data: bytes, filename: str, ocr, cancel=None, progress=None, enough=None) -> list[Page]:
    name = filename.lower()
    if name.endswith(".pdf") or data[:4] == b"%PDF":
        return _pdf_pages(data, ocr, cancel, progress, enough)
    from PIL import Image, ImageOps, ImageSequence  # type: ignore
    if not data:
        raise Unreadable("The file is empty (0 bytes) - download or copy it again.")
    try:
        src = Image.open(io.BytesIO(data))
        frames = [f.copy() for f in ImageSequence.Iterator(src)][:20]  # multi-page TIFF scans
    except Exception:
        ext = name.rsplit(".", 1)[-1] if "." in name else "?"
        if ext in ("heic", "heif"):
            raise Unreadable("iPhone HEIC photo - set the camera to 'Most Compatible' (JPG) or share it as JPG.")
        raise Unreadable(f"Not a PDF or image (.{ext}) - scan PDF, JPG, PNG, TIFF, BMP or WEBP files.")
    pages = []
    for fr in frames:
        _check(cancel)
        img = straighten_photo(ImageOps.exif_transpose(fr).convert("RGB"))
        # phone photos are large; 2000 px on the long side reads the same words at half the detection time
        m, cap = max(img.size), int(__import__("os").environ.get("BILLREADER_PHOTO_MAX", "2000"))
        if m > cap:
            img = img.resize((max(int(img.width * cap / m), 1), max(int(img.height * cap / m), 1)), Image.LANCZOS)
        pages.append(_ocr_page(img, ocr, 1.0))
    return pages


# ----------------------------------------------------------------------------- helpers
GSTIN_RE = re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
CH = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
STATES = {"01": "Jammu & Kashmir", "02": "Himachal Pradesh", "03": "Punjab", "04": "Chandigarh", "05": "Uttarakhand",
          "06": "Haryana", "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh", "10": "Bihar", "18": "Assam",
          "19": "West Bengal", "20": "Jharkhand", "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh",
          "24": "Gujarat", "27": "Maharashtra", "29": "Karnataka", "30": "Goa", "32": "Kerala", "33": "Tamil Nadu",
          "36": "Telangana", "37": "Andhra Pradesh", "97": "Other Territory"}


def gstin_check(g14: str) -> str:
    s = 0
    for i, ch in enumerate(g14):
        p = CH.index(ch) * (2 if i % 2 else 1)
        s += p // 36 + p % 36
    return CH[(36 - s % 36) % 36]


def gstin_valid(g: str) -> bool:
    return bool(g) and bool(re.fullmatch(r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", g)) and gstin_check(g[:14]) == g[14]


def fix_gstin_ocr(g: str) -> str:
    """Common OCR swaps inside a GSTIN: O<->0, I/L<->1, S<->5, B<->8 by position class."""
    g = re.sub(r"\s", "", g.upper())
    if len(g) != 15:
        return g
    to_digit = {"O": "0", "D": "0", "I": "1", "L": "1", "S": "5", "B": "8", "Z": "2", "G": "6"}
    to_alpha = {"0": "O", "1": "I", "5": "S", "8": "B", "2": "Z", "6": "G"}
    pattern = "DDAAAAADDDDA??A"  # D digit, A letter, ? either; 14th char is always Z
    out = []
    for ch, p in zip(g, pattern):
        if p == "D":
            out.append(to_digit.get(ch, ch))
        elif p == "A":
            out.append(to_alpha.get(ch, ch))
        else:
            out.append(ch)
    out[13] = "Z"
    cand = "".join(out)
    return cand if gstin_valid(cand) or not gstin_valid(g) else g


def find_gstins(t: str) -> list[str]:
    """GSTINs in a text run, also when OCR put a space inside ('22AAA AA0000A1Z5') or misread
    a character class (O/0, S/5, 2/Z). A repaired candidate counts only when its check digit
    is right, so a smudged number is never 'corrected' into someone else's GSTIN."""
    u = t.upper()
    out = [m.group(0) for m in GSTIN_RE.finditer(u) if gstin_valid(m.group(0))]
    compact = re.sub(r"[\s\-:.]", "", u)
    i = 0
    while i + 15 <= len(compact):
        w = compact[i:i + 15]
        if re.fullmatch(r"[0-9ODILSBZG]{2}[A-Z0-9]{5}[0-9ODILSBZG]{4}[A-Z0-9]{2}[Z2][0-9A-Z]", w):
            fx = fix_gstin_ocr(w)
            if gstin_valid(fx):
                if fx not in out:
                    out.append(fx)
                i += 15
                continue
        i += 1
    return out


AMT = re.compile(r"-?\(?\d{1,3}(?:,\d{2,3})+(?:\.\d{1,2})?\)?|\d{1,3}(?:\.\d{2,3})+\.\d{2}\b|-?\d+\.\d{1,2}|-?\d{3,}")


def to_num(s: str | None) -> float | None:
    if s is None:
        return None
    s = str(s).strip()
    neg = s.startswith("(") and s.endswith(")") or s.startswith("-")
    s = re.sub(r"[^\d.]", "", s)
    if s.count(".") > 1:  # OCR reads Indian grouping commas as dots: 1.83.112.40
        if re.fullmatch(r"\d{1,3}(\.\d{2,3})+\.\d{1,2}", s):
            s = s.replace(".", "", s.count(".") - 1)
        else:
            return None
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


DATE_RE = re.compile(r"\b(\d{1,2})\s?[-/.]\s?(\d{1,2}|[A-Za-z]{3})\s?[-/.]\s?(\d{2,4})\b|\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b"
                     r"|\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b")
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def norm_date(s: str | None) -> str | None:
    if not s:
        return None
    for m in DATE_RE.finditer(s):  # first match that is a real date
        if m.group(1):
            d, mo, y = m.group(1), m.group(2), m.group(3)
        elif m.group(4):
            d, mo, y = m.group(4), m.group(5), m.group(6)
        else:  # "November 10, 2022"
            mo, d, y = m.group(7), m.group(8), m.group(9)
        mo = MONTHS.get(mo[:3].lower(), None) if mo.isalpha() else int(mo)
        if not mo:
            continue
        y = int(y)
        y = y + 2000 if y < 100 else y
        d = int(d)
        if not (1 <= mo <= 12 and 1 <= d <= 31) or not (2000 <= y <= 2099):  # "2316" is an OCR slip, not a year
            continue
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


@dataclass
class Field:
    value: Any
    raw: str = ""
    conf: float = 1.0
    how: str = ""  # e.g. "label 'BE No' -> below"

    def dict(self):
        return asdict(self)


class Finder:
    """Find values by label and position across pages."""

    def __init__(self, pages: list[Page]):
        self.pages = pages

    def labels(self, rx: str):
        r = re.compile(rx, re.I)
        for pi, p in enumerate(self.pages):
            for w in p.words:
                if r.search(w.t):
                    yield pi, w

    def right_of(self, pi: int, lab: Word, rx: re.Pattern, max_gap: float = 260) -> tuple[Word, str] | None:
        p = self.pages[pi]
        # the value may be inside the label's own text (OCR merges "GSTIN: 08AA...")
        m = rx.search(lab.t)
        cands = [w for w in p.words if w is not lab and abs(w.cy - lab.cy) <= max(lab.h, w.h) * 0.6 and w.x0 >= lab.x1 - 2
                 and w.x0 - lab.x1 <= max_gap]
        for w in sorted(cands, key=lambda w: w.x0):
            mm = rx.search(w.t)
            if mm:
                return w, mm.group(0)
        if m:
            return lab, m.group(0)
        return None

    def below(self, pi: int, lab: Word, rx: re.Pattern, rows: float = 3.0) -> tuple[Word, str] | None:
        p = self.pages[pi]
        cands = [w for w in p.words if w is not lab and w.y0 >= lab.y1 - 1 and w.y0 - lab.y1 <= lab.h * rows
                 and min(w.x1, lab.x1 + 8) - max(w.x0, lab.x0 - 8) > 0]
        for w in sorted(cands, key=lambda w: (w.y0, abs(w.cx - lab.cx))):
            mm = rx.search(w.t)
            if mm:
                return w, mm.group(0)
        return None

    def value(self, label_rx: str, value_rx: str, where: str = "right,below", conv=None, need=None) -> Field | None:
        rx = re.compile(value_rx, re.I)
        lrx = re.compile(label_rx, re.I)
        for pi, lab in self.labels(label_rx):
            # label and value in one text run: "Invoice No: 2026/27/11"
            lm = lrx.search(lab.t)
            tail = lab.t[lm.end():] if lm else ""
            tail = re.sub(r"^[\s.:#\-]*", "", tail)
            if tail:
                mm = rx.search(tail)
                if mm and (need is None or re.search(need, mm.group(0))):
                    v = conv(mm.group(0)) if conv else mm.group(0)
                    if v not in (None, ""):
                        return Field(v, mm.group(0), round(lab.c, 3), f"'{lab.t[:24]}' (same text)")
            for how in where.split(","):
                hit = self.right_of(pi, lab, rx) if how == "right" else self.below(pi, lab, rx)
                if hit:
                    w, raw = hit
                    if need is not None and not re.search(need, raw):
                        continue
                    v = conv(raw) if conv else raw
                    if v is not None and v != "":
                        return Field(v, raw, round(w.c, 3), f"'{lab.t[:24]}' -> {how}")
        return None


def full_text(pages: list[Page]) -> str:
    return "\n".join(p.text() for p in pages)


# ----------------------------------------------------------------------------- classify
def classify(text: str) -> str:
    u = text.upper()
    if "BILL OF ENTRY" in u or ("INDIAN CUSTOMS" in u and "BE NO" in u):
        return "bill_of_entry"
    if re.search(r"\bCREDIT\s*NOTE\b", u):
        return "credit_note"
    if re.search(r"\bDEBIT\s*NOTE\b", u):
        return "debit_note"
    if "IRN" in u and ("ACK NO" in u or "ACK DATE" in u or "E-INVOICE" in u):
        return "e_invoice"
    if re.search(r"\b(PNR|TICKET|BOARDING|IRCTC|E-TICKET)\b", u):
        return "travel"
    if re.search(r"ELECTRICITY|UNITS CONSUMED|CONSUMER NO|K\.?NO\b|BILL MONTH", u):
        return "utility_bill"
    has_gstin = bool(GSTIN_RE.search(u))
    has_amount = bool(re.search(r"\d[\d,]*\.\d{2}\b", u))
    if re.search(r"TAX\s*INVOICE|GST\s*INVOICE|BILL\s*OF\s*SUPPLY|RETAIL\s*INVOICE", u) or (has_gstin and has_amount and re.search(r"INVOICE|BILL", u)) \
            or (re.search(r"(INVOICE|BILL)\s*N[O0]", u) and re.search(r"\bG\.?\s*TOTAL|GRAND\s*TOTAL|TOTAL\s*AMOUNT|\bCGST\b|\bIGST\b", u)):
        # handwritten bills: the GSTIN may be unreadable, but "Invoice No" + a total / tax line is an invoice
        return "tax_invoice"
    return "unknown"


DOC_LABEL = {"tax_invoice": "Tax invoice", "e_invoice": "e-Invoice (IRN)", "bill_of_entry": "Bill of Entry (import)",
             "credit_note": "Credit note", "debit_note": "Debit note", "utility_bill": "Utility bill",
             "travel": "Travel document", "unknown": "Unrecognised document"}


# ----------------------------------------------------------------------------- extract: invoices
NUMV = r"-?\(?\d[\d,]*(?:\.\d{1,2})?\)?"
INVNO = r"[A-Z0-9][A-Z0-9/\-\.]{1,30}"


def _table_by_header(pages: list[Page], headers: dict[str, str]) -> dict[str, Field]:
    """A header row ('Taxable', 'CGST', ..., 'Total') with the numbers in the row below:
    each number belongs to the header whose column it sits in. This is how e-invoice
    and most ERP prints lay out their tax summary."""
    out: dict[str, Field] = {}
    # a multi-page invoice repeats the item table; the tax summary and totals are on the last page
    for pi, p in reversed(list(enumerate(pages))):
        rows = p.lines()
        for ri, row in enumerate(rows):
            # headers are often printed on two or three lines ("Basic" over "Code Rate CGST SGST",
            # NIC: "CGST SGST ... Total Inv." / "Tax'ble Amt Discount" / "Amt Amt ...")
            is_text = lambda r: r and sum(bool(re.fullmatch(NUMV, w.t.replace(" ", ""))) for w in r) < 0.5 * len(r)
            head_words = list(row)
            for k in (ri - 1, ri + 1):
                if 0 <= k < len(rows) and row and rows[k] and is_text(rows[k]) and abs(row[0].cy - rows[k][0].cy) < row[0].h * 3:
                    head_words += rows[k]
            hits = {}
            for key, rx in headers.items():
                for w in head_words:
                    if re.search(rx, w.t, re.I) and not any(w is h for h in hits.values()):
                        hits[key] = w
                        break
            if len(hits) < 3 or not any(k in hits for k in ("cgst", "sgst", "igst")):
                continue
            # an item table: its Total / Sub Total row (same columns) is the invoice figure, not item 1
            tot_rows = [r for r in rows[ri + 1:] if r and re.match(r"^\s*(sub\s*-?\s*total|grand\s*total|total)\b", r[0].t, re.I)
                        and sum(bool(re.fullmatch(NUMV, w.t.replace(" ", ""))) for w in r) >= 2]
            for nxt in tot_rows[:1] + rows[ri + 1: ri + 4]:
                allnum = [w for w in nxt if re.fullmatch(NUMV, w.t.replace(" ", ""))]
                # a row that is nearly all numbers is the value row: its zeros are real columns
                if len(allnum) >= 0.6 * len(nxt) and len(allnum) >= 3:
                    nums = allnum
                else:
                    nums = [w for w in allnum if ("." in w.t) or ("," in w.t) or len(w.t) >= 4]
                if len(nums) < 2:
                    continue
                # distance between the header's span and the number's span (0 when they overlap):
                # works for left-, centre- and right-aligned columns alike
                gap = lambda n, hw: max(0.0, max(n.x0, hw.x0) - min(n.x1, hw.x1))
                used = set()
                for key, hw in sorted(hits.items(), key=lambda kv: kv[1].x0):
                    cands = [n for n in nums if id(n) not in used]
                    if not cands:
                        break
                    best = min(cands, key=lambda n: (gap(n, hw), abs(n.cx - hw.cx)))
                    if gap(best, hw) <= 40 and key not in out:
                        out[key] = Field(to_num(best.t), best.t, round(best.c, 3), f"table column '{hw.t[:20]}'")
                        used.add(id(best))
                if out:
                    return out
    return out


def _gstin_roles(pages: list[Page], text: str, own_gstin: str | None) -> tuple[Field | None, Field | None, list[str]]:
    found = []
    for pi, p in enumerate(pages):
        for w in p.words:
            for g in find_gstins(w.t):
                found.append((pi, w, g))
    if not found:  # nothing passes the check digit: keep the GSTIN-shaped text so the audit can flag it
        for pi, p in enumerate(pages):
            for w in p.words:
                for m in GSTIN_RE.finditer(w.t.upper()):
                    found.append((pi, w, m.group(0)))
    seen = []
    for _, _, g in found:
        if g not in seen:
            seen.append(g)
    sup = buy = None
    own = (own_gstin or "").upper()
    own_fuzzy = False
    if own and own not in seen:
        # our GSTIN written by hand reads with slips (a wrong last letter, '1Z' read as '12'); we know the
        # right value, so a near match (2 edits at most) is ours - never someone else's
        for pi, p in enumerate(pages):
            for w in p.words:
                c = re.sub(r"[^0-9A-Z]", "", w.t.upper())
                if len(c) < 13 or c in seen:
                    continue
                if any(_edits(c[i:i + L], own) <= 2 for L in (13, 14, 15, 16) for i in range(0, max(1, len(c) - L + 1))):
                    found.append((pi, w, own)); seen.append(own); own_fuzzy = True
                    break
            if own_fuzzy:
                break
    # use the nearest preceding role label
    roles = []
    for pi, w, g in found:
        p = pages[pi]
        lab = None
        for x in p.words:
            if x.y1 <= w.y1 + 2 and x.y0 >= w.y0 - 140 and x.x0 <= w.x1 and re.search(
                    r"supplier|seller|from|consignor|recipient|buyer|bill(ed)?\s*to|ship(ped)?\s*to|consignee|customer|party", x.t, re.I):
                if lab is None or (w.y0 - x.y0) + abs(x.x0 - w.x0) * 0.2 < (w.y0 - lab.y0) + abs(lab.x0 - w.x0) * 0.2:
                    lab = x
        role = "buyer" if lab and re.search(r"recipient|buyer|bill|ship|consignee|customer|party", lab.t, re.I) else "supplier"
        roles.append((g, role))
    if own and own in seen:
        others = [g for g in seen if g != own]
        own_role = next((r for g, r in roles if g == own), "buyer")
        if own_role == "supplier" and others and any(g == others[0] and r == "buyer" for g, r in roles):
            # our GSTIN is printed as the supplier: this is our own sales invoice
            return (Field(own, own, 1.0, "company GSTIN printed as supplier"),
                    Field(others[0], others[0], 1.0, "near Buyer/Recipient label"), seen)
        return (Field(others[0], others[0], 1.0, "the other GSTIN on the document") if others else None,
                Field(own, own, 0.85 if own_fuzzy else 1.0, "company GSTIN (handwritten, read with slips)" if own_fuzzy else "matches company GSTIN"), seen)
    for g, role in roles:
        if role == "supplier" and not sup:
            sup = Field(g, g, 1.0, "near Supplier/Seller label")
        if role == "buyer" and not buy and g != (sup.value if sup else None):
            buy = Field(g, g, 1.0, "near Buyer/Recipient label")
    if not sup and seen:
        sup = Field(seen[0], seen[0], 0.6, "first GSTIN on the page")
    if not buy and len(seen) > 1:
        buy = Field(next(g for g in seen if g != sup.value), "", 0.6, "second GSTIN on the page")
    return sup, buy, seen


def _edits(a: str, b: str) -> int:
    """Levenshtein distance (small strings)."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _first_line_amount(text: str, rx: str) -> Field | None:
    for line in text.splitlines():
        if re.search(r"c\s*/\s*f|b\s*/\s*f|carried\s*(over|forward)|brought\s*forward|page\s*total", line, re.I):
            continue  # running totals of a multi-page invoice
        if re.search(rx, line, re.I):
            clean = re.sub(r"@\s*\d+(?:\.\d+)?\s*%|\d+(?:\.\d+)?\s*%", " ", line)
            nums = [n for n in AMT.findall(clean) if to_num(n) is not None]
            if nums:
                return Field(to_num(nums[-1]), nums[-1], 0.85, f"line '{line.strip()[:40]}'")
    return None


RATES = (18, 5, 12, 28, 40, 6, 3, 1.5, 0.25)  # 6% bricks, 1.5% / 0.25% / 3% precious and rough stones, metals


def _amount_variants(n: float, raw: str) -> list[float]:
    """Handwritten amounts end in '/-' which OCR reads as a last digit: '23700/-' -> 237001,
    '711/-' -> 7112. Offer the number without that last character as well; the arithmetic
    check decides which one is real."""
    out = [n]
    digits = re.sub(r"[^\d]", "", raw)
    if "." not in raw and len(digits) >= 4 and digits[-1] in "1279":
        out.append(float(digits[:-1]))
    return out
COMPANY_WORDS = (r"\b(PVT|PRIVATE|LTD|LIMITED|LLP|ENTERPRISES?|INDUSTRIES|INDUSTRY|TRADERS|TRADING|CORPORATION|COMPANY|CO\.|"
                 r"SOLUTIONS|ELECTRICALS?|ELECTRONICS|COMPUTERS?|SERVICES|AGENC(Y|IES)|SONS|ASSOCIATES|SYSTEMS|ENGINEERING|"
                 r"WORKS|UDYOG|INFOTECH|TECHNOLOGIES|TECH|MOTORS|AUTOMOBILES|STORES?|MART|HARDWARE|SUPPLIERS?|EQUIPMENTS?|"
                 r"CONSULTANCY|CONSULTANTS|LOGISTICS|TRANSPORT|CARRIERS|ROADLINES|HOTEL|FURNITURE|PHARMA|CHEMICALS|GLASS)\b")


def _solve_amounts(text: str, f: dict[str, Field]) -> None:
    """When labels fail (scans, odd layouts) the numbers still have to agree:
    taxable x rate = GST (IGST, or CGST = SGST = half) and taxable + GST = total (+/- round-off).
    Finds the largest taxable value for which the document prints all three."""
    val = lambda k: (f[k].value if k in f and isinstance(f[k].value, (int, float)) else None)
    tax = sum(val(k) or 0 for k in ("cgst", "sgst", "igst"))
    tv, tot = val("taxable"), val("total")
    derived = "taxable" in f and f["taxable"].how.startswith("derived")
    std_rate = tv and tax and any(abs(tax / tv * 100 - r) <= 0.1 for r in RATES)
    if tv and tot and tax and not derived and std_rate and abs(tv + tax + (val("cess") or 0) + (val("round_off") or 0) - tot) <= 1.5:
        return  # what we have already agrees, at a real GST rate
    clean = re.sub(r"\d+(?:\.\d+)?\s*%", " ", text)
    clean = re.sub(GSTIN_RE, " ", clean)
    clean = re.sub(DATE_RE, lambda m: " " if norm_date(m.group(0)) else m.group(0), clean)  # "1.83.112.40" is money
    exact, loose = set(), set()
    for raw in AMT.findall(clean):
        v = to_num(raw)
        if not v or not 1 <= abs(v) < 1e10 or len(re.sub(r"\D", "", raw)) >= 10:  # phone / account numbers
            continue
        exact.add(round(abs(v), 2))
        loose.update(round(x, 2) for x in _amount_variants(abs(v), raw)[1:])
    nums = sorted(exact | loose, reverse=True)[:500]
    have = lambda x, tol: next((n for n in nums if abs(n - x) <= tol), None)
    # CGST+SGST or IGST: the two GSTINs' states decide; the words on the page only when a GSTIN is missing
    sg, bg = (str(f[k].value) if k in f else "" for k in ("supplier_gstin", "buyer_gstin"))
    state_intra = (sg[:2] == bg[:2]) if len(sg) == 15 and len(bg) == 15 else None

    def put(T, g, total, r, tax_num, how, conf):
        f["taxable"] = Field(T, "", conf, how)
        f["total"] = Field(total, "", conf, how)
        for k in ("cgst", "sgst", "igst"):
            f.pop(k, None)
        intra = state_intra if state_intra is not None else bool(re.search(r"\bCGST\b", text, re.I)) and not re.search(r"\bIGST\b\s*@?\s*\d", text, re.I)
        if intra:
            half = round(g / 2, 2) if tax_num is None or abs(tax_num - g) <= 1 else tax_num
            f["cgst"] = Field(half, "", conf, how)
            f["sgst"] = Field(half, "", conf, how)
        else:
            f["igst"] = Field(round(g, 2) if tax_num is None else tax_num, "", conf, how)
        f["gst_rate"] = Field(float(r), "", conf, how)

    # 1) taxable, the tax and the total are all printed
    for T in nums:
        if T < 50:
            break
        for r in RATES:
            g = T * r / 100
            if r < 5 and (T < 1000 or g < 2.5):  # 0.25% / 3% on tiny numbers is coincidence
                continue
            tol = max(1.0, g * 0.002)
            igst_n, half_n = have(g, tol), have(g / 2, tol / 2 + 0.5)
            if igst_n is None and half_n is None:
                continue
            total = have(T + g, 1.0)
            if total is None or total == T:
                continue
            tax_n = half_n if (state_intra or (state_intra is None and half_n is not None)) and half_n is not None else igst_n
            # a writer's "/-" after every amount reads as the same last digit on all of them
            # (23700/- 711/- 25122/- -> 237001 7111 251221); real amounts almost never all end alike
            last = {int(x) % 10 for x in (T, total, tax_n or 0) if x == int(x)}
            if len(last) == 1 and last <= {1, 2, 7, 9} and all(x == int(x) and x >= 100 for x in (T, total)):
                T2, tot2 = (T - T % 10) / 10, (total - total % 10) / 10
                if abs(T2 * (1 + r / 100) - tot2) <= 1:
                    put(T2, tot2 - T2, tot2, r, (tax_n - tax_n % 10) / 10 if tax_n else None,
                        f"amounts agree: {T2:,.2f} + {r:g}% GST = {tot2:,.2f} (handwritten '/-' removed - check)", 0.8)
                    return
            put(T, g, total, r, tax_n, f"amounts agree: {T:,.2f} + {r:g}% GST = {total:,.2f}", 0.9)
            return
    # 2) the tax line is unreadable but taxable and total are printed: their ratio is exactly 1 + rate
    for T in nums:
        if T < 100:
            break
        for r in RATES[:5]:
            total = have(T * (1 + r / 100), max(1.0, T * 0.0002))
            if total is not None and total != T and re.search(r"\b(GST|CGST|IGST|SGST|tax)\b", text, re.I):
                put(T, total - T, total, r, None, f"total {total:,.2f} = taxable {T:,.2f} + {r:g}% (tax line unreadable - check)", 0.8)
                return


def _item_description(pages: list[Page]) -> Field | None:
    """Text of the description column of the item table, wrapped pieces joined:
    'BUSINESS SUP' + 'PORT' -> 'BUSINESS SUP PORT' (matched without spaces for the ledger)."""
    hdr_rx = re.compile(r"descript|particular|product|goods\s*(and|&)?\s*services?|item\s*name|service\s*name|nature\s*of\s*service", re.I)
    for p in pages:
        rows = p.lines()
        for ri, row in enumerate(rows):
            hdr = next((w for w in row if hdr_rx.search(w.t)), None)
            if not hdr:
                continue
            right = min((w.x0 for w in row if w.x0 > hdr.x1 + 2), default=p.width)
            left = max((w.x1 for w in row if w.x1 < hdr.x0 - 2), default=0)
            pieces, started = [], False
            for r in rows[ri + 1: ri + 14]:
                first = r[0].t if r else ""
                if re.match(r"^\s*(sub\s*-?\s*total|total|grand|amount\s*(chargeable|in\s*words)|cgst|sgst|igst|tax\s*amount|tax.?ble|hsn)", first, re.I) \
                        or any(re.match(r"^tax.?ble\s*amt", w.t, re.I) for w in r):
                    break
                has_num = any(re.search(r"\d[\d,]*\.?\d*", w.t) and re.fullmatch(r"[\d,.\s%+|-]+", w.t) for w in r)
                if not started and not has_num:
                    continue  # second / third line of the header
                started = True
                for w in r:
                    if w.x0 >= left - 2 and w.x1 <= right + 8 and re.search(r"[A-Za-z]{2}", w.t) and not hdr_rx.search(w.t):
                        pieces.append(w.t.strip())
                if len(" ".join(pieces)) > 140:
                    break
            desc = re.sub(r"\s+", " ", " ".join(pieces)).strip()[:160]
            if len(re.findall(r"[A-Za-z]", desc)) >= 3:
                return Field(desc, desc, 0.8, f"under '{hdr.t[:20]}'")
    return None


def _company_line(text: str, own_name: str | None = None) -> Field | None:
    """The supplier's name is the most company-like line near the top: 'SAMPLE SOLUTIONS PVT LTD'.
    Our own company's name (the buyer, often written by hand: 'SAMPEL TRADRES') is never the supplier."""
    best = None
    own_first = next((w for w in re.findall(r"[A-Z]{4,}", (own_name or "").upper())), "")
    is_ours = lambda s: bool(own_first) and any(_edits(w, own_first) <= 1 for w in re.findall(r"[A-Z]{4,}", s.upper()))
    norm = lambda s: re.sub(r"[^A-Z]", "", s.upper().replace("PRIVATE", "PVT").replace("LIMITED", "LTD"))
    # the signature block names the supplier again: "for Sample Cooling Pvt Ltd", "For :- Sample Computer"
    signed = {norm(m.group(1)) for m in re.finditer(r"\bfor\s*[:\-]*\s*(?:M/?s\.?\s*)?([A-Z][A-Za-z&.,' ]{3,60})", text)
              if re.search(COMPANY_WORDS, m.group(1), re.I) and not re.search(r"recipient|transporter|supply|payment", m.group(1), re.I)}
    # a signature line on its own ("For :- SAMPLE BRICKS", "...  For Sample Merchant") names the supplier even without Pvt / Ltd
    signed |= {norm(m.group(1)) for m in re.finditer(r"(?:^|\s{2,})[Ff][Oo][Rr]\s*[:\-]*\s*(?:M/?s\.?\s*)?([A-Z][A-Za-z&.' ]{3,40}?)\s*$", text, re.M)
               if 2 <= len(m.group(1).split()) <= 5 and not re.search(r"recipient|receipient|transporter|supplier|supply|payment|goods|wall|interest", m.group(1), re.I)}
    lines = text.splitlines()[:18]
    stop = False
    for i, line in enumerate(lines):
        cue_line = re.sub(r"(original|duplicate|triplicate)\s*(copy\s*)?for\s*(the\s*)?(recipient|transporter|supplier|buyer)", " ", line, flags=re.I)
        buyer_cue = re.search(r"\b(bill(ed)?\s*to|buyer|recipient|consignee|ship(ped)?\s*to|customer|invoice\s*to|dispatch\s*to|party)\b", cue_line, re.I)
        for seg in re.split(r"\s{2,}", line.strip()):
            # Tally prints the company's name history: "Sample Electricals - (from 1-Apr-22) - (from 1-Apr-25)"
            seg = re.sub(r"\s*-?\s*\(\s*from\s[^)]*\)", "", seg, flags=re.I)
            s = seg.strip(" :,-")
            if len(s) < 4 or len(s) > 70 or len(re.findall(r"[A-Za-z]", s)) < 4 or len(re.findall(r"\d", s)) > 3:
                continue
            if re.search(r"invoice|gstin|\birn\b|\back\b|original|duplicate|triplicate|recipient|page|phone|mobile|e-?mail|"
                         r"www\.|\bpan\b|state|code|address|road|street|nagar|uploaded|transaction|details|dated|^date|bill\s*to|"
                         r"\bto\s*:|bank|ifsc|account|deals\s*in|authori[sz]ed|for\s*(supplier|transporter|re[cs]e?i?pient|buyer)|transporter", s, re.I):
                continue
            if is_ours(s):
                continue
            legal = bool(re.search(r"\b(PVT|PRIVATE|LTD|LIMITED|LLP)\b", s, re.I))
            one_word = len(re.findall(r"[A-Za-z]{2,}", s)) < 2  # "COMPUTERS" alone is a logo line, not the name
            score = ((4 if re.search(COMPANY_WORDS, s, re.I) else 0) + (2 if legal else 0) + (1 if s.upper() == s else 0) - (3 if one_word else 0)
                     + (5 if norm(s) and any(norm(s) in x or x in norm(s) for x in signed if len(x) >= 6) else 0)
                     - i * 0.15 - (6 if stop else 0))
            if best is None or score > best[0]:
                best = (score, s)
        if buyer_cue:
            stop = True  # names on later lines are the buyer's
    if best and best[0] > 0:
        return Field(best[1], best[1], 0.75 if best[0] >= 4 else 0.6, "company name near the top")
    return None


def extract_invoice(pages: list[Page], own_gstin: str | None = None, own_name: str | None = None) -> dict[str, Field]:
    text = full_text(pages)
    F = Finder(pages)
    f: dict[str, Field] = {}
    sup, buy, all_g = _gstin_roles(pages, text, own_gstin)
    if sup:
        f["supplier_gstin"] = sup
    if buy:
        f["buyer_gstin"] = buy
    # an invoice number always has a digit in it ("Invoice", "Date" are labels, not numbers)
    # OCR reads "No." as "N0." and drops the first letters of a word ("voiceN0.")
    NO = r"(n[o0]|number|#)"
    v = F.value(r"^(invoice|inv|bill|document|doc|note|voucher)\.?\s*" + NO + r"\.?", INVNO, "right,below", need=r"\d") or \
        F.value(r"^(?!.*\b(ISO|PO|order|challan|e-?way|LR|GR|ack)\b).*?((in)?voice|inv|bill|document|doc|note)\.?\s*" + NO + r"\b\.?", INVNO, "right,below", need=r"\d")
    if v:
        f["invoice_no"] = v
    else:
        for line in text.splitlines():
            if re.search(r"\b(ISO|P\.?O|order|challan|e-?way|LR|GR|ack)\b", line, re.I):
                continue
            # "Invoice No: X", or a heading "INVOICE HC--22-23/70"
            m = re.search(r"(?:(?:in)?voice|inv|bill|document|doc)\.?\s*" + NO + r"\.?\s*[:\-]?\s*(" + INVNO + ")", line, re.I) or \
                re.search(r"^\s*(?:tax\s*)?invoice\s*[:#\-]?\s*([A-Z]{1,6}[A-Z0-9/\-\.]*\d[A-Z0-9/\-\.]*)\s*$", line, re.I)
            if m and re.search(r"\d", m.group(m.lastindex)):
                g = m.group(m.lastindex).strip(".-")
                f["invoice_no"] = Field(g, m.group(0), 0.8, "text pattern")
                break
    # the document's own date first; an e-invoice's Ack Date is when the IRP registered it
    d = F.value(r"(invoice|inv|bill|document|doc|note)\.?\s*date|^dated", DATE_RE.pattern, "right,below", norm_date) or \
        F.value(r"^date\b|\bdt\b|^date\s*:", DATE_RE.pattern, "right,below", norm_date) or \
        F.value(r"ack\.?\s*date", DATE_RE.pattern, "right,below", norm_date)
    if not d:  # "...  Date : 29-03-2023" inside a longer OCR run
        for line in text.splitlines():
            if re.search(r"\b(due|LR|GR|e-?way|order|PO|removal|supply|ack)\b", line, re.I):
                continue
            m = re.search(r"\b(?:invoice\s*)?date[d]?\s*[:\-]?\s*(.{6,22})", line, re.I)
            nd = norm_date(m.group(1)) if m else None
            if m and not nd:  # handwritten dates: a slash read as 1 ("22112/2022", "26/212026"), spaces inside ("26/ 2/20 26")
                raw = m.group(1)
                for fixd in (re.sub(r"\b(\d{1,2})[1lI|](\d{1,2})([/\-.]\d{4})\b", r"\1/\2\3", raw),
                             re.sub(r"\b(\d{1,2})([/\-.])(\d{1,2})[1lI|](20\d{2})\b", r"\1\2\3\2\4", raw),
                             re.sub(r"(?<=[\d/\-.])\s+(?=[\d/\-.])", "", raw)):
                    nd = norm_date(fixd)
                    if nd:
                        break
            if nd:
                d = Field(nd, m.group(0), 0.8, "date in text")
                break
    if d:
        f["invoice_date"] = d
    irn = re.search(r"\b[0-9a-f]{64}\b", re.sub(r"\s", "", text)) or re.search(r"IRN\s*[:\-]?\s*([0-9a-f]{20,})", text, re.I)
    if irn:
        f["irn"] = Field(irn.group(0) if irn.lastindex is None else irn.group(1), "", 0.9, "IRN")
    ack = re.search(r"Ack\.?\s*No\.?\s*[:\-]?\s*(\d{10,})", text, re.I)
    if ack:
        f["ack_no"] = Field(ack.group(1), ack.group(1), 1.0, "Ack No")
    hsn = re.search(r"\b(?:HSN|SAC)(?:\s*/\s*SAC)?\s*(?:code)?\s*[:\-]?\s*(\d{4,8})\b", text, re.I)
    if hsn:
        f["hsn_sac"] = Field(hsn.group(1), hsn.group(1), 0.85, "HSN/SAC")
    else:
        # the HSN/SAC column of the item table: the 4-8 digit number under that header
        h = F.value(r"^(HSN|SAC)", r"^\d{4,8}$", "below")
        if h:
            f["hsn_sac"] = h
    tbl = _table_by_header(pages, {"taxable": r"tax.?ble|taxable|^basic$|^basic\s*(amt|amount|value)|assessable", "cgst": r"^cgst|cgst\s*amt", "sgst": r"^sgst|sgst\s*amt|utgst",
                                   "igst": r"^igst|igst\s*amt", "cess": r"^cess\s*amt|^cess$", "total": r"tot(al)?\.?\s*inv|grand\s*total|^total\s*(amt|amount|value)?$|invoice\s*value"})
    for k, fl in tbl.items():
        f[k] = fl
    lines = {"taxable": r"taxable\s*(value|amount|amt)|tax.?ble\s*amt|sub\s*-?\s*total|assessable",
             "cgst": r"\bCGST\b", "sgst": r"\b(SGST|UTGST)\b", "igst": r"\bIGST\b", "cess": r"\bCESS\b(?!.*(state|non))",
             "round_off": r"round\s*(off|ing)", "tds": r"\bTDS\b",
             "total": r"grand\s*total|g\.?\s*total|invoice\s*(value|total|amount)|total\s*(amount|amt)\s*(payable|after\s*tax)?|net\s*(payable|amount)|amount\s*payable|^\s*total\b"
                      r"|\btotal\s*[:\-]?\s*(rs\.?|₹)?\s*[\d,]+(\.\d{1,2})?\s*[/\-]*\s*$"}
    last_first = "\n".join(p.text() for p in reversed(pages))  # totals: last page first
    for k, rx in lines.items():
        if k not in f:
            hit = _first_line_amount(last_first if len(pages) > 1 else text, rx)
            if hit:
                f[k] = hit
    tax_found = sum((f[k].value or 0) for k in ("cgst", "sgst", "igst", "cess") if k in f)
    if "taxable" not in f and "total" in f and tax_found:
        f["taxable"] = Field(round(f["total"].value - tax_found - ((f["round_off"].value or 0) if "round_off" in f else 0), 2),
                             "", 0.8, "derived: total - tax")
    rate = re.search(r"(?:IGST|CGST|GST)\s*@?\s*(\d+(?:\.\d+)?)\s*%", text, re.I) or re.search(r"\b(\d{1,2}(?:\.\d+)?)\s*\+\s*0\.00\b", text)
    if rate:
        r = float(rate.group(1))
        if re.search(r"CGST", rate.group(0), re.I):
            r *= 2
        f["gst_rate"] = Field(r, rate.group(0), 0.85, "rate in text")
    pos = re.search(r"place\s*of\s*supply\s*[:\-]?\s*(\d{2})?[\s\-]*([A-Za-z ]{3,25})", text, re.I)
    if pos:
        f["place_of_supply"] = Field((pos.group(1) or "") + (" " if pos.group(1) else "") + pos.group(2).strip(), pos.group(0), 0.8, "Place of Supply")
    if re.search(r"reverse\s*charge\s*[:\-]?\s*(yes|y)\b", text, re.I):
        f["reverse_charge"] = Field("Yes", "", 0.9, "Reverse Charge: Yes")
    composition = bool(re.search(r"composition|bill\s*of\s*supply", text, re.I))
    if composition:
        # a composition dealer cannot charge GST: tax heads read from lines are noise, and so is a "total" that is not
        # what the item amounts add up to
        for k in ("cgst", "sgst", "igst", "gst_rate", "taxable"):
            if k in f and not f[k].how.startswith("table column"):
                f.pop(k)
        if "total" in f and f["total"].how.startswith("derived"):
            f.pop("total")
    else:
        _solve_amounts(text, f)
    # composition dealer / bill of supply: no GST on the bill and no ITC - the bill amount is the value
    if composition and not any((f[k].value or 0) for k in ("cgst", "sgst", "igst") if k in f):
        f["composition"] = Field("Yes", "", 0.9, "composition scheme / bill of supply printed")
        if "total" not in f:
            amts = []
            for raw in AMT.findall(re.sub(GSTIN_RE, " ", text)):
                v = to_num(raw)
                if v and 10 <= v < 1e8 and len(re.sub(r"\D", "", raw)) < 9:  # not phone / account numbers
                    amts += _amount_variants(v, raw)
            amts = sorted(set(round(a, 2) for a in amts), reverse=True)
            # the bill total is the amount that its item lines add up to ("11500 + 15000 = 26500")
            pick = next((t for t in amts if any(abs(a + b - t) <= 1 for i, a in enumerate(amts) for b in amts[i + 1:] if a < t and b < t)), None)
            if pick:
                f["total"] = Field(pick, "", 0.7, "composition bill: total = sum of the item amounts")
        if "total" in f:
            f["taxable"] = Field(f["total"].value, "", f["total"].conf, "composition bill: no GST, value = bill amount")
            for k in ("cgst", "sgst", "igst"):
                f.pop(k, None)
            f["gst_rate"] = Field(0.0, "", 0.9, "composition scheme - no GST charged, no ITC")
    desc = _item_description(pages)
    if desc:
        f["item_description"] = desc
    nm = _company_line(pages[0].text() if pages else text, own_name)
    if nm:
        f.setdefault("supplier_name", nm)
    # a name under the Supplier / Seller heading: skip the GSTIN, address and number lines
    for pi, lab in F.labels(r"^supplier\s*:?$|^seller|^(sold|billed)\s*by|^from\s*:"):
        p = pages[pi]
        below = sorted([w for w in p.words if w.y0 >= lab.y1 - 1 and w.y0 - lab.y1 <= lab.h * 5
                        and min(w.x1, lab.x1 + 120) - max(w.x0, lab.x0 - 8) > 0], key=lambda w: w.y0)
        for w in below:
            if re.search(r"GSTIN|PAN|STATE|CODE|PHONE|EMAIL|^\d|ADDRESS", w.t, re.I) or len(w.t) < 5:
                continue
            if re.search(r"[A-Za-z]{3}", w.t):
                f["supplier_name"] = Field(re.sub(r"\s{2,}.*", "", w.t).strip(), w.t, round(w.c, 3), f"under '{lab.t[:16]}'")
                break
        if "supplier_name" in f and f["supplier_name"].how.startswith("under"):
            break
    return f


# ----------------------------------------------------------------------------- extract: bill of entry
def extract_boe(pages: list[Page], own_name: str | None = None) -> dict[str, Field]:
    F = Finder(pages)
    f: dict[str, Field] = {}
    num = r"^\d[\d,]*(?:\.\d+)?$"
    pairs = {
        "be_no": (r"^BE\s*No", r"\b\d{6,8}\b", "below", None),
        "be_date": (r"^BE\s*Date", DATE_RE.pattern, "below", norm_date),
        "port_code": (r"^Port\s*Code", r"\bIN[A-Z0-9]{4}\b", "below", None),
        "importer_gstin": (r"GSTIN", r"\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]", "right,below", None),
        "bcd": (r"^1\.\s*BCD", num, "below", to_num),
        "sws": (r"^3\.\s*SWS", num, "below", to_num),
        "igst": (r"^7\.\s*IGST", num, "below", to_num),
        "comp_cess": (r"^8\.\s*G\.?\s*CESS", num, "below", to_num),
        "assessable_value": (r"TOT\.?\s*ASS\.?\s*VAL", num, "below", to_num),
        "total_duty": (r"^(14\.\s*)?TOTAL\s*DUTY", num, "below", to_num),
        "total_amount": (r"19\.\s*TOT\.?\s*AMOUNT", num, "below", to_num),
    }
    for k, (lab, rx, where, conv) in pairs.items():
        v = F.value(lab, rx, where, conv)
        if v is not None:
            f[k] = v
    text = full_text(pages)
    iec = re.search(r"\b([A-Z]{5}\d{4}[A-Z])/\d\b", text)
    if iec:
        f["iec"] = Field(iec.group(1), iec.group(0), 0.9, "IEC/Br")
    # supplier's invoice: an id with letters and digits followed by its value (e.g. "1 ABC-XYZ-CI01 1234567")
    inv = re.search(r"\b\d{1,2}\s+([A-Z][A-Z0-9\-/]*\d[A-Z0-9\-/]*)\s+\d{4,}", text)
    if inv:
        f["supplier_invoice_no"] = Field(inv.group(1), inv.group(0), 0.8, "invoice details")
    # the overseas seller: a company name that is not the importer
    own_first = next(iter(re.findall(r"[A-Z]{4,}", (own_name or "").upper())), None)
    importer = re.compile("|".join(filter(None, [own_first, "IMPORTER", "BUYER"])), re.I)
    for p in pages:
        for w in p.words:
            if re.search(r"\b(LTD|LIMITED|CO\.?,?\s*LTD|INC|CORPORATION|GMBH|S\.?P\.?A|PTE)\b\.?", w.t, re.I) and not importer.search(w.t) \
                    and not re.search(r"CARGO|LOGISTIC|SHIPPING|FORWARD|CUSTOMS|BROKER|AGENC|ASSESSED|COPY|CONTAINER|\bLINES?\b|SEAWAYS|TERMINAL|PORT\b|WAREHOUS|BANK", w.t, re.I) \
                    and len(re.findall(r"\d", w.t)) < 4 and len(w.t) > 8:
                f.setdefault("supplier_name", Field(w.t.strip(), w.t, round(w.c, 3), "seller name"))
                break
    coo = re.search(r"\b(CHINA|GERMANY|ITALY|USA|JAPAN|KOREA|TAIWAN|VIETNAM|THAILAND|MALAYSIA|SINGAPORE|TURKEY|SPAIN|FRANCE)\b", text)
    if coo:
        f["country_of_origin"] = Field(coo.group(1).title(), coo.group(1), 0.8, "country")
    return f


# ----------------------------------------------------------------------------- audit
def audit(doc_type: str, f: dict[str, Field], own_gstin: str | None = None) -> list[dict]:
    out: list[dict] = []
    add = lambda lvl, code, msg: out.append({"level": lvl, "code": code, "message": msg})
    val = lambda k: (f[k].value if k in f else None)
    for k, who in (("supplier_gstin", "Supplier"), ("buyer_gstin", "Buyer"), ("importer_gstin", "Importer")):
        g = val(k)
        if g is None or not str(g).strip():
            continue
        if gstin_valid(g):
            add("ok", f"{k}_valid", f"{who} GSTIN {g} - check digit correct ({STATES.get(g[:2], 'state ' + g[:2])})")
        else:
            add("fail", f"{k}_invalid", f"{who} GSTIN {g} - check digit wrong; expected {g[:14]}{gstin_check(g[:14]) if re.fullmatch(r'[0-9A-Z]{14}', g[:14]) else '?'}")
    if own_gstin and doc_type != "bill_of_entry":
        own = own_gstin.upper()
        if val("supplier_gstin") == own:
            add("warn", "outward", "This is the company's own SALES invoice (our GSTIN is the supplier) - it belongs in GSTR-1, not in purchases")
        elif val("buyer_gstin") and val("buyer_gstin") != own:
            add("warn", "not_our_gstin", f"Buyer GSTIN {val('buyer_gstin')} is not the company GSTIN {own}")
        elif not val("buyer_gstin"):
            add("warn", "no_buyer_gstin", f"Company GSTIN {own} not found on the document - ITC needs our GSTIN on the invoice")
    if doc_type == "bill_of_entry":
        if val("be_no") is None:
            add("fail", "be_no_missing", "BE number not found")
        parts = [val(k) or 0 for k in ("bcd", "sws", "igst", "comp_cess")]
        td = val("total_duty")
        if td is not None:
            s = round(sum(parts), 0)
            if abs(s - td) <= 2:
                add("ok", "duty_total", f"BCD + SWS + IGST + Cess = {s:,.0f} = Total duty {td:,.0f}")
            else:
                add("warn", "duty_total", f"BCD + SWS + IGST + Cess = {s:,.0f}, Total duty shows {td:,.0f} - other duties (ADD/CVD/ACD) or a misread")
        av, bcd, sws, igst = val("assessable_value"), val("bcd"), val("sws"), val("igst")
        if av and igst:
            base = av + (bcd or 0) + (sws or 0)
            eff = igst / base * 100 if base else 0
            if any(abs(eff - r) < 0.15 for r in (5, 12, 18, 28)):
                add("ok", "igst_rate", f"IGST {igst:,.0f} = {eff:.2f}% of (assessable + BCD + SWS)")
            else:
                add("warn", "igst_rate", f"IGST is {eff:.2f}% of (assessable + BCD + SWS) - not a standard rate, check")
        return out
    tax = sum((val(k) or 0) for k in ("cgst", "sgst", "igst", "cess"))
    tv, tot = val("taxable"), val("total")
    if tv is not None and tot is not None:
        exp = tv + tax + (val("round_off") or 0) - (val("tds") or 0 if False else 0)
        diff = round(exp - tot, 2)
        if abs(diff) <= 1:
            add("ok", "total", f"Taxable {tv:,.2f} + tax {tax:,.2f} = total {tot:,.2f}")
        else:
            add("fail", "total", f"Taxable {tv:,.2f} + tax {tax:,.2f} = {tv + tax:,.2f}, but total is {tot:,.2f} (difference {diff:,.2f})")
    else:
        add("fail", "amounts_missing", "Taxable value or invoice total not found")
    sg, bg = val("supplier_gstin"), val("buyer_gstin")
    if sg and bg and gstin_valid(sg) and gstin_valid(bg):
        intra = sg[:2] == bg[:2]
        pos = (val("place_of_supply") or "")
        if intra and (val("igst") or 0) > 0 and "IGST applicable" not in pos:
            add("fail", "tax_type", f"Supplier and buyer both in {STATES.get(sg[:2], sg[:2])} - expected CGST + SGST, found IGST")
        elif not intra and ((val("cgst") or 0) > 0 or (val("sgst") or 0) > 0):
            add("fail", "tax_type", "Different states - expected IGST, found CGST + SGST")
        else:
            add("ok", "tax_type", "Same state: CGST + SGST" if intra else "Different states: IGST")
    if (val("cgst") or 0) and (val("sgst") or 0) and abs(val("cgst") - val("sgst")) > 0.5:
        add("fail", "cgst_sgst", "CGST and SGST are not equal")
    if tv and tax:
        eff = tax / tv * 100
        if any(abs(eff - r) < 0.2 for r in RATES):
            add("ok", "rate", f"GST {eff:.2f}% - a standard rate")
        else:
            add("warn", "rate", f"GST works out to {eff:.2f}% - not a standard rate, check the amounts")
    if val("composition") == "Yes":
        add("warn", "composition", "Composition dealer / bill of supply - no GST on this bill, no ITC")
    if val("invoice_no") is None:
        add("warn", "invoice_no", "Invoice number not found")
    if val("invoice_date") is None:
        add("warn", "invoice_date", "Invoice date not found")
    for k, fl in f.items():
        if fl.conf < 0.75:
            add("warn", f"low_conf_{k}", f"{k.replace('_', ' ')} read with low confidence ({fl.conf:.2f}) - compare with the document")
    return out


def _complete(pages: list[Page], own_gstin, own_name) -> bool:
    """A bill whose number, date, GSTIN and amounts are all read and agree needs no more scanned pages."""
    if classify(full_text(pages)) == "bill_of_entry":
        return False
    f = extract_invoice(pages, own_gstin, own_name)
    need = ["invoice_no", "invoice_date", "supplier_gstin", "taxable", "total", "hsn_sac"] + (["buyer_gstin"] if own_gstin else [])
    if not all(k in f and f[k].value not in (None, "") for k in need):
        return False
    if own_gstin and f["buyer_gstin"].value != own_gstin:
        return False
    # every check must pass and every field be read confidently - otherwise read all pages
    if any(fl.conf < 0.8 for fl in f.values()):
        return False
    return not any(c["level"] in ("fail", "warn") for c in audit("tax_invoice", f, own_gstin))


def process(data: bytes, filename: str, ocr, own_gstin: str | None = None, extra: list | None = None, own_name: str | None = None,
            cancel=None, progress=None, full: bool = False) -> dict:
    """extra: further (bytes, filename) parts of the same document - page 2, 3 photographed separately.
    full: read every scanned page (Read again); otherwise pages not needed for a complete bill are skipped."""
    # skipping middle pages is OFF (every page is read) until it is proven to change nothing;
    # BILLREADER_SKIP_PAGES=1 turns it on for testing
    skip_on = __import__("os").environ.get("BILLREADER_SKIP_PAGES") == "1"
    enough = None if (full or not skip_on) else (lambda pg: _complete(pg, own_gstin, own_name))
    pages = load_document(data, filename, ocr, cancel, progress, enough)
    for d2, n2 in extra or []:
        _check(cancel)
        pages += load_document(d2, n2, ocr, cancel)
    text = full_text(pages)
    doc_type = classify(text)
    fields = extract_boe(pages, own_name) if doc_type == "bill_of_entry" else extract_invoice(pages, own_gstin, own_name)
    checks = audit(doc_type, fields, own_gstin)
    if sum(len(p.words) for p in pages) < 5:
        why = ("the offline OCR engine is not installed - pip install rapidocr onnxruntime"
               if any(p.source == "ocr-unavailable" for p in pages)
               else "the page is blank, too dark or blurred - rescan at 200-300 dpi or take a sharper photo")
        checks = [{"level": "fail", "code": "no_text", "message": f"No readable text found: {why}. Fill the fields by hand or rescan."}]
    return {
        "doc_type": doc_type, "doc_label": DOC_LABEL[doc_type],
        "pages": [{"source": p.source, "angle": p.angle, "words": len(p.words),
                   "confidence": round(statistics.mean([w.c for w in p.words]), 3) if p.words else 0} for p in pages],
        "route": ("digital text" if all(p.source == "pdf-text" for p in pages) else ("OCR" if all(p.source in ("ocr", "ocr-skipped") for p in pages) else "mixed (text + OCR)"))
                 + (f" - {sum(p.source == 'ocr-skipped' for p in pages)} page(s) not needed, not read" if any(p.source == "ocr-skipped" for p in pages) else ""),
        "fields": {k: v.dict() for k, v in fields.items()},
        "checks": checks,
        "status": "Needs review" if any(c["level"] in ("fail", "warn") for c in checks) else "Checked",
        "text": text,
    }
