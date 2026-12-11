"""文字比對的共用工具（唯一一份）：解析的還原度關卡（parsing.pdf）、誤標頁首頁尾（parsing.docling）、解析完整度（quality.verify）
都用同一組正規化、頁碼與版面文字規則。

2026-11-20 合併（使用者決定）：原本還原度關卡另有一組規則，頁尾行（「出納篇 第一章 … 第8頁；共8頁」）會算進原文——
Docling 不輸出頁尾，所以文字少的頁被誤判為「Docling 漏字」而改走 VLM。合併後頁尾不算原文，同時把關卡「太短不檢查」
的門檻從 50 字降到 10 字（parsing.pdf.DOCLING_MIN_CHARS），讓 Docling 幾乎沒輸出的附件頁仍會改走 VLM。
作服 287 份 PDF 驗證：原本因頁尾改道的 21 頁中 16 頁兩條路線一樣完整（留在 Docling），另有 5 頁附件頁改走 VLM（Docling 漏字）"""
import re
import unicodedata
from collections import Counter

# 比對時忽略：空白、Markdown 符號、項目符號、底線（填寫欄）
STRIP = re.compile(r"[\s|#*`>\-—_~•◼▪●○◆■□➢✓＿]")
DOT_LEADER = re.compile(r"[.．·…‧・]{3,}")   # 目錄的點線
# 頁碼：「第 N 頁」「共 N 頁」「N 頁，共」、整行是「頁 N」「page N」「N / M」或只有數字
PAGE_NO = re.compile(r"第\s*\d+\s*頁|共\s*\d+\s*頁|\d+\s*頁\s*[，,；;]?\s*共|^[\s\-—–]*(?:頁\s*\d+|\d+(?:\s*/\s*\d+)?)[\s\-—–]*$|^\s*page\s*\d+", re.I)


def norm(s: str) -> str:
    """比對用正規化：去目錄點線、NFKC、去私用區字元（Wingdings 等）、去空白與 Markdown 符號"""
    s = DOT_LEADER.sub("", s)
    s = unicodedata.normalize("NFKC", s)
    s = "".join(c for c in s if not 0xE000 <= ord(c) <= 0xF8FF)
    return STRIP.sub("", s)


def bigrams(s: str) -> set[str]:
    return {s[i:i + 2] for i in range(len(s) - 1)}


def split_lines(text: str) -> list[str]:
    return [l.strip() for l in re.split(r"[\r\n]+", text) if l.strip()]


def repeated(pages: list[list[str]], short_label: int = 0):
    """版面文字判定：同一份文件中出現在 ≥ 3 頁且 ≥ 30% 頁數的行（標語、浮水印、頁尾）；
    short_label > 0 時，這個字數以內、出現在 ≥ 3 頁的短行也算（簡報角落的部門名稱）。回傳 line -> bool"""
    freq = Counter(norm(l) for pg in pages for l in set(pg))
    limit = max(3, 0.3 * len(pages))

    def check(line: str) -> bool:
        n = norm(line)
        return freq[n] >= limit or (short_label > 0 and freq[n] >= 3 and len(n) <= short_label)
    return check


def page_text_lines(pdf) -> list[list[str]]:
    """還原度關卡：每頁文字層的行，去掉版面文字與頁碼（含「第 N 頁；共 M 頁」的頁尾行）"""
    pages = [split_lines(pdf[i].get_textpage().get_text_range()) for i in range(len(pdf))]
    boiler = repeated(pages)
    return [[l for l in pg if not boiler(l) and not PAGE_NO.search(l)] for pg in pages]


def text_coverage(lines: list[str], md: str) -> tuple[float, int]:
    """還原度關卡：文字層的字（依次數）出現在輸出的比例、文字層字數"""
    need, got = Counter(norm("".join(lines))), Counter(norm(md))
    total = sum(need.values())
    return (sum(min(n, got[c]) for c, n in need.items()) / total if total else 1.0), total


# 文字層缺字：字型缺 Unicode 對應的字（英文、數字、部分中文）讀成空白，列舉的名稱變成「、 、 、」
# （2026-11-26 kerfu Richart 卡權益第 4 頁比較表：61 處；作服＋客服 2,354 頁中其他頁最多 1 處）
GLYPH_GAP = re.compile(r"[、｜；，][ \t　]+(?=[、｜；，])")
MISSING_GLYPH_MIN = 5


def missing_glyphs(text: str) -> int:
    """分隔符號之間只有空白的次數（≥ MISSING_GLYPH_MIN 視為文字層缺字）"""
    return len(GLYPH_GAP.findall(text))


def garbled_text_layer(text: str) -> bool:
    """文字層亂碼：PDF 字型缺 ToUnicode 對應時，抽出的字會落在西里爾、亞美尼亞、泰文等不相干的文字區（玉山金.pdf 第 121 頁）。
    常見文字（中日韓、注音、全形符號、ASCII、拉丁字母、一般標點）以外的字超過兩成 → 亂碼（亂碼頁實測 0.28–0.82）"""
    chars = [c for c in text if not c.isspace()]
    if len(chars) < 20:
        return False

    def common(c):
        o = ord(c)
        return (o < 0x250 or 0x2000 <= o <= 0x33FF or 0x3400 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF
                or 0xFE30 <= o <= 0xFFEF or 0x1F300 <= o <= 0x1FAFF or 0xE000 <= o <= 0xF8FF)
    return sum(not common(c) for c in chars) / len(chars) > 0.2


# 舊名稱（pipeline 相容層、批次腳本）
_cov_norm = norm
PAGE_NO_RE = PAGE_NO
