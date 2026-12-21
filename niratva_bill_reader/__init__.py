"""Read Indian GST bills, e-invoices and Bills of Entry on your own computer."""
from __future__ import annotations

from pathlib import Path

from .extractor import Unreadable, find_gstins, gstin_valid, process
from .ocr import Ocr

__version__ = "0.2.0"
__all__ = ["Ocr", "Unreadable", "find_gstins", "gstin_valid", "process", "read_bill"]

_ocr = Ocr()


def read_bill(path, own_gstin: str | None = None, own_name: str | None = None) -> dict:
    """Read one PDF or image. own_gstin / own_name: your company, so it is never taken for the supplier."""
    path = Path(path)
    return process(path.read_bytes(), path.name, _ocr, own_gstin, own_name=own_name)
