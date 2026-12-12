"""Agent 3: Visual & Screen-Demo production. Playwright UI captures + HTML workflow cards -> FFmpeg motion clips."""
from __future__ import annotations

import base64
import hashlib
import html
import json
import logging
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from utils import llm_client, state_manager  # noqa: E402

log = logging.getLogger("visual")
ROOT = Path(__file__).resolve().parents[1]
FPS = 60
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")
E = lambda s: html.escape(str(s if s is not None else ""))  # noqa: E731


# ------------------------------------------------------------------ HTML templates
def _font_css() -> str:
    for f in sorted((ROOT / "assets" / "fonts").glob("*.[to]tf")) + sorted((ROOT / "assets" / "fonts").glob("*.woff2")):
        mime = "font/woff2" if f.suffix == ".woff2" else "font/ttf"
        b64 = base64.b64encode(f.read_bytes()).decode()
        return f"@font-face{{font-family:'BrandFont';font-weight:100 900;src:url(data:{mime};base64,{b64});}}"
    return ""


CSS = """
:root{--text:#f4f6ff;--dim:#9aa3c7;--accent:#22d3ee;--accent2:#a78bfa;--good:#34d399;--bad:#fb7185;--line:#2a3160;--panel:#0f1428}
*{box-sizing:border-box}
html,body{margin:0;width:1080px;height:1920px;overflow:hidden;color:var(--text);
 font-family:'BrandFont','Inter','Liberation Sans','DejaVu Sans','Noto Color Emoji',sans-serif;
 background:radial-gradient(900px 700px at 12% 8%,rgba(34,211,238,.17),transparent 62%),
 radial-gradient(1000px 800px at 98% 52%,rgba(167,139,250,.17),transparent 62%),#05060c}
.top{position:absolute;left:60px;top:70px;display:flex;gap:16px;align-items:center}
.badge{background:var(--accent);color:#031318;font-weight:900;font-size:38px;letter-spacing:2px;padding:12px 28px;border-radius:999px}
.tool{border:2px solid var(--line);background:rgba(15,20,40,.85);font-weight:700;font-size:34px;padding:10px 24px;border-radius:999px}
.stage{position:absolute;left:60px;top:170px;width:960px;height:900px;display:flex;flex-direction:column;justify-content:center;gap:28px}
.center{align-items:center;text-align:center}
.h1{font-weight:900;line-height:1.06;letter-spacing:-1px}
.grad{background:linear-gradient(90deg,#fff,#a5f3fc 60%,#c4b5fd);-webkit-background-clip:text;background-clip:text;color:transparent}
.sub{color:var(--dim);font-weight:600;line-height:1.25}
.icon{font-size:150px;line-height:1}
.value{font-weight:900;color:var(--accent);line-height:1;letter-spacing:-4px;text-shadow:0 0 70px rgba(34,211,238,.45)}
.panel{background:var(--panel);border:3px solid var(--line);border-radius:36px;padding:34px 40px}
.hl{border-color:var(--accent)!important;box-shadow:0 0 0 10px rgba(34,211,238,.16),0 0 70px rgba(34,211,238,.42)}
.lab{display:inline-block;font-weight:900;font-size:30px;letter-spacing:3px;color:#031318;background:var(--accent2);padding:6px 20px;border-radius:999px;margin-bottom:18px}
.term{background:#070a14;border:3px solid var(--line);border-radius:30px;overflow:hidden}
.term .bar{display:flex;gap:12px;align-items:center;padding:20px 28px;background:#0d1226;border-bottom:3px solid var(--line);color:var(--dim);font-size:28px;font-weight:700}
.term .bar i{width:22px;height:22px;border-radius:50%;background:#fb7185;display:block}
.term .bar i:nth-child(2){background:#fbbf24}.term .bar i:nth-child(3){background:#34d399}
.term .body{padding:34px 36px;font-family:'DejaVu Sans Mono','Liberation Mono',monospace;font-size:40px;line-height:1.5}
.ln{white-space:pre-wrap;word-break:break-all;color:#cbd5ff;padding:2px 12px;border-radius:12px}
.ln.cmd{color:var(--accent);font-weight:700}
.ln.hl{background:rgba(34,211,238,.14);box-shadow:none}
.node{background:var(--panel);border:3px solid var(--line);border-radius:30px;padding:24px 36px;text-align:center}
.node b{display:block;font-size:56px;font-weight:900}.node span{color:var(--dim);font-size:34px;font-weight:600}
.arrow{text-align:center;color:var(--accent);font-size:54px;line-height:.6;font-weight:900}
table{width:100%;border-collapse:separate;border-spacing:0 14px;font-size:46px}
th{font-size:32px;letter-spacing:3px;color:var(--dim);text-align:left;padding:0 22px;font-weight:800}
td{background:var(--panel);padding:24px 22px;font-weight:800}
td:first-child{border-radius:24px 0 0 24px;color:var(--dim);font-weight:700}td:last-child{border-radius:0 24px 24px 0}
td.bad{color:var(--bad)}td.good{color:var(--good)}tr.hl td{background:#142040;outline:none}
.browser{width:960px;height:740px;border-radius:30px;overflow:hidden;border:3px solid var(--line);background:#0b0f1f;box-shadow:0 30px 80px rgba(0,0,0,.55)}
.browser .bar{height:66px;background:#0d1226;display:flex;align-items:center;gap:12px;padding:0 24px;border-bottom:3px solid var(--line)}
.browser .bar i{width:18px;height:18px;border-radius:50%;background:#fb7185;display:block}
.browser .bar i:nth-child(2){background:#fbbf24}.browser .bar i:nth-child(3){background:#34d399}
.browser .url{margin-left:18px;flex:1;background:#070a14;border-radius:999px;padding:8px 22px;font-size:26px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.browser img{display:block;width:960px;height:671px;object-fit:cover;object-position:top}
"""


def _fit(text: str, base: int, minimum: int, per_line: int) -> int:
    """Shrink font size for long text so it never overflows the card."""
    n = len(str(text))
    return base if n <= per_line else max(minimum, int(base * per_line / n * 1.15))


def card_body(scene: dict, brief: dict, shot_b64: str | None) -> str:
    t, c, hl = scene["visual_type"], scene.get("card") or {}, scene.get("highlight")
    if t == "stat":
        v = c.get("value", "")
        return (f'<div class="stage center"><div class="value" style="font-size:{_fit(v, 230, 110, 7)}px">{E(v)}</div>'
                f'<div class="h1" style="font-size:{_fit(c.get("caption", ""), 70, 44, 24)}px">{E(c.get("caption"))}</div>'
                f'<div class="sub" style="font-size:42px">{E(c.get("sub"))}</div></div>')
    if t == "terminal":
        lines = (c.get("lines") or ["$ run"])[:6]
        rows = "".join(f'<div class="ln{" cmd" if str(l).startswith("$") else ""}{" hl" if hl == i else ""}">{E(l)}</div>'
                       for i, l in enumerate(lines))
        return (f'<div class="stage"><div class="term"><div class="bar"><i></i><i></i><i></i>'
                f'<span>{E(c.get("title", "terminal"))}</span></div><div class="body">{rows}</div></div></div>')
    if t == "split":
        def pane(i, lab, txt):
            return (f'<div class="panel{" hl" if hl == i else ""}"><span class="lab">{E(lab)}</span>'
                    f'<div style="font-size:{_fit(txt, 50, 34, 70)}px;font-weight:700;line-height:1.25">{E(txt)}</div></div>')
        return (f'<div class="stage">{pane(0, c.get("left_label", "INPUT"), c.get("left_text", ""))}'
                f'<div class="arrow">▼</div>{pane(1, c.get("right_label", "OUTPUT"), c.get("right_text", ""))}</div>')
    if t == "nodes":
        nodes = (c.get("nodes") or [{"label": brief.get("tool_name", "Tool")}])[:5]
        parts = []
        for i, n in enumerate(nodes):
            if i:
                parts.append('<div class="arrow">▼</div>')
            n = n if isinstance(n, dict) else {"label": str(n)}
            parts.append(f'<div class="node{" hl" if hl == i else ""}"><b>{E(n.get("label"))}</b><span>{E(n.get("sub"))}</span></div>')
        return f'<div class="stage">{"".join(parts)}</div>'
    if t == "compare":
        rows = "".join(f'<tr class="{"hl" if hl == i else ""}"><td>{E(r[0])}</td><td class="bad">{E(r[1])}</td><td class="good">{E(r[2])}</td></tr>'
                       for i, r in enumerate((c.get("rows") or [])[:4]) if isinstance(r, (list, tuple)) and len(r) >= 3)
        return (f'<div class="stage"><div class="h1 grad" style="font-size:72px;text-align:center">{E(c.get("title"))}</div>'
                f'<table><tr><th></th><th>{E(c.get("left_label", "Before"))}</th><th>{E(c.get("right_label", "After"))}</th></tr>{rows}</table></div>')
    if t == "web" and shot_b64:
        host = re.sub(r"^https?://", "", c.get("url", "") or brief.get("tool_url", "")).rstrip("/")
        return (f'<div class="stage center"><div class="h1" style="font-size:58px">{E(c.get("caption"))}</div>'
                f'<div class="browser"><div class="bar"><i></i><i></i><i></i><div class="url">{E(host)}</div></div>'
                f'<img src="data:image/png;base64,{shot_b64}"></div></div>')
    # title (also the fallback for any card that cannot render)
    head = c.get("headline") or c.get("caption") or brief.get("tool_name", "")
    sub = c.get("subline") or c.get("sub") or brief.get("problem_solved", "")
    return (f'<div class="stage center"><div class="icon">{E(c.get("icon", "⚡"))}</div>'
            f'<div class="h1 grad" style="font-size:{_fit(head, 112, 64, 20)}px">{E(head)}</div>'
            f'<div class="sub" style="font-size:46px">{E(sub)}</div></div>')


def scene_html(scene: dict, brief: dict, shot_b64: str | None) -> str:
    badge = f'<div class="badge">{E(scene["badge"])}</div>' if scene.get("badge") else ""
    tool = f'<div class="tool">{E(brief.get("tool_name", ""))}</div>' if scene.get("badge") else ""
    return (f'<!doctype html><html><head><meta charset="utf-8"><style>{_font_css()}{CSS}</style></head><body>'
            f'<div class="top">{badge}{tool}</div>{card_body(scene, brief, shot_b64)}</body></html>')


# ------------------------------------------------------------------ web capture
class WebCapturer:
    def __init__(self, browser):
        self.ctx = browser.new_context(viewport={"width": 1280, "height": 960}, device_scale_factor=1.5,
                                       color_scheme="dark", user_agent=UA, locale="en-US")
        self.cache: dict[tuple, str | None] = {}

    def capture(self, url: str, scroll: float, highlight: str) -> str | None:
        key = (url, round(float(scroll or 0), 2), highlight or "")
        if key in self.cache:
            return self.cache[key]
        b64 = None
        if url.startswith("https://"):
            page = None
            try:
                page = self.ctx.new_page()
                resp = page.goto(url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(2500)
                title = page.title() or ""
                if (resp and resp.status >= 400) or re.search(r"just a moment|access denied|attention required|403|404", title, re.I):
                    raise RuntimeError(f"blocked or error page ({title!r})")
                for label in ("Accept all", "Accept", "I agree", "Got it", "Allow all", "Agree"):
                    loc = page.get_by_role("button", name=re.compile(rf"^{label}", re.I))
                    if loc.count():
                        try:
                            loc.first.click(timeout=1500)
                            page.wait_for_timeout(400)
                        except Exception:  # noqa: BLE001
                            pass
                        break
                total = page.evaluate("Math.max(document.documentElement.scrollHeight - innerHeight, 0)")
                page.evaluate(f"window.scrollTo(0, {int(total * max(0.0, min(float(scroll or 0), 1.0)))})")
                page.wait_for_timeout(600)
                if highlight:
                    loc = page.get_by_text(highlight, exact=False)
                    if loc.count():
                        loc.first.scroll_into_view_if_needed(timeout=2000)
                        box = loc.first.bounding_box()
                        if box:
                            page.evaluate(
                                """([x,y,w,h])=>{const d=document.createElement('div');d.style.cssText=`position:fixed;left:${x-14}px;top:${y-10}px;width:${w+28}px;height:${h+20}px;border:5px solid #22d3ee;border-radius:14px;box-shadow:0 0 0 4000px rgba(0,0,0,.55),0 0 40px #22d3ee;z-index:2147483647;pointer-events:none`;document.body.appendChild(d);}""",
                                [box["x"], box["y"], box["width"], box["height"]])
                            page.wait_for_timeout(200)
                b64 = base64.b64encode(page.screenshot(type="png")).decode()
            except Exception as e:  # noqa: BLE001
                log.warning("Web capture failed for %s: %s", url, str(e)[:120])
            finally:
                if page:
                    page.close()
        self.cache[key] = b64
        return b64


# ------------------------------------------------------------------ stills + clips
def build_stills(script: dict, brief: dict, out_dir: Path) -> list[Path]:
    """Render every scene to a 2160x3840 PNG (1080x1920 @2x) so zoom/pan stays crisp."""
    from playwright.sync_api import sync_playwright
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path | None] = []
    todo = []
    for s in script["scenes"]:
        h = hashlib.md5(json.dumps([s["visual_type"], s.get("card"), s.get("highlight"), s.get("badge"),
                                    brief.get("tool_name")], sort_keys=True, default=str).encode()).hexdigest()[:8]
        p = out_dir / f"scene_{s['id']:02d}_{h}.png"
        paths.append(p)
        if not p.exists():
            todo.append((s, p))
    if not todo:
        return paths  # type: ignore[return-value]
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-sandbox"])
        web = WebCapturer(browser)
        ctx = browser.new_context(viewport={"width": 1080, "height": 1920}, device_scale_factor=2)
        page = ctx.new_page()
        for s, p in todo:
            shot = None
            if s["visual_type"] == "web":
                c = s.get("card") or {}
                shot = web.capture(c.get("url") or brief.get("tool_url", ""), c.get("scroll", 0), c.get("highlight_text", ""))
                if not shot:
                    s["visual_type"] = "title"  # graceful fallback card
                    s["card"] = {"headline": brief.get("tool_name", ""), "subline": brief.get("problem_solved", "")[:70],
                                 "icon": (s.get("card") or {}).get("icon", "⚡")}
            page.set_content(scene_html(s, brief, shot), wait_until="load")
            page.evaluate("document.fonts.ready")
            page.wait_for_timeout(120)
            page.screenshot(path=str(p), type="png")
        browser.close()
    return paths  # type: ignore[return-value]


def _motion_vf(motion: str, frames: int, w: int, h: int) -> str:
    """zoompan expressions keep the zoom anchored near the upper-middle so content never drifts into the clean caption zone."""
    amt = 0.055
    y = "ih*0.29*(1-1/zoom)"
    if motion == "out":
        z, x = f"{1 + amt}-{amt}*on/{frames}", "iw*0.5*(1-1/zoom)"
    elif motion == "pan_left":
        z, x = "1.05", f"(iw-iw/zoom)*(1-on/{frames})"
    elif motion == "pan_right":
        z, x = "1.05", f"(iw-iw/zoom)*on/{frames}"
    else:
        z, x = f"1+{amt}*on/{frames}", "iw*0.5*(1-1/zoom)"
    return f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={w}x{h}:fps={FPS},format=yuv420p"


def make_clip(png: Path, seconds: float, motion: str, out: Path, w: int = 1080, h: int = 1920) -> Path:
    frames = round(seconds * FPS)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(png),
           "-vf", _motion_vf(motion, frames, w, h), "-frames:v", str(frames), "-c:v", "libx264",
           "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", "-r", str(FPS), str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"zoompan failed for {png.name}: {r.stderr[-300:]}")
    return out


def render_clips(stills: list[Path], script: dict, durations: list[float], out_dir: Path, cfg: dict) -> list[Path]:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    w, h = cfg["video"]["width"], cfg["video"]["height"]
    jobs = [(png, d, s.get("motion", "in"), out_dir / f"clip_{s['id']:02d}.mp4")
            for png, d, s in zip(stills, durations, script["scenes"])]
    with ThreadPoolExecutor(max_workers=2) as ex:
        return list(ex.map(lambda j: make_clip(j[0], j[1], j[2], j[3], w, h), jobs))


def build(script: dict, brief: dict, durations: list[float], work_dir: Path, cfg: dict) -> dict:
    """Stills + motion clips for every scene. Returns {"stills": [...], "clips": [...]}."""
    work_dir = Path(work_dir)
    stills = build_stills(script, brief, work_dir / "stills")
    clips = render_clips(stills, script, durations, work_dir / "clips", cfg)
    log.info("Rendered %d scene clips", len(clips))
    return {"stills": [str(p) for p in stills], "clips": [str(p) for p in clips]}


def revise_scenes(script: dict, brief: dict, critique: str, cfg: dict) -> dict:
    """Ask the LLM to fix card payloads/motions per the Executive Producer's critique (narration stays untouched)."""
    system = state_manager.load_prompts()["visual_demo"]
    slim = [{k: s.get(k) for k in ("id", "narration", "badge", "visual_type", "card", "highlight", "motion")}
            for s in script["scenes"]]
    data = llm_client.generate_json(
        f"TOOL: {brief.get('tool_name')} ({brief.get('tool_url')})\nCRITIQUE:\n{critique}\n\nSCENES:\n{json.dumps(slim, ensure_ascii=False)}",
        system=system, temperature=0.6, max_tokens=8192)
    new = {s["id"]: s for s in (data.get("scenes") if isinstance(data, dict) else []) if isinstance(s, dict) and "id" in s}
    for s in script["scenes"]:
        n = new.get(s["id"])
        if not n:
            continue
        if n.get("visual_type") in {"title", "stat", "terminal", "split", "nodes", "compare", "web"}:
            s["visual_type"] = n["visual_type"]
        if isinstance(n.get("card"), dict):
            s["card"] = n["card"]
        s["highlight"] = n.get("highlight", s.get("highlight"))
        if n.get("motion") in {"in", "out", "pan_left", "pan_right"}:
            s["motion"] = n["motion"]
        if n.get("badge") in {"", "STEP 1", "STEP 2", "STEP 3"}:
            s["badge"] = n["badge"]
        if s["visual_type"] == "web" and not (s.get("card") or {}).get("url"):
            s["card"]["url"] = brief.get("tool_url", "")
    return script
