"""Builtin V3 AppProfile table (coverage + evidence-backed scope).

Only grades A/B require verified evidence; planned/future profiles are C/D and
explicitly not verified. Update this table together with docs/v3/acceptance-matrix.md
and docs/v3/app-profiles.json when new evidence lands.
"""
from __future__ import annotations

from .profile import AdapterBinding, AppProfile, AppProfileStore

OFFICE_SMOKE = "docs/v3/runs/v3-office-com-2026-12-24.json"
OFFICE_GATEWAY_SMOKE = "docs/v3/runs/v3-office-gateway-2026-12-24.json"
VISUAL_SMOKE = "docs/v3/runs/v3-visual-fallback-2026-12-24.json"
VISUAL_TYPING_SMOKE = "docs/v3/runs/v3-visual-typing-2026-12-24.json"
OMNIPARSER_PROBE = "docs/v3/runs/v3-omniparser-probe-2026-12-24.json"
BROWSER_REALSITE_SMOKE = "docs/v3/runs/v3-browser-realsite-2026-12-24.json"
BROWSER_MULTITAB_SMOKE = "docs/v3/runs/v3-browser-multitab-2026-12-24.json"
VISUAL_ICON_SMOKE = "docs/v3/runs/v3-visual-icon-2026-12-24.json"
FLORENCE_PROBE = "docs/v3/runs/v3-florence-captioner-2026-12-24.json"


def builtin_profiles() -> list[AppProfile]:
    return [
        AppProfile(
            app_id="notepad",
            display_name="Notepad (记事本)",
            executables=("notepad.exe",),
            frameworks=("win32", "uia"),
            coverage="A", target_coverage="A", status="verified",
            adapters=(AdapterBinding("cua-uia", "cua", "available", True,
                                     ("observe", "read", "set_value", "type_text", "press_key", "verify"),
                                     "structured Notepad path only; not arbitrary editors"),),
            capabilities=("read_document", "replace_text", "save_file", "read_back_verify"),
            evidence=("docs/v2/real-e2e-2026-12-23.json", "docs/v2/real-e2e-save3-2026-12-23.json"),
            known_limits=("Notepad only; other editors not verified", "admin/non-interactive desktop not covered"),
            fallback_order=("cua-uia",), verified_on="2026-12-23",
            notes="V2/V3 structured replace, save x3 and read-back verified",
        ),
        AppProfile(
            app_id="calculator",
            display_name="Windows Calculator (计算器)",
            executables=("calculatorapp.exe", "calc.exe", "windowscalculator.exe"),
            frameworks=("uwp", "uia"),
            coverage="A", target_coverage="A", status="verified",
            adapters=(AdapterBinding("cua-uia", "cua", "available", True,
                                     ("observe", "invoke", "read", "verify"), "UWP frame-host duplicate fix required"),),
            capabilities=("button_invoke", "display_readback"),
            evidence=("docs/v2/real-e2e-calc-2026-12-23.json",),
            known_limits=("137+286 verification only", "other UWP apps not generalized"),
            fallback_order=("cua-uia",), verified_on="2026-12-23",
            notes="UWP ApplicationFrameHost dedupe fix enabled this path",
        ),
        AppProfile(
            app_id="explorer",
            display_name="File Explorer (文件资源管理器)",
            executables=("explorer.exe",),
            frameworks=("win32", "uia"),
            coverage="A", target_coverage="A", status="verified",
            adapters=(AdapterBinding("cua-uia", "cua", "available", True,
                                     ("observe", "invoke", "type_text", "verify", "mkdir"),
                                     "folder creation path verified only"),),
            capabilities=("create_folder", "verify_directory"),
            evidence=("docs/v2/real-e2e-explorer-2026-12-23.json",),
            known_limits=("arbitrary file operations not yet verified",),
            fallback_order=("cua-uia",), verified_on="2026-12-23",
        ),
        AppProfile(
            app_id="managed-browser",
            display_name="Managed Browser (Playwright temp profile)",
            executables=(),
            frameworks=("browser", "playwright", "dom"),
            coverage="B", target_coverage="B", status="verified",
            adapters=(AdapterBinding("browser-playwright", "browser", "available", True,
                                     ("observe", "set_value", "invoke", "verify", "submit_confirm", "iframe_same_origin_observe"),
                                     "managed temporary profile; localhost login/iframe/download/upload/popup fixture + authorized example.com page verified; never touches user profile"),),
            capabilities=("dom_observe", "form_set_value", "submit_with_confirmation", "authorized_domain_policy",
                          "same_origin_iframe", "upload_refusal", "download_policy", "popup_guard",
                          "document_tab_bound_tokens", "multi_tab_adoption", "subresource_policy_opt_in"),
            evidence=("docs/v2/real-e2e-browser-2026-12-23.json", "docs/v3/runs/v3-browser-authorized-2026-12-24.json",
                      BROWSER_REALSITE_SMOKE, BROWSER_MULTITAB_SMOKE),
            known_limits=("local fixture login/iframe/download/upload/popup + public practice-site demo login verified; multi-tab same-scope adoption verified; unauthorized popups may issue a brief request before closure; cross-origin frames refused; uploads always refused; no real personal accounts or payments",
                          "never attaches to user profile/cookies; external smoke uses public demo credentials and exact-host policy with subresource blocking opt-in"),
            fallback_order=("browser-playwright",), verified_on="2026-12-24",
        ),
        AppProfile(
            app_id="excel",
            display_name="Microsoft Excel",
            executables=("excel.exe",),
            frameworks=("office-com", "win32"),
            coverage="B", target_coverage="B", status="isolated-verified",
            adapters=(
                AdapterBinding("office-excel", "office", "available", True,
                               ("read_selection", "read_range", "read_formula", "write_value", "write_formula", "save", "save_as"),
                               "wired through Gateway/MCP closed tools + journal/confirmation; isolated hidden-instance smoke only"),
                AdapterBinding("cua-uia", "cua", "planned", False, ("observe",), "fallback for non-COM dialogs"),
            ),
            capabilities=("selection_read", "range_read", "formula_value_distinct", "write_formula", "revision_fence", "save_verify"),
            evidence=(OFFICE_SMOKE, OFFICE_GATEWAY_SMOKE),
            known_limits=("no user-open document, live model loop or PowerPoint/PDF test yet",),
            fallback_order=("office-excel", "cua-uia"), verified_on="2026-12-24",
            notes="real isolated COM smoke: formula 27000 -> 45000, saved xlsx; Gateway path with journal/confirmation/deictic selection",
        ),
        AppProfile(
            app_id="word",
            display_name="Microsoft Word",
            executables=("winword.exe",),
            frameworks=("office-com", "win32"),
            coverage="B", target_coverage="B", status="isolated-verified",
            adapters=(
                AdapterBinding("office-word", "office", "available", True,
                               ("read_document", "read_selection", "replace_paragraph", "insert_table", "save", "save_as"),
                               "wired through Gateway/MCP closed tools + journal/confirmation; isolated hidden-instance smoke only"),
                AdapterBinding("cua-uia", "cua", "planned", False, ("observe",), "fallback for non-COM dialogs"),
            ),
            capabilities=("paragraphs_headings_read", "tables_read", "replace_paragraph", "insert_table", "save_verify"),
            evidence=(OFFICE_SMOKE, OFFICE_GATEWAY_SMOKE),
            known_limits=("no user-open document, live model loop or UI surface test yet",),
            fallback_order=("office-word", "cua-uia"), verified_on="2026-12-24",
            notes="real isolated COM smoke: paragraph replace verified, 2x2 table, saved docx; Gateway path with journal/confirmation",
        ),
        AppProfile(
            app_id="edge-chrome-real",
            display_name="Microsoft Edge / Google Chrome (normal profile via authorized CDP)",
            executables=("msedge.exe", "chrome.exe"),
            frameworks=("browser", "cdp", "dom"),
            coverage="C", target_coverage="B", status="planned",
            adapters=(
                AdapterBinding("browser-cdp", "browser", "planned", False,
                               ("observe", "set_value", "invoke", "verify", "tab_bind"), "requires authorized domain/tab E2E"),
                AdapterBinding("visual-fallback", "visual", "planned", False, ("screenshot_grounding",), "local visual fallback not built yet"),
            ),
            capabilities=("dom_observe", "tab_binding", "form_fill"),
            known_limits=("no real external site E2E yet", "policy tests exist but authorized-domain workflow needs real test account"),
            fallback_order=("browser-cdp", "visual-fallback"), verified_on="",
        ),
        AppProfile(
            app_id="vscode",
            display_name="Visual Studio Code",
            executables=("code.exe",),
            frameworks=("electron", "chromium", "uia"),
            coverage="C", target_coverage="B", status="planned",
            adapters=(
                AdapterBinding("electron-cdp", "electron-cdp", "planned", False, ("observe", "act"), "not built yet"),
                AdapterBinding("cua-uia", "cua", "planned", False, ("observe",), "Electron accessibility may be partial"),
                AdapterBinding("visual-fallback", "visual", "planned", False, ("screenshot_grounding",), "not built yet"),
            ),
            capabilities=("editor_text", "terminal", "command_palette"),
            known_limits=("no VS Code acceptance run yet",),
            fallback_order=("electron-cdp", "cua-uia", "visual-fallback"), verified_on="",
        ),
        AppProfile(
            app_id="windows-settings",
            display_name="Windows Settings",
            executables=("systemsettings.exe",),
            frameworks=("uwp", "uia"),
            coverage="C", target_coverage="B", status="planned",
            adapters=(
                AdapterBinding("cua-uia", "cua", "planned", False, ("observe", "invoke"), "not yet verified"),
                AdapterBinding("visual-fallback", "visual", "planned", False, ("screenshot_grounding",), "not built yet"),
            ),
            capabilities=("navigate", "toggle", "verify"),
            known_limits=("no Settings E2E yet",),
            fallback_order=("cua-uia", "visual-fallback"), verified_on="",
        ),
        AppProfile(
            app_id="vlc",
            display_name="VLC media player",
            executables=("vlc.exe",),
            frameworks=("qt", "win32", "uia"),
            coverage="C", target_coverage="C", status="planned",
            adapters=(
                AdapterBinding("cua-uia", "cua", "planned", False, ("observe", "invoke"), "Qt accessibility env may be needed"),
                AdapterBinding("visual-fallback", "visual", "planned", False, ("screenshot_grounding",), "not built yet"),
            ),
            capabilities=("open_media", "playback_control"),
            known_limits=("no VLC acceptance run yet",),
            fallback_order=("cua-uia", "visual-fallback"), verified_on="",
        ),
        AppProfile(
            app_id="paint",
            display_name="Paint",
            executables=("mspaint.exe",),
            frameworks=("win32", "uia", "custom-canvas"),
            coverage="C", target_coverage="C", status="planned",
            adapters=(
                AdapterBinding("cua-uia", "cua", "planned", False, ("observe", "invoke"), "canvas area may need visual fallback"),
                AdapterBinding("visual-fallback", "visual", "planned", False, ("screenshot_grounding",), "not built yet"),
            ),
            capabilities=("tool_select", "canvas_draw"),
            known_limits=("canvas strokes not verified",),
            fallback_order=("cua-uia", "visual-fallback"), verified_on="",
        ),
        AppProfile(
            app_id="custom-drawn-test",
            display_name="Custom-drawn / no-UIA test window",
            executables=(),
            frameworks=("custom-drawn", "canvas"),
            coverage="C", target_coverage="C", status="isolated-verified",
            adapters=(
                AdapterBinding("visual-ocr", "visual", "available", True,
                               ("capture_region", "ocr_locate", "set_of_marks", "visual_click", "visual_type", "ocr_readback_verify", "icon_detect_optional"),
                               "local PP-OCRv4 text marks + optional MIT icon_detect_v3; synthetic custom-drawn Canvas window; explicit authorization required"),
            ),
            capabilities=("visual_locate", "visual_click", "visual_type", "ocr_readback_verify",
                          "text_bearing_custom_drawn", "icon_detect_optional", "icon_caption_optional"),
            evidence=(VISUAL_SMOKE, VISUAL_TYPING_SMOKE, OMNIPARSER_PROBE, VISUAL_ICON_SMOKE, FLORENCE_PROBE),
            known_limits=("text-bearing controls and OCR typing verified on a synthetic Tk Canvas; OmniParser v3 icon_detect_v3 (MIT, external weights, opt-in, UI switch) detected an icon-only synthetic control but the end-to-end click was blocked by suppressed desktop input in that smoke; Florence-2 icon captions (MIT, external ~1.09GB weights, CPU) verified on synthetic crops incl. redaction (toy-shape mislabels possible); no third-party custom app benchmark, icon-only click pass, or visual scroll/hotkey yet",
                          "explicit user authorization required (default off); sensitive OCR/caption text redacted and refused; weights/torch/transformers are not bundled in the portable package"),
            fallback_order=("visual-ocr",), verified_on="2026-12-24",
            notes="real isolated Tk Canvas + RapidOCR + Win32 click/Unicode typing + OCR read-back through Gateway; optional OmniParser v3 MIT icon detector + Florence-2 captioner (external weights, CPU, opt-in); zero UIA controls",
        ),
    ]


def builtin_store() -> AppProfileStore:
    store = AppProfileStore()
    for p in builtin_profiles():
        store.add(p)
    return store


__all__ = ["builtin_profiles", "builtin_store"]
