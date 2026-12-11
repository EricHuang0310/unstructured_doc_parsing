"""
從 Outlook 的 RTF 本文還原原始 HTML（RTF 封裝 HTML，MS-OXRTFEX）

Outlook 常把 HTML 郵件包成 RTF 存（開頭有 \\fromhtml1）：
  - {\\*\\htmltagNNN <table ...>}  群組內是原始 HTML 片段，照原樣輸出
  - \\htmlrtf ... \\htmlrtf0      之間是只給 RTF 閱讀器看的內容，略過
  - 其餘一般文字照常輸出
LibreOffice 不認得 \\htmltag，只讀到純文字，表格結構全部遺失；
extract-msg 用的 RTFDE 會還原，但把 cp950（Big5）雙位元組字的兩個 \\'hh 分開解碼而 UnicodeDecodeError。
這裡把連續的位元組（\\'hh 與緊接的一般字元，Big5 尾碼可能是可見 ASCII，如 \\'a5H）累積起來，遇到控制字或群組邊界才一起解碼。
"""
import codecs
import re

# Microsoft cp950 使用者造字區（EUDC）→ Unicode 私用區（PUA），與 Windows / Outlook 一致。
# Python 的 cp950 沒有這段對應：遇到造字會解碼失敗，且錯位把後面的字也讀壞（實例：人名「柯□元」變成「柯�奶�」）。
_EUDC_RANGES = [  # (起始 lead, 結束 lead, PUA 起點)
    (0xFA, 0xFE, 0xE000),
    (0x8E, 0xA0, 0xE311),
    (0x81, 0x8D, 0xEEB8),
    (0xC6, 0xC8, 0xF6B1),  # 0xC6A1 起
]


def _eudc_char(lead: int, trail: int) -> str | None:
    if 0x40 <= trail <= 0x7E:
        t = trail - 0x40
    elif 0xA1 <= trail <= 0xFE:
        t = 63 + trail - 0xA1
    else:
        return None
    for lo, hi, base in _EUDC_RANGES:
        if lo <= lead <= hi:
            if lo == 0xC6:  # C6A1–C8FE：只有 A1–FE 的尾碼，每列 94 個
                if trail < 0xA1 or (lead == 0xC6 and trail < 0xA1):
                    return None
                return chr(base + (lead - lo) * 94 + (trail - 0xA1))
            return chr(base + (lead - lo) * 157 + t)
    return None


def _cp950_eudc(err: UnicodeDecodeError):
    data, i = err.object, err.start
    if i + 1 < len(data):
        ch = _eudc_char(data[i], data[i + 1])
        if ch:
            return ch, i + 2
    raise err


codecs.register_error("cp950_eudc", _cp950_eudc)


def decode_cp950(data: bytes, errors: str = "replace") -> str:
    """cp950 解碼，造字區對應到 PUA；其他無法解碼的位元組依 errors 處理"""
    try:
        return data.decode("cp950", "cp950_eudc")
    except UnicodeDecodeError:
        if errors == "strict":
            raise
        out, i = [], 0
        while i < len(data):  # 逐段處理：造字轉 PUA，其他壞位元組換成 �
            try:
                out.append(data[i:].decode("cp950", "cp950_eudc"))
                break
            except UnicodeDecodeError as e:
                out.append(data[i:i + e.start].decode("cp950", "cp950_eudc"))
                out.append("\ufffd")
                i += e.start + 1
        return "".join(out)

# 這些目的地群組（destination）整段略過
_SKIP_DESTS = {
    "fonttbl", "colortbl", "stylesheet", "info", "pict", "object", "themedata", "colorschememapping",
    "latentstyles", "datastore", "xmlnstbl", "listtable", "listoverridetable", "rsidtbl", "generator",
    "mmathPr", "filetbl", "revtbl", "header", "footer", "headerl", "headerr", "footerl", "footerr",
    "ftnsep", "ftnsepc", "aftnsep", "aftnsepc", "fldinst", "bkmkstart", "bkmkend", "nonshppict", "shp",
}
_TOKEN = re.compile(rb"\\'([0-9a-fA-F]{2})|\\([a-zA-Z]+)(-?\d+)? ?|\\([^a-zA-Z])|([{}])|(\r\n|\n|\r)|([^\\{}\r\n]+)")


def _codec(rtf: bytes) -> str:
    m = re.search(rb"\\ansicpg(\d+)", rtf[:4000])
    cp = m.group(1).decode() if m else "1252"
    return {"950": "cp950", "936": "gb18030", "65001": "utf-8"}.get(cp, f"cp{cp}")


def is_encapsulated_html(rtf: bytes) -> bool:
    return bool(rtf) and b"\\fromhtml" in rtf[:4000]


def deencapsulate_html(rtf: bytes) -> str:
    """回傳還原的 HTML；不是封裝 HTML 的 RTF 回傳空字串"""
    if not is_encapsulated_html(rtf):
        return ""
    codec = _codec(rtf)
    out: list[str] = []
    pending = bytearray()  # 尚未解碼的位元組（雙位元組字可能跨 \'hh 與一般字元）

    def flush():
        if pending:
            out.append(decode_cp950(bytes(pending)) if codec == "cp950" else pending.decode(codec, "replace"))
            pending.clear()

    # 群組狀態：skip（略過的目的地）、tag（在 htmltag 內）、rtf_only（\htmlrtf 區段）、uc（\u 之後略過的字元數）
    state = {"skip": False, "tag": False, "rtf_only": False, "uc": 1}
    stack: list[dict] = []
    expect_dest = False   # 剛遇到 \*，下一個控制字決定目的地
    skip_chars = 0        # \uN 之後要略過的替代字元數

    def emitting() -> bool:
        return not state["skip"] and (state["tag"] or not state["rtf_only"])

    for m in _TOKEN.finditer(rtf):
        hexbyte, word, param, symbol, brace, newline, text = m.groups()
        if brace:
            flush()
            if brace == b"{":
                stack.append(dict(state))
            elif stack:
                state = stack.pop()
            expect_dest = False
            continue
        if newline:  # RTF 原始碼的換行沒有意義
            continue
        if hexbyte:
            if skip_chars:
                skip_chars -= 1
            elif emitting():
                pending.append(int(hexbyte, 16))
            continue
        if text:
            if skip_chars:
                n = min(skip_chars, len(text))
                text, skip_chars = text[n:], skip_chars - n
            if emitting():
                pending.extend(text)
            continue
        flush()
        if symbol:
            if symbol == b"*":
                expect_dest = True
            elif symbol in (b"\\", b"{", b"}") and emitting():
                out.append(symbol.decode())
            elif symbol == b"~" and emitting():
                out.append("\u00a0")
            continue
        w = word.decode()
        if expect_dest:
            expect_dest = False
            if w.startswith("htmltag") or w == "htmltag":
                state["tag"] = True
                continue
            state["skip"] = True
            continue
        if w in _SKIP_DESTS:
            state["skip"] = True
        elif w == "htmlrtf":
            state["rtf_only"] = param != b"0"
        elif w == "uc":
            state["uc"] = int(param or 1)
        elif w == "u":
            if emitting():
                n = int(param or 0)
                out.append(chr(n + 65536 if n < 0 else n))
            skip_chars = state["uc"]
        elif emitting():
            if w in ("par", "line"):
                out.append("\n")
            elif w == "tab":
                out.append("\t")
    flush()
    return "".join(out)
