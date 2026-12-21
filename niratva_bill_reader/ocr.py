"""Local OCR (RapidOCR / PaddleOCR models). Nothing is sent anywhere."""
from __future__ import annotations

import statistics
import threading


class Ocr:
    """RapidOCR wrapper. Loaded once, used under a lock (the engine is not thread-safe)."""

    def __init__(self) -> None:
        self.engine = None
        self.problem = ""
        self.lock = threading.Lock()

    @property
    def available(self) -> bool:
        """Loads the engine on first use: a digital PDF never needs it."""
        with self.lock:
            if self.engine is None and not self.problem:
                try:
                    from rapidocr import RapidOCR  # type: ignore
                    self.engine = RapidOCR()
                except Exception as exc:
                    self.problem = f"RapidOCR not available: {exc}. Install with: pip install rapidocr onnxruntime"
        return self.engine is not None

    @staticmethod
    def _lines(result) -> tuple[str, int, float]:
        """Rebuild reading order: boxes on the same visual row become one line, left to right,
        so 'Taxable Value' and its amount stay on one line for the field parser."""
        boxes = list(result.boxes) if result.boxes is not None else []
        txts = list(result.txts or [])
        scores = [float(s) for s in (result.scores or [])]
        if not txts:
            return "", 0, 0.0
        items = []
        for box, text, score in zip(boxes, txts, scores):
            ys = [float(p[1]) for p in box]
            xs = [float(p[0]) for p in box]
            items.append({"y": sum(ys) / len(ys), "h": max(ys) - min(ys), "x": min(xs), "t": text.strip(), "s": score})
        med_h = statistics.median([i["h"] for i in items]) or 10.0
        items.sort(key=lambda i: (i["y"], i["x"]))
        rows: list[list[dict]] = []
        for it in items:
            if rows and abs(it["y"] - statistics.mean(r["y"] for r in rows[-1])) <= med_h * 0.55:
                rows[-1].append(it)
            else:
                rows.append([it])
        lines = ["  ".join(i["t"] for i in sorted(r, key=lambda i: i["x"])) for r in rows]
        good = sum(1 for t in txts if sum(ch.isalnum() for ch in t) >= 3)
        return "\n".join(lines), good, (sum(scores) / len(scores) if scores else 0.0)

    @staticmethod
    def _sideways(result) -> float:
        """Share of multi-character text boxes that stand upright (taller than wide): a page
        photographed sideways reads word by word, but its lines run top-to-bottom."""
        boxes = list(result.boxes) if result.boxes is not None else []
        txts = list(result.txts or [])
        tall = n = 0
        for box, t in zip(boxes, txts):
            if len(t.strip()) < 4:
                continue
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
            n += 1
            tall += (max(ys) - min(ys)) > 1.5 * (max(xs) - min(xs))
        return tall / n if n else 0.0

    def recognize_image(self, img):
        """OCR a PIL image, turning it upright first when it was photographed sideways.
        Returns (raw RapidOCR result, angle applied). Used by the extractor."""
        def run(a):
            im = img.rotate(-a, expand=True) if a else img
            with self.lock:
                res = self.engine(im)
            _, words, conf = self._lines(res)
            return res, a, words * (0.5 + conf) * (1.0 - self._sideways(res)), self._sideways(res), words, conf
        best = run(0)
        if not best[0].txts:  # blank page: turning it will not find text either
            return best[0], 0
        tries = (90, 270) if best[3] > 0.5 else ((90, 270, 180) if best[4] < 15 or best[5] < 0.8 else ())
        for a in tries:
            cand = run(a)
            if cand[2] > best[2]:
                best = cand
        return best[0], best[1]
