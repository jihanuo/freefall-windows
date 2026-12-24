"""V3 WP4 Excel/Word COM adapter tests with deterministic fake COM objects on
the dedicated STA worker thread (no real Office app is launched or touched)."""

from __future__ import annotations

import asyncio
import re
import threading

import pytest

from freefall.computer_use.drivers.office import (
    ComStaWorker,
    ExcelComAdapter,
    OfficeError,
    OfficeReadOnly,
    OfficeStale,
    OfficeUnsupported,
    WordComAdapter,
    office_com_available,
)


def _col_num(col: str) -> int:
    n = 0
    for ch in col:
        n = n * 26 + (ord(ch) - 64)
    return n


def _col_name(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _coords(a: str) -> tuple[int, int]:
    m = re.match(r"([A-Z]+)(\d+)", a.upper())
    return _col_num(m.group(1)), int(m.group(2))


class FakeRange:
    def __init__(self, sheet, address):
        self.sheet = sheet
        self.address = address
        self.Address = address

    def _cells(self):
        if ":" in self.address:
            a, b = self.address.split(":")
            c1, r1 = _coords(a)
            c2, r2 = _coords(b)
            return [(f"{_col_name(c)}{r}") for r in range(r1, r2 + 1) for c in range(c1, c2 + 1)], (r2 - r1 + 1, c2 - c1 + 1)
        return [self.address.upper()], (1, 1)

    @property
    def Value(self):
        addrs, (rows, cols) = self._cells()
        vals = [self.sheet.value_of(a) for a in addrs]
        if rows == 1 and cols == 1:
            return vals[0]
        return tuple(tuple(vals[r * cols:(r + 1) * cols]) for r in range(rows))

    @Value.setter
    def Value(self, v):
        self._set(v, formula=False)

    @property
    def Formula(self):
        addrs, (rows, cols) = self._cells()
        vals = [self.sheet.formula_of(a) for a in addrs]
        if rows == 1 and cols == 1:
            return vals[0]
        return tuple(tuple(vals[r * cols:(r + 1) * cols]) for r in range(rows))

    @Formula.setter
    def Formula(self, v):
        self._set(v, formula=True)

    def _set(self, v, *, formula):
        addrs, (rows, cols) = self._cells()
        if rows == 1 and cols == 1 and not isinstance(v, (list, tuple)):
            grid = [[v]]
        elif isinstance(v, (list, tuple)):
            grid = [list(row) if isinstance(row, (list, tuple)) else [row] for row in v]
        else:
            grid = [[v]]
        flat = [x for row in grid for x in row]
        for addr, val in zip(addrs, flat):
            self.sheet.set_cell(addr, val, formula=formula)


class FakeSheet:
    def __init__(self, name, cells=None):
        self.Name = name
        self.cells = {}
        for addr, (value, formula) in (cells or {}).items():
            self.cells[addr.upper()] = {"value": value, "formula": formula}

    def Range(self, address):
        return FakeRange(self, address)

    def set_cell(self, addr, val, *, formula):
        rec = self.cells.setdefault(addr.upper(), {"value": None, "formula": None})
        if formula:
            rec["formula"] = val
            rec["value"] = self.compute(val)
        else:
            rec["value"] = val
            rec["formula"] = None

    def compute(self, formula):
        if isinstance(formula, str) and formula.upper().startswith("=SUM("):
            rng = formula[5:-1]
            try:
                r = FakeRange(self, rng)
                rows = r.Value if isinstance(r.Value, tuple) else ((r.Value,),)
                if rows and isinstance(rows[0], tuple):
                    flat = [x for row in rows for x in row]
                else:
                    flat = list(rows)
                return sum(float(x or 0) for x in flat)
            except Exception:
                return 0
        return formula

    def value_of(self, addr):
        rec = self.cells.get(addr.upper(), {})
        return rec.get("value")

    def formula_of(self, addr):
        rec = self.cells.get(addr.upper(), {})
        return rec.get("formula") if rec.get("formula") is not None else rec.get("value")


class FakeSheets:
    def __init__(self, sheets):
        self._sheets = sheets

    @property
    def Count(self):
        return len(self._sheets)

    def __call__(self, key):
        if isinstance(key, int):
            return self._sheets[key - 1]
        for s in self._sheets:
            if s.Name == key:
                return s
        raise KeyError(key)


class FakeWorkbook:
    def __init__(self, sheets, *, read_only=False):
        self.Worksheets = FakeSheets(sheets)
        self.ActiveSheet = sheets[0]
        self.Name = "book1.xlsx"
        self.FullName = r"C:\tmp\book1.xlsx"
        self.ReadOnly = read_only
        self.Saved = True
        self.save_calls = 0

    def Save(self):
        self.save_calls += 1
        self.Saved = True


class FakeExcelApp:
    def __init__(self, wb):
        self.ActiveWorkbook = wb
        self.ActiveSheet = wb.ActiveSheet
        self.ActiveWindow = type("W", (), {"RangeSelection": wb.ActiveSheet.Range("B5")})()
        self.quit_calls = 0

    def Quit(self):
        self.quit_calls += 1


def _excel():
    sheet = FakeSheet("Sheet1", {
        "B2": (12000, 12000),
        "B3": (15000, 15000),
        "B4": (18000, 18000),
        "B5": (27000, "=SUM(B2:B3)"),
    })
    wb = FakeWorkbook([sheet])
    return FakeExcelApp(wb), wb, sheet


class FakeWordRange:
    def __init__(self, doc, text="", owner=None):
        self.doc = doc
        self._text = text
        self.owner = owner

    @property
    def Text(self):
        return self._text

    @Text.setter
    def Text(self, v):
        self._text = v
        if self.owner is not None:
            self.owner._text = v

    def Collapse(self, direction):
        return None


class FakeWordParagraph:
    def __init__(self, doc, text, style="Normal"):
        self.doc = doc
        self._text = text
        self.Style = type("S", (), {"NameLocal": style})()
        self.Range = FakeWordRange(doc, text, owner=self)


class FakeWordParagraphs:
    def __init__(self, doc):
        self.doc = doc
        self._items = []

    @property
    def Count(self):
        return len(self._items)

    def __call__(self, i):
        return self._items[int(i) - 1]

    def Item(self, i):
        return self._items[int(i) - 1]


class FakeWordTable:
    def __init__(self, rows, cols):
        self.Rows = type("R", (), {"Count": rows})()
        self.Columns = type("C", (), {"Count": cols})()
        self.Range = FakeWordRange(None, "\r".join(["|"] * rows))


class FakeWordTables:
    def __init__(self):
        self._items = []

    @property
    def Count(self):
        return len(self._items)

    def __call__(self, i):
        return self._items[int(i) - 1]

    def Item(self, i):
        return self._items[int(i) - 1]

    def Add(self, rng, rows, cols):
        t = FakeWordTable(rows, cols)
        self._items.append(t)
        return t


class FakeWordDocument:
    def __init__(self, *, read_only=False):
        self.Name = "report.docx"
        self.FullName = r"C:\tmp\report.docx"
        self.ReadOnly = read_only
        self.Saved = True
        self.Paragraphs = FakeWordParagraphs(self)
        self.Paragraphs._items = [
            FakeWordParagraph(self, "Weekly report\r"),
            FakeWordParagraph(self, "Progress\r", "Heading 1"),
            FakeWordParagraph(self, "Old summary\r"),
        ]
        self.Tables = FakeWordTables()
        self.Content = type("C", (), {"End": 100})()
        self.save_calls = 0

    def Range(self, pos):
        return FakeWordRange(self, "")

    def Save(self):
        self.save_calls += 1
        self.Saved = True


class FakeWordApp:
    def __init__(self, doc):
        self.ActiveDocument = doc
        self.Selection = type("Sel", (), {"Range": doc.Paragraphs(2).Range})()
        self.quit_calls = 0

    def Quit(self):
        self.quit_calls += 1


def test_com_sta_worker_runs_calls_on_one_thread_propagates_errors_and_closes():
    worker = ComStaWorker("test-sta")
    try:
        caller = threading.get_ident()
        tids = [worker.call(lambda: threading.get_ident()) for _ in range(3)]
        assert len(set(tids)) == 1 and tids[0] != caller
        with pytest.raises(ValueError, match="boom"):
            worker.call(lambda: (_ for _ in ()).throw(ValueError("boom")))
        # A slow call reports a timeout.
        with pytest.raises(OfficeError):
            worker.call(lambda: __import__("time").sleep(0.3), timeout=0.05)
    finally:
        worker.close()
    with pytest.raises(OfficeError):
        worker.call(lambda: 1)


def test_excel_reads_selection_values_and_formulas_without_writing():
    app, wb, sheet = _excel()
    adapter = ExcelComAdapter(app_factory=lambda: app)
    try:
        summary = adapter.summary()
        assert summary["identity"].endswith("book1.xlsx") and summary["read_only"] is False
        assert summary["sheets"] == ["Sheet1"] and summary["revision"] == 0
        sel = adapter.read_selection()
        assert sel["address"] == "B5"
        assert sel["formulas"] == [["=SUM(B2:B3)"]]
        assert sel["values"] == [[27000]]
        assert sel["has_formula"] == [[True]]
        rng = adapter.read_range("Sheet1", "B2:B4")
        assert rng["values"] == [[12000], [15000], [18000]]
        assert rng["has_formula"] == [[False], [False], [False]]
        assert wb.save_calls == 0 and adapter._revision == 0
    finally:
        adapter.close()


def test_excel_write_formula_revision_fence_readback_save_and_readonly():
    app, wb, sheet = _excel()
    adapter = ExcelComAdapter(app_factory=lambda: app)
    try:
        out = adapter.write_range("Sheet1", "C2:C3", [[1], [2]], expected_revision=0)
        assert out["values"] == [[1], [2]] and out["revision"] == 1 and out["written"] is True
        assert wb.Saved is False
        # Writing a formula updates the value via sheet calculation; readback keeps both.
        f = adapter.write_range("Sheet1", "B5", "=SUM(B2:B4)", formulas=True, expected_revision=1)
        assert f["formulas"] == [["=SUM(B2:B4)"]] and f["values"] == [[45000]]
        assert f["revision"] == 2 and f["has_formula"] == [[True]]
        with pytest.raises(OfficeStale):
            adapter.write_range("Sheet1", "C2", 9, expected_revision=1)
        saved = adapter.save(expected_revision=2)
        assert saved["saved"] is True and wb.save_calls == 1
        with pytest.raises(OfficeStale):
            adapter.save(expected_revision=1)
        ro = FakeWorkbook(wb.Worksheets._sheets, read_only=True)
        ro_adapter = ExcelComAdapter(app_factory=lambda: FakeExcelApp(ro))
        try:
            with pytest.raises(OfficeReadOnly):
                ro_adapter.write_range("Sheet1", "C2", 5)
        finally:
            ro_adapter.close()
    finally:
        adapter.close()


def test_word_reads_paragraphs_headings_tables_and_selection():
    doc = FakeWordDocument()
    app = FakeWordApp(doc)
    adapter = WordComAdapter(app_factory=lambda: app)
    try:
        data = adapter.read_document()
        assert data["identity"].endswith("report.docx")
        assert data["paragraph_count"] == 3
        assert [p["text"] for p in data["paragraphs"]] == ["Weekly report", "Progress", "Old summary"]
        assert [p["index"] for p in data["paragraphs"] if p["is_heading"]] == [2]
        assert data["headings"] == [{"index": 2, "style": "Heading 1", "text": "Progress"}]
        assert data["tables"] == [] and data["read_only"] is False
        assert adapter.read_selection()["text"] == "Progress"
    finally:
        adapter.close()


def test_word_replace_insert_table_save_readback_and_fences():
    doc = FakeWordDocument()
    app = FakeWordApp(doc)
    adapter = WordComAdapter(app_factory=lambda: app)
    try:
        out = adapter.replace_paragraph(3, "New verified summary", expected_revision=0)
        assert out["verified"] is True and out["text"] == "New verified summary"
        assert out["revision"] == 1 and out["saved"] is False and doc.Saved is False
        assert doc.Paragraphs(3).Range.Text.startswith("New verified summary")
        with pytest.raises(OfficeStale):
            adapter.replace_paragraph(3, "stale", expected_revision=0)
        tbl = adapter.insert_table(2, 2, after_paragraph=3, expected_revision=1)
        assert tbl["table_index"] == 1 and tbl["revision"] == 2
        data = adapter.read_document()
        assert len(data["tables"]) == 1 and data["tables"][0]["rows"] == 2 and data["tables"][0]["cols"] == 2
        assert data["paragraphs"][2]["text"] == "New verified summary"
        saved = adapter.save(expected_revision=2)
        assert saved["saved"] is True and doc.save_calls == 1
        with pytest.raises(OfficeStale):
            adapter.save(expected_revision=1)
        ro_doc = FakeWordDocument(read_only=True)
        ro = WordComAdapter(app_factory=lambda: FakeWordApp(ro_doc))
        try:
            with pytest.raises(OfficeReadOnly):
                ro.replace_paragraph(3, "nope")
            with pytest.raises(OfficeReadOnly):
                ro.save()
        finally:
            ro.close()
    finally:
        adapter.close()


def test_async_wrappers_and_never_close_user_office_apps():
    app, wb, sheet = _excel()
    adapter = ExcelComAdapter(app_factory=lambda: app)

    async def go():
        s = await adapter.asummary()
        assert s["name"] == "book1.xlsx"
        r = await adapter.aread_selection()
        assert r["values"] == [[27000]]
        w = await adapter.awrite_range("Sheet1", "C2", [[7]], expected_revision=0)
        assert w["values"] == [[7]]
        sv = await adapter.asave(expected_revision=1)
        assert sv["saved"] is True
        return True

    try:
        assert asyncio.run(go()) is True
    finally:
        adapter.close()
    assert app.quit_calls == 0  # user's Excel is never quit/closed

    # An explicitly owned isolated test app is quit on close.
    wdoc = FakeWordDocument()
    wapp = FakeWordApp(wdoc)
    wadapter = WordComAdapter(app_factory=lambda: wapp, owned_app=True)
    wadapter.read_document()
    wadapter.close()
    assert wapp.quit_calls == 1


def test_missing_document_or_office_raises_unsupported_and_probe_is_truthful():
    app, wb, sheet = _excel()
    app.ActiveWorkbook = None
    adapter = ExcelComAdapter(app_factory=lambda: app)
    try:
        with pytest.raises(OfficeUnsupported):
            adapter.summary()
    finally:
        adapter.close()
    caps = office_com_available()
    assert set(caps) == {"pywin32", "excel", "word"}
    assert all(isinstance(v, bool) for v in caps.values())
