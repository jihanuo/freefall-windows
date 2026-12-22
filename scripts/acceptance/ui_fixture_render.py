"""Render the real floating/overlay UI assets over a synthetic desktop backdrop
with headless Microsoft Edge, producing review screenshots and a replayable
fixture set. This checks layout, tokens, contrast, material CSS, action
feedback and annotation drawing; it does NOT prove native DWM acrylic blur
(that requires running the app on a real interactive desktop).

Usage: python scripts/acceptance/ui_fixture_render.py [--edge PATH] [--out DIR]
Outputs: scripts/acceptance/ui_fixture/*.html and docs/v2/screenshots/*.png
"""

from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
UI = ROOT / "clients" / "windows-app" / "ui"
FIX = ROOT / "scripts" / "acceptance" / "ui_fixture"
SHOTS = ROOT / "docs" / "v2" / "screenshots"
EDGE = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"


def compose_floating() -> str:
    html = (UI / "floating.html").read_text(encoding="utf-8")
    css = (UI / "floating.css").read_text(encoding="utf-8") + "\n" + (UI / "glass.css").read_text(encoding="utf-8")
    js = (UI / "floating.js").read_text(encoding="utf-8")
    begin, end = "<!-- FF_STYLE_BEGIN -->", "<!-- FF_STYLE_END -->"
    s0 = html.index(begin) + len(begin)
    s1 = html.index(end)
    html = html[:s0] + "<style>\n" + css + "\n</style>\n" + html[s1:]
    jbegin, jend = "<!-- FF_SCRIPT_BEGIN -->", "<!-- FF_SCRIPT_END -->"
    j0 = html.index(jbegin) + len(jbegin)
    j1 = html.index(jend)
    stub = (
        "<script>window.ipc = { postMessage: function () {} };"
        "window.matchMedia = window.matchMedia || function(){ return { matches: false, addEventListener: function(){} }; };</script>\n"
    )
    html = html[:j0] + stub + "<script>\n" + js + "\n</script>\n" + html[j1:]
    return html


FLOATING_BOOT = """
<script>
window.addEventListener('load', function () {
  setTimeout(function () {
    var snap = JSON.parse(document.getElementById('fixture-snap').textContent);
    window.__floating.state(snap);
  }, 80);
});
</script>
"""

BACKDROPS = {
    "light": "linear-gradient(135deg,#e7efe9 0%,#cddde3 38%,#d8cfe2 72%,#e9dcc9 100%)",
    "dark": "linear-gradient(135deg,#17242c 0%,#223a44 42%,#332a45 78%,#1b2b2f 100%)",
}


def floating_page(base: str, theme: str, snapshot: dict) -> str:
    style = (
        "<style>html{background:" + BACKDROPS[theme] + ";}"
        "body{background:transparent !important;}</style>"
    )
    snap_json = json.dumps(snapshot, ensure_ascii=False).replace("</", "<\\/")
    page = base.replace("</head>", style + "</head>")
    inject = (
        FLOATING_BOOT.replace("window.addEventListener", "window.addEventListener")
        .replace("document.getElementById('fixture-snap')", "document.getElementById('fixture-snap')")
    )
    page = page.replace("</body>", "<script type='application/json' id='fixture-snap'>" + snap_json + "</script>" + inject + "</body>")
    return page


def compose_overlay(commands: list[dict], theme: str = "light") -> str:
    html = (UI / "overlay.html").read_text(encoding="utf-8")
    style = (
        "<style>html{background:" + BACKDROPS[theme] + ";}"
        ".demo{position:fixed;left:60px;top:70px;width:760px;height:430px;border-radius:16px;"
        "background:rgba(255,255,255,.72);border:1px solid rgba(255,255,255,.8);"
        "box-shadow:0 18px 50px rgba(20,40,50,.18);padding:22px;font-family:'Segoe UI',sans-serif;color:#183735;}"
        ".demo h3{margin:0 0 14px;font-size:17px;}.demo .row{height:42px;margin:10px 0;border-radius:10px;"
        "background:rgba(40,127,120,.08);border:1px solid rgba(40,127,120,.2);}</style>"
    )
    html = html.replace("</head>", style + "</head>")
    # Make the demo surface click-through / visible over the backdrop.
    html = html.replace("html, body { margin: 0; width: 100%; height: 100%; overflow: hidden; background: transparent; pointer-events: none; }",
                        "html, body { margin: 0; width: 100%; height: 100%; overflow: hidden; pointer-events: none; }")
    stub = "<script>window.ipc = { postMessage: function () {} };</script>"
    boot = (
        "<div class='demo'><h3>Quarterly report — fixture</h3>"
        "<div class='row'></div><div class='row'></div><div class='row'></div><div class='row'></div></div>"
        "<script>window.addEventListener('load', function(){ setTimeout(function(){"
        + "".join(f"window.__overlay.upsert({json.dumps(c, ensure_ascii=False)});" for c in commands)
        + "}, 60); });</script>"
    )
    html = html.replace("<body>", "<body>" + stub + boot, 1)
    return html


def shoot(edge: str, page: pathlib.Path, out: pathlib.Path, width: int, height: int) -> bool:
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        out.unlink()
    except OSError:
        pass
    profile = pathlib.Path(tempfile.mkdtemp(prefix="aivela-edge-fixture-"))
    cmd = [
        edge, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
        f"--user-data-dir={profile}", f"--window-size={width},{height}",
        f"--screenshot={out}", "--virtual-time-budget=1200", page.as_uri(),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=45)
    except subprocess.TimeoutExpired:
        pass
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if out.is_file() and out.stat().st_size > 0:
            break
        time.sleep(0.25)
    ok = out.is_file() and out.stat().st_size > 0
    shutil.rmtree(profile, ignore_errors=True)
    return ok


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--edge", default=EDGE)
    parser.add_argument("--out", default=str(SHOTS))
    args = parser.parse_args()
    if not pathlib.Path(args.edge).is_file():
        print("Edge not found:", args.edge, file=sys.stderr)
        return 2
    FIX.mkdir(parents=True, exist_ok=True)
    out_dir = pathlib.Path(args.out)
    base = compose_floating()
    base_snap = {
        "theme": "light", "language": "en", "entry_style": "bar", "material": "acrylic",
        "feedback_mode": "collaborative", "reduced_motion": False, "mic": "off",
        "screen": {"state": "off"}, "live_enabled": False, "capabilities": {"pause": True, "resume": True, "cancel": True},
    }
    task_running = dict(base_snap, task={
        "id": "t_1", "title": "Save the quarterly report", "phase": "running", "revision": 2,
        "verified_count": 2, "total": 4, "steps": [
            {"id": "a1", "operation": "desktop:observe", "status": "verified", "revision": 2},
            {"id": "a2", "operation": "desktop:set_value", "status": "verified", "revision": 2},
        ],
    })
    result_snap = dict(base_snap, entry_style="bar", notice={"kind": "result", "text": "Saved to r1_test.txt (verified)."}, run={"title": "Save the quarterly report", "result_summary": "Saved to r1_test.txt (verified)."})
    pages = {
        "floating-bar-light": (floating_page(base, "light", base_snap), 520, 120, "light"),
        "floating-icon-dark": (floating_page(base, "dark", dict(base_snap, theme="dark", entry_style="icon", material="solid")), 220, 120, "dark"),
        "floating-task-light": (floating_page(base, "light", task_running), 620, 140, "light"),
        "floating-result-dark": (floating_page(base, "dark", dict(result_snap, theme="dark", material="tint")), 620, 340, "dark"),
    }
    manifest = []
    for name, (html, w, h, theme) in pages.items():
        page_path = FIX / f"{name}.html"
        page_path.write_text(html, encoding="utf-8")
        shot = out_dir / f"{name}.png"
        ok = shoot(args.edge, page_path, shot, w, h)
        manifest.append({"name": name, "fixture": str(page_path.relative_to(ROOT)).replace("\\", "/"),
                         "screenshot": str(shot.relative_to(ROOT)).replace("\\", "/"),
                         "theme": theme, "width": w, "height": h, "rendered": ok})

    overlay_cmds = [
        {"op": "upsert", "annotation_id": "action-act_1", "rect": {"x": 420, "y": 322, "w": 260, "h": 44},
         "label": "正在填写", "style": "success", "kind": "pointer", "ttl_ms": 8000, "generation": 3, "seq": 1},
        {"op": "upsert", "annotation_id": "ann-el_3", "rect": {"x": 190, "y": 170, "w": 300, "h": 42},
         "label": "这里的合计似乎有误，请核对公式。", "style": "warning", "kind": "arrow", "ttl_ms": 8000, "generation": 3, "seq": 2},
        {"op": "upsert", "annotation_id": "ann-el_4", "rect": {"x": 520, "y": 244, "w": 260, "h": 42},
         "label": "建议从这里打开设置", "style": "info", "kind": "highlight", "ttl_ms": 8000, "generation": 3, "seq": 3},
        {"op": "upsert", "annotation_id": "ann-el_5", "rect": {"x": 240, "y": 396, "w": 280, "h": 42},
         "label": "已核验", "style": "success", "kind": "outline", "ttl_ms": 8000, "generation": 3, "seq": 4},
    ]
    for theme in ("light", "dark"):
        page_path = FIX / f"overlay-kinds-{theme}.html"
        page_path.write_text(compose_overlay(overlay_cmds, theme), encoding="utf-8")
        shot = out_dir / f"overlay-kinds-{theme}.png"
        ok = shoot(args.edge, page_path, shot, 900, 600)
        manifest.append({"name": f"overlay-kinds-{theme}",
                         "fixture": str(page_path.relative_to(ROOT)).replace("\\", "/"),
                         "screenshot": str(shot.relative_to(ROOT)).replace("\\", "/"),
                         "theme": theme, "width": 900, "height": 600, "rendered": ok})

    report = {
        "schema": "aivela.v2-ui.fixture-render",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime()),
        "engine": "Microsoft Edge headless (Chromium) rendering the real ui/*.css/js/html assets",
        "limits": [
            "CSS/material tokens + action feedback + annotation drawing only; synthetic backdrop, not real DWM acrylic blur.",
            "Real native glass requires launching the app on an interactive desktop (not verified by this script).",
        ],
        "items": manifest,
    }
    (ROOT / "docs" / "v2" / "ui-fixture-manifest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for item in manifest:
        print(item["name"], "rendered" if item["rendered"] else "FAILED")
    return 0 if all(i["rendered"] for i in manifest) else 1


if __name__ == "__main__":
    raise SystemExit(main())
