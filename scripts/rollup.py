#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人机周/月记聚合草稿（正文由 AI 补写）。
用法：
  python rollup.py --month 2026-07
  python rollup.py --week 2026-W28
  python rollup.py --from 2026-07-01 --to 2026-07-31
"""
import argparse
import glob
import os
import sys
from collections import Counter
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diary_lib as lib  # noqa: E402


def week_dates(week_str):
    y, w = week_str.split("-W")
    d0 = datetime.fromisocalendar(int(y), int(w), 1).date()
    return [d0 + timedelta(days=i) for i in range(7)]


def month_dates(ym):
    y, m = ym.split("-")
    y, m = int(y), int(m)
    d = datetime(y, m, 1).date()
    out = []
    while d.month == m:
        out.append(d)
        d += timedelta(days=1)
    return out


def collect(data_dir, days):
    rows = []
    for d in days:
        ds = d.isoformat()
        found = None
        for p in sorted(glob.glob(os.path.join(data_dir, "entries", "*", ds + ".md"))):
            found = p
            break
        if not found:
            rows.append((d, None, None))
            continue
        with open(found, "r", encoding="utf-8") as f:
            meta, body = lib.parse_frontmatter(f.read())
        rows.append((d, meta, body))
    return rows


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--month")
    ap.add_argument("--week")
    ap.add_argument("--from", dest="from_")
    ap.add_argument("--to")
    args = ap.parse_args()

    cfg = lib.load_config()
    lib.ensure_data_dirs(cfg)

    if args.month:
        days = month_dates(args.month)
        label = args.month
    elif args.week:
        days = week_dates(args.week)
        label = args.week
    elif args.from_ and args.to:
        days = list(lib.daterange(args.from_, args.to))
        label = args.from_ + "_" + args.to
    else:
        sys.exit("需要 --month / --week / --from+--to")

    rows = collect(cfg["data_dir"], days)
    empties = [d for d, m, _ in rows if m and m.get("status") == "empty"]
    missing = [d for d, m, _ in rows if m is None]
    people = Counter()
    loops = []
    lines = []
    for d, meta, _ in rows:
        if not meta:
            lines.append("- %s %s 〔无条目〕" % (d.isoformat(), lib.weekday_zh(d)))
            continue
        for p in [x.strip() for x in (meta.get("people") or "").split(";") if x.strip()]:
            people[p] += 1
        if meta.get("open_loops"):
            loops.append((d.isoformat(), meta["open_loops"]))
        lines.append("- %s %s [%s] %s%s" % (
            d.isoformat(), lib.weekday_zh(d), meta.get("source", "?"),
            meta.get("summary_1line", ""),
            " 〔空〕" if meta.get("status") == "empty" else ""))

    out = ["# 草稿 %s（自动生成，供补写周/月记正文）" % label, "",
           "## 覆盖", "- 条目 %d 天 / 空日 %d 天 / 缺失 %d 天" % (
               len(days) - len(missing), len(empties), len(missing)),
           "", "## 逐日", *lines, "", "## open_loops 汇总"]
    out += ["- %s: %s" % (d, l) for d, l in loops] or ["（无）"]
    out += ["", "## 人物出现频次"]
    out += ["- %s × %d" % (p, n) for p, n in people.most_common()] or ["（无）"]
    out += ["", "（正文格式见 references/template.md 的周记/月记；空话黑名单同样适用）"]

    draft_dir = os.path.join(cfg["data_dir"], "reviews", "_drafts")
    os.makedirs(draft_dir, exist_ok=True)
    dest = os.path.join(draft_dir, label + ".md")
    with open(dest, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")
    print("草稿已写入：", dest)
    print("条目 %d / 空 %d / 缺 %d" % (len(days) - len(missing), len(empties), len(missing)))
    if missing:
        print("缺失日期：", ", ".join(d.isoformat() for d in missing))


if __name__ == "__main__":
    main()
