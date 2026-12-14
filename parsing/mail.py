"""郵件：表頭 + 本文（表格清理、內嵌圖片）+ 每個附件遞迴解析"""
import html
import io
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from domain.result import PageResult, ParseResult, mark_stopped
from parsing.container import parse_child
from parsing.docling import docling_any
from parsing.generic import html_frame
from parsing.tidy import tidy


def _mail_header_html(mail, attachments) -> str:
    rows = "".join(f"<tr><th>{k}</th><td>{html.escape(v)}</td></tr>" for k, v in mail.headers.items() if v)
    att = "、".join(html.escape(a.name) for a in attachments) or "（無）"
    return f'<table class="mailhead">{rows}<tr><th>附件</th><td>{att}</td></tr></table>'


def _mail_header_md(mail, attachments) -> str:
    subject = mail.headers.get("主旨", "") or "（無主旨）"
    lines = [f"## {subject}", ""]
    lines += [f"- {k}：{v}" for k, v in mail.headers.items() if v and k != "主旨"]
    if attachments:
        lines.append("- 附件：" + "、".join(a.name for a in attachments))
    return "\n".join(lines)


_CID_IMG = re.compile(r"<img\b[^>]*?\bsrc\s*=\s*[\"']?cid:([^\"'\s>]+)[^>]*>", re.I)


def body_inline_images(mail) -> dict[str, tuple[str, bytes]]:
    """本文 HTML 有以 cid: 參照、且夠大（不是簽名檔 Logo）的內嵌圖片 → {cid: (content type, 資料)}"""
    from parsing.email_parts import big_enough
    refs = {m.group(1).strip("<>") for m in _CID_IMG.finditer(mail.html_raw or "")}
    return {cid: v for cid, v in mail.inline_images.items() if cid in refs and big_enough(v[1])}


def mark_inline_images(html_text: str, inline: dict) -> tuple[str, dict[str, str]]:
    """本文中的內嵌大圖換成文字標記（之後填入圖片描述）；小圖（簽名檔）直接拿掉。回傳 (HTML, {標記: cid})"""
    markers: dict[str, str] = {}

    def sub(m):
        cid = m.group(1).strip("<>")
        if cid not in inline:
            return ""
        key = f"ZZINLINEIMG{len(markers) + 1}ZZ"  # 不含底線等 Markdown 會跳脫的字元
        markers[key] = cid
        return f"<p>{key}</p>"
    return _CID_IMG.sub(sub, html_text), markers


def describe_inline(markers: dict[str, str], inline: dict, stem: str, workers: int) -> dict[str, str | None]:
    """{標記: 圖片描述（失敗為 None）}；同一張圖被引用多次只描述一次"""
    from PIL import Image

    from inference.vlm_pictures import describe

    def run(cid):
        try:
            buf = io.BytesIO()
            Image.open(io.BytesIO(inline[cid][1])).convert("RGB").save(buf, format="PNG")
            return describe(buf.getvalue(), f"{stem}_inline.png", True)
        except Exception:  # noqa: BLE001
            return None
    cids = sorted(set(markers.values()))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        result = dict(zip(cids, pool.map(run, cids)))
    return {key: result[cid] for key, cid in markers.items()}


def fill_inline_images(md: str, descs: dict[str, str | None]) -> tuple[str, int]:
    """把 Markdown 中的標記換成圖片描述，回傳 (Markdown, 成功張數)"""
    n = 0
    for key, desc in descs.items():
        if desc:
            n += 1
            block = "\n\n**［本文內嵌圖片］**\n\n" + desc.strip() + "\n\n"
        else:
            block = "\n\n（本文內嵌圖片：描述失敗）\n\n"
        md = md.replace(key, block)
    return re.sub(r"\n{3,}", "\n\n", md).strip(), n


OUTLOOK_INTERNAL_FILES = {"oledata.mso", "editdata.mso", "filelist.xml", "colorschememapping.xml", "themedata.thmx"}


def parse_email(path: Path, res: ParseResult, preview_dir: Path | None, mode: str, workers: int, notify,
                work: Path, depth: int) -> None:
    from parsing.email_parts import read_mail

    res.kind = "paged"
    t0 = time.perf_counter()
    res.message = "拆解郵件"
    notify()
    mail = read_mail(path, work)

    # 本文中以 cid: 參照的內嵌大圖：描述插回本文原位置，不再另列為附件
    inline = body_inline_images(mail)
    attachments = [a for a in mail.attachments if not (a.cid and a.cid in inline)]
    # Outlook / Word 產生 HTML 本文時附帶的內部檔案，不是寄件人附加的檔案（PS39 郵件的 oledata.mso）
    internal = [a for a in attachments if a.name.lower() in OUTLOOK_INTERNAL_FILES]
    attachments = [a for a in attachments if a.name.lower() not in OUTLOOK_INTERNAL_FILES]
    if internal:
        mail.notes.append(f"略過 Outlook 內部檔案 {len(internal)} 個（{'、'.join(a.name for a in internal)}）")

    body = PageResult(page=1, route="email", title="郵件本文", status="running",
                      reason=f"{path.suffix.lower()} 郵件・附件 {len(attachments)} 個",
                      preview_html=_mail_header_html(mail, attachments) + (html_frame(mail.html) if mail.html else
                                                              f'<pre class="srcpre">{html.escape(mail.text)}</pre>'))
    body.meta = {"email": {k: v for k, v in mail.headers.items() if v},
                 "attachments": [a.name for a in attachments], "inline_images": len(inline)}
    res.pages.append(body)
    notify()
    body_md = mail.text.strip()
    notes = list(mail.notes)
    if mail.html:  # HTML 本文交給 Docling 轉 Markdown（表格、清單較完整）
        marked, markers = mark_inline_images(mail.html_raw or mail.html, inline)
        f = work / "body.html"
        f.write_text(marked, encoding="utf-8")
        if markers:
            res.message = f"本文內嵌圖片描述（{len(markers)} 張）"
            notify()
        stop = res.ctl.stopped()
        descs = describe_inline(markers, inline, path.stem, workers) if markers and not stop else {}
        try:
            body_md = tidy(docling_any(f).export_to_markdown(image_placeholder="")) or body_md
        except Exception:  # noqa: BLE001
            pass
        if stop and markers:  # 已停止：圖片不描述，原位置留說明
            for key in markers:
                body_md = body_md.replace(key, f"（本文內嵌圖片未描述：{stop}）")
            notes.append(f"本文內嵌圖片未描述 {len(set(markers.values()))} 張（{stop}）")
        body_md, _ = fill_inline_images(body_md, descs)
        ok = {markers[k] for k, d in descs.items() if d}            # 以圖片（cid）計，同一張圖出現多次只算一張
        bad = {markers[k] for k, d in descs.items() if not d}
        if ok:
            notes.append(f"本文內嵌圖片描述 {len(ok)} 張")
        if bad:
            notes.append(f"內嵌圖片描述失敗 {len(bad)} 張")
    body.markdown = _mail_header_md(mail, attachments) + "\n\n### 本文\n\n" + (body_md or "（無本文）")
    body.status, body.seconds = "done", time.perf_counter() - t0
    body.note = "、".join(notes)
    notify()

    for i, att in enumerate(attachments, 1):
        if res.ctl.stopped():
            p = PageResult(page=len(res.pages) + 1, route="email", title=f"附件 {i}「{att.name}」", reason="附件",
                           source=[att.name])
            mark_stopped(p, res.ctl.reason)
            res.pages.append(p)
            continue
        res.message = f"解析附件 {i}/{len(attachments)}：{att.name}"
        notify()
        if not att.data:
            res.pages.append(PageResult(page=len(res.pages) + 1, route="email", title=f"附件 {i}「{att.name}」",
                                        reason="附件", status="error", note="無法取出附件內容", source=[att.name]))
            continue
        sub_dir = work / f"a{i}"
        sub_dir.mkdir(parents=True, exist_ok=True)
        f = sub_dir / att.name
        f.write_bytes(att.data)
        parse_child(res, f, f"附件 {i}「{att.name}」", att.name, f"a{i}", "email", preview_dir, mode, workers, depth, notify)
    res.message = ""
    notify()
