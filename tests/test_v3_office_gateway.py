"""V3 Phase 1 WB-1 shared tests (Freefall + Aivela): closed Excel/Word tool
contract, Gateway authorization/write gate/journal/confirmation/dispatch-fence/
read-back verification and ContextProjection selection projection.

Aivela-only MCP policy and TaskControl entry tests live in
tests/test_v3_office_wiring.py.
"""

from __future__ import annotations

import pytest

from freefall.computer_use.context import ContextProjection
from freefall.computer_use.contracts import InvalidArguments, Refused
from freefall.computer_use.drivers.office import (
    OfficeError,
    OfficeReadOnly,
    OfficeStale,
    OfficeUnsupported,
)
from freefall.computer_use.gateway import ComputerUseGateway, TaskContext
from freefall.computer_use.office_tools import OfficeToolError, validate_office_request
from test_computer_use_v2 import FakeDriver, run


class FakeExcelAdapter:
    def __init__(self):
        self.revision = 0
        self.read_only = False
        self.saved = False
        self.calls = []
        self.selection = {
            "sheet": "Sheet1", "address": "$B$2",
            "values": [[42]], "formulas": [["=6*7"]], "has_formula": [[True]],
        }

    def _summary(self, **extra):
        out = {
            "identity": "C:\\tmp\\Book1.xlsx", "name": "Book1.xlsx", "path": "C:\\tmp\\Book1.xlsx",
            "read_only": self.read_only, "saved": self.saved, "sheets": ["Sheet1"],
            "selection": dict(self.selection), "revision": self.revision, "app": "Excel.Application",
        }
        out.update(extra)
        return out

    async def asummary(self):
        self.calls.append(("summary", {}))
        return self._summary()

    async def aread_selection(self):
        self.calls.append(("read_selection", {}))
        return self._summary(**self.selection)

    async def aread_range(self, sheet, address):
        self.calls.append(("read_range", {"sheet": sheet, "address": address}))
        if sheet != "Sheet1":
            raise OfficeError("sheet not found")
        return {**self._summary(), "sheet": sheet, "address": address,
                "values": [[42]], "formulas": [["=6*7"]], "has_formula": [[True]]}

    async def awrite_range(self, sheet, address, values, formulas=False, expected_revision=None):
        self.calls.append(("write_range", {"sheet": sheet, "address": address, "values": values,
                                           "formulas": formulas, "expected_revision": expected_revision}))
        if self.read_only:
            raise OfficeReadOnly("the active Excel workbook is read-only")
        if expected_revision is not None and int(expected_revision) != self.revision:
            raise OfficeStale(f"Excel document revision is {self.revision}, not {expected_revision}")
        self.revision += 1
        return {"identity": "C:\\tmp\\Book1.xlsx", "sheet": sheet, "address": address,
                "values": values, "formulas": values, "written": True,
                "revision": self.revision, "read_only": False}

    async def asave(self, expected_revision=None):
        self.calls.append(("save", {"expected_revision": expected_revision}))
        if self.read_only:
            raise OfficeReadOnly("the active Excel workbook is read-only")
        if expected_revision is not None and int(expected_revision) != self.revision:
            raise OfficeStale(f"Excel document revision is {self.revision}, not {expected_revision}")
        self.saved = True
        return {"identity": "C:\\tmp\\Book1.xlsx", "revision": self.revision, "saved": True}

    async def asave_as(self, path, expected_revision=None):
        self.calls.append(("save_as", {"path": path, "expected_revision": expected_revision}))
        if expected_revision is not None and int(expected_revision) != self.revision:
            raise OfficeStale(f"Excel document revision is {self.revision}, not {expected_revision}")
        self.saved = True
        return {"identity": path, "path": path, "revision": self.revision, "saved": True}


class FakeWordAdapter:
    def __init__(self):
        self.revision = 0
        self.read_only = False
        self.saved = False
        self.calls = []

    async def aread_document(self, limit_paragraphs=200, include_tables=True):
        self.calls.append(("read_document", {"limit_paragraphs": limit_paragraphs,
                                              "include_tables": include_tables}))
        return {"identity": "C:\\tmp\\Doc1.docx", "name": "Doc1.docx", "path": "C:\\tmp\\Doc1.docx",
                "read_only": self.read_only, "saved": self.saved, "paragraph_count": 2,
                "paragraphs": [{"index": 1, "style": "Heading 1", "text": "Title", "is_heading": True},
                               {"index": 2, "style": "Normal", "text": "Hello", "is_heading": False}],
                "headings": [{"index": 1, "style": "Heading 1", "text": "Title"}],
                "tables": [], "revision": self.revision, "app": "Word.Application"}

    async def aread_selection(self):
        self.calls.append(("read_selection", {}))
        return {"identity": "C:\\tmp\\Doc1.docx", "text": "selected text", "revision": self.revision,
                "read_only": self.read_only}

    async def areplace_paragraph(self, index, text, expected_revision=None):
        self.calls.append(("replace_paragraph", {"index": index, "text": text,
                                                  "expected_revision": expected_revision}))
        if self.read_only:
            raise OfficeReadOnly("the active Word document is read-only")
        if expected_revision is not None and int(expected_revision) != self.revision:
            raise OfficeStale(f"Word document revision is {self.revision}, not {expected_revision}")
        self.revision += 1
        return {"identity": "C:\\tmp\\Doc1.docx", "index": index, "text": text,
                "revision": self.revision, "saved": False, "verified": True}

    async def ainsert_table(self, rows, cols, after_paragraph=None, expected_revision=None):
        self.calls.append(("insert_table", {"rows": rows, "cols": cols,
                                             "after_paragraph": after_paragraph,
                                             "expected_revision": expected_revision}))
        if expected_revision is not None and int(expected_revision) != self.revision:
            raise OfficeStale(f"Word document revision is {self.revision}, not {expected_revision}")
        self.revision += 1
        return {"identity": "C:\\tmp\\Doc1.docx", "table_index": 1, "rows": rows, "cols": cols,
                "revision": self.revision, "saved": False}

    async def asave(self, expected_revision=None):
        self.calls.append(("save", {"expected_revision": expected_revision}))
        self.saved = True
        return {"identity": "C:\\tmp\\Doc1.docx", "revision": self.revision, "saved": True}

    async def asave_as(self, path, expected_revision=None):
        self.calls.append(("save_as", {"path": path, "expected_revision": expected_revision}))
        self.saved = True
        return {"identity": path, "path": path, "revision": self.revision, "saved": True}


def make_gateway(*, excel=None, word=None, authorize=True, authorize_write=True, **kwargs):
    excel = excel or FakeExcelAdapter()
    word = word or FakeWordAdapter()
    gw = ComputerUseGateway(
        FakeDriver(),
        authorize=(lambda task_id, revision: authorize) if not callable(authorize) else authorize,
        authorize_write=(lambda ctx: authorize_write) if not callable(authorize_write) else authorize_write,
        office_adapters={"excel": excel, "word": word},
        **kwargs,
    )
    gw._started = True
    return gw, excel, word


def ctx(**kw):
    base = {"task_id": "t1", "task_revision": 1, "origin": "s_app", "attempt_id": "att-1", "scope_generation": 0}
    base.update(kw)
    return TaskContext(**base)


def test_closed_office_tool_validation():
    assert validate_office_request("excel", "read_range", {"sheet": "Sheet1", "address": "b2:d5"}, write=False) == {
        "sheet": "Sheet1", "address": "B2:D5"}
    assert validate_office_request("excel", "write_range",
                                   {"sheet": "S", "address": "A1", "values": [[1, "x"], [True, None]]},
                                   write=True)["formulas"] is False
    assert validate_office_request("word", "insert_table", {"rows": 2, "cols": 3}, write=True) == {"rows": 2, "cols": 3}
    for bad in (
        ("excel", "read_document", {}, False),
        ("word", "write_range", {}, False),
        ("excel", "read_range", {"sheet": "S", "address": "not-a-cell"}, False),
        ("excel", "write_range", {"sheet": "S", "address": "A1", "values": "=cmd|' /C calc'!A0"}, True),
        ("excel", "write_range", {"sheet": "S", "address": "A1", "values": [[1]], "extra": 1}, True),
        ("excel", "save_as", {"path": "C:\\tmp\\evil.exe"}, True),
        ("word", "replace_paragraph", {"index": 0, "text": "x"}, True),
        ("word", "replace_paragraph", {"index": 1, "text": ""}, True),
        ("excel", "save", {"path": "C:\\tmp\\a.xlsx"}, True),
        ("word", "replace_paragraph", {"index": 1, "text": "x" * 5000}, True),
        ("excel", "write_range", {"sheet": "S", "address": "A1:E50", "values": [[1] * 5 for _ in range(50)]}, True),
        ("excel", "write_range", {"sheet": "S", "address": "A1", "values": [[1], [1, 2]]}, True),
        ("excel", "read_range", {"sheet": "", "address": "A1"}, False),
    ):
        app, op, args, write = bad
        with pytest.raises(OfficeToolError):
            validate_office_request(app, op, args, write=write)


def test_office_read_projects_excel_selection_for_deictic_reference():
    projection = ContextProjection(ttl_ms=4000)

    async def go():
        gw, excel, _ = make_gateway(context=projection)
        out = await gw.office_read(ctx(), app="excel", op="summary")
        assert out["status"] == "ok" and out["revision"] == 0
        assert excel.calls[-1][0] == "summary"
        observations = projection.observations()
        ids = {o.entity_id: o for o in observations}
        assert "office:excel:selection" in ids and "office:excel:document" in ids
        sel = ids["office:excel:selection"]
        assert sel.source == "selection" and sel.coordinate_space == "document_logical"
        assert "formula" in sel.semantic_names and "Sheet1" in sel.semantic_names
        assert ids["office:excel:document"].source == "focus"
        resolved = projection.resolve("这个公式")
        assert resolved.status == "resolved" and resolved.chosen["entity_id"] == "office:excel:selection"
        # A newer revision replaces the selection.
        rng = await gw.office_read(ctx(), app="excel", op="read_range", args={"sheet": "Sheet1", "address": "B2"})
        assert rng["status"] == "ok" and rng["address"] == "B2"
        # Switching document identity invalidates the previous projection.
        excel._summary = lambda **extra: {
            "identity": "C:\\tmp\\Book2.xlsx", "name": "Book2.xlsx", "read_only": False,
            "saved": False, "sheets": ["Sheet1"], "selection": dict(excel.selection),
            "revision": 0, "app": "Excel.Application", **extra,
        }
        await gw.office_read(ctx(), app="excel", op="summary")
        assert any(i.get("reason") == "document switched" for i in projection.invalidations)
        doc = next(o for o in projection.observations() if o.entity_id == "office:excel:document")
        assert doc.document_id == "excel:Book2.xlsx"

    run(go())


def test_office_write_goes_through_gate_journal_confirmation_and_readback():
    prepared, emitted, events, confirmations = [], [], [], []

    async def approve(request):
        confirmations.append(request)
        return True

    async def go():
        gw, excel, word = make_gateway(
            on_prepare=prepared.append, on_action=emitted.append,
            on_presentation=events.append, request_confirmation=approve,
        )
        # write_range: write gate + journal + dispatched + read-back verified; no confirmation.
        res = await gw.office_act(
            ctx(), app="excel", op="write_range",
            args={"sheet": "Sheet1", "address": "A1", "values": [["你好"]]}, expected_revision=0,
        )
        assert res["status"] == "verified" and res["effect"] == "confirmed"
        assert res["state_revision"] == 1 and res["office"]["written"] is True
        assert len(prepared) == 1 and prepared[0]["action"] == "office_write_range"
        assert prepared[0]["args"]["values_cells"] == 1 and "values" not in prepared[0]["args"]
        assert "你好" not in str(prepared[0])  # journal never stores document text
        assert not confirmations
        assert [e["kind"] for e in events] == ["action.started", "action.result"]
        assert all(e["attempt_id"] == "att-1" for e in events)
        assert emitted[-1]["status"] == "verified" and emitted[-1]["verification"]["source"] == "office_com"

        # save needs a one-time confirmation bound to the exact request.
        saved = await gw.office_act(ctx(), app="excel", op="save", expected_revision=1)
        assert saved["status"] == "verified" and saved["office"]["saved"] is True
        assert len(confirmations) == 1
        req = confirmations[0]
        assert "save the active Excel workbook" in req["summary"]
        assert req["action"] == "office_save" and req["attempt_id"] == "att-1"

        # Word replace + insert table verified from adapter read-back.
        rep = await gw.office_act(ctx(), app="word", op="replace_paragraph",
                                  args={"index": 2, "text": "Hello VIVO"}, expected_revision=0)
        assert rep["status"] == "verified" and rep["office"]["verified"] is True
        ins = await gw.office_act(ctx(), app="word", op="insert_table",
                                  args={"rows": 2, "cols": 2}, expected_revision=1)
        assert ins["status"] == "verified" and ins["office"]["table_index"] == 1
        # save_as path is confirmed and basename-only in the journal record.
        sa = await gw.office_act(ctx(), app="word", op="save_as",
                                 args={"path": "C:\\tmp\\out.docx"}, expected_revision=2)
        assert sa["status"] == "verified"
        assert confirmations[-1]["summary"].startswith('Allow Aivela to save the active Word document as "out.docx"')
        assert prepared[-1]["args"]["path_name"] == "out.docx" and "path" not in prepared[-1]["args"]

    run(go())


def test_office_write_declined_stale_readonly_and_fence():
    prepared, events = [], []
    allowed = {"write": True}

    async def decline(request):
        return False

    async def go():
        # No confirmation callback: save returns needs_confirmation before any journal/write.
        gw, excel, _ = make_gateway(on_prepare=prepared.append, on_presentation=events.append)
        res = await gw.office_act(ctx(), app="excel", op="save", expected_revision=0)
        assert res["status"] == "needs_confirmation" and res["next"] == "ask_user"
        assert not prepared and not excel.calls
        assert any(e["kind"] == "needs_confirmation" for e in events)

        # Declined confirmation: refused, never journaled or dispatched.
        gw, excel, _ = make_gateway(on_prepare=prepared.append, request_confirmation=decline)
        res = await gw.office_act(ctx(), app="excel", op="save_as",
                                  args={"path": "C:\\tmp\\a.xlsx"}, expected_revision=0)
        assert res["status"] == "refused" and "declined" in res["reason"]
        assert not prepared and not excel.calls

        # Stale expected revision -> stale, adapter refuses without mutation.
        gw, excel, _ = make_gateway(on_prepare=prepared.append)
        res = await gw.office_act(ctx(), app="excel", op="write_range",
                                  args={"sheet": "Sheet1", "address": "A1", "values": [[1]]},
                                  expected_revision=7)
        assert res["status"] == "stale" and res["error_kind"] == "stale" and excel.revision == 0

        # Read-only workbook -> policy_refused.
        excel.read_only = True
        res = await gw.office_act(ctx(), app="excel", op="write_range",
                                  args={"sheet": "Sheet1", "address": "A1", "values": [[1]]},
                                  expected_revision=0)
        assert res["status"] == "refused" and res["error_kind"] == "policy_refused"
        excel.read_only = False

        # Unsupported adapter -> refused unsupported (read and write).
        class Dead:
            async def asummary(self):
                raise OfficeUnsupported("no running Excel.Application instance")

        gw, _, _ = make_gateway(excel=Dead())
        rd = await gw.office_read(ctx(), app="excel", op="summary")
        assert rd["status"] == "refused" and rd["error_kind"] == "unsupported"

        # Write gate off, journal failure and late dispatch-fence revocation.
        gw, excel, _ = make_gateway(authorize_write=False)
        with pytest.raises(Refused):
            await gw.office_act(ctx(), app="excel", op="write_range",
                                args={"sheet": "Sheet1", "address": "A1", "values": [[1]]})
        assert not excel.calls

        def broken(record):
            raise RuntimeError("disk full")

        gw, excel, _ = make_gateway(on_prepare=broken)
        res = await gw.office_act(ctx(), app="excel", op="write_range",
                                  args={"sheet": "Sheet1", "address": "A1", "values": [[1]]})
        assert res["status"] == "refused" and "journal unavailable" in res["reason"]
        assert not excel.calls

        def revoke(record):
            allowed["write"] = False

        gw, excel, _ = make_gateway(
            on_prepare=revoke,
            authorize_write=lambda c: allowed["write"],
        )
        before = gw._dispatch_fence_refusals
        res = await gw.office_act(ctx(), app="excel", op="write_range",
                                  args={"sheet": "Sheet1", "address": "A1", "values": [[1]]})
        assert res["status"] == "refused" and gw._dispatch_fence_refusals == before + 1
        assert not excel.calls

    run(go())


def test_office_gateway_rejects_invalid_requests_before_any_call():
    async def go():
        gw, excel, _ = make_gateway()
        with pytest.raises(InvalidArguments):
            await gw.office_read(ctx(), app="excel", op="replace_paragraph", args={})
        with pytest.raises(InvalidArguments):
            await gw.office_act(ctx(), app="word", op="read_selection")
        with pytest.raises(InvalidArguments):
            await gw.office_act(ctx(), app="excel", op="save", expected_revision=-1)
        denied, _, _ = make_gateway(authorize=False)
        with pytest.raises(Refused):
            await denied.office_read(TaskContext("t1", 1, origin="s_app"), app="excel", op="summary")
        assert not excel.calls

    run(go())
