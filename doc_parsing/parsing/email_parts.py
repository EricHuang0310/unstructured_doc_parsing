"""
郵件拆解：.eml（Python email）與 .msg（extract-msg）→ 表頭、本文（HTML / 純文字）、附件

- 附件包含一般附件、內嵌圖片（cid，太小的視為簽名檔 Logo 略過）、郵件內附的郵件（另存為 .eml / .msg）
- 本文 HTML 內的 cid: 圖片換成 data URI，網頁預覽才看得到
"""
import base64
import email
import email.policy
import io
import mimetypes
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

MIN_INLINE_SIDE = 150  # 內嵌圖片短邊小於此像素視為簽名檔 / Logo，不當附件


@dataclass
class Attachment:
    name: str
    data: bytes
    content_type: str = ""
    inline: bool = False
    cid: str = ""             # 內嵌圖片的 Content-ID（本文以 cid: 參照）


@dataclass
class Mail:
    headers: dict[str, str] = field(default_factory=dict)   # 主旨、寄件者、收件者、副本、日期
    html: str = ""                                            # 預覽用：cid 圖片已換成 data URI
    html_raw: str = ""                                        # 解析用：保留 cid: 參照，圖片描述要插回原位置
    text: str = ""
    inline_images: dict[str, tuple[str, bytes]] = field(default_factory=dict)  # cid → (content type, 資料)
    attachments: list[Attachment] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)            # 解析過程的備援說明，顯示在網頁上


def safe_name(name: str, fallback: str) -> str:
    name = Path(str(name or "").replace("\\", "/")).name.strip()
    name = re.sub(r'[\x00-\x1f<>:"|?*]', "_", name)
    return name or fallback


def _ext_for(ct: str) -> str:
    return mimetypes.guess_extension(ct or "") or ".bin"


def big_enough(data: bytes) -> bool:
    try:
        from PIL import Image
        return min(Image.open(io.BytesIO(data)).size) >= MIN_INLINE_SIDE
    except Exception:  # noqa: BLE001
        return False


def _inline_cids(html: str, cids: dict[str, tuple[str, bytes]]) -> str:
    def sub(m):
        cid = m.group(2).strip("<>")
        if cid in cids:
            ct, data = cids[cid]
            return f'{m.group(1)}data:{ct};base64,{base64.b64encode(data).decode()}'
        return m.group(0)
    return re.sub(r'(src=["\']?)cid:([^"\'\s>]+)', sub, html, flags=re.I)


# ---------------------------------------------------------------- .eml

MIME_HEADER = re.compile(rb"^(from|to|subject|date|received|return-path|message-id|mime-version|content-type|"
                         rb"x-[\w-]+|delivered-to|reply-to|cc|sender|thread-\w+)[ \t]*:", re.I | re.M)
TEXT_MAIL_KEYS = {"寄件者": "寄件者", "寄件人": "寄件者", "from": "寄件者", "收件者": "收件者", "收件人": "收件者", "to": "收件者",
                  "副本": "副本", "cc": "副本", "主旨": "主旨", "subject": "主旨", "寄件日期": "日期", "傳送日期": "日期",
                  "日期": "日期", "sent": "日期", "date": "日期"}


def looks_like_mime(data: bytes) -> bool:
    """開頭 50 行內有 RFC 822 標頭（From: / Subject: / MIME-Version: …）才當成 MIME 郵件"""
    head = b"\n".join(data[:20_000].splitlines()[:50])
    return len(MIME_HEADER.findall(head)) >= 2


def read_text_mail(path: Path) -> Mail:
    """不是 MIME 的 .eml：Outlook「另存為純文字」等（2026-11-11 格式測試：RE 信件測試.eml 是 Big5 純文字，
    標準郵件解析器讀不到標頭與本文，結果整份變成「（無本文）」）。開頭的「寄件者:\t…」等行當標頭，其餘是本文"""
    from parsing.generic import decode_text
    text, enc = decode_text(path.read_bytes())
    lines = text.replace("\r\n", "\n").split("\n")
    headers = {"主旨": "", "寄件者": "", "收件者": "", "副本": "", "日期": ""}
    i = 0
    while i < len(lines) and i < 30:
        m = re.match(r"^\s*([^:：\t]{1,8})\s*[:：]\s*(.*)$", lines[i])
        key = TEXT_MAIL_KEYS.get(m.group(1).strip().lower()) if m else None
        if not key:
            break
        headers[key] = m.group(2).strip()
        i += 1
    mail = Mail(headers=headers, text="\n".join(lines[i:]).strip())
    mail.notes.append(f"不是標準郵件格式（MIME），依純文字讀取（原始編碼 {enc}）")
    return mail


def read_eml(path: Path) -> Mail:
    if not looks_like_mime(path.read_bytes()[:20_000]):
        return read_text_mail(path)
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    mail = Mail(headers={k: str(msg.get(h, "") or "") for k, h in
                         (("主旨", "Subject"), ("寄件者", "From"), ("收件者", "To"), ("副本", "Cc"), ("日期", "Date"))})
    html_part = msg.get_body(preferencelist=("html",))
    text_part = msg.get_body(preferencelist=("plain",))
    mail.html = html_part.get_content() if html_part else ""
    mail.text = text_part.get_content() if text_part else ""

    cids = {}
    nested = set()  # 內附郵件裡面的各部分，由內附郵件自己拆，外層不要重複取
    for i, part in enumerate(msg.walk(), 1):
        if id(part) in nested:
            continue
        ct = part.get_content_type()
        if ct == "message/rfc822":
            for sub in part.walk():
                if sub is not part:
                    nested.add(id(sub))
        elif part.is_multipart() or part in (html_part, text_part):
            continue
        cid = (part.get("Content-ID") or "").strip("<> ")
        fname = part.get_filename()
        disp = part.get_content_disposition()
        if ct == "message/rfc822":  # 郵件內附的郵件
            inner = part.get_payload(0) if isinstance(part.get_payload(), list) else part.get_content()
            data = inner.as_bytes() if hasattr(inner, "as_bytes") else bytes(inner)
            subj = str(inner.get("Subject", "") or "") if hasattr(inner, "get") else ""
            default = f"{subj or '附件郵件'}.eml"
            mail.attachments.append(Attachment(safe_name(fname or default, f"附件郵件_{i}.eml"), data, ct))
            continue
        if not fname and disp != "attachment" and not cid:
            continue
        data = part.get_payload(decode=True) or b""
        if cid and ct.startswith("image/"):
            cids[cid] = (ct, data)
        if cid and disp != "attachment" and not fname:
            if ct.startswith("image/") and big_enough(data):
                mail.attachments.append(Attachment(f"內嵌圖片_{i}{_ext_for(ct)}", data, ct, inline=True, cid=cid))
            continue
        mail.attachments.append(Attachment(safe_name(fname, f"附件_{i}{_ext_for(ct)}"), data, ct,
                                           inline=disp == "inline", cid=cid))
    mail.inline_images = cids
    if mail.html:
        mail.html_raw = mail.html
        mail.html = _inline_cids(mail.html, cids)
    return mail


# ---------------------------------------------------------------- .msg（Outlook）

def rtf_to_html(rtf: bytes, work: Path) -> str:
    """RTF 本文 → HTML（LibreOffice）。extract-msg 還原 HTML 失敗時用"""
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if not soffice or not rtf:
        return ""
    out = work / "rtf_body"
    out.mkdir(parents=True, exist_ok=True)
    (out / "body.rtf").write_bytes(rtf)
    from conversion.proc_util import run_killable
    with tempfile.TemporaryDirectory() as prof:
        run_killable([soffice, f"-env:UserInstallation={Path(prof).as_uri()}", "--headless", "--norestore",
                      "--convert-to", "html:XHTML Writer File:UTF8", "--outdir", str(out), str(out / "body.rtf")],
                     timeout=120, name="LibreOffice RTF 轉換")
    f = out / "body.html"
    return f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""


def _msg_body(msg, mail: Mail, work: Path) -> None:
    """本文四層備援：
      1. extract-msg 的 htmlBody
      2. RTF 封裝 HTML（\\fromhtml）自行還原（rtf_html.py）——保留表格；處理 cp950 雙位元組與造字
      3. RTF 經 LibreOffice 轉 HTML（不是封裝 HTML 的一般 RTF）——LibreOffice 不認得 \\htmltag，封裝 HTML 的表格會變純文字
      4. 純文字 body
    Outlook 常把 HTML 郵件包成 RTF（cp950）；extract-msg 用 RTFDE 還原時把 Big5 雙位元組字拆開解碼而 UnicodeDecodeError"""
    from parsing.rtf_html import deencapsulate_html, is_encapsulated_html

    try:
        mail.text = msg.body or ""
    except Exception as e:  # noqa: BLE001
        mail.notes.append(f"純文字本文讀取失敗（{type(e).__name__}）")
    try:
        html = msg.htmlBody
        mail.html = html.decode("utf-8", "replace") if isinstance(html, bytes) else (html or "")
        return
    except Exception as e:  # noqa: BLE001
        reason = f"{type(e).__name__}"
    try:
        rtf = msg.rtfBody or b""
    except Exception:  # noqa: BLE001
        rtf = b""
    how = ""
    if is_encapsulated_html(rtf):
        try:
            mail.html = deencapsulate_html(rtf)
            how = "改用 RTF 內封裝的 HTML 自行還原"
        except Exception:  # noqa: BLE001
            mail.html = ""
    if not mail.html:
        try:
            mail.html = rtf_to_html(rtf, work)
            how = "改用 RTF 本文經 LibreOffice 轉換（表格可能遺失）"
        except Exception:  # noqa: BLE001
            mail.html = ""
    mail.notes.append(f"HTML 本文還原失敗（{reason}），" + (how if mail.html else "改用純文字本文"))


def read_msg(path: Path, work: Path) -> Mail:
    import extract_msg

    msg = extract_msg.openMsg(str(path))
    try:
        mail = Mail(headers={"主旨": msg.subject or "", "寄件者": msg.sender or "", "收件者": msg.to or "",
                             "副本": msg.cc or "", "日期": str(msg.date or "")})
        _msg_body(msg, mail, work)
        cids = {}
        for i, att in enumerate(msg.attachments, 1):
            name = safe_name(getattr(att, "longFilename", None) or getattr(att, "shortFilename", None), f"附件_{i}")
            data = att.data
            if not isinstance(data, (bytes, bytearray)):  # 內附的 .msg
                out = work / f"embedded_{i}"
                out.mkdir(parents=True, exist_ok=True)
                try:
                    att.save(customPath=str(out), extractEmbedded=True)
                    saved = next((p for p in out.rglob("*") if p.is_file()), None)
                    if saved:
                        mail.attachments.append(Attachment(safe_name(saved.name, f"附件郵件_{i}.msg"), saved.read_bytes()))
                except Exception:  # noqa: BLE001
                    mail.attachments.append(Attachment(f"附件郵件_{i}.msg", b"", "application/vnd.ms-outlook"))
                continue
            ct = getattr(att, "mimetype", "") or mimetypes.guess_type(name)[0] or ""
            cid = (getattr(att, "cid", "") or getattr(att, "contentId", "") or "").strip("<> ")
            if cid and ct.startswith("image/"):
                cids[cid] = (ct, bytes(data))
                hidden = getattr(att, "hidden", False)
                if hidden or not big_enough(bytes(data)):
                    continue
            mail.attachments.append(Attachment(name, bytes(data), ct, inline=bool(cid), cid=cid))
        mail.inline_images = cids
        if mail.html:
            mail.html_raw = mail.html
            mail.html = _inline_cids(mail.html, cids)
        return mail
    finally:
        msg.close()


def read_mail(path: Path, work: Path) -> Mail:
    return read_msg(path, work) if path.suffix.lower() == ".msg" else read_eml(path)


def mhtml_html(path: Path) -> str:
    """.mhtml / .mht → 主頁 HTML（cid / content-location 圖片換成 data URI），網頁預覽用"""
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    part = msg.get_body(preferencelist=("html",))
    html = part.get_content() if part else ""
    res = {}
    for p in msg.walk():
        if p.get_content_maintype() == "image":
            data = p.get_payload(decode=True) or b""
            for key in ((p.get("Content-ID") or "").strip("<> "), p.get("Content-Location") or ""):
                if key:
                    res[key] = (p.get_content_type(), data)
    html = _inline_cids(html, res)
    for loc, (ct, data) in res.items():
        if loc.startswith(("http", "file")):
            html = html.replace(loc, f"data:{ct};base64,{base64.b64encode(data).decode()}")
    return html
