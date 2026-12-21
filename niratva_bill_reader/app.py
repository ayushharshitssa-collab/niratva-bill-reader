"""A small window: choose bills, see the figures, save them to Excel."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import Ocr, Unreadable, __version__, gstin_valid, process
from .excel import BILL_COLUMNS, BOE_COLUMNS, write_excel
from .extractor import Cancelled

TYPES = [("Bills", "*.pdf *.jpg *.jpeg *.png *.tif *.tiff *.bmp *.webp"), ("All files", "*.*")]
SETTINGS = Path.home() / ".niratva-bill-reader.json"  # only your own GSTIN and company name
COLUMNS = [("file", "File", 170), ("supplier", "Supplier", 200), ("gstin", "Supplier GSTIN", 140), ("no", "Bill no", 110),
           ("date", "Date", 85), ("taxable", "Taxable value", 105), ("gst", "GST", 95), ("total", "Total", 105), ("status", "Status", 110)]
MARK = {"ok": "OK", "warn": "Check", "fail": "Problem"}


def money(v) -> str:
    """Indian grouping: 12,34,567.00"""
    if v is None:
        return ""
    whole, dec = f"{abs(v):.2f}".split(".")
    head, tail = whole[:-3], whole[-3:]
    while head:
        head, tail = head[:-2], head[-2:] + "," + tail
    return ("-" if v < 0 else "") + tail + "." + dec


def show_date(v) -> str:
    parts = str(v or "").split("-")
    return "-".join(reversed(parts)) if len(parts) == 3 else str(v or "")


def summary(r: dict) -> list[str]:
    """One table row for a result."""
    v = {k: f["value"] for k, f in r.get("fields", {}).items()}
    name, status = Path(r["file"]).name, r.get("status", "Could not read")
    if r.get("doc_type") == "bill_of_entry":
        # its total is duty, not a bill amount, so the Total column stays empty; the details show it
        return [name, v.get("supplier_name") or "", "", f"BE {v.get('be_no') or ''}".strip(), show_date(v.get("be_date")),
                money(v.get("assessable_value")), money(v.get("igst")), "", status]
    taxes = [v[k] for k in ("cgst", "sgst", "igst", "cess") if v.get(k) is not None]
    return [name, v.get("supplier_name") or "", v.get("supplier_gstin") or "", v.get("invoice_no") or "", show_date(v.get("invoice_date")),
            money(v.get("taxable")), money(sum(taxes)) if taxes else "", money(v.get("total")), status]


class App:
    def __init__(self, root: tk.Tk, settings: Path = SETTINGS) -> None:
        self.root, self.settings = root, settings
        self.ocr = Ocr()
        self.results: dict[str, dict] = {}  # row id -> result
        self.paths: dict[str, str] = {}     # row id -> file
        self.jobs: queue.Queue = queue.Queue()
        self.events: queue.Queue = queue.Queue()
        self.waiting: set[str] = set()
        self.dropped: set[str] = set()
        self.closing = False
        self._build()
        threading.Thread(target=self._work, daemon=True).start()
        self._poll()

    # ---- window
    def _build(self) -> None:
        root = self.root
        root.title(f"Niratva Bill Reader {__version__}")
        root.minsize(860, 520)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=3)
        root.rowconfigure(3, weight=2)

        try:
            saved = json.loads(self.settings.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        own = ttk.Frame(root, padding=(12, 12, 12, 4))
        own.grid(row=0, column=0, sticky="ew")
        self.gstin = tk.StringVar(value=saved.get("gstin", ""))
        self.name = tk.StringVar(value=saved.get("name", ""))
        ttk.Label(own, text="Your GSTIN").grid(row=0, column=0, padx=(0, 6))
        ttk.Entry(own, textvariable=self.gstin, width=20).grid(row=0, column=1, padx=(0, 16))
        ttk.Label(own, text="Your company name").grid(row=0, column=2, padx=(0, 6))
        ttk.Entry(own, textvariable=self.name, width=32).grid(row=0, column=3, padx=(0, 16))
        ttk.Label(own, text="Optional. Helps tell your company from the supplier.").grid(row=0, column=4)

        bar = ttk.Frame(root, padding=(12, 4, 12, 8))
        bar.grid(row=1, column=0, sticky="ew")
        self.add_btn = ttk.Button(bar, text="Add bills...", command=self.choose)
        self.save_btn = ttk.Button(bar, text="Save to Excel...", command=self.save)
        self.open_btn = ttk.Button(bar, text="Open bill", command=self.open_bill)
        self.remove_btn = ttk.Button(bar, text="Remove from list", command=self.remove)
        for b in (self.add_btn, self.save_btn, self.open_btn, self.remove_btn):
            b.pack(side="left", padx=(0, 8))
        self.note = tk.StringVar(value="Add PDF, scan or photo bills to start. They stay on this computer.")
        ttk.Label(bar, textvariable=self.note).pack(side="left", padx=8)

        box = ttk.Frame(root, padding=(12, 0))
        box.grid(row=2, column=0, sticky="nsew")
        box.columnconfigure(0, weight=1)
        box.rowconfigure(0, weight=1)
        self.table = ttk.Treeview(box, columns=[c for c, _, _ in COLUMNS], show="headings", selectmode="extended")
        scale = root.winfo_fpixels("1i") / 96
        for c, head, w in COLUMNS:
            side = "e" if c in ("taxable", "gst", "total") else "w"
            self.table.heading(c, text=head, anchor=side)
            self.table.column(c, width=int(w * scale), anchor=side, stretch=c in ("file", "supplier"))
        ttk.Style(root).configure("Treeview", rowheight=int(24 * scale))
        self.table.tag_configure("review", background="#FFF2CC", foreground="#000000")
        self.table.tag_configure("error", background="#F8D7DA", foreground="#000000")
        ys = ttk.Scrollbar(box, orient="vertical", command=self.table.yview)
        xs = ttk.Scrollbar(box, orient="horizontal", command=self.table.xview)
        self.table.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        self.table.grid(row=0, column=0, sticky="nsew")
        ys.grid(row=0, column=1, sticky="ns")
        xs.grid(row=1, column=0, sticky="ew")
        self.table.bind("<<TreeviewSelect>>", lambda _e: self.show_details())
        self.table.bind("<Double-1>", lambda e: self.table.identify_row(e.y) and self.open_bill())
        self.table.bind("<Delete>", lambda _e: self.remove())

        low = ttk.Frame(root, padding=12)
        low.grid(row=3, column=0, sticky="nsew")
        low.columnconfigure(0, weight=1)
        low.rowconfigure(0, weight=1)
        self.details = tk.Text(low, height=10, wrap="word", relief="solid", borderwidth=1, padx=8, pady=6, font="TkDefaultFont",
                               tabs=(int(150 * scale),))
        ds = ttk.Scrollbar(low, orient="vertical", command=self.details.yview)
        self.details.configure(yscrollcommand=ds.set, state="disabled")
        self.details.grid(row=0, column=0, sticky="nsew")
        ds.grid(row=0, column=1, sticky="ns")
        self.details.tag_configure("fail", foreground="#A61B1B")
        self.details.tag_configure("warn", foreground="#8A5A00")
        ttk.Label(low, text="Compare the figures with the bill before you use them.").grid(row=1, column=0, sticky="w", pady=(6, 0))
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.show_details()
        self._buttons()

    def _buttons(self) -> None:
        on = lambda b, yes: b.configure(state="normal" if yes else "disabled")
        picked = self.table.selection()
        on(self.save_btn, self.results and not self.waiting)
        on(self.open_btn, len(picked) == 1)
        on(self.remove_btn, picked)

    # ---- actions
    def own(self) -> tuple[str | None, str | None] | None:
        """Your GSTIN and name, or None when the GSTIN is mistyped."""
        g = "".join(self.gstin.get().split()).upper()
        if g and not gstin_valid(g):
            messagebox.showwarning("Your GSTIN", "Your GSTIN looks wrong: its check digit does not match. Correct it or leave it empty.")
            return None
        self.gstin.set(g)
        return g or None, self.name.get().strip() or None

    def choose(self) -> None:
        if self.own() is not None:
            self.add(filedialog.askopenfilenames(parent=self.root, title="Choose bills", filetypes=TYPES))

    def add(self, files) -> None:
        own = self.own()
        if own is None:
            return
        have = {os.path.normcase(p) for p in self.paths.values()}
        for f in files:
            f = os.path.abspath(f)
            if os.path.normcase(f) in have:
                continue
            have.add(os.path.normcase(f))
            row = self.table.insert("", "end", values=[Path(f).name] + [""] * 7 + ["Waiting"])
            self.paths[row] = f
            self.waiting.add(row)
            self.jobs.put((row, f, *own))
        self._say()
        self._buttons()

    def remove(self) -> None:
        for row in self.table.selection():
            self.dropped.add(row)
            self.waiting.discard(row)
            self.results.pop(row, None)
            self.paths.pop(row, None)
            self.table.delete(row)
        self._say()
        self.show_details()

    def open_bill(self) -> None:
        picked = self.table.selection()
        if len(picked) != 1:
            return
        path = self.paths[picked[0]]
        try:
            if sys.platform == "win32":
                os.startfile(path)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])
        except OSError as exc:
            messagebox.showerror("Open bill", f"The bill could not be opened: {exc}")

    def save(self) -> None:
        path = filedialog.asksaveasfilename(parent=self.root, title="Save to Excel", defaultextension=".xlsx",
                                            initialfile="bills.xlsx", filetypes=[("Excel workbook", "*.xlsx")])
        if path:
            self.save_to(path)

    def save_to(self, path) -> bool:
        try:
            write_excel([self.results[r] for r in self.table.get_children() if r in self.results], path)
        except PermissionError:
            messagebox.showerror("Save to Excel", "The file could not be saved. If it is open in Excel, close it and save again.")
            return False
        except OSError as exc:
            messagebox.showerror("Save to Excel", f"The file could not be saved: {exc}")
            return False
        self.note.set(f"Saved {Path(path).name}")
        return True

    def show_details(self) -> None:
        picked = self.table.selection()
        r = self.results.get(picked[0]) if len(picked) == 1 else None
        d = self.details
        d.configure(state="normal")
        d.delete("1.0", "end")
        if r is None:
            d.insert("end", "Select a bill to see everything that was read and what to check.")
        elif "error" in r:
            d.insert("end", r["error"], "fail")
        else:
            for c in sorted(r["checks"], key=lambda c: ("fail", "warn", "ok").index(c["level"])):
                d.insert("end", f"{MARK[c['level']]}\t{c['message']}\n", c["level"])
            d.insert("end", "\n")
            heads = {k: h for h, k in (BOE_COLUMNS if r["doc_type"] == "bill_of_entry" else BILL_COLUMNS)}
            d.insert("end", f"Document\t{r['doc_label']}\n")
            for k, f in r["fields"].items():
                v = f["value"]
                shown = show_date(v) if k.endswith("_date") else f"{v:g}" if k == "gst_rate" else money(v) if isinstance(v, (int, float)) else v
                d.insert("end", f"{heads.get(k, k.replace('_', ' ').capitalize())}\t{shown}\n")
        d.configure(state="disabled")
        self._buttons()

    def close(self) -> None:
        self.closing = True
        try:
            self.settings.write_text(json.dumps({"gstin": self.gstin.get().strip(), "name": self.name.get().strip()}), encoding="utf-8")
        except OSError:
            pass
        self.root.after_cancel(self.timer)
        self.root.destroy()

    # ---- reading (worker thread; only the queues are shared with the window)
    def _work(self) -> None:
        while True:
            row, f, gstin, name = self.jobs.get()
            stop = lambda: self.closing or row in self.dropped
            if stop():
                continue
            self.events.put((row, "Reading", None))
            try:
                r = process(Path(f).read_bytes(), Path(f).name, self.ocr, gstin, own_name=name, cancel=stop,
                            progress=lambda done, total: self.events.put((row, f"Reading {min(done + 1, total)}/{total}", None)))
                self.events.put((row, None, {"file": f, **r}))
            except Cancelled:
                pass
            except (Unreadable, OSError) as exc:
                self.events.put((row, None, {"file": f, "error": str(exc)}))
            except Exception as exc:  # one odd file must not stop the rest
                self.events.put((row, None, {"file": f, "error": f"This bill could not be read ({type(exc).__name__}: {exc})"}))

    def _poll(self) -> None:
        while not self.events.empty():
            row, text, result = self.events.get()
            if row in self.dropped:
                continue
            if result is None:
                self.table.set(row, "status", text)
                continue
            self.waiting.discard(row)
            self.results[row] = result
            tag = "error" if "error" in result else "" if result["status"] == "Checked" else "review"
            self.table.item(row, values=summary(result), tags=(tag,) if tag else ())
            if not self.table.selection():
                self.table.selection_set(row)
            elif row in self.table.selection():
                self.show_details()
            self._say()
            self._buttons()
        self.timer = self.root.after(100, self._poll)

    def _say(self) -> None:
        if self.waiting:
            self.note.set(f"{len(self.waiting)} left to read. A scan can take a minute or two.")
        elif self.results:
            n = sum(r.get("status") != "Checked" for r in self.results.values())
            self.note.set(f"{len(self.results)} read, {n} to check." if n else f"{len(self.results)} read.")
        else:
            self.note.set("Add PDF, scan or photo bills to start. They stay on this computer.")


def main() -> None:
    for s in ("stdout", "stderr"):  # a windowed app has neither, and the OCR library logs to them
        if getattr(sys, s) is None:
            setattr(sys, s, open(os.devnull, "w", encoding="utf-8"))
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
    root = tk.Tk()
    app = App(root)
    app.add(sys.argv[1:])
    root.mainloop()


if __name__ == "__main__":
    main()
