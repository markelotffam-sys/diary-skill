#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补记状态推进：Phase 2 每生成完一天，主流程跑这个标记。
用法：
  python mark_state.py 2026-01-05 --status generated
  python mark_state.py 2026-01-05 --status gen_failed --note "子代理超时"
  python mark_state.py 2026-01-05 --status failed --note "采集失败"   # 采集失败才 retries++
summary_1line / open_loops 缺省自动从 $DATA/outbox/diary_<date>.md 的 frontmatter 读，
不写也行（子代理报告里有，但从产物读更稳）。
状态语义：failed = 采集失败（--retry-failed 重采集，上限 3 次）；
gen_failed = 采集成功但生成失败（直接重跑生成，不重采集）。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diary_lib as lib  # noqa: E402


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("date")
    ap.add_argument("--status", required=True,
                    choices=["pending", "fetched", "generated", "failed", "gen_failed"])
    ap.add_argument("--note", default="")
    ap.add_argument("--summary", default="", help="summary_1line，写进 cache/index.md")
    ap.add_argument("--loops", default="", help="open_loops，写进 cache/index.md")
    ap.add_argument("--force", action="store_true",
                    help="允许把 failed 直接改成 generated（确认旧材料可生成时用）")
    args = ap.parse_args()

    cfg = lib.load_config()
    lib.ensure_data_dirs(cfg)
    lib.parse_date(args.date)  # 校验格式

    cur = (lib.load_state(cfg).get("days", {}).get(args.date, {}) or {}).get("status")
    if args.status == "generated" and cur == "failed" and not args.force:
        sys.exit("拒绝：%s 当前是采集失败 failed，不能直接标 generated（会把故障日写成空日记）。"
                 "先 --retry-failed 重采集；确认旧材料够生成再用 --force。" % args.date)

    kw = {"status": args.status}
    if args.note:
        kw["note"] = args.note
    elif args.status == "failed":
        kw["note"] = "采集失败，--retry-failed 重试"
    elif args.status == "gen_failed":
        kw["note"] = "生成失败，直接重跑生成"
    elif args.status == "generated":
        kw["note"] = ""  # 成功后清掉旧报错

    # 只有采集失败计 retries（生成失败是 Phase 2 自己重跑，不动采集重试预算）；
    # 重入 failed 不重复扣预算
    if args.status == "failed" and cur != "failed":
        prev = (lib.load_state(cfg).get("days", {}).get(args.date, {}) or {}).get("retries", 0)
        kw["retries"] = int(prev) + 1

    lib.set_day_state(cfg, args.date, **kw)

    # 只有 generated 才写索引（gen_failed 的残次稿别污染后 3 天生成上下文）
    if args.status == "generated":
        meta = {}
        outp = os.path.join(cfg["data_dir"], "outbox", "diary_%s.md" % args.date)
        if os.path.exists(outp):
            meta, _ = lib.parse_frontmatter(lib.read_text(outp))
            meta = meta or {}
        summary = args.summary or str(meta.get("summary_1line", "") or "")
        loops = args.loops or str(meta.get("open_loops", "") or "")
        if summary or loops:
            lib.update_index(cfg["data_dir"], args.date, "feishu",
                             summary, loops, index_dir="cache")
            print("已记 cache/index.md")
    print("%s → %s" % (args.date, args.status))


if __name__ == "__main__":
    main()
