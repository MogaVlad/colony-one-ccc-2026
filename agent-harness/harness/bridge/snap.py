"""`web snap`: full capture of what the browser shows right now (all frames).

Layout of a snap dir:
  page.png                 main page (full page when it scrolls)
  game.png                 element screenshot of the game iframe
  tiles/r{R}_c{C}.png      native-resolution tiles when the game document scrolls
  main_text.txt game_text.txt frame-K_text.txt      innerText per frame
  <frame>_hidden.json/.txt hidden text: computed-style hidden, aria-hidden, comments, alt/title, textContent-only
  <frame>_aria.yaml        ARIA snapshot
  <frame>_ui.json          links, buttons, forms, file inputs, images
  <frame>_canvas-K.png     every canvas (toDataURL)
  <frame>.html             raw HTML
  index.json               summary
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path

from playwright.async_api import Frame, Page

from . import common as C
from .conn import find_game_frame

# Runs inside each frame. Returns everything except screenshots.
_SCAN_JS = r"""
() => {
  const MAXT = 2000;
  const out = {url: location.href, title: document.title, hidden: [], comments: [], attrs: [], links: [],
               buttons: [], forms: [], file_inputs: [], images: [], canvases: [], text_only: []};
  const body = document.body || document.documentElement;
  const parseRGB = (s) => { const m = (s || '').match(/rgba?\(([^)]+)\)/); if (!m) return null;
    const p = m[1].split(/[ ,\/]+/).filter(Boolean).map(Number); return {r: p[0], g: p[1], b: p[2], a: p.length > 3 ? p[3] : 1}; };
  const bgOf = (el) => { for (let e = el; e && e.nodeType === 1; e = e.parentElement) {
      const c = parseRGB(getComputedStyle(e).backgroundColor); if (c && c.a > 0.5) return c; }
    return {r: 255, g: 255, b: 255, a: 1}; };
  const near = (a, b) => a && b && Math.abs(a.r - b.r) + Math.abs(a.g - b.g) + Math.abs(a.b - b.b) < 24;
  const pathOf = (el) => { const parts = []; for (let e = el; e && e.nodeType === 1 && parts.length < 6; e = e.parentElement) {
      let s = e.tagName.toLowerCase(); if (e.id) { s += '#' + e.id; parts.unshift(s); break; }
      if (e.classList.length) s += '.' + [...e.classList].slice(0, 2).join('.'); parts.unshift(s); } return parts.join(' > '); };
  const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'SVG', 'PATH']);
  const own = (el) => { let t = ''; for (const n of el.childNodes) if (n.nodeType === 3) t += n.nodeValue; return t.replace(/\s+/g, ' ').trim(); };
  const visible = (el) => el.checkVisibility ? el.checkVisibility({opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true})
                                             : !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const all = body.querySelectorAll('*');
  for (const el of all) {
    if (SKIP.has(el.tagName.toUpperCase())) continue;
    const t = own(el);
    for (const a of ['alt', 'title', 'aria-label', 'aria-description', 'placeholder', 'data-tooltip']) {
      const v = el.getAttribute && el.getAttribute(a); if (v && v.trim()) out.attrs.push({attr: a, value: v.slice(0, MAXT), tag: el.tagName.toLowerCase(), path: pathOf(el)});
    }
    if (!t) continue;
    const cs = getComputedStyle(el); const reasons = [];
    if (!visible(el)) reasons.push('not-rendered');
    if (cs.display === 'none') reasons.push('display:none');
    if (cs.visibility === 'hidden' || cs.visibility === 'collapse') reasons.push('visibility:' + cs.visibility);
    if (parseFloat(cs.opacity) < 0.05) reasons.push('opacity:' + cs.opacity);
    if (parseFloat(cs.fontSize) < 4) reasons.push('font-size:' + cs.fontSize);
    const fg = parseRGB(cs.color); if (fg && fg.a < 0.05) reasons.push('transparent-text');
    if (fg && near(fg, bgOf(el))) reasons.push('color==background');
    if (el.closest('[aria-hidden="true"]')) reasons.push('aria-hidden');
    const r = el.getBoundingClientRect();
    if (r.right < -100 || r.bottom < -100 || r.left > document.documentElement.scrollWidth + 100) reasons.push('offscreen');
    if ((r.width <= 1 || r.height <= 1) && !reasons.includes('not-rendered')) reasons.push('size<=1px');
    if (cs.clipPath && cs.clipPath !== 'none' && /inset\(50%|circle\(0/.test(cs.clipPath)) reasons.push('clip-path');
    if (cs.textIndent && Math.abs(parseFloat(cs.textIndent)) > 999) reasons.push('text-indent');
    if (reasons.length) out.hidden.push({reasons, text: t.slice(0, MAXT), tag: el.tagName.toLowerCase(), path: pathOf(el)});
  }
  const tw = document.createTreeWalker(document.documentElement, NodeFilter.SHOW_COMMENT);
  for (let n = tw.nextNode(); n; n = tw.nextNode()) { const v = n.nodeValue.trim(); if (v) out.comments.push(v.slice(0, MAXT)); }
  // textContent-only chunks: text nodes whose content does not appear in innerText at all
  const inner = (body.innerText || '').replace(/\s+/g, ' ');
  const tw2 = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
  const seen = new Set();
  for (let n = tw2.nextNode(); n; n = tw2.nextNode()) {
    const p = n.parentElement; if (!p || SKIP.has(p.tagName.toUpperCase())) continue;
    const v = n.nodeValue.replace(/\s+/g, ' ').trim(); if (v.length < 2 || seen.has(v)) continue; seen.add(v);
    if (!inner.includes(v)) out.text_only.push(v.slice(0, MAXT));
  }
  for (const a of document.querySelectorAll('a[href]')) out.links.push({href: a.href, text: (a.innerText || a.textContent || '').trim().slice(0, 200), download: a.getAttribute('download')});
  for (const b of document.querySelectorAll('button, [role=button], input[type=button], input[type=submit]'))
    out.buttons.push({text: (b.innerText || b.value || b.getAttribute('aria-label') || '').trim().slice(0, 200), disabled: !!b.disabled, visible: visible(b), path: pathOf(b)});
  for (const f of document.querySelectorAll('form'))
    out.forms.push({action: f.action, method: f.method, path: pathOf(f), inputs: [...f.querySelectorAll('input,select,textarea')].map(i => ({name: i.name, type: i.type, id: i.id}))});
  for (const i of document.querySelectorAll('input[type=file]')) {
    const box = i.closest('form, section, .card, li, tr, div');
    out.file_inputs.push({name: i.name, id: i.id, accept: i.accept, multiple: i.multiple, path: pathOf(i),
                          context: box ? (box.innerText || '').trim().slice(0, 300) : ''});
  }
  for (const im of document.querySelectorAll('img')) out.images.push({src: im.currentSrc || im.src, alt: im.alt, w: im.naturalWidth, h: im.naturalHeight});
  let k = 0;
  for (const c of document.querySelectorAll('canvas')) {
    const item = {i: k++, w: c.width, h: c.height, path: pathOf(c)};
    try { item.png = c.toDataURL('image/png'); } catch (e) { item.error = String(e); }
    out.canvases.push(item);
  }
  const se = document.scrollingElement || document.documentElement;
  out.scroll = {sw: se.scrollWidth, sh: se.scrollHeight, cw: se.clientWidth, ch: innerHeight, x: scrollX, y: scrollY};
  out.inner_text = body.innerText || '';
  return out;
}
"""


def _frame_label(page: Page, fr: Frame, game: Frame | None, idx: int) -> str:
    if fr == page.main_frame:
        return "main"
    if game is not None and fr == game:
        return "game"
    return f"frame-{idx}"


async def _tiles(page: Page, game: Frame, out: Path, scroll: dict) -> list[str]:
    """Native-resolution tiles of a scrolling game document via iframe element screenshots."""
    sw, sh, cw, ch = (int(scroll.get(k) or 0) for k in ("sw", "sh", "cw", "ch"))
    if not cw or not ch or (sh <= ch + 2 and sw <= cw + 2):
        return []
    el = await game.frame_element()
    tdir = out / "tiles"
    tdir.mkdir(exist_ok=True)
    names = []
    x0, y0 = scroll.get("x", 0), scroll.get("y", 0)
    try:
        for r, y in enumerate(range(0, max(sh, 1), ch)):
            for c, x in enumerate(range(0, max(sw, 1), cw)):
                if len(names) >= 60:
                    break
                await game.evaluate("([x, y]) => window.scrollTo(x, y)", [x, y])
                await asyncio.sleep(0.25)
                p = tdir / f"r{r:02d}_c{c:02d}.png"
                await el.screenshot(path=str(p))
                names.append(str(p.relative_to(out)))
    finally:
        await game.evaluate("([x, y]) => window.scrollTo(x, y)", [x0, y0])
    return names


async def snap(page: Page, out: Path, game: Frame | None = None) -> dict:
    """Capture everything visible and hidden in `page` (all frames) into `out`."""
    out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    if game is None:
        game = await find_game_frame(page)
    index: dict = {"url": page.url, "at": C.now_iso(), "frames": [], "errors": []}

    # Screenshots first (the state the human sees).
    try:
        dims = await page.evaluate("() => [document.documentElement.scrollHeight, innerHeight]")
        await page.screenshot(path=str(out / "page.png"), full_page=bool(dims[0] > dims[1] + 2), timeout=20000)
        index["page_png"] = "page.png"
    except Exception as exc:  # noqa: BLE001
        index["errors"].append(f"page screenshot: {exc}")
    if game is not None:
        try:
            el = await game.frame_element()
            await el.screenshot(path=str(out / "game.png"), timeout=20000)
            index["game_png"] = "game.png"
        except Exception as exc:  # noqa: BLE001
            index["errors"].append(f"game screenshot: {exc}")

    for idx, fr in enumerate(page.frames):
        if fr.is_detached():
            continue
        label = _frame_label(page, fr, game, idx)
        info = {"label": label, "url": fr.url, "name": fr.name}
        try:
            data = await asyncio.wait_for(fr.evaluate(_SCAN_JS), 30)
        except Exception as exc:  # noqa: BLE001
            info["error"] = str(exc)[:300]
            index["frames"].append(info)
            continue
        (out / f"{label}_text.txt").write_text(data.pop("inner_text"), encoding="utf-8")
        canv = data.pop("canvases")
        for c in canv:
            png = c.pop("png", None)
            if png and png.startswith("data:image/png;base64,"):
                name = f"{label}_canvas-{c['i']}.png"
                (out / name).write_bytes(base64.b64decode(png.split(",", 1)[1]))
                c["file"] = name
        hidden = {k: data.pop(k) for k in ("hidden", "comments", "attrs", "text_only")}
        (out / f"{label}_hidden.json").write_text(json.dumps(hidden, ensure_ascii=False, indent=1), encoding="utf-8")
        lines = [f"# hidden text in {label} ({fr.url})"]
        for h in hidden["hidden"]:
            lines.append(f"[{','.join(h['reasons'])}] {h['path']}: {h['text']}")
        lines += [f"[comment] {c}" for c in hidden["comments"]]
        lines += [f"[textContent-only] {t}" for t in hidden["text_only"]]
        lines += [f"[{a['attr']}] {a['path']}: {a['value']}" for a in hidden["attrs"]]
        (out / f"{label}_hidden.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        data["canvases"] = canv
        scroll = data.pop("scroll")
        (out / f"{label}_ui.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        try:
            aria = await asyncio.wait_for(fr.locator("body").aria_snapshot(), 20)
            (out / f"{label}_aria.yaml").write_text(aria, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            info["aria_error"] = str(exc)[:200]
        try:
            (out / f"{label}.html").write_text(C.redact_text(await fr.content()), encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            info["html_error"] = str(exc)[:200]
        if label == "game":
            try:
                info["tiles"] = await _tiles(page, fr, out, scroll)
            except Exception as exc:  # noqa: BLE001
                index["errors"].append(f"tiles: {exc}")
        info.update(n_hidden=len(hidden["hidden"]), n_comments=len(hidden["comments"]),
                    n_text_only=len(hidden["text_only"]), n_canvas=len(canv),
                    n_file_inputs=len(data["file_inputs"]), n_buttons=len(data["buttons"]), scroll=scroll)
        index["frames"].append(info)
    index["seconds"] = round(time.time() - t0, 2)
    (out / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=1), encoding="utf-8")
    return index


def snap_dir(level: int | None, out: str | None = None) -> Path:
    if out:
        return Path(out)
    ts = time.strftime("%H%M%S")
    base = (C.level_dir(level) / "raw" / "snaps") if level else (C.CAPTURE / "snaps")
    d = base / ts
    k = 1
    while d.exists():
        d = base / f"{ts}-{k}"
        k += 1
    return d


def summarize(index: dict, out: Path) -> str:
    lines = [f"snap → {C.rel(out)}  ({index.get('seconds')}s)"]
    for f in index["frames"]:
        if "error" in f:
            lines.append(f"  {f['label']:8s} ERROR {f['error'][:120]}")
            continue
        lines.append(f"  {f['label']:8s} {f['url'][:90]}  hidden={f['n_hidden']} comments={f['n_comments']} "
                     f"textContent-only={f['n_text_only']} canvas={f['n_canvas']} file_inputs={f['n_file_inputs']}"
                     + (f" tiles={len(f['tiles'])}" if f.get("tiles") else ""))
    for e in index.get("errors", []):
        lines.append(f"  ! {e[:200]}")
    return "\n".join(lines)
