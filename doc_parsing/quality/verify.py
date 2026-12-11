"""
解析完整度：用程式讀原檔的文字（不用模型），檢查每一頁的文字有沒有出現在解析結果裡

每頁一個判定（PageResult.verify）：
  ok      完整：原文的字 ≥ 97% 出現在輸出（或 ≥ 90% 且只是零散的字差異），且沒有警告（截斷、圖片描述失敗…）
  check   請留意：還原率偏低或有警告；missing 列出「原文有、輸出找不到」的行，讓使用者自己判斷
  model   模型描述：圖片、掃描頁、文字層是亂碼或太少（< 30 字）的 VLM 頁——沒有原文可以比對
  failed  解析失敗或未處理
  na      不適用（郵件本文、壓縮檔清單、文字檔、隱藏或空白工作表…）

原文來源與排除（與 2026-11-17/18 作服 530 份還原度檢查相同的規則，減少誤報）：
  PDF / 簡報（LibreOffice 轉出的 PDF）：每頁文字層；排除每頁重複的版面文字（≥ 3 頁且 ≥ 30% 頁數）、
      純頁碼、「第 N 頁」、目錄點線、頁面最上 / 最下 6% 範圍內的文字（頁首頁尾，照規則不輸出）
  Word：document.xml 的段落文字（頁首頁尾在別的檔案，本來就不含；已接受修訂的版本）
  Excel：可見工作表中的文字儲存格（數字、日期的顯示格式與原始值不同，不比對）
VLM 頁只比對畫面上看得到的文字（文字層 ∩ OCR，見 visible_lines），被遮住 / 逐步顯示還沒出現的文字不算
  另外排除：附件圖示下的檔名（副檔名結尾、C:\\Documents and Settings…，及拆成兩行的前半）、Word 審閱註解框（「已註解 [」）、
  15 字以內且出現在 ≥ 3 頁的短標籤（「通路營運事業處」）
已知仍可能誤報為「請留意」的情況：註解框的後續行、瀏覽器列印的頁首（「Microsoft Edge」）
"""
import re
import zipfile
from collections import Counter
from pathlib import Path

from quality.text import (GLYPH_GAP, MISSING_GLYPH_MIN, PAGE_NO, bigrams, garbled_text_layer, missing_glyphs, norm,
                          repeated, split_lines)

OK_COVERAGE = 0.97     # 字元還原率門檻（低於這個且列得出找不到的行 → 請留意）
LOW_COVERAGE = 0.90    # 低於這個一律請留意
MIN_CHARS = 30         # 原文少於這個字數不判定（太少，比例沒有意義）
EDGE_BAND = 0.06       # 頁面最上 / 最下這個比例內的文字視為頁首頁尾
MAX_MISSING = 8        # 每頁最多列出幾行「找不到的原文」

# 附件圖示下的檔名（Word 轉 PDF 的嵌入檔案）：「…修訂前後對照表.doc」「C:\Documents and Settings\…」
_FILE_LINE = re.compile(r"\.(?:docx?|xlsx?|xlsm|pptx?|pdf|msg|eml|txt|zip|rar|7z)\s*$|^[A-Za-z]:\\|Documents and|Settings\\", re.I)
_COMMENT = re.compile(r"^\s*已註解\s*\[")     # Word 審閱註解框（轉 PDF 時印在右側）
SHORT_LABEL = 15       # 這個字數以內、出現在 ≥ 3 頁的行視為版面標籤（「通路營運事業處」）


def score(lines: list[str], output: str) -> dict:
    """原文的行 vs 輸出：字元還原率（依次數）、找不到的行（相鄰兩字有一半以上不在輸出）"""
    out = norm(output)
    src = norm("".join(lines))
    if not src:
        return {"src_chars": 0, "coverage": None, "missing": []}
    got, need = Counter(out), Counter(src)
    cov = sum(min(n, got[c]) for c, n in need.items()) / len(src)
    out_bi = bigrams(out)
    missing, short, partial = [], [], []
    for l in lines:
        b = bigrams(norm(l))
        if not b:
            continue
        r = len(b & out_bi) / len(b)
        if r < 0.5:
            (missing if len(norm(l)) >= 6 else short).append(l.strip()[:90])
        elif r < 0.8 and len(norm(l)) >= 6:
            partial.append(l.strip()[:90])
    sc = {"src_chars": len(src), "coverage": round(cov, 4), "missing": list(dict.fromkeys(missing))[:MAX_MISSING]}
    if not missing and cov < LOW_COVERAGE:
        if short:
            # 流程圖方塊等短標籤整個不見（母法附件一第 8 頁：「業務員」「送件明細表」「業務主管」被 Docling 丟掉）
            sc["missing"] = list(dict.fromkeys(short))[:MAX_MISSING]
        elif partial:
            # 沒有整行不見、但整體偏低：列出只有部分文字出現的行，讓使用者知道要看哪裡
            sc.update(missing=list(dict.fromkeys(partial))[:MAX_MISSING], partial=True)
    return sc


# ---------------------------------------------------------------- 各格式的原文

def pdf_lines(pdf_path: Path) -> list[dict]:
    """每頁：{"lines": [...], "garbled": bool}"""
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        raw, edges = [], []
        for i in range(len(pdf)):
            page = pdf[i]
            tp = page.get_textpage()
            raw.append(split_lines(tp.get_text_range()))
            w, h = page.get_size()
            band = h * EDGE_BAND
            edge = tp.get_text_bounded(0, h - band, w, h) + "\n" + tp.get_text_bounded(0, 0, w, band)
            edges.append({norm(l) for l in split_lines(edge) if norm(l)})
    finally:
        pdf.close()
    boilerplate = repeated(raw, short_label=SHORT_LABEL)
    out = []
    for lines, edge in zip(raw, edges):
        text = "\n".join(lines)
        broken = missing_glyphs(text) >= MISSING_GLYPH_MIN   # 文字層缺字的頁：缺字的行（「網購｜ 、 、 、」）不拿來比對
        keep = []
        for i, l in enumerate(lines):
            n = norm(l)
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            if not n or boilerplate(l) or n in edge or PAGE_NO.search(l) or _COMMENT.search(l) or _FILE_LINE.search(l):
                continue
            if broken and GLYPH_GAP.search(l):
                continue
            if _FILE_LINE.search(nxt) and len(n) <= 20 and not re.search(r"[，。；：]", l):
                continue   # 被拆成兩行的檔名前半（「1060619修訂前後對」+「照表.doc」）
            keep.append(l)
        out.append({"lines": keep, "garbled": garbled_text_layer(text)})
    return out


def docx_lines(docx: Path) -> list[str]:
    import html
    x = zipfile.ZipFile(docx).read("word/document.xml").decode("utf-8", "replace")
    x = re.sub(r"<mc:Fallback>.*?</mc:Fallback>", "", x, flags=re.S)   # 文字方塊的舊版備援，與新版重複
    paras = [html.unescape("".join(re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>", p)))
             for p in re.findall(r"<w:p[ >].*?</w:p>", x, flags=re.S)]
    return [p for p in paras if p.strip()]


def xlsx_lines(xlsx: Path) -> dict[str, list[str]]:
    """可見工作表 → 文字儲存格（每列一行）"""
    import openpyxl
    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    out = {}
    try:
        for ws in wb.worksheets:
            if ws.sheet_state != "visible":
                continue
            rows = []
            for r in ws.iter_rows(values_only=True):
                t = " ".join(v.strip() for v in r if isinstance(v, str) and v.strip())
                if t:
                    rows.append(t)
            out[ws.title] = rows
    finally:
        wb.close()
    return out


def visible_lines(lines: list[str], ocr: str) -> tuple[list[str], int]:
    """VLM 頁：只比對畫面上看得到的文字。文字層可能含有被圖形蓋住、逐步顯示的簡報還沒出現的文字
    （合規電台 114.02.26 第 11 頁：文字層 801 字，畫面上只有約一半），模型看圖本來就不會輸出；
    OCR 只讀得到畫面上的字，所以文字層中 OCR 也找不到的行不算。OCR 失敗（空的）就不過濾。
    回傳 (留下的行, 排除的字數)"""
    if not norm(ocr):
        return lines, 0
    ocr_bi, ocr_chars = bigrams(norm(ocr)), set(norm(ocr))
    keep, hidden = [], 0
    for l in lines:
        n = norm(l)
        b = bigrams(n)
        seen = len(b & ocr_bi) / len(b) >= 0.5 if b else all(c in ocr_chars for c in n)
        if seen:
            keep.append(l)
        else:
            hidden += len(n)
    return keep, hidden


# ---------------------------------------------------------------- 判定

def _judge(p, sc: dict | None, model_reason: str = "") -> dict:
    from domain.result import _WARNING_RE
    warn = p.status == "done" and _WARNING_RE.search(p.note or "")
    if p.status in ("error", "cancelled"):
        return {"status": "failed"}
    if p.status != "done":
        return {}
    if sc is None or sc["src_chars"] < MIN_CHARS:
        if model_reason:
            v = {"status": "model", "reason": model_reason}
        else:
            v = {"status": "na"}
        if warn:
            v = {"status": "check", "reason": "解析有警告：" + warn.group(0)}
        return v
    v = {"status": "ok", "coverage": sc["coverage"], "src_chars": sc["src_chars"], "missing": sc["missing"]}
    if sc.get("partial"):
        v["partial"] = True
    reasons = []
    # 低於門檻且「列得出找不到的行」才請使用者留意；只有零散的字差異（淡化的文字、全半形標點）不算，除非低於 90%
    if sc["coverage"] < OK_COVERAGE and (sc["missing"] or sc["coverage"] < LOW_COVERAGE):
        reasons.append(f"原文有 {1 - sc['coverage']:.0%} 的字沒有出現在結果中")
    if warn:
        reasons.append("解析有警告：" + warn.group(0))
    if reasons:
        v.update(status="check", reason="；".join(reasons))
    return v


def annotate(res, kind: str, source: Path) -> None:
    """parse() 結束時呼叫：只處理這份檔案本身的頁（source 為空）；附件、內嵌檔案在各自遞迴的 parse() 裡處理。
    kind：pdf（含簡報轉出的 PDF）/ docx / xlsx / image / none"""
    pages = [p for p in res.pages if not p.source]
    if kind == "pdf":
        src = pdf_lines(source)
        for p in pages:
            info = src[p.page - 1] if 1 <= p.page <= len(src) else None
            if info is None:
                p.verify = _judge(p, None)
            elif info["garbled"]:
                p.verify = _judge(p, None, "文字層是亂碼，內容由模型看圖描述")
            else:
                lines, hidden = visible_lines(info["lines"], getattr(p, "_ocr", "")) if p.route == "vlm" else (info["lines"], 0)
                sc = score(lines, p.markdown)
                p.verify = _judge(p, sc, "沒有文字層（圖片或掃描內容），由模型看圖描述" if p.route == "vlm" else "")
                if hidden and p.verify.get("status") in ("ok", "check"):
                    p.verify["hidden_chars"] = hidden
    elif kind == "docx":
        lines = docx_lines(source)
        for p in pages:
            p.verify = _judge(p, score(lines, p.markdown))
    elif kind == "xlsx":
        sheets = xlsx_lines(source)
        for p in pages:
            name = (p.meta or {}).get("sheet")
            p.verify = _judge(p, score(sheets[name], p.markdown) if name in sheets else None)
    elif kind == "image":
        for p in pages:
            p.verify = _judge(p, None, "圖片檔，內容由模型看圖描述")
    else:
        for p in pages:
            p.verify = _judge(p, None)


def summary(pages: list[dict]) -> dict:
    """整份的完整度摘要（pages：JSON / state 的頁，dict）"""
    vs = [p.get("verify") or {} for p in pages]
    n = Counter(v.get("status") for v in vs if v.get("status"))
    scored = [v for v in vs if v.get("coverage") is not None]
    total = sum(v["src_chars"] for v in scored)
    cov = round(sum(v["coverage"] * v["src_chars"] for v in scored) / total, 4) if total else None
    checked = n["ok"] + n["check"]
    parts = []
    if checked:
        parts.append(f"可驗證的 {checked} 頁中，{n['ok']} 頁完整" + (f"、{n['check']} 頁請留意" if n["check"] else ""))
    elif n["check"]:
        parts.append(f"{n['check']} 頁請留意")
    if n["model"]:
        parts.append(f"{n['model']} 頁為圖片或掃描內容（由模型描述，無法驗證）")
    if n["failed"]:
        parts.append(f"{n['failed']} 頁解析失敗或未處理")
    text = "；".join(parts)
    if cov is not None:
        text += f"。文字還原率 {cov:.1%}（只計算有原文可比對的部分）"
    return {"ok": n["ok"], "check": n["check"], "model": n["model"], "failed": n["failed"], "na": n["na"],
            "coverage": cov, "src_chars": total, "text": text,
            "check_pages": [i for i, v in enumerate(vs, 1) if v.get("status") == "check"]}
