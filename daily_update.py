#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日盘后一键更新脚本：抓取当日大盘统计、自动补齐前几日已公布的融资净买入、更新 Excel 与静态网页，并可选发布到 Dropfly。"""
import argparse
import datetime as dt
import glob
import json
import os
import sys
from pathlib import Path

FOLDER = Path(__file__).resolve().parent
sys.path.insert(0, str(FOLDER))

import export_excel as ex  # noqa: E402
import export_web as ew  # noqa: E402
import fetch_market_stats as fms  # noqa: E402


def backfill_pending_margins():
    """检查所有 stats_YYYY-MM-DD.json，把已公布的融资净买入补进去。"""
    pending = []
    for fp in sorted(glob.glob(str(FOLDER / "stats_????-??-??.json"))):
        r = json.loads(Path(fp).read_text(encoding="utf-8"))
        mg = r.get("margin") or {}
        if mg.get("date") != r.get("date") or mg.get("net_buy_yi") is None:
            pending.append((Path(fp), r))
    if not pending:
        return []
    mh = fms.margin_history()
    updated = []
    for fp, r in pending:
        d = r["date"]
        if d in mh and mh[d].get("RZJME") is not None:
            row = mh[d]
            r["margin"] = {
                "date": d,
                "net_buy_yi": round(row["RZJME"] / 1e8, 2),
                "balance_yi": round(row["RZYE"] / 1e8, 2) if row.get("RZYE") is not None else None,
            }
            fp.write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
            updated.append((d, r["margin"]["net_buy_yi"]))
    return updated


def is_trading_day(date_iso):
    days, _ = fms.trading_days(date_iso, lookback=15)
    return date_iso in days


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="目标交易日 YYYY-MM-DD，默认今天（北京时间）")
    ap.add_argument("--backfill-only", action="store_true", help="只检查并补齐历史融资净买入，并重建本地 Excel/网页")
    ap.add_argument("--publish", action="store_true", help="将更新后的网页与验证文件发布到 Dropfly")
    args = ap.parse_args()

    target = args.date or dt.date.today().isoformat()
    fetched_today = False

    if not args.backfill_only:
        if not is_trading_day(target):
            print(f"{target} 不是 A 股交易日，跳过抓取。")
            return
        res = fms.build(target)
        out_json = FOLDER / f"stats_{target}.json"
        out_json.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Saved {out_json}")
        fetched_today = True

    filled = backfill_pending_margins()
    if filled:
        for d, v in filled:
            print(f"Backfilled margin {d}: {v:+.2f} 亿")
    else:
        print("No new margin data to backfill.")

    if fetched_today or filled or not (FOLDER / "web" / "index.html").exists():
        rows = ex.load_rows()
        xlsx = ex.export(rows)
        html_path, n = ew.build_local(rows)
        print(f"Updated {xlsx} and {html_path} ({n} trading days)")
        if args.publish:
            pub = ew.publish_dropfly()
            print(f"Published version {pub['version']} to {pub['url']} (files: {pub['files']})")
    else:
        print("Nothing changed; skipped rebuild/publish.")


if __name__ == "__main__":
    main()
