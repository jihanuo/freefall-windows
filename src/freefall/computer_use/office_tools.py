"""Closed tool contract for the Excel/Word COM adapters (V3 Phase 1 WB-1).

Both the MCP tool policy and the Gateway validate through this module so the
closed enums and argument rules can never drift apart. There is no shell, no
arbitrary COM ProgID, no arbitrary method name and no free-form ``kwargs``:
``app`` and ``op`` are fixed tables and every argument is validated per op.

This module is deliberately dependency-free (no pywin32 import) so it is safe
to import in the MCP child and in unit tests on any platform.
"""

from __future__ import annotations

import os
import re

OFFICE_APPS = ("excel", "word")

OFFICE_READ_OPS: dict[str, tuple[str, ...]] = {
    "excel": ("summary", "read_selection", "read_range"),
    "word": ("read_document", "read_selection"),
}
OFFICE_WRITE_OPS: dict[str, tuple[str, ...]] = {
    "excel": ("write_range", "save", "save_as"),
    "word": ("replace_paragraph", "insert_table", "save", "save_as"),
}
# Saving/overwriting the user's open document always needs one confirmation.
OFFICE_CONFIRM_OPS = ("save", "save_as")

READ_ARGS: dict[tuple[str, str], tuple[str, ...]] = {
    ("excel", "summary"): (),
    ("excel", "read_selection"): (),
    ("excel", "read_range"): ("sheet", "address"),
    ("word", "read_document"): ("limit_paragraphs", "include_tables"),
    ("word", "read_selection"): (),
}
WRITE_ARGS: dict[tuple[str, str], tuple[str, ...]] = {
    ("excel", "write_range"): ("sheet", "address", "values", "formulas"),
    ("excel", "save"): (),
    ("excel", "save_as"): ("path",),
    ("word", "replace_paragraph"): ("index", "text"),
    ("word", "insert_table"): ("rows", "cols", "after_paragraph"),
    ("word", "save"): (),
    ("word", "save_as"): ("path",),
}

MAX_TEXT_CHARS = 4000
MAX_CELLS = 200
MAX_CELL_CHARS = 1000
MAX_PATH_CHARS = 260
MAX_INDEX = 100000

_A1 = re.compile(r"^[A-Za-z]{1,3}[1-9][0-9]{0,6}(:[A-Za-z]{1,3}[1-9][0-9]{0,6})?$")
# Legacy DDE / macro-sheet style formula injection is never a legitimate task step.
_FORMULA_REFUSED = re.compile(r"^\s*=\s*(?:cmd|msexcel|dde|msaccess|msinfo)\b", re.IGNORECASE)
PATH_EXTS = {
    "excel": (".xlsx", ".xlsm", ".xls"),
    "word": (".docx", ".docm", ".doc"),
}
APP_LABELS = {"excel": "Excel", "word": "Word"}


class OfficeToolError(ValueError):
    """A closed Office tool request is invalid (refused before any COM call)."""


def office_action_name(op: str) -> str:
    return f"office_{op}"


def _short(value, field: str, *, low: int = 1, high: int = 200) -> str:
    if not isinstance(value, str):
        raise OfficeToolError(f"{field} must be a string")
    text = value.strip()
    if len(text) < low or len(text) > high:
        raise OfficeToolError(f"{field} must be {low}..{high} characters")
    if any(ord(ch) < 32 for ch in text):
        raise OfficeToolError(f"{field} contains control characters")
    return text


def _integer(value, field: str, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise OfficeToolError(f"{field} must be an integer")
    if value < low or value > high:
        raise OfficeToolError(f"{field} is out of range ({low}..{high})")
    return value


def _boolean(value, field: str) -> bool:
    if not isinstance(value, bool):
        raise OfficeToolError(f"{field} must be a boolean")
    return value


def _scalar(value, field: str):
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        if len(value) > MAX_CELL_CHARS:
            raise OfficeToolError(f"{field} exceeds {MAX_CELL_CHARS} characters")
        if _FORMULA_REFUSED.match(value):
            raise OfficeToolError("formula-like DDE/macro-sheet expressions are refused by policy")
        return value
    raise OfficeToolError(f"{field} must be a string, number, boolean or null")


def _values_grid(value) -> list[list]:
    """Normalize a scalar or rectangular 2-D grid, bounded to MAX_CELLS."""
    if isinstance(value, list):
        if not value or not all(isinstance(row, list) and row for row in value):
            raise OfficeToolError("values must be a scalar or a non-empty rectangular 2-D list")
        cols = len(value[0])
        if cols > 100 or len(value) > 100 or len(value) * cols > MAX_CELLS:
            raise OfficeToolError(f"values must contain at most {MAX_CELLS} cells")
        out: list[list] = []
        for r, row in enumerate(value):
            if len(row) != cols:
                raise OfficeToolError("values rows must all have the same length")
            out.append([_scalar(cell, f"values[{r}]") for cell in row])
        return out
    return [[_scalar(value, "values")]]


def office_args_table(write: bool) -> dict[tuple[str, str], tuple[str, ...]]:
    return WRITE_ARGS if write else READ_ARGS


def validate_office_request(app, op, args, *, write: bool) -> dict:
    """Fail-closed validation. Returns a normalized copy of ``args``."""
    if not isinstance(app, str) or app not in OFFICE_APPS:
        raise OfficeToolError(f"app must be one of {', '.join(OFFICE_APPS)}")
    table = office_args_table(write)
    if not isinstance(op, str) or (app, op) not in table:
        allowed = ", ".join(o for (a, o) in table if a == app)
        raise OfficeToolError(f"op for {app} must be one of {allowed}")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise OfficeToolError("args must be an object")
    keys = table[(app, op)]
    extra = set(args) - set(keys)
    if extra:
        raise OfficeToolError(f"{op} does not accept: {', '.join(sorted(extra))}")
    out: dict = {}

    def need(key: str):
        if key not in args or args[key] is None:
            raise OfficeToolError(f"{op} needs {key}")
        return args[key]

    if op == "read_range":
        out["sheet"] = _short(need("sheet"), "sheet", high=80)
        address = _short(need("address"), "address", high=32)
        if not _A1.match(address):
            raise OfficeToolError("address must be an A1 cell or range such as B2 or B2:D5")
        out["address"] = address.upper()
    elif op == "write_range":
        out["sheet"] = _short(need("sheet"), "sheet", high=80)
        address = _short(need("address"), "address", high=32)
        if not _A1.match(address):
            raise OfficeToolError("address must be an A1 cell or range such as B2 or B2:D5")
        out["address"] = address.upper()
        out["values"] = _values_grid(need("values"))
        if "formulas" in args and args["formulas"] is not None:
            out["formulas"] = _boolean(args["formulas"], "formulas")
        else:
            out["formulas"] = False
    elif op == "read_document":
        if "limit_paragraphs" in args and args["limit_paragraphs"] is not None:
            out["limit_paragraphs"] = _integer(args["limit_paragraphs"], "limit_paragraphs", low=1, high=2000)
        if "include_tables" in args and args["include_tables"] is not None:
            out["include_tables"] = _boolean(args["include_tables"], "include_tables")
    elif op == "replace_paragraph":
        out["index"] = _integer(need("index"), "index", low=1, high=MAX_INDEX)
        text = need("text")
        if not isinstance(text, str) or not text.strip():
            raise OfficeToolError("text must be a non-empty string")
        if len(text) > MAX_TEXT_CHARS:
            raise OfficeToolError(f"text exceeds {MAX_TEXT_CHARS} characters")
        out["text"] = text
    elif op == "insert_table":
        out["rows"] = _integer(need("rows"), "rows", low=1, high=50)
        out["cols"] = _integer(need("cols"), "cols", low=1, high=30)
        if "after_paragraph" in args and args["after_paragraph"] is not None:
            out["after_paragraph"] = _integer(args["after_paragraph"], "after_paragraph", low=1, high=MAX_INDEX)
    elif op == "save_as":
        path = need("path")
        if not isinstance(path, str) or not path.strip():
            raise OfficeToolError("path must be a non-empty string")
        path = path.strip()
        if len(path) > MAX_PATH_CHARS or "\x00" in path or any(ord(ch) < 32 for ch in path):
            raise OfficeToolError(f"path must be a plain path of at most {MAX_PATH_CHARS} characters")
        if not path.lower().endswith(PATH_EXTS[app]):
            raise OfficeToolError(f"path must end with one of {', '.join(PATH_EXTS[app])}")
        out["path"] = path
    return out


def sanitize_office_args(app: str, op: str, args: dict | None) -> dict:
    """Journal/overlay-friendly summary: lengths and shapes, never document text."""
    clean = args if isinstance(args, dict) else {}
    out: dict = {"action": office_action_name(op), "app": app, "op": op}
    for key in ("sheet", "address", "index", "rows", "cols", "after_paragraph",
                "limit_paragraphs", "include_tables", "formulas"):
        if key in clean and clean[key] is not None:
            out[key] = clean[key]
    if isinstance(clean.get("text"), str):
        out["text_length"] = len(clean["text"])
    if "values" in clean:
        try:
            grid = _values_grid(clean["values"])
            out["values_rows"] = len(grid)
            out["values_cols"] = len(grid[0])
            out["values_cells"] = len(grid) * len(grid[0])
        except OfficeToolError:
            out["values_invalid"] = True
    if isinstance(clean.get("path"), str):
        path = clean["path"].replace("\\", "/")
        out["path_name"] = os.path.basename(path)[:120]
    return out


def confirmation_summary(app: str, op: str, args: dict | None) -> str:
    """Short plain-language sentence shown on the one-time confirmation card."""
    clean = args if isinstance(args, dict) else {}
    label = APP_LABELS.get(app, app)
    if op == "save":
        return f"Allow Aivela to save the active {label} {'workbook' if app == 'excel' else 'document'}? Only this exact save; nothing else runs."
    if op == "save_as":
        name = os.path.basename(str(clean.get("path") or "").replace("\\", "/"))[:80]
        return f'Allow Aivela to save the active {label} {"workbook" if app == "excel" else "document"} as "{name}"? Only this exact save; nothing else runs.'
    return f"Allow Aivela to run {op} on the active {label} document? Only this exact action; nothing else runs."


__all__ = [
    "APP_LABELS",
    "MAX_CELLS",
    "MAX_TEXT_CHARS",
    "OFFICE_APPS",
    "OFFICE_CONFIRM_OPS",
    "OFFICE_READ_OPS",
    "OFFICE_WRITE_OPS",
    "OfficeToolError",
    "confirmation_summary",
    "office_action_name",
    "sanitize_office_args",
    "validate_office_request",
]
