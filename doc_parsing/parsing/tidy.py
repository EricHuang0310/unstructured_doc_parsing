"""Markdown 清理：空標題、表格（全空欄、重複表頭）、跳脫的直線"""
import html
import re




_TABLE_SEP = re.compile(r"^\|(\s*:?-+:?\s*\|)+\s*$")


def compact_table_line(line: str) -> str:
    """Docling 會用空白把表格欄位補到等寬（問答集 496 列 → 33 萬字），壓成單一空白"""
    if _TABLE_SEP.match(line):
        return re.sub(r"\s*(:?)-+(:?)\s*", r"\1---\2", line)
    return re.sub(r" {2,}", " ", line).rstrip()


def _split_row(line: str) -> list[str]:
    """表格列 → 儲存格（不切跳脫的 \\|）"""
    body = line.strip()
    body = body[1:] if body.startswith("|") else body
    body = body[:-1] if body.endswith("|") and not body.endswith("\\|") else body
    return [c.strip() for c in re.split(r"(?<!\\)\|", body)]


def continue_table(md: str, header: list[str], label: str) -> str:
    """頁面開頭的表格是上一頁表格的延續：換上原本的表頭、標示「（續上頁表格）」，
    第一列第一欄空白（上一頁最後一列跨頁）時填「上一列標籤（續）」；Docling 把延續的第一列當成表頭的情況一併修正"""
    lines = md.split("\n")
    i = next((k for k, l in enumerate(lines) if l.lstrip().startswith("|")), None)
    if i is None or i + 1 >= len(lines) or not _TABLE_SEP.match(lines[i + 1].strip()):
        return md
    first = _split_row(lines[i])
    if len(first) != len(header):
        return md
    esc = lambda c: c.replace("|", "\\|")
    rest = lines[i + 2:]
    if first == header:   # 原檔每頁重印表頭：延續的是表頭下第一列
        rows = []
        if rest and rest[0].lstrip().startswith("|"):
            nxt = _split_row(rest[0])
            if nxt and not nxt[0] and label:
                nxt[0] = f"{label}（續）"
                rest = ["| " + " | ".join(nxt) + " |"] + rest[1:]
    else:
        rows = [first]
        if not first[0] and label:
            rows[0][0] = f"{label}（續）"
    new = ["（續上頁表格）", "", "| " + " | ".join(map(esc, header)) + " |", lines[i + 1]]
    new += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines[:i] + new + rest)


def clean_table(lines: list[str]) -> list[str]:
    """一張 Markdown 表格的清理（2026-11-11 格式測試：Outlook 從 Excel 貼上的表格）
    - 整欄都空白的欄位刪除（列尾 0–2px 的間隔格變成的空欄）
    - 第一列資料與表頭完全相同時刪除（表頭 rowspan=2，Docling 展開跨列時把表頭複製一份）"""
    if len(lines) < 2 or not _TABLE_SEP.match(lines[1].strip()):
        return lines
    rows = [_split_row(l) for l in lines]
    width = max(len(r) for r in rows)
    rows = [r + [""] * (width - len(r)) for r in rows]
    keep = [c for c in range(width) if any(rows[i][c] for i in range(len(rows)) if i != 1)]
    if not keep:
        return lines
    if len(keep) == width and not (len(rows) > 2 and rows[2] == rows[0]):
        return lines
    rows = [[r[c] for c in keep] for r in rows]
    if len(rows) > 2 and rows[2] == rows[0]:
        del rows[2]
    out = ["| " + " | ".join(r) + " |" for r in rows]
    out[1] = "|" + "---|" * len(keep)
    return out


def tidy(md: str) -> str:
    """最小後處理：還原 &gt; 等跳脫字元、去掉圖片佔位、壓縮表格空白"""
    md = html.unescape(md)
    md = md.replace("<!-- image -->", "")
    md = "\n".join(compact_table_line(l) if l.lstrip().startswith("|") else l for l in md.split("\n"))
    out, block = [], []
    for line in md.split("\n") + [""]:
        if line.lstrip().startswith("|"):
            block.append(line)
            continue
        if block:
            out += clean_table(block)
            block = []
        out.append(line)
    md = "\n".join(out[:-1])
    md = re.sub(r"(?m)^#{1,6}[ \t]*$\n?", "", md)  # 空標題（Markdown 原檔「--------」底線沒有對應文字時，Docling 輸出「## 」）
    return re.sub(r"\n{3,}", "\n\n", md).strip()
