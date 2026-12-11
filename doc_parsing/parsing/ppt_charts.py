"""
PowerPoint 投影片內的圖表：直接讀圖表定義（python-pptx），不看圖片

為什麼：簡報整頁走 VLM，Gemma 看圖讀圖表數字大致正確，但會出錯而且無從得知。
實測 20250529 季報（25 個圖表、630 個數值）：
  - 類別「2025.1」被讀成「2025.10」（投影片 22）
  - 堆疊圖只抄圖上標的合計，各數列（台幣 / 外幣）的分項不見
圖表的類別、數列名稱與數值都存在 pptx 裡（Excel 存檔時的快取），程式讀出來保證正確。

輸出（附在該投影片的 VLM 結果後面、備忘稿前面）：
  ### 圖表數據（程式從 PPT 圖表讀出）：標題
  類型：直條圖（堆疊）｜數列：台幣、外幣
  | 類別 | 台幣 | 外幣 |
數值依圖表設定的數字格式顯示（與圖上標籤一致）：百分比 → 乘 100 加 %；結尾逗號 → 除以 1000；其他依小數位數。
注意：數列名稱取自圖表資料，可能與投影片上的文字標題不同（季報投影片 5：資料裡叫「CAR」的圖表，投影片上其實是 D/E）。
"""
import re

MAX_ROWS = 200

KIND = [
    ("COLUMN", "直條圖"), ("BAR", "橫條圖"), ("LINE", "折線圖"), ("PIE", "圓餅圖"), ("DOUGHNUT", "環圈圖"),
    ("AREA", "區域圖"), ("XY_SCATTER", "散佈圖"), ("BUBBLE", "泡泡圖"), ("RADAR", "雷達圖"),
    ("SURFACE", "曲面圖"), ("STOCK", "股價圖"), ("CONE", "立體圖"), ("CYLINDER", "立體圖"), ("PYRAMID", "立體圖"),
]
NS_C = "http://schemas.openxmlformats.org/drawingml/2006/chart"


def _kind(chart_type) -> str:
    name = str(chart_type).split(" ")[0].upper()
    base = next((zh for key, zh in KIND if name.startswith(key)), name)
    if "STACKED_100" in name:
        return base + "（百分比堆疊）"
    if "STACKED" in name:
        return base + "（堆疊）"
    return base


def _axis_code(plot) -> str:
    """這組數列所屬數值軸的格式（例：主軸「###,###,###,」、副軸「0.0%」）"""
    if plot is None:
        return ""
    area = plot._element.getparent()
    ids = {a.get("val") for a in plot._element.findall(f"{{{NS_C}}}axId")}
    for ax in area.findall(f"{{{NS_C}}}valAx"):
        ax_id = ax.find(f"{{{NS_C}}}axId")
        if ax_id is not None and ax_id.get("val") in ids:
            nf = ax.find(f"{{{NS_C}}}numFmt")
            return nf.get("formatCode", "") if nf is not None else ""
    return ""


def _format_code(series, plot=None) -> str:
    """資料標籤顯示用的格式：
    1. 資料標籤自己指定（sourceLinked=0）的格式
    2. 資料快取的格式（標籤預設跟著來源）
    3. 來源是 General、但數值軸是百分比 → 用軸的百分比格式（成長率常見）
    實測季報投影片 5：資料 22.92、快取格式 #,##0 → 圖上標 23（與 VLM 看到的一致）；投影片 34 快取格式 ###,###,###, → 9,283"""
    for owner in (series._element, plot._element if plot is not None else None):
        if owner is None:
            continue
        nf = owner.find(f"{{{NS_C}}}dLbls/{{{NS_C}}}numFmt")
        if nf is not None and nf.get("sourceLinked") == "0" and nf.get("formatCode", "").lower() not in ("", "general"):
            return nf.get("formatCode")
    el = series._element.find(f".//{{{NS_C}}}val//{{{NS_C}}}formatCode")
    if el is None:
        el = series._element.find(f".//{{{NS_C}}}yVal//{{{NS_C}}}formatCode")
    code = (el.text or "").strip() if el is not None else ""
    if code.lower() in ("", "general") and "%" in _axis_code(plot):
        return _axis_code(plot)
    return code


def fmt_value(v, code: str) -> str:
    if v is None:
        return ""
    if not isinstance(v, (int, float)):
        return str(v)
    section = code.split(";")[0]
    section = re.sub(r'"[^"]*"|\\.|_.|\[[^\]]*\]', "", section)  # 去掉文字、跳脫字元、對齊空白、顏色
    digits = re.search(r"0\.(0+)", section)
    n = len(digits.group(1)) if digits else 0
    scale = len(re.search(r"(,*)\s*$", section.rstrip(" )")).group(1)) if re.search(r"[#0],+\s*$", section.rstrip(" )")) else 0
    v = v / (1000 ** scale)  # 格式結尾的逗號：每個除以 1000（標籤自己指定這種格式時）
    if "%" in section:
        return f"{v * 100:.{n}f}%"
    if not section or section.lower() == "general":
        return f"{v:.10g}"
    s = f"{v:,.{n}f}" if "," in section else f"{v:.{n}f}"
    return s


def _cell(s) -> str:
    return str(s).replace("|", "\\|").replace("\n", " ").strip()


def chart_markdown(chart) -> str:
    title = ""
    try:
        if chart.has_title:
            title = chart.chart_title.text_frame.text.strip()
    except Exception:  # noqa: BLE001
        pass
    series = []  # (名稱, 類別, 值字串)
    kinds = []
    for plot in chart.plots:
        try:
            cats = [str(c) for c in plot.categories]
        except Exception:  # noqa: BLE001
            cats = []
        kinds.append(_kind(chart.chart_type) if len(chart.plots) == 1 else _kind_of_plot(plot))
        for se in plot.series:
            code = _format_code(se, plot)
            vals = [fmt_value(v, code) for v in se.values]
            series.append((se.name or f"數列{len(series) + 1}", cats or [str(i + 1) for i in range(len(vals))], vals))
    if not series:
        return ""
    head = "### 圖表數據（程式從 PPT 圖表讀出）" + (f"：{title}" if title else "")
    info = f"類型：{'＋'.join(dict.fromkeys(kinds))}｜數列：{'、'.join(_cell(s[0]) for s in series)}"
    info += "\n（數值依圖表的數字格式顯示，與圖上標籤一致；數列名稱取自圖表資料，可能與投影片上的文字標題不同）"
    # 類別相同的數列併成一張表（組合圖常見：柱狀＋成長率折線）
    tables, groups = [], {}
    for name, cats, vals in series:
        groups.setdefault(tuple(cats), []).append((name, vals))
    for cats, cols in groups.items():
        rows = ["| 類別 | " + " | ".join(_cell(n) for n, _ in cols) + " |", "|---" * (len(cols) + 1) + "|"]
        for i, c in enumerate(cats[:MAX_ROWS]):
            rows.append(f"| {_cell(c)} | " + " | ".join(_cell(v[i]) if i < len(v) else "" for _, v in cols) + " |")
        if len(cats) > MAX_ROWS:
            rows.append(f"（共 {len(cats)} 個類別，只列前 {MAX_ROWS} 個）")
        tables.append("\n".join(rows))
    return "\n\n".join([head, info] + tables)


def _kind_of_plot(plot) -> str:
    tag = plot._element.tag.split("}")[-1]  # barChart / lineChart …
    bar_dir = plot._element.find(f"{{{NS_C}}}barDir")
    grouping = plot._element.find(f"{{{NS_C}}}grouping")
    base = {"barChart": "直條圖" if bar_dir is None or bar_dir.get("val") == "col" else "橫條圖",
            "bar3DChart": "立體直條圖", "lineChart": "折線圖", "line3DChart": "立體折線圖", "pieChart": "圓餅圖",
            "doughnutChart": "環圈圖", "areaChart": "區域圖", "scatterChart": "散佈圖", "bubbleChart": "泡泡圖",
            "radarChart": "雷達圖"}.get(tag, tag)
    g = grouping.get("val") if grouping is not None else ""
    return base + ("（堆疊）" if g == "stacked" else "（百分比堆疊）" if g == "percentStacked" else "")


def slide_charts(slide) -> tuple[str, int]:
    """投影片上所有圖表（含群組內）→ (Markdown, 圖表數)；讀取失敗的圖表略過"""
    parts = []

    def walk(shapes):
        for sh in shapes:
            if sh.shape_type is not None and sh.shape_type == 6:  # 群組
                walk(sh.shapes)
            elif getattr(sh, "has_chart", False) and sh.has_chart:
                try:
                    md = chart_markdown(sh.chart)
                    if md:
                        parts.append(md)
                except Exception:  # noqa: BLE001
                    pass

    walk(slide.shapes)
    return "\n\n".join(parts), len(parts)
