#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人机周/月记聚合草稿（正文由 AI 补写）。
用法：
  python rollup.py --month 2026-01
  python rollup.py --week 2026-W28
  python rollup.py --from 2026-01-01 --to 2026-01-31
"""
import argparse
import glob
import os
import re
import sys
from collections import Counter
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diary_lib as lib  # noqa: E402


def week_dates(week_str):
    y, w = week_str.upper().split("-W")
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
    """每天一条或多条（同日多 source 各出一行）。"""
    rows = []
    for d in days:
        ds = d.isoformat()
        found = sorted(glob.glob(os.path.join(glob.escape(data_dir), "entries", "*", ds + ".md")))
        if not found:
            rows.append((d, None, None))
            continue
        for p in found:
            try:
                meta, body = lib.parse_frontmatter(lib.read_text(p))
            except (UnicodeDecodeError, OSError) as e:
                # 坏编码/读失败显式标记（与 sync load_entry 一致）：单个 GBK 条目别让
                # 整月 rollup traceback 卡死
                rows.append((d, {"source": "?",
                                 "summary_1line": "〔读取失败：%s〕" % os.path.basename(p)},
                             "〔读取失败（%s）：%s〕" % (type(e).__name__, os.path.basename(p))))
                continue
            if meta is None:
                # 坏 frontmatter 显式标记，别静默当「无条目」（人工修订弄坏时要能看见）
                meta = {"source": "?", "summary_1line": "〔frontmatter 损坏：%s〕" % os.path.basename(p)}
            rows.append((d, meta, body))
    return rows


def norm_month(s):
    m = re.match(r"^(\d{4})-(\d{1,2})$", s or "")
    if not m:
        sys.exit("--month 格式应为 YYYY-MM（如 2026-01），现 %r" % s)
    y, mo = int(m.group(1)), int(m.group(2))
    if not 1 <= mo <= 12:
        sys.exit("--month 月份非法：%r" % s)
    return "%04d-%02d" % (y, mo)


def norm_week(s):
    m = re.match(r"^(\d{4})-W(\d{1,2})$", (s or "").upper())
    if not m:
        sys.exit("--week 格式应为 YYYY-Www（如 2026-W02），现 %r" % s)
    y, w = int(m.group(1)), int(m.group(2))
    try:
        datetime.fromisocalendar(y, w, 1)
    except ValueError:
        sys.exit("--week 周数非法：%r" % s)
    return "%04d-W%02d" % (y, w)


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--month")
    ap.add_argument("--week")
    ap.add_argument("--from", dest="from_")
    ap.add_argument("--to")
    args = ap.parse_args()

    cfg = lib.load_config()
    if cfg.get("role") != "personal":
        print("警告：config.role 不是 personal（%s），rollup 通常在个人机做。" % cfg.get("role"))
    lib.ensure_data_dirs(cfg)

    if args.month:
        label = norm_month(args.month)  # 归一化：2026-1 → 2026-01，否则和 sync 的文件名对不上
        days = month_dates(label)
    elif args.week:
        label = norm_week(args.week)  # 归一化：2026-W2 → 2026-W02
        days = week_dates(label)
    elif args.from_ and args.to:
        s_, e_ = lib.parse_date(args.from_), lib.parse_date(args.to)
        if s_ > e_:
            sys.exit("--from 晚于 --to：%s > %s（日期写反了）" % (args.from_, args.to))
        days = list(lib.daterange(s_, e_))
        label = args.from_ + "_" + args.to
    else:
        sys.exit("需要 --month / --week / --from+--to")

    rows = collect(cfg["data_dir"], days)
    # 空日/缺失按天计（同日多来源别重复计数）；占位 []/无/- 不算内容。
    # 未来日不算缺失（当月月中跑月报别虚报一堆「缺」）
    today = date.today()
    empties = {d for d, m, _ in rows if m and m.get("status") == "empty"}
    missing = {d for d, m, _ in rows if m is None and d <= today}
    future = [d for d in days if d > today]
    n_with = len({d for d, m, _ in rows if m})  # 按天去重（同日多来源算一天，标签是「天」）
    people = Counter()
    loops = []
    lines = []
    for d, meta, _ in rows:
        if not meta:
            lines.append("- %s %s %s" % (d.isoformat(), lib.weekday_zh(d),
                                         "〔未来〕" if d > today else "〔无条目〕"))
            continue
        for p in [x.strip() for x in re.split(r"[;；]", meta.get("people") or "")
                  if x.strip() and x.strip() not in ("[]", "无", "-")]:
            people[p] += 1
        lp = str(meta.get("open_loops") or "").strip()
        if lp and lp not in ("[]", "无", "-"):
            loops.append((d.isoformat(), lp))
        lines.append("- %s %s [%s] %s%s" % (
            d.isoformat(), lib.weekday_zh(d), meta.get("source", "?"),
            meta.get("summary_1line", ""),
            " 〔空〕" if meta.get("status") == "empty" else ""))

    out = ["# 草稿 %s（自动生成，供补写周/月记正文）" % label, "",
           "## 覆盖", "- 有日记 %d 天（其中空日 %d 天）/ 无日记 %d 天%s" % (
               n_with, len(empties), len(missing),
               ("（%d 个未来日不计）" % len(future)) if future else ""),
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
    print("有日记 %d 天（含空日 %d）/ 无日记 %d 天%s" % (n_with, len(empties), len(missing),
                                        ("（%d 个未来日不计）" % len(future)) if future else ""))
    if missing:
        print("缺失日期：", ", ".join(d.isoformat() for d in sorted(missing)))


if __name__ == "__main__":
    main()
