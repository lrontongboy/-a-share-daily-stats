#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""根据 stats_YYYY-MM-DD.json 生成 A股盘后大盘统计 静态网页，并可选发布到 Dropfly。

网页表格按用户原表「汇总」的网格生成：
- 每个交易日占两行，最新日期在最上面；
- 原表 A..BO 共 67 列，逻辑列按原表做横向合并，多数列上下两行合并；
- AD（R85大N支 / 日无30分无）、AM（备注）、AW（30分钟/60分钟多空）上下两行分开。

页面带「复制表格」按钮：同时写入 text/html（内联样式、rowspan/colspan）和
text/plain（制表符分列，按 67 列网格留空）。直接选中表格复制时也会写入同样内容。

默认只生成本地网页，不上传；传入 --publish 时会把 index.html 和 web/ 目录下的
验证 .txt 文件一起打包上传到已认领的 Dropfly 部署。
"""
import argparse
import datetime as dt
import html
import io
import json
import os
import re
import sys
import urllib.error
import urllib.request
import uuid
import zipfile
from pathlib import Path

FOLDER = Path(__file__).resolve().parent
WEB_DIR = FOLDER / "web"
INDEX_OUT = WEB_DIR / "index.html"
COPY_OUT = WEB_DIR / "A股盘后大盘统计.html"
API_KEY_FILE = WEB_DIR / ".dropfly_api_key"
DEPLOYMENT_ID = "8308b5e8-ec33-41ed-8e18-ed6b9243286c"
PUBLIC_URL = "https://dropfly.cn/tzcbc/"
VERIFY_TXT = "9dd79873df4ecc63cee63f06035008d8.txt"
VERIFY_CONTENT = "538a5943517485014406d4a745294935e24e6462"

sys.path.insert(0, str(FOLDER))
import export_excel as ex  # noqa: E402

# ---------------- 原表网格 ----------------
NCOLS = 65  # 原表 A..BO 共 67 列；网页去掉热点与威廉之间的空白列 Y:Z（2 列）


def col_idx(letter):
    n = 0
    for ch in letter:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


# 原表列宽（字符宽），来自用户原表「汇总」
_WIDTHS = {"A": 10.0, "B": 9.45, "C": 9.36, "D": 0.63, "E": 6.36, "F": 0.45, "G": 9.54,
           "H": 21.27, "I": 4.54, "J": 3.18, "K": 15.0, "L": 6.91, "M": 3.09, "N": 10.54,
           "O": 0.09, "P": 14.36, "Q": 9.73, "R": 3.45, "S": 6.27, "T": 18.36,
           "U": 8.91, "V": 8.91, "W": 8.91, "X": 1.36, "Y": 2.91, "Z": 0.36,
           "AA": 8.91, "AB": 5.45, "AC": 8.91, "AD": 9.54, "AE": 0.82, "AF": 8.91, "AG": 8.91,
           "AH": 5.91, "AI": 0.82, "AJ": 9.0, "AK": 0.09, "AL": 2.0,
           "AT": 6.63, "AU": 8.91, "AV": 8.91, "AW": 7.91, "AX": 8.91, "AY": 8.91, "AZ": 1.09,
           "BA": 8.91, "BB": 0.73, "BC": 8.91, "BD": 3.54, "BE": 8.91, "BF": 4.63,
           "BL": 8.27}
DEFAULT_WIDTH = 8.91


def col_letter(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def col_px(i):
    w = _WIDTHS.get(col_letter(i), DEFAULT_WIDTH)
    return max(2, round(w * 7 + 5))


BLUE, GREEN_LINE, BLACK_LINE = "#BBD4E8", "#9BBB59", "#000000"
PRICE_BG = "#DEF0F6"
RED, GREEN, BLACK, GRAY = "#FF0000", "#00B050", "#000000", "#888888"
HEX = {ex.RED: RED, ex.GREEN: GREEN, ex.BLACK: BLACK}


def hx(c):
    return HEX.get(c, BLACK)


def span(a, b):
    return col_idx(b) - col_idx(a) + 1


# 逻辑块：(起始列, 结束列, 所在行 0=上行 1=下行 None=上下合并, 左侧区域)
# 显示顺序按用户 2026/12 截图（及已确认的 Excel）：
# 日期 收盘 涨跌幅 主力净额 净占比 上证-逆回购 热点 空 威廉… R85/日无30分无 连板(一串) 涨停-跌幅 备注 30/60分钟 ‖ 融资 流入 IF
# 每项：(键, 原表起始列, 原表结束列, 所在行)；横向宽度沿用原表对应项目的合并宽度，连板为原表 AH:AL 合计 5 列。
BLOCKS = [
    ("A", "A", "B", None), ("C", "C", "D", None), ("E", "E", "F", None), ("G", "G", "H", None), ("I", "I", "K", None),
    ("N", "N", "O", None), ("P", "P", "X", None), ("AA", "AA", "AC", None),
    ("AD", "AD", "AG", 0), ("AD", "AD", "AG", 1),
    ("LAD", "AH", "AL", None),
    ("L", "L", "M", None),
    ("AM", "AM", "AV", 0), ("AM", "AM", "AV", 1),
    ("AW", "AW", "BC", 0), ("AW", "AW", "BC", 1),
    ("BD", "BD", "BE", None), ("BF", "BF", "BJ", None), ("BK", "BK", "BO", None),
]
LEFT_BLUE = {"A", "C", "E", "G", "I"}  # 左侧淡蓝区域：日期到主力净占比


def block_positions():
    """按显示顺序计算每个块在输出网格中的起始列号和跨列数。"""
    pos = {}
    cur = 0
    for key, a, b, sub in BLOCKS:
        w = span(a, b)
        if sub in (None, 0):
            pos[(key, sub)] = (cur, w)
            cur += w
        else:
            pos[(key, sub)] = pos[(key, 0)]
    assert cur == NCOLS, cur
    return pos


def display_col_sources():
    """输出网格每一列对应的原表列号（用于列宽）。"""
    src = []
    for key, a, b, sub in BLOCKS:
        if sub in (None, 0):
            src += list(range(col_idx(a), col_idx(b) + 1))
    return src


def fmt_date(iso_date):
    return dt.date.fromisoformat(iso_date).strftime("%Y/%m/%d")




def day_cells(row):
    """返回 {(起始列字母, 行): dict(html=..., text=..., ...style)}，内容与颜色沿用现有口径。"""
    pc = hx(ex.dir_color(row["pct"]))
    mc = hx(ex.dir_color(row["sh_flow"]))
    lc, rc = hx(row["left_color"]), hx(row["right_color"])
    e = html.escape

    close_txt = f"{row['close']:.2f}点" if row.get("close") is not None else ""
    pct_txt = f"{abs(row['pct']):.2f}%" if row.get("pct") is not None else ""
    sh_flow_txt = f"{ex.fmt_abs(row['sh_flow'])}亿" if row.get("sh_flow") is not None else ""
    sh_pct_txt = f"{abs(row['sh_flow_pct']):.2f}%" if row.get("sh_flow_pct") is not None else ""
    up, down = row.get("up") or "", row.get("down") or ""
    lwr_txt = f"R{int(row['lwr'])}" if row.get("lwr") is not None else ""

    cells = {}

    def put(col, sub, text, h=None, **style):
        cells[(col, sub)] = dict(text=text, html=e(text) if h is None else h, style=style)

    put("A", None, fmt_date(row["date"]), font="Arial", size=12, align="center")
    put("C", None, close_txt, color=pc, font="SimSun,宋体,serif", size=14, fill=PRICE_BG)
    put("E", None, pct_txt, color=pc, font="Arial", size=14, fill=PRICE_BG)
    put("G", None, sh_flow_txt, color=mc, font="'Microsoft YaHei',微软雅黑,sans-serif", size=14, fill=PRICE_BG)
    put("I", None, sh_pct_txt, color=mc, font="Arial", size=14, fill=PRICE_BG)
    # 原表 L:M 是「涨停--跌停」：涨停部分红，跌幅部分绿
    put("L", None, up + down,
        h=f'<span style="color:{RED}">{e(up)}</span><span style="color:{GREEN}">{e(down)}</span>',
        color=RED, font="Arial", size=9, bold=True)
    put("N", None, f"{row['amt']}={row['gc']}",
        h=f'<span style="color:{lc}">{e(row["amt"])}=</span><span style="color:{rc}">{e(row["gc"])}</span>',
        color=lc, font="Arial", size=12, align="left")
    put("P", None, row.get("hot") or "", font="SimSun,宋体,serif", size=9, bold=True, wrap=True, align="left", pad_left="1px")
    put("Y", None, "", font="SimSun,宋体,serif", size=12, bold=True)  # 原表此处为手工填写的 多/空，不统计
    put("AA", None, lwr_txt, font="Arial", size=12, align="left", pad_left="1px")
    put("AD", 0, "", font="Calibri", size=12)  # R85大N支：自定义指标，不统计
    put("AD", 1, "日无30分无", font="SimSun,宋体,serif", size=12)  # 原表固定文字
    put("LAD", None, row.get("ladder") or "", font="Arial", size=12)  # 截图：连板合成一串
    put("AM", 0, "")
    put("AM", 1, "")
    put("AW", 0, "", font="Arial", size=11, bold=True)  # 30分钟多空：不统计
    put("AW", 1, "", font="Arial", size=10, bold=True)  # 60分钟多空：不统计

    if row.get("mg") is not None:
        put("BD", None, ex.fmt_abs(row["mg"]), color=hx(ex.dir_color(row["mg"])), font="Arial", size=9, align="left")
    else:
        put("BD", None, "待公布", color=GRAY, font="SimSun,宋体,serif", size=8)
    if row.get("mf") is not None:
        put("BF", None, str(int(abs(row["mf"]))), color=hx(ex.dir_color(row["mf"])), font="Calibri", size=14)
    else:
        put("BF", None, "", font="Calibri", size=14)
    if row.get("if_txt"):
        ilc, isc = hx(row["if_long_color"]), hx(row["if_short_color"])
        put("BK", None, row["if_txt"],
            h=(f'<span style="color:{ilc}">{e(row["if_long"])}</span>'
               f'<span style="color:{BLACK}">=</span>'
               f'<span style="color:{isc}">{e(row["if_short"])}</span>'),
            font="Calibri", size=10, align="left")
    else:
        put("BK", None, "", font="Calibri", size=10, align="left")
    return cells


def cell_style(col, sub, style, header=False):
    left_line = BLUE if col in LEFT_BLUE else GREEN_LINE
    if col == "BD":
        left_line = BLACK_LINE  # 30/60分钟多空 与 融资 之间的黑色竖线
    b = f"2px solid {left_line}"
    g = f"2px solid {BLUE if col in LEFT_BLUE else GREEN_LINE}"
    parts = [
        f"border-left:{b}",
        f"border-right:{g}",
        f"border-top:{'2px solid ' + (BLUE if col in LEFT_BLUE else GREEN_LINE) if sub != 1 else 'none'}",
        f"border-bottom:{'2px solid ' + (BLUE if col in LEFT_BLUE else GREEN_LINE) if sub != 0 else 'none'}",
        "vertical-align:middle",
        f"text-align:{style.get('align', 'center')}",
        f"padding:1px 2px 1px {style.get('pad_left', '2px')}",
        "white-space:normal" if style.get("wrap") else "white-space:nowrap",
    ]
    if header:
        parts += [f"background:{'#EBF6FF'}", "color:#333333", "font-family:SimSun,宋体,serif",
                  "font-size:12px", "font-weight:normal", "white-space:normal"]
    else:
        parts += [f"background:{style.get('fill', '#FFFFFF')}",
                  f"color:{style.get('color', BLACK)}",
                  f"font-family:{style.get('font', 'Arial')},sans-serif" if 'serif' not in style.get('font', '') else f"font-family:{style.get('font')}",
                  f"font-size:{style.get('size', 12)}px",
                  f"font-weight:{'bold' if style.get('bold') else 'normal'}"]
    return ";".join(parts)


def render_tables(rows):
    """返回 (页面表格 HTML, 复制用 HTML, TSV)。"""
    colgroup = "<colgroup>" + "".join(
        f'<col style="width:{col_px(i)}px" width="{col_px(i)}">' for i in display_col_sources()) + "</colgroup>"

    # 表头：两行，合并方式与数据行一致
    header_text = {
        ("A", None): "日期", ("C", None): "收盘价", ("E", None): "涨跌幅",
        ("G", None): "主力净流入<br>净额", ("I", None): "主力净流入<br>净占比",
        ("N", None): "上证-逆回购<br>（亿）", ("P", None): "热点",
        ("Y", None): "", ("AA", None): "威廉-KDJ-机构资金-多空",
        ("AD", 0): "", ("AD", 1): "",
        ("LAD", None): "连板梯队<br>2+3+4+5+6+7板+一字", ("L", None): "涨停-跌幅分档",
        ("AM", 0): "", ("AM", 1): "",
        ("AW", 0): "30分钟多空", ("AW", 1): "60分钟多空",
        ("BD", None): "融资<br>亿", ("BF", None): "流入", ("BK", None): "IF",
    }
    pos = block_positions()
    head_rows = ["", ""]
    for key, a, b, sub in BLOCKS:
        attrs = f' colspan="{span(a, b)}"'
        if sub is None:
            attrs += ' rowspan="2"'
        st = cell_style(key, sub, {}, header=True)
        cell = f'<th{attrs} style="{st}">{header_text.get((key, sub), "")}</th>'
        if sub is None:
            head_rows[0] += cell
        else:
            head_rows[sub] += cell
    thead = f"<thead><tr>{head_rows[0]}</tr><tr>{head_rows[1]}</tr></thead>"

    body_rows = []
    copy_rows = []
    tsv_lines = []
    for i, row in enumerate(rows):
        cells = day_cells(row)
        page = ["", ""]
        cp = [""]
        grid = [["" for _ in range(NCOLS)]]
        for key, a, b, sub in BLOCKS:
            c = cells[(key, sub)]
            attrs = f' colspan="{span(a, b)}"'
            if sub is None:
                attrs += ' rowspan="2"'
            st = cell_style(key, sub, c["style"])
            td_page = f'<td{attrs} style="{st}">{c["html"]}</td>'
            start = pos[(key, sub)][0]
            if sub is None:
                page[0] += td_page
            else:
                page[sub] += td_page
            # 「复制表格」只复制最新日期的上行，也就是表头下面的第一行数据。
            # 复制时去掉 rowspan，保证粘贴出来只有一行。
            if i == 0 and sub in (None, 0):
                copy_attrs = f' colspan="{span(a, b)}"'
                cp[0] += f'<td{copy_attrs} style="{st}">{c["html"]}</td>'
                grid[0][start] = c["text"]
        body_rows += [f"<tr>{page[0]}</tr>", f"<tr>{page[1]}</tr>"]
        if i == 0:
            copy_rows.append(f"<tr>{cp[0]}</tr>")
            tsv_lines.append("\t".join(grid[0]))

    page_table = (f'<table id="stats" class="stats" cellspacing="0" cellpadding="0">{colgroup}'
                  f'{thead}<tbody>{"".join(body_rows)}</tbody></table>')
    copy_table = (f'<table border="1" cellspacing="0" cellpadding="0" '
                  f'style="border-collapse:collapse">{colgroup}<tbody>{"".join(copy_rows)}</tbody></table>')
    return page_table, copy_table, "\n".join(tsv_lines)


PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>A股盘后大盘统计</title>
  <style>
    * {{ box-sizing: border-box; }}
    html, body {{ margin: 0; padding: 0; background: #fff; color: #000;
      font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans SC", "WenQuanYi Micro Hei", "SimSun", sans-serif; }}
    body {{ padding: 16px 12px 28px; }}
    h1 {{ margin: 0 0 8px; font-size: 22px; font-weight: 700; line-height: 1.3; }}
    .hint {{ margin: 0 0 10px; color: #555; font-size: 14px; line-height: 1.5; }}
    .toolbar {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin: 0 0 12px; }}
    #copyBtn {{ font-size: 16px; padding: 10px 18px; border: 0; border-radius: 6px;
      background: #1f6feb; color: #fff; cursor: pointer; }}
    #copyBtn:active {{ background: #1858b8; }}
    #copyMsg {{ font-size: 14px; color: #1a7f37; }}
    #copyMsg.err {{ color: #b42318; }}
    .table-wrap {{ overflow-x: auto; -webkit-overflow-scrolling: touch; background: #fff; }}
    table.stats {{ border-collapse: collapse; table-layout: fixed; background: #fff; }}
    table.stats th, table.stats td {{ line-height: 1.25; height: 20px; }}
    table.stats td {{ overflow: visible; }}
    #fallbackBox {{ margin-top: 10px; }}
    #fallbackBox textarea {{ width: 100%; height: 120px; font-size: 12px; }}
    @media (max-width: 720px) {{ body {{ padding: 12px 8px 24px; }} h1 {{ font-size: 20px; }} }}
  </style>
</head>
<body>
  <h1>A股盘后大盘统计</h1>
  <p class="hint">格式与原表「汇总」一致：每个交易日两行，最新交易日在最上方。手机上可左右滑动查看完整表格。<br>
    复制到 Excel/WPS：点「复制表格」，再到表格中选好起始单元格粘贴（建议用「保留源格式」粘贴）。复制内容不含表头。</p>
  <div class="toolbar">
    <button id="copyBtn" type="button">复制表格</button>
    <span id="copyMsg" role="status"></span>
  </div>
  <div class="table-wrap">
    {page_table}
  </div>
  <div id="fallbackBox" hidden>
    <p class="hint">浏览器不允许自动写入剪贴板，请长按下面的文本全选并复制，再粘贴到表格：</p>
    <textarea id="fallbackText" readonly></textarea>
  </div>
  <textarea id="copyHtml" hidden aria-hidden="true">{copy_html_escaped}</textarea>
  <textarea id="copyTsv" hidden aria-hidden="true">{tsv_escaped}</textarea>
  <script>
  (function () {{
    var copyHtml = document.getElementById('copyHtml').value;
    var copyTsv = document.getElementById('copyTsv').value;
    var msg = document.getElementById('copyMsg');
    var table = document.getElementById('stats');

    function show(text, err) {{
      msg.textContent = text;
      msg.className = err ? 'err' : '';
    }}

    function legacyCopy() {{
      // 兼容不支持 ClipboardItem 的浏览器：用 copy 事件写入两种格式
      var ok = false;
      function handler(e) {{
        if (!e.clipboardData) return;
        e.clipboardData.setData('text/html', copyHtml);
        e.clipboardData.setData('text/plain', copyTsv);
        e.preventDefault();
        ok = true;
      }}
      var sel = window.getSelection();
      var saved = sel.rangeCount ? sel.getRangeAt(0) : null;
      document.addEventListener('copy', handler, true);
      try {{
        var r = document.createRange();
        r.selectNode(table);
        sel.removeAllRanges();
        sel.addRange(r);
        document.execCommand('copy');
      }} catch (err) {{}}
      document.removeEventListener('copy', handler, true);
      sel.removeAllRanges();
      if (saved) sel.addRange(saved);
      return ok;
    }}

    function showFallback() {{
      var box = document.getElementById('fallbackBox');
      var ta = document.getElementById('fallbackText');
      ta.value = copyTsv;
      box.hidden = false;
      ta.focus();
      ta.select();
      show('自动复制失败，请使用下方文本框手动复制', true);
    }}

    function doCopy() {{
      var done = function () {{ show('已复制，可到 Excel/WPS 中粘贴'); document.getElementById('fallbackBox').hidden = true; }};
      if (navigator.clipboard && window.ClipboardItem && window.isSecureContext) {{
        try {{
          var item = new ClipboardItem({{
            'text/html': new Blob([copyHtml], {{ type: 'text/html' }}),
            'text/plain': new Blob([copyTsv], {{ type: 'text/plain' }})
          }});
          navigator.clipboard.write([item]).then(done, function () {{
            if (legacyCopy()) done(); else showFallback();
          }});
          return;
        }} catch (err) {{}}
      }}
      if (legacyCopy()) done(); else showFallback();
    }}

    document.getElementById('copyBtn').addEventListener('click', doCopy);

    // 直接选中表格再复制时，只带表格本身（不含标题、说明、按钮）
    document.addEventListener('copy', function (e) {{
      var sel = window.getSelection();
      if (!sel || sel.rangeCount === 0 || sel.isCollapsed || !e.clipboardData) return;
      var range = sel.getRangeAt(0);
      if (!range.intersectsNode(table)) return;
      var node = range.commonAncestorContainer;
      var el = node.nodeType === 1 ? node : node.parentNode;
      // 只要选区碰到统计表，就复制整张数据表（与「复制表格」按钮内容相同），
      // 不带标题、说明和按钮，也不会因为只选中一部分而丢列。
      e.clipboardData.setData('text/html', copyHtml);
      e.clipboardData.setData('text/plain', copyTsv);
      e.preventDefault();
    }});

  }})();
  </script>
</body>
</html>
"""


def render_html(rows):
    page_table, copy_table, tsv = render_tables(rows)
    copy_doc = ('<html xmlns:o="urn:schemas-microsoft-com:office:office" '
                'xmlns:x="urn:schemas-microsoft-com:office:excel"><head><meta charset="utf-8"></head><body>'
                '<!--StartFragment-->' + copy_table + '<!--EndFragment--></body></html>')
    return PAGE.format(
        page_table=page_table,
        copy_html_escaped=html.escape(copy_doc, quote=False),
        tsv_escaped=html.escape(tsv, quote=False),
    )


def build_local(rows=None):
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    if rows is None:
        rows = ex.load_rows()
    doc = render_html(rows)
    INDEX_OUT.write_text(doc, encoding="utf-8")
    COPY_OUT.write_text(doc, encoding="utf-8")
    return INDEX_OUT, len(rows)


def ensure_verify_file():
    p = WEB_DIR / VERIFY_TXT
    if not p.exists() or p.read_text(encoding="utf-8") != VERIFY_CONTENT:
        raise RuntimeError(f"验证文件缺失或内容不符: {p}")
    return p


def build_zip_bytes():
    ensure_verify_file()
    buf = io.BytesIO()
    included = []
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(INDEX_OUT, "index.html")
        included.append("index.html")
        for txt_file in sorted(WEB_DIR.glob("*.txt")):
            z.write(txt_file, txt_file.name)
            included.append(txt_file.name)
    return buf.getvalue(), included


def publish_dropfly():
    if not API_KEY_FILE.exists():
        raise FileNotFoundError(f"Missing Dropfly API key file: {API_KEY_FILE}")
    key = API_KEY_FILE.read_text(encoding="utf-8").strip()
    zip_bytes, included = build_zip_bytes()
    boundary = "----dropfly" + uuid.uuid4().hex
    parts = [
        (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="file"; filename="site.zip"\r\n'
            f'Content-Type: application/zip\r\n\r\n'
        ).encode() + zip_bytes + b"\r\n",
        (
            f'--{boundary}\r\n'
            f'Content-Disposition: form-data; name="entryFile"\r\n\r\n'
            f'index.html\r\n'
        ).encode(),
        f"--{boundary}--\r\n".encode(),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        f"https://dropfly.cn/api/v1/deployments/{DEPLOYMENT_ID}/files",
        data=body,
        method="PUT",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8", "replace")
            code = r.status
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        raw = re.sub(r"dfly_[A-Za-z0-9_-]+", "dfly_[redacted]", raw)
        raise RuntimeError(f"Dropfly upload failed HTTP {e.code}: {raw[:500]}") from e
    data = json.loads(raw).get("data", {})
    return dict(status=code, version=data.get("version"), url=data.get("url", PUBLIC_URL), files=included)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--publish", action="store_true", help="Upload built index.html and web/*.txt to Dropfly")
    args = ap.parse_args()
    out, n = build_local()
    print(f"Built {out} ({n} trading days)")
    if args.publish:
        res = publish_dropfly()
        print(f"Published version {res['version']} to {res['url']} with files: {res['files']}")


if __name__ == "__main__":
    main()
