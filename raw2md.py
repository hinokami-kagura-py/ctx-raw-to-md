"""スキル2: 指定フォルダの Raw ファイルのうち、まだ Markdown が無いものだけを OKF Markdown にする。

出力先は「同じ相対パス・同じベースネーム + .md」。
例: raw/小説/PMAI/Vol 1/draft.docx → md/小説/PMAI/Vol 1/draft.md
すでに出力先に .md があるファイルは触らない（再変換しない）。

変換方法:
  .md/.txt など          → 本文をそのまま使い、OKF frontmatter を付ける
  .py/.json/.csv など    → コードブロックで包む
  .pdf/.docx/.pptx/.xlsx/.html/.epub → markitdown（文字が取れない PDF は yomitoku で OCR）
  画像                   → yomitoku で OCR
  音声・動画             → Whisper で文字起こし（GPU ロックを取ってから）
  .eml/.msg              → メールとして整形
  （targets[].html を設定したフォルダは、md から図入りの HTML も作る → md2html.py）

使い方:
  python raw2md.py              # config.yaml の targets を処理
  python raw2md.py --dry-run    # 何を変換するかだけ表示
  python raw2md.py --src D:\\some\\folder --out ~/.claude/docs/md/some   # 一時的に別フォルダを処理
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from ctxcommon import expand, iso, load_config, load_state, match_any, run_log, save_state  # noqa: E402
import mailparse  # noqa: E402
import md2html  # noqa: E402
import okf  # noqa: E402

PRODUCER = "context-ecosystem-raw2md/0.1"

TEXT_EXT = {".md", ".markdown", ".txt", ".log", ".text"}
CODE_EXT = {".py": "python", ".js": "javascript", ".ts": "typescript", ".ps1": "powershell", ".sh": "bash",
            ".bat": "bat", ".cmd": "bat", ".sql": "sql", ".json": "json", ".yaml": "yaml", ".yml": "yaml",
            ".toml": "toml", ".ini": "ini", ".csv": "csv", ".tsv": "tsv", ".xml": "xml", ".c": "c", ".cpp": "cpp",
            ".h": "c", ".java": "java", ".go": "go", ".rs": "rust", ".rb": "ruby", ".v": "verilog",
            ".sv": "systemverilog", ".tcl": "tcl", ".sdc": "tcl", ".upf": "tcl"}
DOC_EXT = {".pdf": "Document", ".docx": "Document", ".doc": "Document", ".pptx": "Presentation",
           ".xlsx": "Spreadsheet", ".xls": "Spreadsheet", ".html": "Web Page", ".htm": "Web Page",
           ".epub": "Book", ".rtf": "Document"}
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff", ".gif"}
AV_EXT = {".mp3", ".m4a", ".wav", ".flac", ".ogg", ".aac", ".wma", ".mp4", ".mov", ".mkv", ".webm", ".avi"}
MAIL_EXT = {".eml", ".msg"}
IGNORE_NAMES = {"desktop.ini", "thumbs.db", ".ds_store"}

KIND_JA = {"Note": "メモ", "Source Code": "コード", "Document": "文書", "Presentation": "スライド",
           "Spreadsheet": "表", "Web Page": "Web ページ", "Book": "書籍", "Transcript": "文字起こし",
           "Image Text": "画像の文字", "Email": "メール"}


def read_text(p: Path) -> str:
    raw = p.read_bytes()
    for enc in ("utf-8-sig", "cp932", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


# ------------------------------------------------------------------ 変換器
class Converters:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self._md = None
        self._whisper = None
        self._gpu = None

    def markitdown(self, p: Path) -> tuple[str, str | None]:
        if self._md is None:
            from markitdown import MarkItDown  # type: ignore

            self._md = MarkItDown()
        r = self._md.convert(str(p))
        return r.text_content or "", getattr(r, "title", None)

    def yomitoku_pdf(self, pdf: Path, out_md: Path, figures: bool = True) -> str:
        """yomitoku の出力を最終パスに直接書かせる（図は <名前>_figures/ に保存され、相対リンクが合う）。
        呼び出し側が frontmatter 付きで上書きする。失敗時は main() が frontmatter の無い残骸を消す。"""
        py, script = self.cfg.get("yomitoku_python"), self.cfg.get("yomitoku_script")
        if not py or not script:
            raise RuntimeError("yomitoku が未設定（config.yaml の yomitoku_python / yomitoku_script）")
        py, script = str(expand(py)), str(expand(script))
        out_md.parent.mkdir(parents=True, exist_ok=True)
        cmd = [py, script, str(pdf), "-o", str(out_md), "--device", "auto", "--ignore-line-break"]
        if not figures:
            cmd.append("--no-figure")
        subprocess.run(cmd, check=True, capture_output=True, timeout=3600)
        return read_text(out_md)

    def pdf(self, p: Path, out_md: Path) -> tuple[str, str]:
        text, _ = self.markitdown(p)
        try:
            import fitz  # type: ignore

            pages = fitz.open(str(p)).page_count
        except Exception:
            pages = 1
        if self.cfg.get("pdf_ocr_fallback", True) and len(text.strip()) < 50 * max(pages, 1):
            with self.gpu():
                return self.yomitoku_pdf(p, out_md), "yomitoku OCR"
        return text, "markitdown"

    def image(self, p: Path, out_md: Path) -> tuple[str, str]:
        import fitz  # type: ignore

        tmp_pdf = out_md.with_name("." + out_md.stem + ".img.tmp.pdf")
        tmp_pdf.parent.mkdir(parents=True, exist_ok=True)
        img = fitz.open(str(p))
        tmp_pdf.write_bytes(img.convert_to_pdf())
        try:
            with self.gpu():
                return self.yomitoku_pdf(tmp_pdf, out_md, figures=False), "yomitoku OCR"
        finally:
            tmp_pdf.unlink(missing_ok=True)

    # GPU は Plaud/Notta の Whisper と共有なのでロックを取る
    def gpu(self):
        conv = self

        class _Ctx:
            def __enter__(self_inner):
                if conv._gpu is None:
                    sys.path.insert(0, str(Path.home() / ".claude" / "scripts"))
                    try:
                        import gpu_lock  # type: ignore

                        conv._gpu = gpu_lock.GpuLock()
                        conv._gpu_mod = gpu_lock
                    except Exception:
                        conv._gpu = False
                if conv._gpu and conv._gpu.held and conv._gpu_mod.REQUEST_PATH.exists():
                    # 他の文字起こし（Plaud など）が GPU を待っている → いったん譲る
                    conv._whisper = None
                    conv._gpu.release()
                    time.sleep(30)
                if conv._gpu and not conv._gpu.held:
                    conv._gpu_mod.request_gpu()
                    deadline = time.time() + 900
                    while not conv._gpu.acquire(wait=False):
                        if time.time() > deadline:
                            raise TimeoutError("GPU ロックを 15 分待っても取れなかった（他の文字起こしが実行中）")
                        time.sleep(10)
                    conv._gpu_mod.clear_request()
                return self_inner

            def __exit__(self_inner, *a):
                return False

        return _Ctx()

    def release_gpu(self):
        self._whisper = None
        if self._gpu:
            self._gpu.release()

    def transcribe(self, p: Path) -> tuple[str, str]:
        with self.gpu():
            if self._whisper is None:
                import torch  # type: ignore
                import whisper  # type: ignore

                dev = "cuda" if torch.cuda.is_available() else "cpu"
                self._whisper = whisper.load_model(self.cfg.get("whisper_model", "small"), device=dev)
            r = self._whisper.transcribe(str(p), language=self.cfg.get("whisper_language", "ja"))
        lines = []
        for seg in r.get("segments") or []:
            s = int(seg.get("start", 0))
            lines.append(f"[{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}] {seg.get('text', '').strip()}")
        text = "\n".join(lines) or (r.get("text") or "").strip() or "（音声が検出されなかった）"
        return text, f"whisper {self.cfg.get('whisper_model', 'small')}"


# ------------------------------------------------------------------ 1 ファイル
def classify(p: Path) -> str | None:
    e = p.suffix.lower()
    if e in TEXT_EXT:
        return "text"
    if e in MAIL_EXT:
        return "mail"
    if e in DOC_EXT:
        return "doc"
    if e in CODE_EXT:
        return "code"
    if e in IMG_EXT:
        return "image"
    if e in AV_EXT:
        return "av"
    return None


def convert(p: Path, out_md: Path, conv: Converters, root: Path, rel: str) -> tuple[dict, str]:
    kind = classify(p)
    ext = p.suffix.lower()
    title = p.stem
    converter = "text"
    ctype = "Note"
    fm_extra: dict = {}
    if kind == "text":
        text = read_text(p)
        old_fm, body = okf.split_frontmatter(text)[:2]
        if old_fm:  # 既に frontmatter がある .md はそれを引き継ぐ
            fm_extra = {k: v for k, v in old_fm.items() if k not in ("generated",)}
            text = body
        m = re.search(r"^#\s+(.+)$", text, re.M)
        title = (m.group(1).strip() if m else None) or title
        content = text
    elif kind == "code":
        ctype = "Source Code"
        content = f"```{CODE_EXT[ext]}\n{read_text(p).rstrip()}\n```"
    elif kind == "doc":
        ctype = DOC_EXT[ext]
        if ext == ".pdf":
            content, converter = conv.pdf(p, out_md)
        else:
            content, t = conv.markitdown(p)
            converter = "markitdown"
            title = t or title
    elif kind == "image":
        ctype = "Image Text"
        content, converter = conv.image(p, out_md)
    elif kind == "av":
        ctype = "Transcript"
        content, converter = conv.transcribe(p)
    elif kind == "mail":
        m = mailparse.parse_eml(p) if ext == ".eml" else mailparse.parse_msg(p)
        fm, body = mailparse.render_thread(
            [m], mailbox="file", my_addresses=[], body_limit=0, thread_id=m["id"],
            resource=okf.bundle_ref(root, p), producer=PRODUCER)
        fm["x-ctx-source-path"] = str(p)
        return fm, body
    else:
        raise ValueError("未対応の形式")

    st = p.stat()
    ref = okf.bundle_ref(root, p)
    first = okf.one_line(re.sub(r"[#>*`\[\]|]", " ", content), 60)
    fm = {
        "type": fm_extra.pop("type", None) or ctype,
        "title": fm_extra.pop("title", None) or title,
        "description": fm_extra.pop("description", None)
        or f"{KIND_JA.get(ctype, '資料')}「{okf.one_line(title, 50)}」の Markdown 版（冒頭: {first}）。",
        "resource": ref,
        "tags": [ext.lstrip("."), rel.split("/")[0] if "/" in rel else "raw"],
        "sources": [{"id": "src", "resource": ref, "title": p.name, "last_modified": iso(st.st_mtime)}],
        "generated": {"by": PRODUCER, "at": iso()},
        "x-ctx-source-path": str(p),
        "x-ctx-source-size": st.st_size,
        "x-ctx-converter": converter,
    }
    for k, v in fm_extra.items():
        fm.setdefault(k, v)
    body = content.strip()
    if not body.lstrip().startswith("#"):
        body = f"# {title}\n\n{body}"
    return fm, body


def out_path_for(p: Path, src: Path, out: Path) -> Path:
    rel_dir = p.parent.relative_to(src)
    cand = out / rel_dir / (p.stem + ".md")
    if cand.exists():
        fm, _ = okf.read_concept(cand)
        owner = (fm or {}).get("x-ctx-source-path")
        if owner and Path(owner) != p:  # 同じベースネームの別ファイルが先に変換済み
            return out / rel_dir / (p.name + ".md")
    return cand


def has_sibling_transcript(p: Path) -> bool:
    for q in p.parent.glob(p.stem + "*"):
        if q != p and q.suffix.lower() in (".md", ".txt") and q.name.startswith(p.stem):
            return True
    return False


# ------------------------------------------------------------------ main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--src")
    ap.add_argument("--out")
    ap.add_argument("--max-files", type=int)
    ap.add_argument("--budget-minutes", type=float)
    ap.add_argument("--only", choices=["text", "code", "doc", "image", "av", "mail"], help="この種類だけ処理する")
    args = ap.parse_args()

    cfg = load_config()
    rc = cfg.get("raw2md", {})
    root = cfg["_root"]
    targets = [{"src": args.src, "out": args.out, "exclude": []}] if args.src else rc.get("targets", [])
    max_files = args.max_files or rc.get("max_files_per_run", 300)
    budget = (args.budget_minutes if args.budget_minutes is not None else rc.get("budget_minutes", 50)) * 60
    state = load_state("raw2md")
    failed = state.setdefault("failed", {})
    conv = Converters(rc)
    t0 = time.time()
    done, errors, pending_left, skipped = [], [], 0, {"exists": 0, "excluded": 0, "unsupported": 0, "sibling": 0}
    touched: dict[Path, list[str]] = {}
    unsupported_ext: dict[str, int] = {}
    html_done: list[str] = []

    with run_log("ctx-raw2md") as log:
        for tg in targets:
            src = expand(tg["src"])
            out = expand(tg.get("out") or str(src.parent / "md"))
            excl = tg.get("exclude") or []
            if not src.is_dir():
                errors.append(f"フォルダが無い: {src}")
                continue
            files = sorted((p for p in src.rglob("*") if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
            for p in files:
                rel = p.relative_to(src).as_posix()
                if any(part.startswith(".") for part in p.relative_to(src).parts) or p.name.lower() in IGNORE_NAMES \
                        or p.name.startswith("~$") or "_figures/" in rel:
                    continue
                if match_any(rel, excl):
                    skipped["excluded"] += 1
                    continue
                kind = classify(p)
                if kind is None:
                    skipped["unsupported"] += 1
                    unsupported_ext[p.suffix.lower() or "(拡張子なし)"] = unsupported_ext.get(p.suffix.lower() or "(拡張子なし)", 0) + 1
                    continue
                if args.only and kind != args.only:
                    continue
                if kind == "text" and not rc.get("wrap_markdown", True):
                    continue
                if kind == "image" and not rc.get("ocr_images", True):
                    continue
                out_md = out_path_for(p, src, out)
                if out_md.exists():
                    skipped["exists"] += 1
                    continue
                if kind == "av" and rc.get("skip_sibling_transcript", True) and has_sibling_transcript(p):
                    skipped["sibling"] += 1
                    continue
                key = str(p)
                f = failed.get(key)
                if f and f.get("mtime") == p.stat().st_mtime and f.get("count", 0) >= 2:
                    continue  # 2回失敗したものは、ファイルが更新されるまで再挑戦しない
                if len(done) >= max_files or time.time() - t0 > budget:
                    pending_left += 1
                    continue
                if args.dry_run:
                    print(f"[変換予定:{kind}] {rel} -> {out_md}")
                    done.append(out_md)
                    continue
                try:
                    fm, body = convert(p, out_md, conv, root, rel)
                    okf.write_concept(out_md, fm, body)
                    failed.pop(key, None)
                    done.append(out_md)
                    touched.setdefault(out_md.parent, []).append(
                        f"**Creation** [{okf.one_line(str(fm.get('title')), 60)}]"
                        f"({okf.rel_link(out, out_md)}) - {fm.get('x-ctx-converter', '')} で変換")
                    print(f"[変換:{kind}] {rel}")
                except Exception as e:  # 1ファイルの失敗で全体を止めない
                    if out_md.exists() and okf.read_concept(out_md)[0] is None:
                        out_md.unlink()  # OCR 途中の残骸（frontmatter なし）は消して次回やり直せるようにする
                    cnt = (f or {}).get("count", 0) + 1 if f and f.get("mtime") == p.stat().st_mtime else 1
                    failed[key] = {"mtime": p.stat().st_mtime, "count": cnt, "error": str(e)[:300]}
                    errors.append(f"{rel}: {e}")
                    print(f"[失敗] {rel}: {e}")
            if touched and not args.dry_run:
                entries = [e for v in touched.values() for e in v]
                okf.append_log(out, entries, title="Markdown 変換ログ")
            # 人が読む HTML（図入り）。md より古い・無いものだけ作る（既存分の後追い作成も兼ねる）
            for hc in ([] if args.dry_run else (tg.get("html") or [])):
                hout = expand(hc["out"])
                for md in sorted(out.glob(hc["glob"])):
                    if md.name in okf.RESERVED or md.name.startswith("."):
                        continue
                    hp = hout / md.relative_to(out).with_suffix(".html")
                    if hp.exists() and hp.stat().st_mtime >= md.stat().st_mtime:
                        continue
                    try:
                        r = md2html.render(md, hp, kindle=bool(hc.get("kindle")))
                        html_done.append(str(hp))
                        print(f"[HTML] {md.relative_to(out).as_posix()} (図 {r['images']})")
                    except Exception as e:
                        errors.append(f"HTML {md.name}: {e}")
                        print(f"[HTML失敗] {md.name}: {e}")
        conv.release_gpu()
        if not args.dry_run:
            save_state("raw2md", state)
            if touched:
                okf.refresh_bundle(cfg, touched.keys())
        log.metric("converted", len(done))
        log.metric("errors", len(errors))
        if errors:
            log.warn(f"{len(errors)} 件失敗")
        log.set_summary(f"{len(done)} 件変換、残り {pending_left} 件")

    print("\n=== 結果 ===")
    print(json.dumps({
        "converted": len(done), "remaining": pending_left, "errors": len(errors),
        "skipped": skipped, "unsupported_ext": unsupported_ext, "dry_run": args.dry_run,
        "new_files": [str(x) for x in done[:30]],
        "html_files": html_done[:30],
    }, ensure_ascii=False, indent=1))
    for e in errors[:20]:
        print("  失敗:", e)
    return 0


if __name__ == "__main__":
    sys.exit(main())
