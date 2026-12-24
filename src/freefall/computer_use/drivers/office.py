"""V3 WP4 — Excel/Word COM adapters on a dedicated STA worker.

Scope of this module (minimal content-level Office actions per the V3 guide):

- Excel: read workbook/sheet/selection/range values AND formulas (distinct),
  write values/formulas with expected_revision fencing, read back, save.
- Word: read paragraphs/headings/selection/tables, replace a paragraph,
  insert a table, save, read back.
- A dedicated COM STA worker thread executes every COM call; COM objects are
  never passed across threads and only plain data leaves the worker.
- The adapters attach to an already-open Office instance by default and never
  close/quit the user's application. An explicit ``isolated=True`` factory can
  create a separate hidden instance for automated tests; only that owned
  instance is quit on close.
- Office not installed/open returns ``OfficeUnsupported`` (capability probe
  reports false) rather than blocking generic features.

Every write still needs a trusted caller/Gateway authorization when wired into
the desktop tool surface; this module itself is not a permission grant and
records nothing until a future Gateway/journal integration calls it.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import os
import queue
import threading
import time
from typing import Any, Callable


class OfficeError(RuntimeError):
    """Base error with a short, safe message."""


class OfficeUnsupported(OfficeError):
    """Office/pywin32 is unavailable or no matching document is open."""


class OfficeStale(OfficeError):
    """The document revision changed since the caller observed it."""


class OfficeReadOnly(OfficeError):
    """The open document is read-only; writes are refused."""


def office_com_available() -> dict[str, bool]:
    """Read-only probe: pywin32 importable and Excel/Word ProgIDs present."""
    result = {"pywin32": False, "excel": False, "word": False}
    try:
        import win32com.client  # noqa: F401
        import pythoncom  # noqa: F401
        result["pywin32"] = True
    except Exception:  # noqa: BLE001
        return result
    if os.name != "nt":
        return result
    try:
        import winreg

        for key, progid in (("excel", "Excel.Application"), ("word", "Word.Application")):
            try:
                with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid + "\\CLSID"):
                    result[key] = True
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        pass
    return result


class ComStaWorker:
    """One dedicated thread with COM STA initialization and a call queue."""

    def __init__(self, name: str = "aivela-office-com"):
        self.name = name
        self._q: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._closed = False
        self.thread_id: int | None = None
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)
        self._thread.start()
        self._ready.wait(timeout=5.0)

    def _run(self) -> None:
        com_ready = False
        try:
            try:
                import pythoncom
                pythoncom.CoInitialize()
                com_ready = True
            except Exception:  # noqa: BLE001 - non-Windows/fake tests still run
                com_ready = False
            self.thread_id = threading.get_ident()
            self._ready.set()
            while True:
                item = self._q.get()
                if item is None:
                    break
                fn, future = item
                if future.cancelled():
                    continue
                try:
                    result = fn()
                except BaseException as exc:  # noqa: BLE001 - propagate to caller
                    if not future.done():
                        try:
                            future.set_exception(exc)
                        except concurrent.futures.InvalidStateError:
                            pass
                else:
                    if not future.done():
                        try:
                            future.set_result(result)
                        except concurrent.futures.InvalidStateError:
                            pass
        finally:
            if com_ready:
                try:
                    import pythoncom
                    pythoncom.CoUninitialize()
                except Exception:  # noqa: BLE001
                    pass

    def call(self, fn: Callable[[], Any], *, timeout: float = 15.0) -> Any:
        if self._closed:
            raise OfficeError("Office COM worker is closed")
        if self.thread_id == threading.get_ident():
            return fn()
        future: concurrent.futures.Future = concurrent.futures.Future()
        self._q.put((fn, future))
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise OfficeError(f"Office COM call timed out after {timeout:.1f}s") from exc

    async def acall(self, fn: Callable[[], Any], *, timeout: float = 15.0) -> Any:
        return await asyncio.to_thread(self.call, fn, timeout=timeout)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._q.put(None)
        self._thread.join(timeout=3.0)


def _grid(value: Any) -> list[list[Any]]:
    """Normalize COM scalar / tuple-of-tuples to a plain list-of-lists."""
    def norm(v: Any) -> Any:
        if isinstance(v, tuple):
            return [norm(x) for x in v]
        if isinstance(v, list):
            return [norm(x) for x in v]
        if isinstance(v, float) and v.is_integer():
            return int(v)
        return v

    if isinstance(value, (tuple, list)):
        rows = norm(value)
        if rows and isinstance(rows[0], list):
            return rows
        return [rows]
    return [[norm(value)]]


def _item(coll: Any, key: Any) -> Any:
    if callable(coll):
        return coll(key)
    return coll.Item(key)


def _clean_word_text(text: Any) -> str:
    s = str(text or "")
    return s.replace("\r", " ").replace("\x07", "").replace("\x0b", " ").strip()


class _OfficeAdapterBase:
    """Shared STA worker/attachment lifecycle. Never closes a user's app."""

    progid = ""

    def __init__(self, *, worker: ComStaWorker | None = None,
                 app_factory: Callable[[], Any] | None = None,
                 owned_app: bool = False, timeout: float = 15.0):
        self._worker = worker
        self._owns_worker = worker is None
        self._app_factory = app_factory
        self._owned_app = bool(owned_app)
        self._timeout = float(timeout)
        self._app: Any = None
        self._attached_at: float | None = None
        self._revision = 0
        self._identity: str = ""

    def _get_worker(self) -> ComStaWorker:
        if self._worker is None:
            self._worker = ComStaWorker(name=f"aivela-office-{self.progid or 'com'}")
        return self._worker

    def _default_factory(self) -> Any:
        if os.name != "nt":
            raise OfficeUnsupported("Office COM adapters are Windows-only")
        try:
            import win32com.client
        except Exception as exc:  # noqa: BLE001
            raise OfficeUnsupported("pywin32 is not installed in this interpreter") from exc
        if self._owned_app:
            app = win32com.client.DispatchEx(self.progid)
            try:
                app.Visible = False
                app.DisplayAlerts = False
            except Exception:  # noqa: BLE001 - property support varies
                pass
            return app
        try:
            return win32com.client.GetActiveObject(self.progid)
        except Exception as exc:  # noqa: BLE001
            raise OfficeUnsupported(f"no running {self.progid} instance; open the document first (Aivela will not start your Office app)") from exc

    def _ensure_app(self) -> Any:
        if self._app is None:
            factory = self._app_factory or self._default_factory
            self._app = factory()
            self._attached_at = time.time()
        return self._app

    def call(self, fn: Callable[[Any], Any], *, timeout: float | None = None) -> Any:
        return self._get_worker().call(lambda: fn(self._ensure_app()), timeout=timeout or self._timeout)

    async def acall(self, fn: Callable[[Any], Any], *, timeout: float | None = None) -> Any:
        return await asyncio.to_thread(self.call, fn, timeout=timeout)

    def close(self) -> None:
        # Never close/quit a user's Excel/Word. Only an explicitly owned
        # isolated test instance is quit.
        if self._app is not None and self._owned_app:
            def quit_app() -> None:
                try:
                    self._app.Quit()
                except Exception:  # noqa: BLE001
                    pass
            try:
                self._get_worker().call(quit_app, timeout=5.0)
            except Exception:  # noqa: BLE001
                pass
        self._app = None
        if self._owns_worker and self._worker is not None:
            self._worker.close()
            self._worker = None

    def capabilities(self) -> dict[str, bool]:
        return office_com_available()


class ExcelComAdapter(_OfficeAdapterBase):
    """Excel content-level read/write with formula/value separation."""

    progid = "Excel.Application"

    def _book(self, app: Any):
        wb = getattr(app, "ActiveWorkbook", None)
        if wb is None:
            raise OfficeUnsupported("no active Excel workbook")
        return wb

    def _sync_identity(self, wb: Any) -> str:
        ident = str(getattr(wb, "FullName", "") or getattr(wb, "Name", "") or "excel:active")
        if ident != self._identity:
            self._identity = ident
            self._revision = 0
        return ident

    def _range_payload(self, ws: Any, rng: Any) -> dict:
        values = _grid(getattr(rng, "Value", None))
        formulas = _grid(getattr(rng, "Formula", None))
        has_formula = [[isinstance(f, str) and f.startswith("=") for f in row] for row in formulas]
        return {
            "sheet": str(getattr(ws, "Name", "") or ""),
            "address": str(getattr(rng, "Address", "") or ""),
            "values": values,
            "formulas": formulas,
            "has_formula": has_formula,
            "coordinate_space": "excel_a1",
        }

    def summary(self) -> dict:
        def work(app: Any) -> dict:
            wb = self._book(app)
            ident = self._sync_identity(wb)
            sheets = []
            try:
                for i in range(1, int(wb.Worksheets.Count) + 1):
                    sheets.append(str(_item(wb.Worksheets, i).Name))
            except Exception:  # noqa: BLE001
                pass
            selection = None
            try:
                selection = self._range_payload(app.ActiveSheet, app.ActiveWindow.RangeSelection)
            except Exception:  # noqa: BLE001
                pass
            return {
                "identity": ident,
                "name": str(getattr(wb, "Name", "") or ""),
                "path": str(getattr(wb, "FullName", "") or ""),
                "read_only": bool(getattr(wb, "ReadOnly", False)),
                "saved": bool(getattr(wb, "Saved", True)),
                "sheets": sheets,
                "selection": selection,
                "revision": self._revision,
                "app": self.progid,
            }
        return self.call(work)

    def read_selection(self) -> dict:
        def work(app: Any) -> dict:
            wb = self._book(app)
            ident = self._sync_identity(wb)
            ws = getattr(app, "ActiveSheet", None)
            rng = app.ActiveWindow.RangeSelection
            out = self._range_payload(ws, rng)
            out.update({"identity": ident, "revision": self._revision, "read_only": bool(getattr(wb, "ReadOnly", False))})
            return out
        return self.call(work)

    def read_range(self, sheet: str, address: str) -> dict:
        def work(app: Any) -> dict:
            wb = self._book(app)
            ident = self._sync_identity(wb)
            ws = _item(wb.Worksheets, str(sheet))
            out = self._range_payload(ws, ws.Range(str(address)))
            out.update({"identity": ident, "revision": self._revision, "read_only": bool(getattr(wb, "ReadOnly", False))})
            return out
        return self.call(work)

    def write_range(self, sheet: str, address: str, values: Any, *,
                    formulas: bool = False, expected_revision: int | None = None) -> dict:
        grid = _grid(values)

        def work(app: Any) -> dict:
            wb = self._book(app)
            ident = self._sync_identity(wb)
            if bool(getattr(wb, "ReadOnly", False)):
                raise OfficeReadOnly("the active Excel workbook is read-only")
            if expected_revision is not None and int(expected_revision) != self._revision:
                raise OfficeStale(f"Excel document revision is {self._revision}, not {expected_revision}")
            ws = _item(wb.Worksheets, str(sheet))
            rng = ws.Range(str(address))
            if formulas:
                rng.Formula = grid[0][0] if len(grid) == 1 and len(grid[0]) == 1 else grid
            else:
                rng.Value = grid[0][0] if len(grid) == 1 and len(grid[0]) == 1 else grid
            self._revision += 1
            try:
                wb.Saved = False
            except Exception:  # noqa: BLE001
                pass
            out = self._range_payload(ws, ws.Range(str(address)))
            out.update({"identity": ident, "revision": self._revision, "read_only": False, "written": True})
            return out
        return self.call(work)

    def save(self, *, expected_revision: int | None = None) -> dict:
        def work(app: Any) -> dict:
            wb = self._book(app)
            ident = self._sync_identity(wb)
            if bool(getattr(wb, "ReadOnly", False)):
                raise OfficeReadOnly("the active Excel workbook is read-only")
            if expected_revision is not None and int(expected_revision) != self._revision:
                raise OfficeStale(f"Excel document revision is {self._revision}, not {expected_revision}")
            wb.Save()
            return {"identity": ident, "revision": self._revision, "saved": bool(getattr(wb, "Saved", True))}
        return self.call(work)

    def save_as(self, path: str, *, expected_revision: int | None = None) -> dict:
        target = str(path)
        if not target.lower().endswith((".xlsx", ".xlsm", ".xls")):
            raise OfficeError("Excel save_as needs an .xlsx/.xlsm/.xls path")
        def work(app: Any) -> dict:
            wb = self._book(app)
            ident = self._sync_identity(wb)
            if bool(getattr(wb, "ReadOnly", False)):
                raise OfficeReadOnly("the active Excel workbook is read-only")
            if expected_revision is not None and int(expected_revision) != self._revision:
                raise OfficeStale(f"Excel document revision is {self._revision}, not {expected_revision}")
            wb.SaveAs(target)
            # SaveAs changes FullName but not the document identity: keep the
            # revision monotonic so a pre-save expected_revision cannot match a
            # reset (nor bypass the stale fence).
            self._identity = str(getattr(wb, "FullName", "") or target)
            return {"identity": self._identity, "path": target, "revision": self._revision,
                    "saved": bool(getattr(wb, "Saved", True))}
        return self.call(work)

    async def aread_selection(self) -> dict:
        return await asyncio.to_thread(self.read_selection)

    # async wrappers (run on the STA worker via to_thread + worker.call)
    async def asummary(self) -> dict:
        return await asyncio.to_thread(self.summary)

    async def aread_range(self, sheet: str, address: str) -> dict:
        return await asyncio.to_thread(self.read_range, sheet, address)

    async def awrite_range(self, sheet: str, address: str, values: Any, **kwargs: Any) -> dict:
        return await asyncio.to_thread(lambda: self.write_range(sheet, address, values, **kwargs))

    async def asave(self, **kwargs: Any) -> dict:
        return await asyncio.to_thread(lambda: self.save(**kwargs))


class WordComAdapter(_OfficeAdapterBase):
    """Word content-level read/replace/insert-table/save with read-back."""

    progid = "Word.Application"

    def _doc(self, app: Any):
        doc = getattr(app, "ActiveDocument", None)
        if doc is None:
            raise OfficeUnsupported("no active Word document")
        return doc

    def _sync_identity(self, doc: Any) -> str:
        ident = str(getattr(doc, "FullName", "") or getattr(doc, "Name", "") or "word:active")
        if ident != self._identity:
            self._identity = ident
            self._revision = 0
        return ident

    @staticmethod
    def _para(paragraphs: Any, index: int) -> Any:
        return _item(paragraphs, int(index))

    def _paragraph_data(self, p: Any, index: int) -> dict:
        rng = getattr(p, "Range", p)
        style = ""
        try:
            obj = getattr(p, "Style", None)
            style = str(getattr(obj, "NameLocal", "") or obj or "")
        except Exception:  # noqa: BLE001
            style = ""
        return {
            "index": int(index),
            "style": style,
            "text": _clean_word_text(getattr(rng, "Text", "")),
            "is_heading": style.casefold().startswith(("heading", "标题")),
            "coordinate_space": "word_paragraph_1_based",
        }

    def read_document(self, *, limit_paragraphs: int = 200, include_tables: bool = True) -> dict:
        limit = max(1, min(int(limit_paragraphs), 2000))

        def work(app: Any) -> dict:
            doc = self._doc(app)
            ident = self._sync_identity(doc)
            paragraphs = []
            headings = []
            total = int(getattr(doc.Paragraphs, "Count", 0) or 0)
            for i in range(1, min(total, limit) + 1):
                item = self._paragraph_data(self._para(doc.Paragraphs, i), i)
                paragraphs.append(item)
                if item["is_heading"]:
                    headings.append({"index": i, "style": item["style"], "text": item["text"]})
            tables = []
            if include_tables:
                try:
                    count = int(getattr(doc.Tables, "Count", 0) or 0)
                    for ti in range(1, min(count, 20) + 1):
                        table = _item(doc.Tables, ti)
                        rows = int(getattr(table, "Rows", 0).Count if hasattr(getattr(table, "Rows", 0), "Count") else getattr(table, "Rows", 0) or 0)
                        cols = int(getattr(table, "Columns", 0).Count if hasattr(getattr(table, "Columns", 0), "Count") else getattr(table, "Columns", 0) or 0)
                        text = ""
                        try:
                            text = _clean_word_text(getattr(table.Range, "Text", ""))
                        except Exception:  # noqa: BLE001
                            pass
                        tables.append({"index": ti, "rows": rows, "cols": cols, "text": text[:1000]})
                except Exception:  # noqa: BLE001
                    pass
            return {
                "identity": ident,
                "name": str(getattr(doc, "Name", "") or ""),
                "path": str(getattr(doc, "FullName", "") or ""),
                "read_only": bool(getattr(doc, "ReadOnly", False)),
                "saved": bool(getattr(doc, "Saved", True)),
                "paragraph_count": total,
                "paragraphs": paragraphs,
                "headings": headings,
                "tables": tables,
                "revision": self._revision,
                "app": self.progid,
            }
        return self.call(work)

    def read_selection(self) -> dict:
        def work(app: Any) -> dict:
            doc = self._doc(app)
            ident = self._sync_identity(doc)
            sel = getattr(app, "Selection", None)
            rng = getattr(sel, "Range", sel)
            text = _clean_word_text(getattr(rng, "Text", "")) if rng is not None else ""
            return {"identity": ident, "text": text, "revision": self._revision,
                    "read_only": bool(getattr(doc, "ReadOnly", False))}
        return self.call(work)

    def replace_paragraph(self, index: int, text: str, *, expected_revision: int | None = None) -> dict:
        new_text = " ".join(str(text or "").split())
        if not new_text:
            raise OfficeError("replacement text is empty")

        def work(app: Any) -> dict:
            doc = self._doc(app)
            ident = self._sync_identity(doc)
            if bool(getattr(doc, "ReadOnly", False)):
                raise OfficeReadOnly("the active Word document is read-only")
            if expected_revision is not None and int(expected_revision) != self._revision:
                raise OfficeStale(f"Word document revision is {self._revision}, not {expected_revision}")
            paragraphs = doc.Paragraphs
            total = int(getattr(paragraphs, "Count", 0) or 0)
            idx = int(index)
            if idx < 1 or idx > total:
                raise OfficeError(f"paragraph {idx} is outside 1..{total}")
            p = self._para(paragraphs, idx)
            p.Range.Text = new_text + "\r"
            self._revision += 1
            try:
                doc.Saved = False
            except Exception:  # noqa: BLE001
                pass
            readback = self._paragraph_data(self._para(doc.Paragraphs, idx), idx)
            return {
                "identity": ident, "index": idx, "text": readback["text"],
                "revision": self._revision, "saved": bool(getattr(doc, "Saved", False)),
                "verified": readback["text"] == new_text,
            }
        return self.call(work)

    def insert_table(self, rows: int, cols: int, *, after_paragraph: int | None = None,
                     expected_revision: int | None = None) -> dict:
        r, c = int(rows), int(cols)
        if r < 1 or c < 1 or r > 50 or c > 30:
            raise OfficeError("table dimensions are out of bounds (1..50 rows, 1..30 cols)")

        def work(app: Any) -> dict:
            doc = self._doc(app)
            ident = self._sync_identity(doc)
            if bool(getattr(doc, "ReadOnly", False)):
                raise OfficeReadOnly("the active Word document is read-only")
            if expected_revision is not None and int(expected_revision) != self._revision:
                raise OfficeStale(f"Word document revision is {self._revision}, not {expected_revision}")
            if after_paragraph is not None:
                p = self._para(doc.Paragraphs, int(after_paragraph))
                rng = p.Range
                rng.Collapse(0)  # wdCollapseEnd
            else:
                rng = doc.Range(doc.Content.End - 1)
            table = doc.Tables.Add(rng, r, c)
            self._revision += 1
            try:
                doc.Saved = False
            except Exception:  # noqa: BLE001
                pass
            count = int(getattr(doc.Tables, "Count", 0) or 0)
            return {"identity": ident, "table_index": count, "rows": r, "cols": c,
                    "revision": self._revision, "saved": bool(getattr(doc, "Saved", False))}
        return self.call(work)

    def save(self, *, expected_revision: int | None = None) -> dict:
        def work(app: Any) -> dict:
            doc = self._doc(app)
            ident = self._sync_identity(doc)
            if bool(getattr(doc, "ReadOnly", False)):
                raise OfficeReadOnly("the active Word document is read-only")
            if expected_revision is not None and int(expected_revision) != self._revision:
                raise OfficeStale(f"Word document revision is {self._revision}, not {expected_revision}")
            doc.Save()
            return {"identity": ident, "revision": self._revision, "saved": bool(getattr(doc, "Saved", True))}
        return self.call(work)

    def save_as(self, path: str, *, expected_revision: int | None = None) -> dict:
        target = str(path)
        if not target.lower().endswith((".docx", ".docm", ".doc")):
            raise OfficeError("Word save_as needs a .docx/.docm/.doc path")
        def work(app: Any) -> dict:
            doc = self._doc(app)
            ident = self._sync_identity(doc)
            if bool(getattr(doc, "ReadOnly", False)):
                raise OfficeReadOnly("the active Word document is read-only")
            if expected_revision is not None and int(expected_revision) != self._revision:
                raise OfficeStale(f"Word document revision is {self._revision}, not {expected_revision}")
            if hasattr(doc, "SaveAs2"):
                doc.SaveAs2(target)
            else:
                doc.SaveAs(target)
            # Same document at a new path: keep revision monotonic so a stale
            # pre-save expected_revision can never match a reset.
            self._identity = str(getattr(doc, "FullName", "") or target)
            return {"identity": self._identity, "path": target, "revision": self._revision,
                    "saved": bool(getattr(doc, "Saved", True))}
        return self.call(work)

    async def aread_document(self, **kwargs: Any) -> dict:
        return await asyncio.to_thread(lambda: self.read_document(**kwargs))

    async def aread_selection(self) -> dict:
        return await asyncio.to_thread(self.read_selection)

    async def areplace_paragraph(self, index: int, text: str, **kwargs: Any) -> dict:
        return await asyncio.to_thread(lambda: self.replace_paragraph(index, text, **kwargs))

    async def ainsert_table(self, rows: int, cols: int, **kwargs: Any) -> dict:
        return await asyncio.to_thread(lambda: self.insert_table(rows, cols, **kwargs))

    async def asave(self, **kwargs: Any) -> dict:
        return await asyncio.to_thread(lambda: self.save(**kwargs))


__all__ = [
    "ComStaWorker",
    "ExcelComAdapter",
    "OfficeError",
    "OfficeReadOnly",
    "OfficeStale",
    "OfficeUnsupported",
    "WordComAdapter",
    "office_com_available",
]
