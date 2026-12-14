# 複製自 OCR-service-code/postproc/parse_tables.py（2026-12-10，內容未修改）：內部 25633 表格服務的後處理。
# demo 機改用 NVIDIA 雲端 Nemotron 3.5 Parse 時，用同一份規則把 LaTeX 表格轉 HTML、切開合併表。
"""Nemotron 3.5 Parse 表格輸出的後處理（服務端用；只用 stdlib，前端容器與專案 venv 都能 import）。

兩件事（來源：experiments/table_eval/REPORT.md §十六、PARSE_FIX_PROPOSAL.md 方案 5／6）：

L  LaTeX tabular 轉表：Parse 偶爾把整張表寫成 markdown 裡的 ``\\begin{tabular}…\\end{tabular}``，
   ``tables[]`` 卻沒有收。把它轉成 HTML 表補進清單；數字詞元和既有表重疊 ≥80% 的視為重複，不補。
T  合併表切分（收緊版）：兩張上下相鄰的表被讀成一張時，在「中途重起表頭」的那一列切開。
   在第 k 列切（2 ≤ k ≤ 列數−2），三個條件都要成立：
     (1) 第 k 列沒有金額格（含數字、但不像年／月／日／期間／日期的格才算金額）；
     (2) 第 k 列「像表頭」，以下兩種情況之一：
         - 有跨 ≥2 欄的格，這格不在第 0 欄、有字且 ≤8 字，而且整列每格都 ≤12 字；
         - 非空文字集合等於第 0 列或第 1 列的（整列比，或去掉第 0 欄再比），而且至少 2 個非空格；
     (3) 這一段（從上一個切點起）已經出現過有金額的列；
     (4) 第 k 列以下還有含數字的列（新的一段要有資料；擋掉表尾「付息方式｜每年付息乙次」這類鍵值列。
         用「含數字」而不用「金額」，因為利率區間「2.16%~3.36%」不算金額）。
   切點會往上吸收緊鄰的列，吸收條件是「無金額、有字、每格 ≤8 字」（例：分兩列寫的「營業成｜本及費用」）。
   跨越切點的 rowspan 截到該段結尾。
   字數一律以 NFKC 後、去掉空白來算。

這兩條規則是看著 tune2＋ext 那 50 頁定出來的（條件 (4) 是看了 tune2 p0008 t0 被切壞後才加的），
樣本內 TEDS 0.8127→0.8969、切壞 0 張；這是樣本內數字。換新頁的驗收規格見
experiments/table_eval/holdout_v1/SPEC.md，驗收前服務端預設不開。
"""
from __future__ import annotations

import html as _html
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from html.parser import HTMLParser

__all__ = ["Cell", "parse_table", "build_html", "latex_tables", "split_merged", "postprocess"]


# ───────────────────────── HTML 表 ↔ 格子 ─────────────────────────
@dataclass
class Cell:
    r: int
    c: int
    rs: int
    cs: int
    inner: str          # 格內原始 HTML（保留 <sup> 等標記）
    text: str           # 純文字
    tag: str = "td"
    attrs: list = field(default_factory=list)   # rowspan／colspan 以外的屬性，原樣保留


class _TableParser(HTMLParser):
    """只取第一個 <table>；巢狀表當成格內 HTML。"""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.rows: list[list[dict]] = []
        self.depth = 0          # <table> 深度
        self.cell = None        # 目前的格（dict）
        self.done = False

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag == "table":
            self.depth += 1
            if self.depth == 1:
                return
        if self.depth == 1 and self.cell is None:
            if tag == "tr":
                self.rows.append([])
            elif tag in ("td", "th"):
                if not self.rows:
                    self.rows.append([])
                self.cell = {"tag": tag, "attrs": attrs, "inner": [], "text": []}
            return
        if self.cell is not None:
            self.cell["inner"].append(self.get_starttag_text() or f"<{tag}>")

    def handle_startendtag(self, tag, attrs):
        if self.cell is not None and not self.done:
            self.cell["inner"].append(self.get_starttag_text() or f"<{tag}/>")

    def handle_endtag(self, tag):
        if self.done:
            return
        if tag == "table":
            self.depth -= 1
            if self.depth == 0:
                self._close_cell()
                self.done = True
                return
            if self.cell is not None:
                self.cell["inner"].append("</table>")
            return
        if self.depth == 1 and tag in ("td", "th") and self.cell is not None and self.cell["tag"] == tag:
            self._close_cell()
            return
        if self.depth == 1 and tag == "tr" and self.cell is not None:
            self._close_cell()
            return
        if self.cell is not None:
            self.cell["inner"].append(f"</{tag}>")

    def handle_data(self, data):
        if self.cell is not None and not self.done:
            self.cell["inner"].append(_html.escape(data, quote=False))
            self.cell["text"].append(data)

    def _close_cell(self):
        if self.cell is not None:
            self.rows[-1].append(self.cell)
            self.cell = None


def _int_attr(attrs, name):
    for k, v in attrs:
        if k == name:
            try:
                return max(1, int(str(v).strip()))
            except (TypeError, ValueError):
                return 1
    return 1


def parse_table(table_html: str) -> tuple[list[Cell], int, int]:
    """回 (origin 格清單, 列數, 欄數)。rowspan 超出表尾就截到表尾。"""
    p = _TableParser()
    p.feed(table_html)
    p.close()
    p._close_cell()
    rows = p.rows
    nr = len(rows)
    occ: set[tuple[int, int]] = set()
    cells: list[Cell] = []
    nc = 0
    for r, row in enumerate(rows):
        c = 0
        for d in row:
            while (r, c) in occ:
                c += 1
            rs = min(_int_attr(d["attrs"], "rowspan"), max(1, nr - r))
            cs = _int_attr(d["attrs"], "colspan")
            other = [(k, v) for k, v in d["attrs"] if k not in ("rowspan", "colspan")]
            cells.append(Cell(r, c, rs, cs, "".join(d["inner"]), " ".join("".join(d["text"]).split()), d["tag"], other))
            for a in range(rs):
                for b in range(cs):
                    occ.add((r + a, c + b))
            c += cs
            nc = max(nc, c)
    return cells, nr, nc


def build_html(cells: list[Cell], nrows: int) -> str:
    rows: dict[int, list[Cell]] = {}
    for x in cells:
        rows.setdefault(x.r, []).append(x)
    out = ["<table>"]
    for r in range(nrows):
        out.append("<tr>")
        for x in sorted(rows.get(r, []), key=lambda y: y.c):
            a = "".join(f' {k}="{_html.escape(v or "", quote=True)}"' for k, v in x.attrs)
            if x.rs > 1:
                a += f' rowspan="{x.rs}"'
            if x.cs > 1:
                a += f' colspan="{x.cs}"'
            out.append(f"<{x.tag}{a}>{x.inner}</{x.tag}>")
        out.append("</tr>")
    out.append("</table>")
    return "".join(out)


# ───────────────────────── 共用小工具 ─────────────────────────
def _key(t: str) -> str:
    """比對與算字數用：NFKC、去空白。"""
    return "".join(unicodedata.normalize("NFKC", t or "").split())


_DATEISH = re.compile(r"年|月|日|至|以上|以下|~|^\d{2,3}\.\d{1,2}\.\d{1,2}$|^\d{2,3}年")


def _is_amount(t: str) -> bool:
    return bool(re.search(r"\d", t)) and not _DATEISH.search(t)


_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")


def _num_tokens(text: str) -> Counter:
    return Counter(m.group(0).replace(",", "") for m in _NUM.finditer(unicodedata.normalize("NFKC", text)))


# ───────────────────────── T：合併表切分 ─────────────────────────
def find_cuts(cells: list[Cell], nr: int) -> list[int]:
    rows: dict[int, list[Cell]] = {}
    for x in cells:
        rows.setdefault(x.r, []).append(x)

    def txt(r, skip0=False):
        return frozenset(_key(x.text) for x in rows.get(r, []) if _key(x.text) and not (skip0 and x.c == 0))

    def amount(r):
        return any(_is_amount(_key(x.text)) for x in rows.get(r, []))

    def has_digit(r):
        return any(re.search(r"\d", x.text) for x in rows.get(r, []))

    cuts: list[int] = []
    start, seen_amt = 0, False
    for k in range(nr):
        if 2 <= k <= nr - 2 and seen_amt and not amount(k) and txt(k) and any(has_digit(r) for r in range(k + 1, nr)):
            tk = txt(k)
            span = any(x.cs >= 2 and x.c >= 1 and _key(x.text) and len(_key(x.text)) <= 8 for x in rows.get(k, [])) \
                and all(len(t) <= 12 for t in tk)
            same = len(tk) >= 2 and any(
                tk == txt(h) or (txt(k, True) and txt(k, True) == txt(h, True)) for h in (0, 1) if h < k)
            if span or same:
                j = k
                while j - 1 > start and not amount(j - 1) and txt(j - 1) and all(len(t) <= 8 for t in txt(j - 1)):
                    j -= 1
                cuts.append(j)
                start, seen_amt = j, False
                continue
        if amount(k):
            seen_amt = True
    return cuts


def split_merged(table_html: str) -> list[str]:
    """沒有切點就原字串奉還（一個字都不改）。"""
    cells, nr, _ = parse_table(table_html)
    cuts = find_cuts(cells, nr)
    if not cuts:
        return [table_html]
    out = []
    bounds = [0] + cuts + [nr]
    for a, b in zip(bounds, bounds[1:]):
        seg = [Cell(x.r - a, x.c, min(x.rs, b - x.r), x.cs, x.inner, x.text, x.tag, x.attrs)
               for x in cells if a <= x.r < b]
        out.append(build_html(seg, b - a))
    return out


# ───────────────────────── L：LaTeX tabular → HTML ─────────────────────────
_ENVS = ("tabular*", "tabularx", "tabular", "longtable")
_BEGIN = re.compile(r"\\begin\{(tabular\*|tabularx|tabular|longtable)\}")
_RULES = re.compile(r"\\(?:hline|toprule|midrule|bottomrule|endhead|endfirsthead|endfoot|endlastfoot|hdashline|centering)\b"
                    r"|\\(?:cline|cmidrule)(?:\([^)]*\))?\{[^}]*\}")
_UNWRAP = ("thead", "mbox", "textbf", "textit", "text", "emph", "underline", "makecell", "textrm", "textsf",
           "texttt", "textup", "textnormal", "hbox", "shortstack", "bfseries")
_ESC = {"$": "$", "%": "%", "&": "&", "_": "_", "#": "#", "{": "{", "}": "}"}


def _brace_arg(s: str, i: int) -> tuple[str, int]:
    """s[i] 應為 '{'（前面空白可略過）；回 (內容, 右括號後的位置)。沒有就回 ('', i)。"""
    j = i
    while j < len(s) and s[j] in " \t\n":
        j += 1
    if j >= len(s) or s[j] != "{":
        return "", i
    depth, k = 0, j
    while k < len(s):
        ch = s[k]
        if ch == "\\":
            k += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return s[j + 1:k], k + 1
        k += 1
    return s[j + 1:], len(s)


def _opt_arg(s: str, i: int) -> int:
    """略過 [..] 選項參數，回新位置。"""
    j = i
    while j < len(s) and s[j] in " \t\n":
        j += 1
    if j < len(s) and s[j] == "[":
        k = s.find("]", j)
        return k + 1 if k >= 0 else len(s)
    return i


def _split_top(s: str, sep: str) -> list[str]:
    """在大括號深度 0、非跳脫的 sep 處切開；sep 是 '&' 或 '\\\\'（列尾）。"""
    out, buf, depth, i = [], [], 0, 0
    while i < len(s):
        ch = s[i]
        if sep == "\\\\" and depth == 0 and s.startswith("\\\\", i):
            out.append("".join(buf))
            buf = []
            i = _opt_arg(s, i + 2)
            continue
        if sep == "\\\\" and depth == 0 and s.startswith("\\tabularnewline", i):
            out.append("".join(buf))
            buf = []
            i += len("\\tabularnewline")
            continue
        if ch == "\\" and i + 1 < len(s):
            buf.append(s[i:i + 2])
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            out.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    out.append("".join(buf))
    return out


def _ncols(spec: str) -> int:
    """欄格式字串的欄數（l c r p{} m{} b{} X，支援 *{n}{..}；| @{} >{} <{} 不算）。"""
    n, i = 0, 0
    while i < len(spec):
        ch = spec[i]
        if ch == "*":
            cnt, j = _brace_arg(spec, i + 1)
            sub, j = _brace_arg(spec, j)
            try:
                n += int(cnt) * _ncols(sub)
            except ValueError:
                pass
            i = j
            continue
        if ch in "@!><":
            _, i = _brace_arg(spec, i + 1)
            continue
        if ch in "pmbw":
            n += 1
            _, i = _brace_arg(spec, i + 1)
            continue
        if ch in "lcrXSL":
            n += 1
        i += 1
    return n


def _clean(s: str) -> str:
    """一格 LaTeX 轉純文字。"""
    s = _RULES.sub("", s)
    # 拆掉包裝巨集：\name[opt]{x} → x（由內而外反覆做）
    pat = re.compile(r"\\(" + "|".join(_UNWRAP) + r")\*?\s*(?=[\[{])")
    for _ in range(20):
        m = pat.search(s)
        if not m:
            break
        j = _opt_arg(s, m.end())
        arg, k = _brace_arg(s, j)
        if k == j:          # 沒有 {..}
            s = s[:m.start()] + s[m.end():]
            continue
        s = s[:m.start()] + arg + s[k:]
    s = re.sub(r"\\\\(\[[^\]]*\])?", " ", s)                 # 格內換行（\makecell 拆完後殘留）
    s = re.sub(r"\\([$%&_#{}])", lambda m: _ESC[m.group(1)], s)
    s = re.sub(r"\\(?:quad|qquad|,|;|:|!| )", " ", s)
    s = re.sub(r"\\[A-Za-z]+\*?", "", s)                    # 其餘不認得的無參數巨集
    s = s.replace("**", "")
    s = re.sub(r"(?<!\\)[{}]", "", s)
    return " ".join(s.split())


def _cell_spec(raw: str) -> tuple[str, int, int]:
    """回 (文字, rowspan, colspan)；處理 \\multicolumn{n}{spec}{x} 與 \\multirow[..]{n}{w}{x}（可巢狀）。"""
    s = raw.strip()
    rs = cs = 1
    for _ in range(3):
        m = re.match(r"\\multicolumn\s*", s)
        if m:
            n, j = _brace_arg(s, m.end())
            _, j = _brace_arg(s, j)
            body, j = _brace_arg(s, j)
            try:
                cs = max(1, int(n.strip()))
            except ValueError:
                pass
            s = (body + s[j:]).strip()
            continue
        m = re.match(r"\\multirow\s*", s)
        if m:
            j = _opt_arg(s, m.end())
            n, j = _brace_arg(s, j)
            j = _opt_arg(s, j)
            _, j = _brace_arg(s, j)
            j = _opt_arg(s, j)
            body, j = _brace_arg(s, j)
            try:
                rs = max(1, int(n.strip()))
            except ValueError:
                pass
            s = (body + s[j:]).strip()
            continue
        break
    return _clean(s), rs, cs


def _find_envs(md: str) -> list[tuple[str, str]]:
    """回 [(欄格式, 內容)]，只取最外層；內層巢狀 tabular 當成格內文字。"""
    out, pos = [], 0
    while True:
        m = _BEGIN.search(md, pos)
        if not m:
            return out
        env = m.group(1)
        j = m.end()
        if env in ("tabular*", "tabularx"):
            _, j = _brace_arg(md, j)          # 寬度
        j = _opt_arg(md, j)
        spec, j = _brace_arg(md, j)
        depth, k = 1, j
        end_pat = re.compile(r"\\(begin|end)\{(tabular\*|tabularx|tabular|longtable)\}")
        body_end = None
        for e in end_pat.finditer(md, j):
            depth += 1 if e.group(1) == "begin" else -1
            if depth == 0:
                body_end, k = e.start(), e.end()
                break
        if body_end is None:              # 沒收尾：取到字串結尾
            body_end, k = len(md), len(md)
        body = md[j:body_end]
        # 內層 tabular：環境標記拿掉、列尾換空白，免得被外層切列
        body = re.sub(r"\\(begin|end)\{(tabular\*|tabularx|tabular|longtable)\}(\{[^}]*\})?",
                      " ", _flatten_inner(body))
        out.append((spec, body))
        pos = k


def _flatten_inner(body: str) -> str:
    """把內層 tabular 的內容換成單行文字（\\\\ 與 & 都換成空白）。"""
    res, pos = [], 0
    for m in _BEGIN.finditer(body):
        if m.start() < pos:
            continue
        depth, k = 1, None
        for e in re.finditer(r"\\(begin|end)\{(tabular\*|tabularx|tabular|longtable)\}", body[m.end():]):
            depth += 1 if e.group(1) == "begin" else -1
            if depth == 0:
                k = m.end() + e.end()
                break
        if k is None:
            break
        inner = body[m.start():k]
        inner = re.sub(r"\\\\(\[[^\]]*\])?|(?<!\\)&", " ", inner)
        res.append(body[pos:m.start()])
        res.append("{" + inner + "}")
        pos = k
    res.append(body[pos:])
    return "".join(res)


def latex_to_html(spec: str, body: str) -> str | None:
    nc_decl = _ncols(spec)
    rows_raw = _split_top(body, "\\\\")
    grid_rows = []
    for rr in rows_raw:
        rr = _RULES.sub("", rr)
        if not rr.strip():
            continue
        parts = [_cell_spec(c) for c in _split_top(rr, "&")]
        if all(not t for t, _, _ in parts) and all(rs == 1 and cs == 1 for _, rs, cs in parts):
            continue                      # 全空列（多半是 \hline 那一行或留白列）
        grid_rows.append(parts)
    if not grid_rows:
        return None
    occ: set[tuple[int, int]] = set()
    cells: list[Cell] = []
    for r, parts in enumerate(grid_rows):
        c = 0
        for t, rs, cs in parts:
            while (r, c) in occ:
                if not t:                 # \multirow 下方的佔位空格：吃掉
                    break
                c += 1
            if (r, c) in occ:
                c += 1
                continue
            rs = min(rs, len(grid_rows) - r)
            esc = _html.escape(t, quote=False)
            cells.append(Cell(r, c, rs, cs, esc, t))
            for a in range(rs):
                for b in range(cs):
                    occ.add((r + a, c + b))
            c += cs
    if nc_decl:
        # 宣告欄數之外多出來的空格（模型常在列尾多吐 & \mbox{}）丟掉；有字的保留
        cells = [x for x in cells if x.c < nc_decl or x.text]
    return build_html(cells, len(grid_rows))


def latex_tables(markdown: str) -> list[str]:
    out = []
    for spec, body in _find_envs(markdown or ""):
        h = latex_to_html(spec, body)
        if h:
            out.append(h)
    return out


def _duplicate(new_html: str, existing: list[str]) -> bool:
    _, _, _ = parse_table(new_html)
    new_text = " ".join(x.text for x in parse_table(new_html)[0])
    nt = _num_tokens(new_text)
    for h in existing:
        old_text = " ".join(x.text for x in parse_table(h)[0])
        if sum(nt.values()) >= 3:
            ot = _num_tokens(old_text)
            if sum((nt & ot).values()) / sum(nt.values()) >= 0.8:
                return True
        elif SequenceMatcher(None, _key(new_text), _key(old_text)).ratio() >= 0.9:
            return True
    return False


# ───────────────────────── 對外入口 ─────────────────────────
def postprocess(tables_html: list[str], markdown: str = "", latex: bool = True, split: bool = True) -> list[dict]:
    """回 [{"html", "op": "keep"|"split"|"latex", "src": 原表索引或 None, "part": 第幾段}]。
    順序：原表依序（切開的表依段落順序就地展開），LaTeX 轉出的表接在最後。"""
    out: list[dict] = []
    for i, h in enumerate(tables_html):
        segs = split_merged(h) if split and "<table" in h else [h]
        if len(segs) == 1:
            out.append({"html": h, "op": "keep", "src": i, "part": 0})
        else:
            out += [{"html": s, "op": "split", "src": i, "part": k} for k, s in enumerate(segs)]
    if latex:
        for h in latex_tables(markdown):
            if not _duplicate(h, [x["html"] for x in out]):
                out.append({"html": h, "op": "latex", "src": None, "part": 0})
    return out
