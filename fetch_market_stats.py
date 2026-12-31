#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A股每日盘后大盘统计 —— 按用户复盘表口径抓取公开数据。

用法:
    python fetch_market_stats.py                 # 最近一个已收盘交易日
    python fetch_market_stats.py --date 2026-12-18
    python fetch_market_stats.py --date 2026-12-18 --json-only
    python fetch_market_stats.py --date 2026-12-18 --save out.json

依赖: requests, pandas, baostock

字段与数据源 (均来自实时接口返回, 不做估算):
 1 上证收盘/涨跌幅          东方财富 push2his 日K (http)
 2 上证主力净流入/净占比     东方财富 push2his 资金流日K secid=1.000001
 3 上证成交额=7天逆回购      左: 上证日K成交额; 右: 上交所 GC007(7天国债逆回购) 成交额
                           (注意: 与央行7天逆回购操作量不符; 央行公告同时列出供参考)
 4 涨停热点板块             东方财富涨停池 所属行业 计数 (用户表里混有概念/个股, 只能近似)
 5 连板梯队 2+3+4+5+6+7板+一字  东方财富涨停池 连板数 + 全市场日线判断一字(开=高=低=收=涨停)
 6 涨停 30cm-20cm-10cm       东方财富涨停池按代码分档
   跌幅 20cm跌停+10cm左右跌幅+10%~20%跌幅   baostock 全市场日线 (不含北交所)
 7 融资净买入               东方财富数据中心 RPTA_RZRQ_LSHJ 的 RZJME (融资买入-融资偿还)
 8 上证流入/流出             实为沪深两市主力净流入 = 上证+深证主力净流入
 9 IF 中信期货多/空持仓及增减 中金所 成交持仓排名 CSV, 取当月(最近未交割)合约
"""
import argparse
import csv
import datetime as dt
import html
import io
import json
import math
import re
import sys
import time
from collections import Counter

import requests

UA = {"User-Agent": "Mozilla/5.0"}
SESSION = requests.Session()
SESSION.headers.update(UA)


def get(url, *, params=None, tries=6, timeout=25):
    last = None
    for i in range(tries):
        try:
            r = SESSION.get(url, params=params, timeout=timeout)
            if r.status_code == 200:
                return r
            last = RuntimeError(f"HTTP {r.status_code} for {url}")
        except Exception as e:  # noqa
            last = e
        time.sleep(min(3 + 3 * i, 12))
    raise last


def d8(date_iso):
    return date_iso.replace("-", "")


# ---------------------------------------------------------------- 指数日K
def em_kline(secid, beg, end):
    url = "http://push2his.eastmoney.com/api/qt/stock/kline/get"
    params = dict(secid=secid, fields1="f1,f2,f3,f4,f5,f6",
                  fields2="f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
                  klt=101, fqt=1, beg=d8(beg), end=d8(end))
    data = get(url, params=params).json().get("data") or {}
    out = {}
    for k in data.get("klines", []):
        p = k.split(",")
        out[p[0]] = dict(open=float(p[1]), close=float(p[2]), high=float(p[3]), low=float(p[4]),
                         volume=float(p[5]), amount=float(p[6]),
                         pct=float(p[8]) if len(p) > 8 else None)
    return out


def compute_lwr(kl, target_iso, n=9, m1=3):
    dates = sorted(d for d in kl if d <= target_iso)
    if len(dates) < n:
        return None
    lwr1 = None
    for i in range(n - 1, len(dates)):
        win = [kl[dates[j]] for j in range(i - n + 1, i + 1)]
        hhv = max(x["high"] for x in win)
        llv = min(x["low"] for x in win)
        rsv = (hhv - kl[dates[i]]["close"]) / (hhv - llv) * 100 if hhv != llv else 50.0
        lwr1 = rsv if lwr1 is None else (rsv + (m1 - 1) * lwr1) / m1
    return round(lwr1, 2) if lwr1 is not None else None


def trading_days(end_iso, lookback=100):
    end = dt.date.fromisoformat(end_iso)
    beg = end - dt.timedelta(days=lookback)
    kl = em_kline("1.000001", beg.isoformat(), end_iso)
    return sorted(kl), kl


def resolve_date(arg):
    today = dt.date.today()
    now = dt.datetime.now()
    days, _ = trading_days(today.isoformat(), 40)
    if arg:
        if arg not in days:
            raise SystemExit(f"{arg} 不是交易日或无数据 (最近交易日: {days[-3:]})")
        return arg
    last = days[-1]
    # 当天是交易日但尚未收盘(15:05前) -> 用上一交易日
    if last == today.isoformat() and now.time() < dt.time(15, 5):
        last = days[-2]
    return last


# ---------------------------------------------------------------- 资金流
def em_fflow(secid):
    url = "http://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
    params = dict(lmt=0, klt=101, secid=secid, fields1="f1,f2,f3,f7",
                  fields2="f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65")
    data = get(url, params=params).json().get("data") or {}
    out = {}
    for k in data.get("klines", []):
        p = k.split(",")
        out[p[0]] = dict(main_net=float(p[1]), main_pct=float(p[6]))
    return out


# ---------------------------------------------------------------- 涨停/跌停池
def em_pool(kind, date_iso):
    ep = {"zt": "getTopicZTPool", "dt": "getTopicDTPool"}[kind]
    url = f"https://push2ex.eastmoney.com/{ep}"
    params = dict(ut="7eea3edcaed734bea9cbfc24409ed989", dpt="wz.ztzt", Pageindex=0,
                  pagesize=10000, sort="fbt:asc" if kind == "zt" else "fund:asc", date=d8(date_iso))
    data = get(url, params=params).json().get("data")
    if not data:
        return []
    return data.get("pool") or []


def board_of(code):
    code = str(code).zfill(6)
    if code.startswith(("8", "4", "92")):
        return 30
    if code.startswith(("300", "301", "688", "689")):
        return 20
    return 10


# ---------------------------------------------------------------- 全市场日线 (baostock)
def bs_daily(dates):
    import baostock as bs
    import pandas as pd
    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError("baostock login failed: " + lg.error_msg)
    out = {}
    try:
        for d in dates:
            rs = bs.query_daily_history_k_AStock(date=d)
            rows = []
            while rs.error_code == "0" and rs.next():
                rows.append(rs.get_row_data())
            if not rows:
                raise RuntimeError(f"baostock 无 {d} 数据")
            df = pd.DataFrame(rows, columns=rs.fields)
            for c in ["open", "high", "low", "close", "preclose", "pctChg"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            out[d] = df
    finally:
        bs.logout()
    return out


def limit_ratio(code, is_st):
    c = code.split(".")[1]
    if c.startswith(("30", "68")):
        return 0.20
    if is_st == "1":
        return 0.05
    return 0.10


def round2(x):
    return math.floor(x * 100 + 0.5 + 1e-6) / 100


def analyse_market(frames, target):
    """返回 target 日的 一字涨停、跌幅分档 等 (沪深, 不含北交所)。"""
    df = frames[target].copy()
    df["ratio"] = [limit_ratio(c, s) for c, s in zip(df["code"], df["isST"])]
    df["lup"] = [round2(p * (1 + r)) for p, r in zip(df["preclose"], df["ratio"])]
    df["ldn"] = [round2(p * (1 - r)) for p, r in zip(df["preclose"], df["ratio"])]
    traded = df["tradestatus"] == "1"
    df["up"] = traded & (df["close"] >= df["lup"] - 1e-6)
    df["dn"] = traded & (df["close"] <= df["ldn"] + 1e-6)
    df["yz"] = df["up"] & (df["open"] == df["close"]) & (df["high"] == df["low"])
    t = df.set_index("code")
    t = t[t["tradestatus"] == "1"]
    is20 = t.index.str.split(".").str[1].str.startswith(("30", "68"))
    pct = t["pctChg"]
    dn20 = int((t["dn"] & is20).sum())                          # 20cm 跌停
    dn10_like = int(((~is20) & (pct <= -9.5)).sum())            # 非20cm 10cm跌停/大跌(剔除ST后5%跌停不计入，且不与20cm重复计数)
    mid = int(((pct <= -10) & (pct > -19.8) & is20).sum())      # 20cm 个股跌 10%~20% (未跌停)
    yz = t[t["yz"]]
    return dict(
        yizi_codes=list(yz.index),
        yizi_non_st=[c for c in yz.index if yz.loc[c, "isST"] != "1"],
        down_20cm_limit=dn20,
        down_10pct_like=dn10_like,
        down_10_to_20=mid,
        down_10cm_limit=int((t["dn"] & ~is20 & (t["isST"] != "1")).sum()),
        st_limit_down=int((t["dn"] & (t["isST"] == "1")).sum()),
        universe=int(len(t)),
    )


# ---------------------------------------------------------------- 央行公告
def pboc_ops(date_iso):
    base = "https://www.pbc.gov.cn/zhengcehuobisi/125207/125213/125431/125475"
    links = []
    for i in range(1, 4):
        url = f"{base}/index.html" if i == 1 else f"{base}/17081-{i}.html"
        try:
            s = get(url, timeout=25).text
        except Exception:
            break
        links += re.findall(r'href="(/zhengcehuobisi/125207/125213/125431/125475/(20\d{6})\d*/index\.html)"', s)
        if any(d < d8(date_iso) for _, d in links):
            break
    hits = [u for u, d in dict.fromkeys(links) if d == d8(date_iso)]
    res = []
    for u in hits:
        rr = get("https://www.pbc.gov.cn" + u)
        rr.encoding = "utf-8"
        s = rr.text
        s = re.sub(r"(?s)<(script|style)[^>]*>.*?</\1>", " ", s)
        t = html.unescape(re.sub(r"<[^>]+>", " ", s))
        t = re.sub(r"\s+", " ", t)
        i = t.find("文章来源")
        body = t[i:i + 1500]
        j = body.find("公开市场业务操作室")
        body = body[:j] if j > 0 else body
        res.append(dict(url="https://www.pbc.gov.cn" + u, text=body.strip()))
    parsed = dict(overnight=None, d7=None, d14=None, outright=None)
    for r in res:
        txt = r["text"].replace(" ", "")
        for key, pat in [("overnight", r"(\d+)亿元隔夜逆回购"), ("d7", r"(\d+)亿元7天期逆回购"),
                         ("d14", r"(\d+)亿元14天期逆回购"), ("outright", r"(\d+)亿元买断式逆回购")]:
            m = re.search(pat, txt)
            if m:
                parsed[key] = int(m.group(1))
        if "7天期逆回购操作量为零" in txt:
            parsed["d7"] = 0
    return dict(announcements=res, **parsed)


# ---------------------------------------------------------------- 融资
def margin_history():
    url = "https://datacenter-web.eastmoney.com/api/data/v1/get"
    params = dict(reportName="RPTA_RZRQ_LSHJ", columns="ALL", pageSize=30,
                  sortColumns="DIM_DATE", sortTypes=-1, source="WEB", client="WEB")
    data = get(url, params=params).json()["result"]["data"]
    return {r["DIM_DATE"][:10]: r for r in data}


# ---------------------------------------------------------------- 中金所
def cffex_if(date_iso):
    d = d8(date_iso)
    path = f"/sj/ccpm/{d[:6]}/{d[6:]}/IF_1.csv"
    txt = None
    err = None
    for scheme in ("http", "https"):
        try:
            r = get(f"{scheme}://www.cffex.com.cn{path}", tries=2)
            txt = r.content.decode("gbk", errors="ignore")
            break
        except Exception as e:
            err = e
    if txt is None:
        raise err
    rows = list(csv.reader(io.StringIO(txt)))
    contracts = {}
    for row in rows:
        if len(row) < 12 or not row[1].startswith("IF"):
            continue
        contracts.setdefault(row[1].strip(), []).append(row)
    return contracts


def citic_positions(contracts):
    out = {}
    for c, rows in contracts.items():
        info = dict(long=None, long_chg=None, short=None, short_chg=None, total_long=None)
        for row in rows:
            if row[2].strip() == "999" and row[7].strip():
                info["total_long"] = int(row[7])
            if row[6].strip().startswith("中信期货"):
                info["long"] = int(row[7]); info["long_chg"] = int(row[8])
            if row[9].strip().startswith("中信期货"):
                info["short"] = int(row[10]); info["short_chg"] = int(row[11])
        out[c] = info
    return out


def pick_front_contract(pos):
    """当月合约 = 最近月份且仍有持仓的合约 (交割日当天持仓归零, 自动换到下一个月)。"""
    for c in sorted(pos):
        v = pos[c]
        if (v["total_long"] or 0) > 0 or (v["long"] or 0) > 0 or (v["short"] or 0) > 0:
            return c
    return None


# ---------------------------------------------------------------- 主流程
def fmt_signed(n):
    if n is None:
        return "NA"
    return f"+{n}" if n > 0 else f"{n}"


def build(date_iso):
    res = {"date": date_iso, "errors": {}, "notes": []}
    days, kl = trading_days(date_iso, 120)
    idx = days.index(date_iso)
    prev = days[idx - 1] if idx > 0 else None
    res["prev_trading_day"] = prev

    k = kl[date_iso]
    pct = k["pct"]
    if pct is None and prev:
        pct = (k["close"] / kl[prev]["close"] - 1) * 100
    res["sh_index"] = dict(close=k["close"], pct=pct, amount_yi=round(k["amount"] / 1e8, 2), lwr1=compute_lwr(kl, date_iso))

    try:
        sh = em_fflow("1.000001")
        sz = em_fflow("0.399001")
        res["sh_main_flow"] = dict(date=date_iso, net_yi=round(sh[date_iso]["main_net"] / 1e8, 2),
                                   pct=sh[date_iso]["main_pct"]) if date_iso in sh else None
        if date_iso in sh and date_iso in sz:
            tot = (sh[date_iso]["main_net"] + sz[date_iso]["main_net"]) / 1e8
            res["market_main_flow"] = dict(date=date_iso, net_yi=round(tot, 2), abs_int=int(abs(tot)),
                                          direction="流入" if tot > 0 else "流出")
        else:
            res["market_main_flow"] = None
            res["notes"].append("资金流历史接口只保留最近约120个交易日, 该日期无数据")
    except Exception as e:
        res["errors"]["fund_flow"] = repr(e)

    try:
        g = em_kline("1.204007", date_iso, date_iso)
        res["gc007"] = dict(amount_yi=round(g[date_iso]["amount"] / 1e8, 2),
                            amount_yi_int=int(round(g[date_iso]["amount"] / 1e8)))
    except Exception as e:
        res["errors"]["gc007"] = repr(e)

    try:
        res["pboc"] = pboc_ops(date_iso)
    except Exception as e:
        res["errors"]["pboc"] = repr(e)

    try:
        zt = em_pool("zt", date_iso)
        boards = {30: 0, 20: 0, 10: 0}
        for x in zt:
            boards[board_of(x["c"])] += 1
        res["limit_up"] = dict(total=len(zt), cm30=boards[30], cm20=boards[20], cm10=boards[10],
                               text=f"{boards[30]}-{boards[20]}-{boards[10]}")
        ladder = {n: 0 for n in range(2, 8)}
        higher = 0
        for x in zt:
            n = int(x.get("lbc") or 1)
            if 2 <= n <= 7:
                ladder[n] += 1
            elif n > 7:
                higher += 1
        res["ladder_counts"] = {str(n): ladder[n] for n in ladder}
        if higher:
            res["ladder_counts"]["8+"] = higher
        cnt = Counter((x.get("hybk") or "").rstrip("Ⅱ") for x in zt)
        res["hot_industries"] = [dict(industry=a, count=b) for a, b in cnt.most_common() if b >= 3]
        res["zt_list"] = [dict(code=x["c"], name=x["n"], lbc=x.get("lbc"), industry=x.get("hybk"),
                               first_seal=x.get("fbt"), breaks=x.get("zbc")) for x in zt]
    except Exception as e:
        res["errors"]["zt_pool"] = repr(e)
    try:
        dtp = em_pool("dt", date_iso)
        res["limit_down_pool"] = dict(total=len(dtp), codes=[x["c"] for x in dtp])
    except Exception as e:
        res["errors"]["dt_pool"] = repr(e)

    try:
        hist = [d for d in days if d <= date_iso][-1:]
        frames = bs_daily(hist)
        m = analyse_market(frames, date_iso)
        res["market_daily"] = m
        yz_non_st = len(m["yizi_non_st"])
        lc = res.get("ladder_counts", {})
        res["ladder_text"] = "+".join(str(lc.get(str(n), 0)) for n in range(2, 8)) + f"+{yz_non_st}"
        res["down_text"] = f"-{m['down_20cm_limit']}+{m['down_10pct_like']}+{m['down_10_to_20']}"
    except Exception as e:
        res["errors"]["baostock"] = repr(e)

    try:
        mh = margin_history()
        if date_iso in mh:
            r = mh[date_iso]
            res["margin"] = dict(date=date_iso, net_buy_yi=round(r["RZJME"] / 1e8, 2),
                                 balance_yi=round(r["RZYE"] / 1e8, 2))
        else:
            latest = max(mh)
            res["margin"] = dict(date=None, requested=date_iso, latest_available=latest,
                                 latest_net_buy_yi=round(mh[latest]["RZJME"] / 1e8, 2))
    except Exception as e:
        res["errors"]["margin"] = repr(e)

    try:
        pos = citic_positions(cffex_if(date_iso))
        front = pick_front_contract(pos)
        res["if_positions"] = dict(contract=front, **pos.get(front, {}), all=pos)
    except Exception as e:
        res["errors"]["cffex"] = repr(e)
    return res


def summary(r):
    L = []
    d = r["date"]
    L.append(f"===== A股盘后统计 {d} =====")
    si = r["sh_index"]
    L.append(f"上证指数: {si['close']:.2f}点  涨跌幅 {si['pct']:+.2f}%" + (f"  LWR: R{int(si['lwr1'])}({si['lwr1']:.1f})" if si.get('lwr1') is not None else ""))
    f = r.get("sh_main_flow")
    if f:
        L.append(f"上证主力资金: 净流入 {f['net_yi']:+.2f}亿  净占比 {f['pct']:+.2f}%")
    g = r.get("gc007")
    left = int(si["amount_yi"])
    L.append(f"上证成交额=GC007七天国债逆回购成交额: {left}={g['amount_yi_int'] if g else 'NA'}"
             + (f"  (GC007 {g['amount_yi']}亿)" if g else ""))
    p = r.get("pboc")
    if p:
        L.append(f"  参考-央行当日操作: 隔夜逆回购 {p['overnight']}亿, 7天期 {p['d7']}亿, 14天期 {p['d14']}亿, 买断式 {p['outright']}亿")
    hi = r.get("hot_industries")
    if hi is not None:
        L.append("涨停热点行业(>=3家): " + (" ".join(f"{x['industry']}{x['count']}" for x in hi) or "无"))
    if "ladder_text" in r:
        L.append(f"连板梯队(2板+3板+4板+5板+6板+7板+一字): {r['ladder_text']}")
    lu = r.get("limit_up")
    if lu:
        L.append(f"涨停 30cm-20cm-10cm: {lu['text']}  (共{lu['total']}家)")
    if "down_text" in r:
        m = r["market_daily"]
        L.append(f"跌幅 20cm跌停+10cm左右跌幅+10%~20%跌幅: {r['down_text']}")
        L.append(f"  参考: 非ST 10cm跌停 {m['down_10cm_limit']}家, ST跌停 {m['st_limit_down']}家, "
                 f"跌停池(东财) {(r.get('limit_down_pool') or {}).get('total')}家")
    mg = r.get("margin")
    if mg:
        if mg.get("date"):
            L.append(f"融资净买入({mg['date']}): {mg['net_buy_yi']:+.2f}亿")
        else:
            L.append(f"融资净买入: {d} 尚未公布, 最新为 {mg['latest_available']} {mg['latest_net_buy_yi']:+.2f}亿")
    mf = r.get("market_main_flow")
    if mf:
        L.append(f"沪深两市主力净{'流入' if mf['net_yi'] > 0 else '流出'}(表中'上证流入/流出'): {mf['net_yi']:+.2f}亿 -> 记 {mf['abs_int']}")
    ip = r.get("if_positions")
    if ip and ip.get("contract"):
        L.append(f"{ip['contract']} 中信期货: 多单 {ip['long']}{fmt_signed(ip['long_chg'])} = 空单 {ip['short']}{fmt_signed(ip['short_chg'])}")
    if r["errors"]:
        L.append("抓取失败: " + json.dumps(r["errors"], ensure_ascii=False))
    for n in r["notes"]:
        L.append("注意: " + n)
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser(description="A股每日盘后大盘统计")
    ap.add_argument("--date", help="交易日 YYYY-MM-DD, 默认最近一个已收盘交易日")
    ap.add_argument("--json-only", action="store_true")
    ap.add_argument("--save", help="把 JSON 保存到文件")
    a = ap.parse_args()
    date_iso = resolve_date(a.date)
    r = build(date_iso)
    js = json.dumps(r, ensure_ascii=False, indent=2, default=str)
    if a.save:
        with open(a.save, "w", encoding="utf-8") as fh:
            fh.write(js)
    if a.json_only:
        print(js)
    else:
        print(summary(r))
        print()
        print(js)


if __name__ == "__main__":
    main()
