#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把盘后统计导出成用户复盘表「汇总」的样式（按用户 12/15-12/17 截图的列顺序）。

每个交易日占 2 行，最新日期在最上面。
列顺序（截图）:
 日期 | 上证收盘 | 涨跌幅 | 上证主力净额 | 主力净占比 | 上证成交额=GC007 | 热点 | 空 |
 R(威廉LWR)-KDJ-机构资金-多空 | R85大N支 | 连板梯队(2+3+4+5+6+7+一字) | 涨停(30-20-10cm)-跌幅分档 |
 备注空栏 | 30分钟/60分钟多空 |‖黑线‖ 融资净买入 | 两市主力净流入/流出 | 中信IF当月多空
"""
import datetime as dt
import glob
import json
import math
import os
import pickle
import sys

import openpyxl
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

FOLDER = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(FOLDER, "A股盘后大盘统计.xlsx")

# 早期 JSON 在 LWR / 跌幅分档修正、12/21 新浪兜底之前保存，使用已核对的值
VERIFIED_LWR = {"2026-12-15": 44.43, "2026-12-16": 49.28, "2026-12-17": 53.67,
                "2026-12-18": 56.43, "2026-12-21": 61.89}
VERIFIED_DOWN = {"2026-12-15": "-2+46+13", "2026-12-16": "-1+36+4", "2026-12-17": "-2+22+4",
                 "2026-12-18": "-3+19+9", "2026-12-21": "-3+13+3"}
VERIFIED_LADDER = {"2026-12-21": "3+5+1+0+0+0+3"}

RED, GREEN, BLACK = "FFFF0000", "FF00B050", "FF000000"
BLUE_FILL = "FFDEF0F6"
BLUE_LINE, GREEN_LINE = "FFBBD4E8", "FF9BBB59"


def fmt_signed(n):
    n = int(n or 0)
    return f"+{n}" if n > 0 else f"{n}"


def fmt_abs(x, decimals=2):
    """用户表里不写正负号，方向用红绿表示。"""
    if x is None:
        return None
    a = abs(float(x))
    if decimals == 0 or abs(a - round(a)) < 1e-9:
        return f"{int(round(a))}"
    s = f"{a:.{decimals}f}".rstrip("0").rstrip(".")
    return s


def dir_color(x):
    if x is None:
        return BLACK
    return RED if float(x) >= 0 else GREEN


def load_klines():
    """上证指数与 GC007 日K，用来判断 成交额=GC007 两侧的颜色。"""
    sys.path.insert(0, FOLDER)
    cache_sh = os.path.join(FOLDER, "cache", "sh_kline_2026.pkl")
    cache_gc = os.path.join(FOLDER, "cache", "gc007_2026.pkl")
    try:
        import fetch_market_stats as f
        sh = f.em_kline("1.000001", "20260101", dt.date.today().isoformat())
        gc = f.em_kline("1.204007", "20260101", dt.date.today().isoformat())
        pickle.dump(sh, open(cache_sh, "wb"))
        pickle.dump(gc, open(cache_gc, "wb"))
        return sh, gc
    except Exception as e:  # 网络失败时用缓存
        print("kline fetch failed, using cache:", e)
        sh = pickle.load(open(cache_sh, "rb")) if os.path.exists(cache_sh) else {}
        gc = pickle.load(open(cache_gc, "rb")) if os.path.exists(cache_gc) else {}
        return sh, gc


def load_rows():
    sh, gc = load_klines()
    rows = []
    for fp in sorted(glob.glob(os.path.join(FOLDER, "stats_????-??-??.json")), reverse=True):
        r = json.load(open(fp, encoding="utf-8"))
        d = r["date"]
        si, sf, mf = r.get("sh_index", {}), r.get("sh_main_flow", {}), r.get("market_main_flow", {})
        g, lu, mg, ip = r.get("gc007", {}), r.get("limit_up", {}), r.get("margin", {}), r.get("if_positions", {})

        lwr = si.get("lwr1")
        if lwr is None:
            lwr = VERIFIED_LWR.get(d)
        hot = "".join(f"{x['industry']}{x['count']}" for x in (r.get("hot_industries") or [])[:3])
        ladder = r.get("ladder_text") or VERIFIED_LADDER.get(d) or ""
        up = lu.get("text") or ""
        down = VERIFIED_DOWN.get(d) or r.get("down_text") or ""

        amt = si.get("amount_yi")
        amt_txt = f"{int(math.floor(amt))}" if amt is not None else ""
        gc_txt = f"{g['amount_yi_int']}" if g.get("amount_yi_int") is not None else ""

        # 左侧上证成交额：跟随上证当日涨跌（涨红跌绿）
        left_color = dir_color(si.get("pct"))
        # 右侧 GC007 成交额：跟随 GC007 当日K线阴阳（收盘>=开盘 红，收盘<开盘 绿）
        gk = gc.get(d)
        right_color = (RED if gk["close"] >= gk["open"] else GREEN) if gk else BLACK

        mg_val = mg["net_buy_yi"] if (mg.get("date") == d and mg.get("net_buy_yi") is not None) else None
        mf_net = mf.get("net_yi")

        if ip.get("contract"):
            if_txt = f"{ip['long']}{fmt_signed(ip['long_chg'])}={ip['short']}{fmt_signed(ip['short_chg'])}"
            if_long = f"{ip['long']}{fmt_signed(ip['long_chg'])}"
            if_short = f"{ip['short']}{fmt_signed(ip['short_chg'])}"
            if_long_color = RED if (ip.get("long_chg") or 0) > 0 else (GREEN if (ip.get("long_chg") or 0) < 0 else BLACK)
            if_short_color = RED if (ip.get("short_chg") or 0) > 0 else (GREEN if (ip.get("short_chg") or 0) < 0 else BLACK)
        else:
            if_txt = ""
            if_long = if_short = ""
            if_long_color = if_short_color = BLACK

        rows.append(dict(
            date=d, close=si.get("close"), pct=si.get("pct"),
            sh_flow=sf.get("net_yi"), sh_flow_pct=sf.get("pct"),
            amt=amt_txt, gc=gc_txt, left_color=left_color, right_color=right_color,
            hot=hot, lwr=lwr, ladder=ladder, up=up, down=down,
            mg=mg_val, mf=mf_net, if_txt=if_txt,
            if_long=if_long, if_short=if_short,
            if_long_color=if_long_color, if_short_color=if_short_color,
        ))
    return rows


# 列定义: key, 宽度(字符), 表头
COLS = [
    ("date", 9.5, "日期"),
    ("close", 10.0, "收盘价"),
    ("pct", 6.8, "涨跌幅"),
    ("sh_flow", 9.6, "主力净流入\n净额"),
    ("sh_pct", 8.6, "主力净流入\n净占比"),
    ("amt", 10.6, "上证-逆回购\n（亿）"),
    ("hot", 15.5, "热点"),
    ("kong", 3.3, ""),
    ("ind", 14.4, "威廉-KDJ-机构资金-多空"),
    ("big", 11.0, ""),
    ("ladder", 14.0, "连板梯队\n2+3+4+5+6+7板+一字"),
    ("updown", 13.0, "涨停-跌幅分档"),
    ("note", 60.6, ""),
    ("m3060", 9.7, "30分钟/60分钟多空"),
    ("margin", 3.9, "融资\n亿"),
    ("inflow", 4.2, "流入"),
    ("if", 15.5, "IF"),
]
LEFT_BLOCK = {"date", "close", "pct", "sh_flow", "sh_pct"}  # 淡蓝底、浅蓝边框


def export(rows, out_path=OUT):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "汇总"
    ws.sheet_view.showGridLines = False

    for i, (_, w, _) in enumerate(COLS, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    idx = {k: i for i, (k, _, _) in enumerate(COLS, start=1)}

    def side(style, color):
        return Side(style=style, color=color)

    def box(key, top=True, bottom=True):
        line = BLUE_LINE if key in LEFT_BLOCK else GREEN_LINE
        left_color, left_style = line, "medium"
        if key == "margin":
            left_color = BLACK  # 30/60分钟多空 与 融资 之间的黑色竖线
        return Border(left=side(left_style, left_color), right=side("medium", line),
                      top=side("medium", line) if top else None,
                      bottom=side("medium", line) if bottom else None)

    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    just = Alignment(horizontal="justify", vertical="center", wrap_text=True)

    # 表头（1 行）
    ws.row_dimensions[1].height = 32
    for i, (k, _, title) in enumerate(COLS, start=1):
        c = ws.cell(1, i, title)
        c.font = Font(name="宋体", size=9, color="FF333333")
        c.fill = PatternFill("solid", fgColor="FFEBF6FF")
        c.alignment = center
        c.border = box(k)

    r = 2
    for row in rows:
        r2 = r + 1
        ws.row_dimensions[r].height = 14
        ws.row_dimensions[r2].height = 17.5
        for k, _, _ in COLS:
            col = idx[k]
            ws.merge_cells(start_row=r, start_column=col, end_row=r2, end_column=col)
            for rr in (r, r2):
                c = ws.cell(rr, col)
                c.border = box(k)
                c.alignment = center
                if k in LEFT_BLOCK and k != "date":
                    c.fill = PatternFill("solid", fgColor=BLUE_FILL)
                else:
                    c.fill = PatternFill("solid", fgColor="FFFFFFFF")

        def put(k, value, font, align=None):
            c = ws.cell(r, idx[k])
            c.value = value
            c.font = font
            if align:
                c.alignment = align

        d = dt.date.fromisoformat(row["date"])
        put("date", d, Font(name="Arial", size=9, color=BLACK))
        ws.cell(r, idx["date"]).number_format = "yyyy/mm/dd"

        pc = dir_color(row["pct"])
        put("close", f"{row['close']:.2f}点", Font(name="宋体", size=10.5, color=pc))
        put("pct", abs(row["pct"]) / 100, Font(name="Arial", size=10.5, color=pc))
        ws.cell(r, idx["pct"]).number_format = "0.00%"

        mc = dir_color(row["sh_flow"])
        put("sh_flow", f"{fmt_abs(row['sh_flow'])}亿", Font(name="微软雅黑", size=10.5, color=mc))
        put("sh_pct", abs(row["sh_flow_pct"]) / 100, Font(name="Arial", size=10.5, color=mc))
        ws.cell(r, idx["sh_pct"]).number_format = "0.00%"

        amt_rich = CellRichText(
            TextBlock(InlineFont(rFont="Arial", sz=9, color=row["left_color"]), f"{row['amt']}="),
            TextBlock(InlineFont(rFont="Arial", sz=9, color=row["right_color"]), row["gc"]),
        )
        put("amt", amt_rich, Font(name="Arial", size=9))

        put("hot", row["hot"], Font(name="宋体", size=6.5, bold=True, color=BLACK), just)

        if row["lwr"] is not None:
            put("ind", f"R{int(row['lwr'])}", Font(name="Arial", size=9, color=BLACK), just)

        put("ladder", row["ladder"], Font(name="Arial", size=9, color=BLACK))

        ud = CellRichText(
            TextBlock(InlineFont(rFont="Arial", sz=8, b=True, color=RED), row["up"]),
            TextBlock(InlineFont(rFont="Arial", sz=8, b=True, color=GREEN), row["down"]),
        )
        put("updown", ud, Font(name="Arial", size=8, bold=True), just)

        if row["mg"] is not None:
            put("margin", float(fmt_abs(row["mg"])), Font(name="Arial", size=6.5, color=dir_color(row["mg"])))
        else:
            put("margin", "待公布", Font(name="宋体", size=6, color="FF888888"))

        if row["mf"] is not None:
            put("inflow", int(abs(row["mf"])), Font(name="Calibri", size=10.5, color=dir_color(row["mf"])), just)

        if row["if_txt"]:
            if_rich = CellRichText(
                TextBlock(InlineFont(rFont="Calibri", sz=7.5, color=row["if_long_color"]), row["if_long"]),
                TextBlock(InlineFont(rFont="Calibri", sz=7.5, color=BLACK), "="),
                TextBlock(InlineFont(rFont="Calibri", sz=7.5, color=row["if_short_color"]), row["if_short"]),
            )
            put("if", if_rich, Font(name="Calibri", size=7.5, color=BLACK),
                Alignment(horizontal="left", vertical="center", wrap_text=True))
        r = r2 + 1

    ws.freeze_panes = "B2"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.print_area = f"A1:{get_column_letter(len(COLS))}{r - 1}"
    wb.save(out_path)
    return out_path


if __name__ == "__main__":
    rows = load_rows()
    print("Saved:", export(rows), "days:", len(rows))
    for x in rows:
        print(x)
