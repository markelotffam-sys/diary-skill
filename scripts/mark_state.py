#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""补记状态推进：Phase 2 每生成完一天，主流程跑这个标记。
用法：
  python mark_state.py 2026-01-05 --status generated
  python mark_state.py 2026-01-05 --status failed --note "子代理超时"
另可顺手记工作机临时索引（无状态生成的 open_loops 来源）：
  python mark_state.py 2026-01-05 --status generated --summary "一句话" --loops "未收尾事项"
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
                    choices=["pending", "fetched", "generated", "failed"])
    ap.add_argument("--note", default="")
    ap.add_argument("--summary", default="", help="summary_1line，写进 cache/index.md")
    ap.add_argument("--loops", default="", help="open_loops，写进 cache/index.md")
    args = ap.parse_args()

    cfg = lib.load_config()
    lib.ensure_data_dirs(cfg)
    lib.parse_date(args.date)  # 校验格式

    kw = {"status": args.status}
    if args.note:
        kw["note"] = args.note
    lib.set_day_state(cfg, args.date, **kw)

    if args.summary or args.loops:
        lib.update_index(cfg["data_dir"], args.date, "feishu",
                         args.summary, args.loops, index_dir="cache")
        print("已记 cache/index.md")
    print("%s → %s" % (args.date, args.status))


if __name__ == "__main__":
    main()
