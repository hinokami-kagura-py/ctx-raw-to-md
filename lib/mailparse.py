"""メール（.eml / .msg / Gmail コネクタの JSON）を共通形式にして OKF Markdown にする。"""
from __future__ import annotations

import email
import email.policy
import email.utils
import re
from pathlib import Path
from typing import Any

import okf
from ctxcommon import iso, parse_iso

# 返信の引用履歴が始まる行（ここから下は前のメールの引用なので落とす）
_QUOTE_START = re.compile(
    r"^(-{2,}\s*Original Message\s*-{2,}|-{2,}\s*元のメッセージ\s*-{2,}|_{10,}|"
    r"On .{5,200} wrote:|.{0,80}\d{4}年\d{1,2}月\d{1,2}日.{0,60}(のメッセージ|wrote|書きました).*|"
    r"(From|差出人|送信者)\s*[:：].{3,}\s*$)",
    re.I,
)


def html_to_text(html: str) -> str:
    try:
        from bs4 import BeautifulSoup  # type: ignore

        soup = BeautifulSoup(html, "html.parser")
        for t in soup(["script", "style", "head"]):
            t.decompose()
        text = soup.get_text("\n")
    except Exception:
        text = re.sub(r"<[^>]+>", " ", html)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def strip_quoted(body: str, limit: int) -> str:
    """引用履歴（> 行や「On ... wrote:」以降）を落とし、長すぎれば切る。"""
    out: list[str] = []
    for ln in body.replace("\r\n", "\n").split("\n"):
        if ln.lstrip().startswith(">"):
            continue
        if out and sum(len(x) for x in out) > 40 and _QUOTE_START.match(ln.strip()):
            out.append("（以下、引用履歴を省略）")
            break
        out.append(ln.rstrip())
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
    if limit and len(text) > limit:
        text = text[:limit].rstrip() + f"\n\n（本文が長いため {limit} 文字で省略）"
    return text


def _addr_list(v: Any) -> list[str]:
    if not v:
        return []
    if isinstance(v, list):
        return [str(x) for x in v if x]
    return [f"{n} <{a}>" if n else a for n, a in email.utils.getaddresses([str(v)])]


def parse_eml(path: Path) -> dict:
    with open(path, "rb") as f:
        msg = email.message_from_binary_file(f, policy=email.policy.default)
    body_plain, body_html, atts = None, None, []
    for part in msg.walk():
        if part.is_multipart():
            continue
        disp = part.get_content_disposition()
        fn = part.get_filename()
        if disp == "attachment" or (fn and disp != "inline"):
            atts.append(fn or "(名前なし)")
            continue
        ctype = part.get_content_type()
        try:
            content = part.get_content()
        except Exception:
            payload = part.get_payload(decode=True) or b""
            content = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if ctype == "text/plain" and body_plain is None:
            body_plain = content
        elif ctype == "text/html" and body_html is None:
            body_html = content
    body = body_plain if body_plain and body_plain.strip() else html_to_text(body_html or "")
    try:
        date = iso(email.utils.parsedate_to_datetime(str(msg.get("Date"))))
    except Exception:
        date = iso(path.stat().st_mtime)
    return {
        "id": str(msg.get("Message-ID") or path.name).strip("<>"),
        "date": date,
        "from": str(msg.get("From") or ""),
        "to": _addr_list(msg.get("To")),
        "cc": _addr_list(msg.get("Cc")),
        "subject": str(msg.get("Subject") or "(件名なし)"),
        "body": body or "",
        "attachments": atts,
        "labels": [],
    }


def parse_msg(path: Path) -> dict:
    """Outlook の .msg。extract_msg があれば使う。無ければ markitdown に任せる。"""
    try:
        import extract_msg  # type: ignore

        m = extract_msg.Message(str(path))
        try:
            d = parse_iso(str(m.date)) if m.date else None
        except Exception:
            d = None
        return {
            "id": (m.messageId or path.name).strip("<>"), "date": iso(d) if d else iso(path.stat().st_mtime),
            "from": m.sender or "", "to": _addr_list(m.to), "cc": _addr_list(m.cc),
            "subject": m.subject or "(件名なし)", "body": m.body or html_to_text(m.htmlBody or ""),
            "attachments": [a.longFilename or a.shortFilename or "" for a in m.attachments], "labels": [],
        }
    except ImportError:
        from markitdown import MarkItDown  # type: ignore

        r = MarkItDown().convert(str(path))
        return {"id": path.name, "date": iso(path.stat().st_mtime), "from": "", "to": [], "cc": [],
                "subject": r.title or path.stem, "body": r.text_content, "attachments": [], "labels": []}


def from_gmail_json(thread: dict) -> list[dict]:
    """Gmail コネクタ get_thread の結果（htmlBody を除いたもの）→ 共通形式。"""
    msgs = []
    for m in thread.get("messages") or []:
        body = m.get("plaintextBody") or html_to_text(m.get("htmlBody") or "") or m.get("snippet") or ""
        atts = [a.get("filename") or a.get("name") or "" if isinstance(a, dict) else str(a)
                for a in (m.get("attachments") or [])]
        msgs.append({
            "id": m.get("id", ""), "date": m.get("date") or "", "from": m.get("sender") or m.get("from") or "",
            "to": m.get("toRecipients") or m.get("to") or [], "cc": m.get("ccRecipients") or m.get("cc") or [],
            "subject": m.get("subject") or "(件名なし)", "body": body, "attachments": [a for a in atts if a],
            "labels": m.get("labelIds") or [], "view_url": m.get("viewUrl"),
        })
    return msgs


def is_from_me(m: dict, my_addresses: list[str]) -> bool:
    if "SENT" in (m.get("labels") or []):
        return True
    frm = (m.get("from") or "").lower()
    return any(a.lower() in frm for a in my_addresses or [])


def _fmt_date(s: str) -> str:
    d = parse_iso(s)
    return d.astimezone().strftime("%Y-%m-%d %H:%M") if d else s


def render_thread(msgs: list[dict], *, mailbox: str, my_addresses: list[str], body_limit: int,
                  thread_id: str, resource: str, producer: str) -> tuple[dict, str]:
    msgs = sorted(msgs, key=lambda m: parse_iso(m.get("date") or "") or parse_iso("1970-01-01T00:00:00Z"))
    subject = msgs[0].get("subject") or "(件名なし)"
    subject_clean = re.sub(r"^((re|fw|fwd|転送|返信)\s*[:：]\s*)+", "", subject, flags=re.I).strip() or subject
    people: list[str] = []
    for m in msgs:
        for a in [m.get("from")] + list(m.get("to") or []) + list(m.get("cc") or []):
            if a and a not in people:
                people.append(a)
    mine = [is_from_me(m, my_addresses) for m in msgs]
    first, last = _fmt_date(msgs[0].get("date", "")), _fmt_date(msgs[-1].get("date", ""))
    others = [m.get("from") for m, me in zip(msgs, mine) if not me and m.get("from")]
    counterpart = others[0] if others else (msgs[0].get("to") or ["(宛先なし)"])[0]
    kind = "Email Thread" if len(msgs) > 1 else "Email"
    fm = {
        "type": kind,
        "title": subject_clean,
        "description": okf.one_line(
            f"{okf.one_line(counterpart, 50)} とのメール「{okf.one_line(subject_clean, 50)}」"
            f"{len(msgs)} 通（{first[:10]}〜{last[:10]}）。", 200),
        "resource": resource,
        "tags": ["email", mailbox] + (["sent-by-me"] if any(mine) else []),
        "sources": [{"id": "mail", "resource": resource, "title": subject, "last_modified": msgs[-1].get("date")}],
        "generated": {"by": producer, "at": iso()},
        "x-ctx-mailbox": mailbox,
        "x-ctx-thread-id": thread_id,
        "x-ctx-message-ids": [m.get("id") for m in msgs if m.get("id")],
        "x-ctx-participants": people[:20],
        "x-ctx-from-me": any(mine),
        "x-ctx-first-date": msgs[0].get("date"),
        "x-ctx-last-date": msgs[-1].get("date"),
        "x-ctx-labels": sorted({lb for m in msgs for lb in (m.get("labels") or [])}),
    }
    out = [f"# {subject_clean}", "",
           f"- メールボックス: {mailbox}",
           f"- 期間: {first} 〜 {last}（{len(msgs)} 通）",
           f"- 参加者: {', '.join(okf.one_line(p, 60) for p in people[:8])}" + (" ほか" if len(people) > 8 else ""),
           ""]
    for i, (m, me) in enumerate(zip(msgs, mine), 1):
        who = "本人送信" if me else "受信"
        to = ", ".join(okf.one_line(x, 50) for x in (m.get("to") or [])[:5])
        out.append(f"## {i}. [{who}] {okf.one_line(m.get('from') or '', 60)} → {to}（{_fmt_date(m.get('date', ''))}）")
        out.append("")
        if m.get("subject") and m.get("subject") != subject:
            out.append(f"件名: {m['subject']}")
        if m.get("cc"):
            out.append(f"CC: {', '.join(okf.one_line(x, 50) for x in m['cc'][:8])}")
        if m.get("attachments"):
            out.append(f"添付: {', '.join(m['attachments'])}")
        if m.get("subject") != subject or m.get("cc") or m.get("attachments"):
            out.append("")
        out.append(strip_quoted(m.get("body") or "", body_limit) or "（本文なし）")
        out.append("")
    return fm, "\n".join(out)
