"""OKF Markdown（yomitoku の OCR 結果など）を、人が読むための HTML にする。

- 図（<名前>_figures/*.png）は base64 で埋め込み、HTML 1ファイルで持ち運べるようにする。
- --kindle のときは Kindle 画面キャプチャ由来のノイズを掃除する:
  「ページ30/329 ·8%」「Location 1 of 3622 . 0%」などの進捗表示、毎ページ先頭に出る柱（書名）、
  画面の切れ目（---）で途切れた段落のつなぎ直し。
- 元の md は書き換えない（AI 用の md と人用の HTML を分ける）。

使い方:
  python md2html.py <md> <html> [--kindle]
  raw2md.py からは config.yaml の raw2md.targets[].html で呼ばれる。
"""
from __future__ import annotations

import argparse
import base64
import html
import mimetypes
import re
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import okf  # noqa: E402

PROGRESS_RE = re.compile(
    r"^\s*(ページ\s*\S?\d+\s*/\s*\d+\s*[·・.]?\s*\d+\s*%|Location\s+\d+\s+of\s+\d+\s*[.·・]?\s*\d+\s*%|位置No\.?\s*\d+.*%)\s*$",
    re.I)
PROGRESS_TAIL_RE = re.compile(
    r"\s*(ページ\s*\d+\s*/\s*\d+\s*[·・.]?\s*\d+\s*%|Location\s+\d+\s+of\s+\d+\s*[.·・]?\s*\d+\s*%)\s*$", re.I)
IMG_RE = re.compile(r'<img\s+src="([^"]+)"[^>]*>(?:<br>)?')
SENT_END = tuple("。．.!?！？」』）)】:：")


def _norm(line: str) -> str:
    return re.sub(r"^#+\s*", "", line).strip()


def kindle_clean(body: str) -> str:
    chunks = re.split(r"\n-{3,}\n", body)
    # 毎ページ先頭に出る柱（書名など）: 各ページの1行目のうち、何度も繰り返されるもの
    firsts = Counter()
    for c in chunks:
        lines = [l for l in c.splitlines() if l.strip()]
        if lines:
            firsts[_norm(lines[0])] += 1
    headers = {t for t, n in firsts.items() if t and n >= max(5, len(chunks) * 0.15)}

    cleaned: list[str] = []
    for c in chunks:
        out = []
        for line in c.splitlines():
            if PROGRESS_RE.match(line) or (line.strip() and _norm(line) in headers):
                continue
            out.append(PROGRESS_TAIL_RE.sub("", line))
        text = "\n".join(out).strip()
        if text:
            cleaned.append(text)

    # 画面の切れ目で途切れた段落をつなぐ
    merged: list[str] = []
    for c in cleaned:
        if merged:
            prev_last = merged[-1].rstrip().splitlines()[-1].strip()
            first = c.lstrip().splitlines()[0].strip()
            plain = lambda s: s and not re.match(r"^(#|<|\||[-*+] |\d+\.\s|!\[|```)", s)  # noqa: E731
            if plain(prev_last) and plain(first) and not prev_last.endswith(SENT_END):
                merged[-1] = merged[-1].rstrip() + c.lstrip()
                continue
        merged.append(c)
    return "\n\n".join(merged)


def embed_images(body: str, base: Path) -> tuple[str, int]:
    n = 0

    def rep(m: re.Match) -> str:
        nonlocal n
        src = m.group(1)
        p = (base / src)
        if not p.is_file():
            return m.group(0)
        mime = mimetypes.guess_type(p.name)[0] or "image/png"
        data = base64.b64encode(p.read_bytes()).decode()
        n += 1
        return (f'\n\n<figure><img src="data:{mime};base64,{data}" alt="{html.escape(p.stem)}" '
                f'loading="lazy" title="クリックで拡大"></figure>\n\n')

    return IMG_RE.sub(rep, body), n


CSS = """
:root{--bg:#fbfaf7;--fg:#222;--muted:#6b6b6b;--line:#e4e1da;--accent:#2f5d8a;--card:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#1b1c1e;--fg:#e6e4df;--muted:#9a978f;--line:#34363a;--accent:#8fb8e0;--card:#232427}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font-family:"Yu Gothic UI","Hiragino Sans","Noto Sans JP",sans-serif;line-height:1.9;font-size:17px}
main{max-width:46em;margin:0 auto;padding:24px 16px 80px}
header.doc{border-bottom:1px solid var(--line);margin-bottom:28px;padding-bottom:16px}
header.doc h1{font-size:1.7em;line-height:1.4;margin:0 0 8px}
header.doc p{color:var(--muted);margin:4px 0;font-size:.9em}
h1,h2,h3,h4{line-height:1.5;margin:1.8em 0 .6em}
main h1{font-size:1.35em;border-left:4px solid var(--accent);padding-left:10px}
main h2{font-size:1.2em}
p{margin:.9em 0}
figure{margin:1.6em 0;text-align:center}
figure img{max-width:100%;height:auto;background:#fff;border:1px solid var(--line);border-radius:6px;padding:6px}
table{border-collapse:collapse;margin:1em 0;display:block;overflow-x:auto;font-size:.9em}
td,th{border:1px solid var(--line);padding:4px 8px}
details.toc{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:8px 14px;margin-bottom:24px;font-size:.9em}
details.toc ol{max-height:60vh;overflow:auto;padding-left:1.4em;margin:.5em 0}
details.toc a{color:var(--accent);text-decoration:none}
a{color:var(--accent)}
figure img{cursor:zoom-in}
#zoom{position:fixed;inset:0;background:rgba(0,0,0,.85);display:none;align-items:center;justify-content:center;z-index:9;cursor:zoom-out;padding:12px}
#zoom.on{display:flex}
#zoom img{max-width:100%;max-height:100%;background:#fff;border-radius:4px}
"""

JS = """<div id="zoom"><img alt=""></div><script>
const z=document.getElementById('zoom'),zi=z.querySelector('img');
document.addEventListener('click',e=>{const t=e.target;
 if(t.matches('figure img')){zi.src=t.src;z.classList.add('on')}else if(z.contains(t)){z.classList.remove('on')}});
document.addEventListener('keydown',e=>{if(e.key==='Escape')z.classList.remove('on')});
</script>"""


def render(md_path: Path, html_path: Path, kindle: bool = False) -> dict:
    import markdown  # type: ignore

    fm, body = okf.read_concept(md_path)
    fm = fm or {}
    title = str(fm.get("title") or md_path.stem)
    if kindle:
        body = kindle_clean(body)
    body = re.sub(r"^#\s+" + re.escape(title) + r"\s*$", "", body, count=1, flags=re.M)  # 先頭の書名見出しは header に出す
    body, n_img = embed_images(body, md_path.parent)
    md = markdown.Markdown(extensions=["tables", "toc", "sane_lists"], extension_configs={"toc": {"toc_depth": "1-2"}})
    content = md.convert(body)
    toc_items = []

    def walk(tokens):
        for t in tokens:
            toc_items.append(f'<li><a href="#{t["id"]}">{html.escape(t["name"])}</a></li>')
            walk(t.get("children", []))

    walk(getattr(md, "toc_tokens", []))
    toc = (f'<details class="toc"><summary>見出し一覧（{len(toc_items)}）</summary><ol>{"".join(toc_items)}</ol></details>'
           if toc_items else "")
    src = fm.get("x-ctx-source-path", "")
    meta = []
    if fm.get("description"):
        meta.append(f"<p>{html.escape(str(fm['description']))}</p>")
    if src:
        meta.append(f'<p>元ファイル: <a href="{Path(src).as_uri()}">{html.escape(Path(src).name)}</a>'
                    f'　／　AI 用 Markdown: <a href="{md_path.resolve().as_uri()}">{html.escape(md_path.name)}</a>'
                    f'　／　変換: {html.escape(str(fm.get("x-ctx-converter", "")))}（OCR のため誤字あり）</p>')
    doc = f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)}</title><style>{CSS}</style></head>
<body><main>
<header class="doc"><h1>{html.escape(title)}</h1>{''.join(meta)}</header>
{toc}
{content}
</main>{JS}</body></html>
"""
    html_path.parent.mkdir(parents=True, exist_ok=True)
    html_path.write_text(doc, encoding="utf-8")
    return {"html": str(html_path), "images": n_img, "headings": len(toc_items), "bytes": len(doc.encode())}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("md")
    ap.add_argument("html")
    ap.add_argument("--kindle", action="store_true")
    a = ap.parse_args()
    print(render(Path(a.md), Path(a.html), a.kindle))
    return 0


if __name__ == "__main__":
    sys.exit(main())
