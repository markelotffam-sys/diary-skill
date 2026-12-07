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
import re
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
                    help="越过拦截与产物校验：failed→generated/gen_failed 也可标，"
                         "产物缺失/字段错/源名不合规也放行（确认后果）")
    args = ap.parse_args()

    cfg = lib.load_config()
    lib.ensure_data_dirs(cfg)
    if cfg.get("role") != "work":
        print("警告：config.role=%r 不是 work——mark_state 是工作机补记工具，在个人机跑会污染 backfill_state" % cfg.get("role"))
    args.date = lib.parse_date(args.date).isoformat()  # 归一化：2026-7-8 → 2026-07-08，防状态键错位

    cur = (lib.load_state(cfg).get("days", {}).get(args.date, {}) or {}).get("status")
    if args.status in ("generated", "gen_failed") and cur == "failed" and not args.force:
        sys.exit("拒绝：%s 当前是采集失败 failed，不能标 %s（会把故障日当采集成功，"
                 "--resume 就不再重采、生成直接吃残缺材料）。"
                 "先 --retry-failed 重采集；确认旧材料够用再用 --force。" % (args.date, args.status))

    # 标 generated 前先验产物：文件在、frontmatter 可解析、日期对得上、摘要在。
    # 产品缺失/写错路径时这里直接失败，别让状态机静默少一天（--force 才放行）
    meta = {}
    outp = os.path.join(cfg["data_dir"], "outbox", "diary_%s.md" % args.date)
    if args.status == "generated":
        if not os.path.exists(outp):
            if not args.force:
                sys.exit("拒绝：产物不存在 %s（子代理漏写/写错路径？补齐产物再标 generated；确要推进加 --force）"
                         % outp)
            print("警告：产物不存在仍标 generated（--force）")
        else:
            meta, body = lib.parse_frontmatter(lib.read_text(outp))
            meta = meta or {}
            if not meta and not args.force:
                sys.exit("拒绝：产物 frontmatter 解析失败 %s（先修产物；确要推进加 --force）" % outp)
            # 必填字段逐个查（缺 date 等不许短路放行，content_hash 可 auto）
            missing = [k for k in ("schema_version", "date", "source", "generated_at",
                                   "status", "summary_1line")
                       if not str(meta.get(k, "") or "").strip()]
            if missing and not args.force:
                sys.exit("拒绝：产物 frontmatter 缺字段 %s（%s）——补齐再标；确要推进加 --force"
                         % (",".join(missing), outp))
            if meta.get("date") != args.date and not args.force:
                sys.exit("拒绝：产物 frontmatter date=%r 与 %s 不一致（子代理写错日期？先修再标）"
                         % (meta.get("date"), args.date))
            if str(meta.get("schema_version", "")).strip() != "1" and not args.force:
                sys.exit("拒绝：产物 schema_version=%r 不是 1（先修产物；确要推进加 --force）"
                         % meta.get("schema_version"))
            if str(meta.get("status", "")).strip() not in ("normal", "empty") and not args.force:
                sys.exit("拒绝：产物 status=%r 不在 normal/empty（先修产物；确要推进加 --force）"
                         % meta.get("status"))
            src = str(meta.get("source", "") or "").strip()
            if src and not re.match(r"^[A-Za-z0-9_\-]+$", src) and not args.force:
                sys.exit("拒绝：产物 source=%r 含非常规字符（个人机 ingest 只认字母数字_-，"
                         "写了也入不了库；先修产物；确要推进加 --force）" % src)
            if not (body or "").strip() and not args.force:
                sys.exit("拒绝：产物正文为空 %s（半成品？先补正文再标；确要推进加 --force）" % outp)

    kw = {"status": args.status}
    if args.note:
        kw["note"] = args.note
    elif args.status == "failed":
        kw["note"] = "采集失败，--retry-failed 重试"
    elif args.status == "gen_failed":
        kw["note"] = "生成失败，直接重跑生成"
    else:
        kw["note"] = ""  # generated/fetched/pending 等都清掉旧报错，别让陈年 note 误导

    # 只有采集失败计 retries（生成失败是 Phase 2 自己重跑，不动采集重试预算）；
    # 重入 failed 不重复扣预算
    if args.status == "failed" and cur != "failed":
        prev = (lib.load_state(cfg).get("days", {}).get(args.date, {}) or {}).get("retries", 0)
        kw["retries"] = int(prev) + 1

    # 先写索引再落 state（generated 才写索引，gen_failed 的残次稿别污染后 3 天生成上下文）：
    # 反过来被 kill 会留下「state=generated 但索引无行」，后 3 天丢 loop 链；索引先有行
    # 而 state 未动，重标时会覆写，内容本身已验过不会被误引用为错东西
    if args.status == "generated":
        summary = args.summary or str(meta.get("summary_1line", "") or "")
        loops = args.loops or str(meta.get("open_loops", "") or "")
        # 占位不算内容（模板要求无内容省略字段）：别让 []/无/- 污染索引与后续承接
        if loops.strip() in ("[]", "无", "-"):
            print("警告：open_loops 是占位 %r，按空处理" % loops.strip())
            loops = ""
        if summary or loops:
            lib.update_index(cfg["data_dir"], args.date, meta.get("source") or "feishu",
                             summary, loops, index_dir="cache")
            print("已记 cache/index.md")
    lib.set_day_state(cfg, args.date, **kw)
    print("%s → %s" % (args.date, args.status))


if __name__ == "__main__":
    main()
