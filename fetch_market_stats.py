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
import calendar
import csv
import os
import pickle
import socket
import struct
import subprocess
import zipfile
import datetime as dt
import html
import io
import json
import math
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import requests

UA = {"User-Agent": "Mozilla/5.0"}
SESSION = requests.Session()
SESSION.headers.update(UA)

FAST_TIMEOUT = (3, 6)
_DOWN = {}
_CACHE = {}
_SOURCES = {}
_FALLBACK_NOTES = []
TENCENT_KLINE_HOSTS = (
    "https://web.ifzq.gtimg.cn",
    "https://proxy.finance.qq.com/ifzqgtimg",
    "https://ifzq.gtimg.cn",
)


def _log_fallback(label, error):
    msg = f"{label}: {type(error).__name__}: {error}"
    if msg not in _FALLBACK_NOTES:
        _FALLBACK_NOTES.append(msg)
    print("[fallback] " + msg, file=sys.stderr, flush=True)


def get(url, *, params=None, tries=2, timeout=FAST_TIMEOUT, headers=None):
    parsed = urlsplit(url)
    # push2his 的日K与资金流共用同一服务；同一进程内避免重复等待已失效的服务。
    key = parsed.hostname if parsed.hostname == "push2his.eastmoney.com" else (
        parsed.scheme + "://" + parsed.netloc + parsed.path)
    if parsed.hostname == "push2his.eastmoney.com" and key in _DOWN:
        raise RuntimeError(f"跳过本次已失效的主源 {key}: {_DOWN[key]}")
    if isinstance(timeout, (int, float)):
        timeout = (min(3, timeout), min(8, timeout))
    tries = max(1, min(tries, 3))
    last = None
    for i in range(tries):
        retry = True
        try:
            kw = dict(params=params, timeout=timeout)
            if headers:
                kw["headers"] = headers
            r = SESSION.get(url, **kw)
            if r.status_code == 200:
                return r
            last = RuntimeError(f"HTTP {r.status_code} for {url}")
            if r.status_code in (400, 401, 403, 404, 410, 429):
                retry = False
        except Exception as e:  # noqa
            last = e
            if isinstance(e, requests.exceptions.Timeout):
                if parsed.hostname == "push2his.eastmoney.com":
                    _DOWN[key] = type(e).__name__
                    retry = False
        if not retry:
            break
        if i + 1 < tries:
            time.sleep(0.5)
    if parsed.hostname == "push2his.eastmoney.com":
        _DOWN[key] = str(last)
    raise last


def d8(date_iso):
    return date_iso.replace("-", "")


def _iso(value):
    s = d8(value)
    return dt.datetime.strptime(s, "%Y%m%d").date().isoformat()


def _finite(value):
    x = float(value)
    if not math.isfinite(x):
        raise ValueError(f"非有限数值: {value}")
    return x


def _signed_pct(close, prev):
    if not prev:
        return None
    raw = (close / prev - 1) * 100
    return round2(raw) if close >= prev else -round2(-raw)


# ---------------------------------------------------------------- 指数日K
def _parse_em_kline(secid, beg, end):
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


def _parse_tencent_quote(content):
    out = {}
    for line in content.decode("gbk").splitlines():
        if '="' in line:
            k, v = line.split('="', 1)
            out[k.removeprefix("v_")] = v.rsplit('"', 1)[0].split("~")
    return out


def _tencent_kline_host(host, sym, beg, end):
    out = {}
    cursor = end
    quote = None
    for page in range(20):
        # 最近数据沿用已核对的请求；历史日期明确指定结束日。
        end_param = "" if page == 0 and end >= dt.date.today().isoformat() else end if page == 0 else cursor
        param = f"{sym},day,,{end_param},320,"
        r = get(host + "/appstock/app/newfqkline/get", params={"param": param},
                tries=1, headers={"Referer": "https://gu.qq.com/"})
        node = (r.json().get("data") or {}).get(sym) or {}
        rows = node.get("day") or []
        if not rows:
            raise RuntimeError(f"腾讯 {sym} 日K为空")
        prev = None
        added = {}
        for x in rows:
            day = _iso(x[0])
            o, c, h, l = [_finite(v) for v in x[1:5]]
            v = _finite(x[5])
            amount = v * 1000 if sym == "sh204007" else _finite(x[8]) * 10000
            added[day] = dict(open=o, close=c, high=h, low=l, volume=v, amount=amount,
                              pct=_signed_pct(c, prev))
            prev = c
        # 分页交界处，上一页最早一根需要用更早一页的收盘价计算涨跌幅。
        if out:
            first_existing = min(out)
            earlier = [d for d in added if d < first_existing]
            if earlier:
                out[first_existing]["pct"] = _signed_pct(out[first_existing]["close"],
                                                        added[max(earlier)]["close"])
        for day, bar in added.items():
            out.setdefault(day, bar)
        if page == 0:
            quote = (node.get("qt") or {}).get(sym)

        # 第一页若没有覆盖结束日，不代表错误（可能是休市日）。
        first = min(added)
        if first < beg or len(rows) < 300:
            break
        next_cursor = (dt.date.fromisoformat(first) - dt.timedelta(days=1)).isoformat()
        if page > 0 and next_cursor >= cursor:
            raise RuntimeError("腾讯日K分页没有前进")
        cursor = next_cursor
    else:
        raise RuntimeError("腾讯日K分页次数过多")

    selected = {d: dict(v) for d, v in sorted(out.items()) if beg <= d <= end}
    if not selected:
        raise RuntimeError(f"腾讯 {sym} 在 {beg} 至 {end} 无日K")

    latest = max(d for d in out if d <= end) if any(d <= end for d in out) else None
    if latest in selected:
        qday = ""
        try:
            qday = _iso(quote[30][:8]) if quote else ""
        except Exception:
            pass
        if not qday:
            try:
                qr = get("https://qt.gtimg.cn/q=" + sym, tries=1)
                quote = _parse_tencent_quote(qr.content).get(sym)
                qday = _iso(quote[30][:8]) if quote else ""
            except Exception:
                quote = None
                qday = ""
        if qday == latest:
            cur = selected[latest]
            if len(quote) <= 35:
                raise RuntimeError(f"腾讯 {sym} 收盘行情字段缺失")
            if quote[30][8:12] < "1500" and latest == dt.date.today().isoformat():
                # 收盘前的调用仍保留日K；build 会拒绝未收盘的备用数据。
                cur["_intraday"] = True
            elif [cur["open"], cur["close"], cur["high"], cur["low"]] != [
                    float(quote[5]), float(quote[3]), float(quote[33]), float(quote[34])]:
                raise RuntimeError(f"腾讯 {sym} {latest} 日K与行情快照不一致")
            else:
                exact = _finite(quote[35].split("/")[2])
                if abs(exact - cur["amount"]) >= 1000:
                    raise RuntimeError(f"腾讯 {sym} {latest} 成交额不一致")
                cur["amount"] = exact
                cur["pct"] = _finite(quote[32])
    return selected


def tencent_kline(secid, beg, end, require_end=False):
    sym = {"1.000001": "sh000001", "1.204007": "sh204007"}.get(secid)
    if not sym:
        raise ValueError(f"没有配置腾讯日K备用源: {secid}")
    beg, end = _iso(beg), _iso(end)
    key = ("tx_kline", secid, beg, end)
    if key in _CACHE:
        out, source = _CACHE[key]
        if not require_end or end in out:
            return {d: dict(v) for d, v in out.items()}, source

    # 复用本次进程中范围更大的腾讯日K，避免重复请求。
    for ck, cv in _CACHE.items():
        if isinstance(ck, tuple) and len(ck) == 4 and ck[0] == "tx_kline" and ck[1] == secid:
            if ck[2] <= beg and ck[3] >= end:
                out = {d: dict(v) for d, v in cv[0].items() if beg <= d <= end}
                if out and (not require_end or end in out):
                    return out, cv[1]

    errors = []
    for host in TENCENT_KLINE_HOSTS:
        try:
            out = _tencent_kline_host(host, sym, beg, end)
            if require_end and end not in out:
                raise RuntimeError(f"腾讯 {sym} 缺少 {end} 日K")
            source = f"腾讯 newfqkline/get ({urlsplit(host).hostname}) 与 qt.gtimg.cn/行情快照"
            _CACHE[key] = (out, source)
            return {d: dict(v) for d, v in out.items()}, source
        except Exception as e:
            errors.append(f"{host}: {e}")
            _log_fallback(f"腾讯 {sym} {urlsplit(host).hostname}", e)
    raise RuntimeError("腾讯日K全部入口失败: " + " | ".join(errors))


def _check_kline(out, end, require_end):
    if not out:
        raise RuntimeError("日K返回为空")
    if require_end:
        if end not in out:
            raise RuntimeError(f"日K缺少 {end}")
        bar = out[end]
        for c in ("open", "close", "high", "low", "amount"):
            _finite(bar[c])
        if bar["pct"] is not None:
            _finite(bar["pct"])
        if bar.get("_intraday"):
            raise RuntimeError(f"{end} 尚未收盘")


def _kline(secid, beg, end, require_end=False):
    beg, end = _iso(beg), _iso(end)
    field = "gc007" if secid == "1.204007" else "sh_index"
    try:
        out = _parse_em_kline(secid, beg, end)
        _check_kline(out, end, require_end)
        source = "东方财富 push2his 日K"
    except Exception as primary_error:
        if secid not in ("1.000001", "1.204007"):
            raise
        _log_fallback(f"{field} 主源失败，切换腾讯", primary_error)
        out, source = tencent_kline(secid, beg, end, require_end=require_end)
        _check_kline(out, end, require_end)
    _SOURCES[field] = source
    return out


def em_kline(secid, beg, end):
    return _kline(secid, beg, end, require_end=(d8(beg) == d8(end)))


def szse_is_trading_day(date_iso):
    date_iso = _iso(date_iso)
    month = date_iso[:7]
    key = ("szse_calendar", month)
    if key not in _CACHE:
        r = get("https://www.szse.cn/api/report/exchange/onepersistenthour/monthList",
                params={"month": month})
        data = r.json().get("data")
        if not isinstance(data, list) or not data:
            raise RuntimeError(f"深交所未返回 {month} 交易日历")
        cal = {}
        for row in data:
            if str(row.get("jybz")) not in ("0", "1"):
                raise RuntimeError("深交所交易日历字段异常")
            cal[_iso(row["jyrq"])] = str(row["jybz"]) == "1"
        year, mon = map(int, month.split("-"))
        expected = {f"{month}-{n:02d}" for n in range(1, calendar.monthrange(year, mon)[1] + 1)}
        if set(cal) != expected:
            raise RuntimeError("深交所交易日历不完整")
        _CACHE[key] = cal
    return _CACHE[key][date_iso]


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


def trading_days(end_iso, lookback=100, require_end=False):
    end = dt.date.fromisoformat(end_iso)
    beg = end - dt.timedelta(days=lookback)
    kl = _kline("1.000001", beg.isoformat(), end_iso, require_end=require_end)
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
def _parse_flow(url, secid, params):
    data = get(url, params=params).json().get("data") or {}
    if data.get("code") is not None and str(data["code"]) != secid.split(".")[1]:
        raise RuntimeError(f"资金流代码不符: {data.get('code')} != {secid}")
    out = {}
    for k in data.get("klines") or []:
        p = k.split(",")
        out[p[0]] = dict(main_net=_finite(p[1]), main_pct=_finite(p[6]))
    if not out:
        raise RuntimeError(f"{secid} 资金流为空")
    return out


def em_fflow(secid, date_iso=None):
    primary = "http://push2his.eastmoney.com/api/qt/stock/fflow/daykline/get"
    backup = "https://emdatah5.eastmoney.com/dc/ZJLX/getDBHistoryData"
    fields = dict(fields1="f1,f2,f3,f7",
                  fields2="f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65")
    field = "sh_fund_flow" if secid == "1.000001" else "sz_fund_flow"
    errors = []
    for url, params, source in (
        (primary, dict(lmt=0, klt=101, secid=secid, **fields), "东方财富 push2his 资金流日K"),
        (backup, dict(secid=secid, **fields), "东方财富移动数据中心 emdatah5.eastmoney.com/dc/ZJLX/getDBHistoryData"),
    ):
        try:
            out = _parse_flow(url, secid, params)
            if date_iso and date_iso not in out:
                raise RuntimeError(f"{secid} 缺少 {date_iso} 资金流")
            _SOURCES[field] = source
            return out
        except Exception as e:
            errors.append(str(e))
            _log_fallback(f"{field} {urlsplit(url).hostname}", e)
    raise RuntimeError("资金流获取失败: " + " | ".join(errors))


# ---------------------------------------------------------------- 涨停/跌停池
def em_pool(kind, date_iso):
    ep = {"zt": "getTopicZTPool", "dt": "getTopicDTPool"}[kind]
    params = dict(ut="7eea3edcaed734bea9cbfc24409ed989", dpt="wz.ztzt", Pageindex=0,
                  pagesize=10000, sort="fbt:asc" if kind == "zt" else "fund:asc", date=d8(date_iso))
    field = "limit_up_pool" if kind == "zt" else "limit_down_pool"
    errors = []
    empty_source = None
    for scheme in ("https", "http"):
        url = f"{scheme}://push2ex.eastmoney.com/{ep}"
        try:
            payload = get(url, params=params).json()
            data = payload.get("data")
            if not data:
                empty_source = url
                continue
            pool = data.get("pool")
            if pool is None and data.get("tc") == 0:
                pool = []
            if not isinstance(pool, list):
                raise RuntimeError("涨跌停池字段异常")
            if data.get("tc") is not None and int(data["tc"]) != len(pool):
                raise RuntimeError(f"涨跌停池不完整: {len(pool)}/{data['tc']}")
            if data.get("qdate") is not None and str(data["qdate"]) != d8(date_iso):
                raise RuntimeError(f"涨跌停池日期不符: {data['qdate']} != {d8(date_iso)}")
            if kind == "zt" and not pool:
                empty_source = url
                continue
            for x in pool:
                if kind == "zt":
                    _ = (x["c"], x["n"])
                else:
                    _ = x["c"]
            _SOURCES[field] = f"东方财富涨跌停池 {scheme}://push2ex.eastmoney.com/{ep}"
            return pool
        except Exception as e:
            errors.append(str(e))
            _log_fallback(f"{field} {scheme}", e)
    if empty_source and not errors:
        _SOURCES[field] = "东方财富涨跌停池（返回为空） " + empty_source
        return []
    raise RuntimeError("涨跌停池获取失败: " + " | ".join(errors))


def board_of(code):
    code = str(code).zfill(6)
    if code.startswith(("8", "4", "92")):
        return 30
    if code.startswith(("300", "301", "688", "689")):
        return 20
    return 10


# ---------------------------------------------------------------- 全市场日线 (baostock)
def _baostock_fetch(dates):
    import baostock as bs
    import pandas as pd
    from baostock.util.socketutil import SocketUtil
    from baostock.common import context

    original_connect = SocketUtil.connect

    def timed_connect(self, api_key):
        original = socket.socket.connect

        def connect(sock, address):
            sock.settimeout(6)
            return original(sock, address)

        socket.socket.connect = connect
        try:
            original_connect(self, api_key)
        finally:
            socket.socket.connect = original
        s = getattr(context, "default_socket", None)
        if s is not None:
            s.settimeout(10)

    SocketUtil.connect = timed_connect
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
            if rs.error_code != "0":
                raise RuntimeError(f"baostock {d} 查询失败: {rs.error_msg}")
            if not rows:
                raise RuntimeError(f"baostock 无 {d} 数据")
            df = pd.DataFrame(rows, columns=rs.fields)
            for c in ["open", "high", "low", "close", "preclose", "pctChg"]:
                df[c] = pd.to_numeric(df[c], errors="coerce")
            out[d] = df
    finally:
        bs.logout()
    return out


def bs_daily(dates, timeout=60):
    """在独立进程中运行 baostock，超时后终止，避免阻塞备用源。"""
    worker = (
        "import contextlib,json,pickle,sys\n"
        "sys.path.insert(0,sys.argv[1])\n"
        "result=sys.stdout.buffer\n"
        "with contextlib.redirect_stdout(sys.stderr):\n"
        " import sys as _s\n"
        " try:\n"
        "  import fetch_market_stats as f\n"
        "  payload=('ok',f._baostock_fetch(json.loads(sys.argv[2])))\n"
        " except Exception as e:\n"
        "  payload=('error',repr(e))\n"
        "result.write(pickle.dumps(payload))\n"
        "result.flush()\n"
    )
    folder = os.path.dirname(os.path.abspath(__file__))
    try:
        p = subprocess.run([sys.executable, "-B", "-c", worker, folder, json.dumps(list(dates))],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"baostock 超过 {timeout} 秒，已终止") from None
    if p.stderr:
        sys.stderr.write(p.stderr.decode("utf-8", errors="replace"))
    if p.returncode != 0:
        raise RuntimeError(f"baostock 子进程退出: {p.returncode}")
    try:
        status, payload = pickle.loads(p.stdout)
    except Exception as e:
        raise RuntimeError(f"baostock 子进程返回无效: {e}") from e
    if status != "ok":
        raise RuntimeError(payload)
    return payload


def _validate_market_frame(df, target):
    if df is None or len(df) < 5000:
        raise RuntimeError(f"{target} 全市场数据不完整: {0 if df is None else len(df)}")
    if df["code"].duplicated().any():
        raise RuntimeError(f"{target} 全市场数据存在重复代码")
    traded = df[df["tradestatus"] == "1"]
    if len(traded) < 4500:
        raise RuntimeError(f"{target} 已交易个股数量异常: {len(traded)}")
    if not traded["code"].str.startswith("sh.").any() or not traded["code"].str.startswith("sz.").any():
        raise RuntimeError(f"{target} 缺少沪市或深市数据")
    for c in ("open", "high", "low", "close", "preclose", "pctChg"):
        vals = traded[c].astype(float)
        if vals.isna().any() or not vals.map(math.isfinite).all():
            raise RuntimeError(f"{target} 全市场 {c} 存在缺失值")


def tencent_market(target):
    import pandas as pd

    # 快照只能代表最近交易日；先检查日期，历史日期直接交给盘后包。
    index_r = get("https://qt.gtimg.cn/q=sh000001", tries=1)
    index_q = _parse_tencent_quote(index_r.content).get("sh000001") or []
    if len(index_q) <= 30 or not index_q[30].startswith(d8(target)) or index_q[30][8:12] < "1500":
        raise RuntimeError(f"腾讯当前快照不是 {target} 的收盘数据")

    headers = {"Referer": "https://stockapp.finance.qq.com/"}

    def page(offset):
        p = dict(_appver="11.17.0", board_code="aStock", sort_type="price", direct="down",
                 offset=offset, count=200)
        data = get("https://proxy.finance.qq.com/cgi/cgi-bin/rank/hs/getBoardRankList",
                   params=p, headers=headers, timeout=(3, 12)).json().get("data")
        if not isinstance(data, dict) or not data.get("rank_list"):
            raise RuntimeError("腾讯全市场排行返回为空")
        return int(data["total"]), data["rank_list"]

    total, batch = page(0)
    if total < 5000:
        raise RuntimeError(f"腾讯全市场数量异常: {total}")
    rank = {x["code"]: x for x in batch}
    step = max(1, len(batch) * 4 // 5)
    offsets = list(range(step, total, step))
    with ThreadPoolExecutor(max_workers=4) as pool:
        for n, rows in pool.map(page, offsets):
            if n != total:
                raise RuntimeError("腾讯全市场排行总数发生变化")
            rank.update({x["code"]: x for x in rows})
    if len(rank) != total:
        raise RuntimeError(f"腾讯全市场排行不完整: {len(rank)}/{total}")

    codes = sorted(c for c in rank if c.startswith(("sh", "sz")))
    chunks = [codes[i:i + 80] for i in range(0, len(codes), 80)]

    def fetch(chunk):
        r = get("https://qt.gtimg.cn/q=" + ",".join(chunk), timeout=(3, 12))
        out = _parse_tencent_quote(r.content)
        missing = [c for c in chunk if c not in out or len(out[c]) < 49]
        if missing:
            raise RuntimeError(f"腾讯行情缺少 {len(missing)} 只股票: {missing[:5]}")
        return {c: out[c] for c in chunk}

    quotes = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for part in pool.map(fetch, chunks):
            quotes.update(part)

    rows = []
    for sym, v in sorted(quotes.items()):
        def num(i):
            try:
                return float(v[i])
            except (ValueError, IndexError):
                return float("nan")
        suspended = rank[sym].get("state") == "S"
        traded = not suspended and num(6) > 0 and v[30].startswith(d8(target)) and num(3) > 0
        close = num(3)
        if not traded and (not close or close <= 0):
            close = num(4)
        rows.append(dict(code=sym[:2] + "." + sym[2:], name=v[1], open=num(5), close=close,
                         high=num(33), low=num(34), preclose=num(4), pctChg=num(32),
                         tradestatus="1" if traded else "0", isST="1" if "ST" in v[1].upper() else "0",
                         limitup=num(47), limitdown=num(48), date=v[30]))
    df = pd.DataFrame(rows)
    _validate_market_frame(df, target)
    t = df[df["tradestatus"] == "1"]
    if not (t["date"].str[8:12] >= "1500").all():
        raise RuntimeError("腾讯全市场行情尚未收盘")
    bad = t[(abs((t["close"] / t["preclose"] - 1) * 100 - t["pctChg"]) > .011)]
    if len(bad):
        raise RuntimeError(f"腾讯行情涨跌幅不一致: {len(bad)} 只")
    mismatch = []
    for code, close, pct in zip(t["code"], t["close"], t["pctChg"]):
        s = rank[code.replace(".", "")]
        try:
            if abs(float(s["zxj"]) - close) > .001 or abs(float(s["zdf"]) - pct) > .011:
                mismatch.append(code)
        except Exception:
            mismatch.append(code)
    if len(mismatch) > 10:
        raise RuntimeError(f"腾讯行情与排行不一致: {len(mismatch)} 只")
    return df


def tdx_market(target):
    """通达信官网盘后包；支持历史交易日，通常在收盘后数小时发布。"""
    import pandas as pd
    ymd = d8(target)
    r = get(f"https://www.tdx.com.cn/products/data/data/g4day/{ymd}.zip",
            tries=1, timeout=(3, 20))
    archive = zipfile.ZipFile(io.BytesIO(r.content))
    rows = []
    for market in ("sh", "sz"):
        cod = archive.read(f"{market}{ymd[2:]}.cod")
        md1 = archive.read(f"{market}{ymd[2:]}.md1")
        if not cod or len(cod) % 150 or len(md1) % 512 or len(cod) // 150 != len(md1) // 512:
            raise RuntimeError("通达信盘后包结构异常")
        for offset in range(0, len(cod), 150):
            rec = cod[offset:offset + 150]
            c = rec[:6].decode("ascii", errors="replace")
            ok = ((market == "sh" and re.fullmatch(r"(?:60[0135]|68[89])[0-9]{3}", c)) or
                  (market == "sz" and re.fullmatch(r"(?:00[0-3]|30[0-2])[0-9]{3}", c)))
            if not ok:
                continue
            seq = struct.unpack("<H", rec[32:34])[0]
            block = md1[seq * 512:(seq + 1) * 512]
            if len(block) != 512:
                raise RuntimeError("通达信盘后包行情块越界")
            prev = round(struct.unpack("<d", block[4:12])[0], 4)
            o, h, l, cl = [round(x, 4) for x in struct.unpack("<4d", block[12:44])]
            volume = struct.unpack("<Q", block[56:64])[0]
            name = rec[40:72].partition(bytes([0]))[0].decode("gbk", errors="replace").strip()
            traded = cl > 0 and volume > 0
            if traded and (not all(math.isfinite(x) for x in (prev, o, h, l, cl)) or prev <= 0):
                raise RuntimeError(f"通达信 {market}{c} 价格异常")
            pct = _signed_pct(cl, prev) if traded else float("nan")
            rows.append(dict(code=market + "." + c, name=name, open=o, high=h, low=l,
                             close=cl, preclose=prev, pctChg=pct,
                             tradestatus="1" if traded else "0",
                             isST="1" if "ST" in name.upper() else "0"))
    df = pd.DataFrame(rows)
    _validate_market_frame(df, target)
    return df


def market_daily(dates):
    # 保留 baostock 优先；失败后使用已核对的腾讯快照，再尝试通达信盘后包。
    try:
        frames = bs_daily(dates)
        for d in dates:
            _validate_market_frame(frames.get(d), d)
        _SOURCES["market_daily"] = "baostock 全市场日线"
        return frames
    except Exception as e:
        _log_fallback("全市场 baostock 失败，切换腾讯", e)
    out = {}
    sources = []
    for d in dates:
        try:
            out[d] = tencent_market(d)
            source = "腾讯全市场收盘快照；腾讯行情快照与腾讯排行交叉核对"
        except Exception as e:
            _log_fallback(f"全市场腾讯 {d} 失败，切换通达信", e)
            out[d] = tdx_market(d)
            source = "通达信官网每日盘后包"
        if source not in sources:
            sources.append(source)
    _SOURCES["market_daily"] = "; ".join(sources)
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
            s = get(url, tries=1, timeout=FAST_TIMEOUT).text
        except Exception:
            break
        links += re.findall(r'href="(/zhengcehuobisi/125207/125213/125431/125475/(20\d{6})\d*/index\.html)"', s)
        if any(d < d8(date_iso) for _, d in links):
            break
    hits = [u for u, d in dict.fromkeys(links) if d == d8(date_iso)]
    res = []
    for u in hits:
        rr = get("https://www.pbc.gov.cn" + u, tries=1)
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
    params = dict(reportName="RPTA_RZRQ_LSHJ", columns="ALL", pageSize=30,
                  sortColumns="DIM_DATE", sortTypes=-1, source="WEB", client="WEB")
    urls = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get",
        "https://datacenter.eastmoney.com/api/data/v1/get",
        "https://datacenter.eastmoney.com/securities/api/data/v1/get",
    )
    errors = []
    for url in urls:
        try:
            data = get(url, params=params).json()["result"]["data"]
            if not data:
                raise RuntimeError("融资数据为空")
            out = {}
            for r in data:
                day = _iso(r["DIM_DATE"][:10])
                _ = r["RZJME"]
                out[day] = r
            _SOURCES["margin"] = "东方财富融资融券 RPTA_RZRQ_LSHJ " + url
            return out
        except Exception as e:
            errors.append(str(e))
            _log_fallback("融资 " + urlsplit(url).hostname, e)
    raise RuntimeError("融资数据获取失败: " + " | ".join(errors))


# ---------------------------------------------------------------- 中金所
def cffex_if(date_iso):
    d = d8(date_iso)
    path = f"/sj/ccpm/{d[:6]}/{d[6:]}/IF_1.csv"
    err = None
    for scheme in ("http", "https"):
        try:
            url = f"{scheme}://www.cffex.com.cn{path}"
            r = get(url, tries=2)
            txt = r.content.decode("gbk", errors="ignore")
            rows = list(csv.reader(io.StringIO(txt)))
            contracts = {}
            for row in rows:
                if len(row) < 12 or not row[1].startswith("IF"):
                    continue
                if d8(row[0].strip()) != d:
                    raise RuntimeError(f"中金所数据日期不符: {row[0].strip()} != {d}")
                contracts.setdefault(row[1].strip(), []).append(row)
            if not contracts:
                raise RuntimeError(f"中金所 {date_iso} 无有效 IF 持仓数据")
            pos = citic_positions(contracts)
            front = pick_front_contract(pos)
            if not front or any(pos[front].get(k) is None for k in ("long", "long_chg", "short", "short_chg")):
                raise RuntimeError(f"中金所 {date_iso} 当月中信期货持仓不完整")
            _SOURCES["if_positions"] = "中金所 " + url
            return contracts
        except Exception as e:
            err = e
            _log_fallback(f"中金所 {scheme}", e)
    raise err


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
    _SOURCES.clear()
    days, kl = trading_days(date_iso, 120, require_end=True)
    idx = days.index(date_iso)
    prev = days[idx - 1] if idx > 0 else None
    res["prev_trading_day"] = prev

    k = kl[date_iso]
    pct = k["pct"]
    if pct is None and prev:
        pct = (k["close"] / kl[prev]["close"] - 1) * 100
    res["sh_index"] = dict(close=k["close"], pct=pct, amount_yi=round(k["amount"] / 1e8, 2), lwr1=compute_lwr(kl, date_iso))

    try:
        sh = sz = None
        flow_errors = []
        try:
            sh = em_fflow("1.000001", date_iso)
        except Exception as e:
            flow_errors.append(repr(e))
        try:
            sz = em_fflow("0.399001", date_iso)
        except Exception as e:
            flow_errors.append(repr(e))
        if sh is None and sz is None:
            raise RuntimeError(" | ".join(flow_errors))
        if flow_errors:
            res["errors"]["fund_flow"] = " | ".join(flow_errors)
        sh = sh or {}
        sz = sz or {}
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
        frames = market_daily(hist)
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
    res["data_sources"] = dict(_SOURCES)
    if "sh_index" in _SOURCES:
        res["data_sources"]["trading_calendar"] = _SOURCES["sh_index"]
    if "sh_index" in _SOURCES and "gc007" in _SOURCES:
        a, b = _SOURCES["sh_index"], _SOURCES["gc007"]
        res["data_sources"]["sh_index_and_gc007"] = a if a == b else f"上证: {a}; GC007: {b}"
    if "sh_fund_flow" in _SOURCES and "sz_fund_flow" in _SOURCES:
        a, b = _SOURCES["sh_fund_flow"], _SOURCES["sz_fund_flow"]
        res["data_sources"]["fund_flow"] = a if a == b else f"上证: {a}; 深证: {b}"
    if "pboc" in res:
        res["data_sources"]["pboc"] = "中国人民银行官网"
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
