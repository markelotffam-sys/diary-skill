#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人机：渲染月文档并幂等写入个人飞书（只在个人机跑）。
用法：
  python sync_feishu.py --month 2026-07 [--dry-run] [--doc TOKEN]
结构：文档标题「日记 YYYY-MM」，一级分节 = 周、二级条目 = 日；月记置文档开头。
建文档失败时走手动兜底（渲染稿留在 reviews/_sync/），本地主库不受影响。
"""
import argparse
import glob
import json
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diary_lib as lib  # noqa: E402


def month_days(ym):
    y, m = [int(x) for x in ym.split("-")]
    d = datetime(y, m, 1).date()
    out = []
    while d.month == m:
        out.append(d)
        d += timedelta(days=1)
    return out


def load_entry(data_dir, d):
    ds = d.isoformat()
    metas = []
    for p in sorted(glob.glob(os.path.join(data_dir, "entries", "*", ds + ".md"))):
        with open(p, "r", encoding="utf-8") as f:
            meta, body = lib.parse_frontmatter(f.read())
        metas.append((meta or {}, body or "", p))
    return metas


def render_month(data_dir, ym):
    days = month_days(ym)
    missing, parts = [], []
    month_review = os.path.join(data_dir, "reviews", ym + ".md")
    if os.path.exists(month_review):
        with open(month_review, "r", encoding="utf-8") as f:
            _, body = lib.parse_frontmatter(f.read())
        parts.append("# 月记\n")
        parts.append(body.strip())
        parts.append("")

    weeks = {}
    for d in days:
        iso = d.isocalendar()
        weeks.setdefault((iso[0], iso[1]), []).append(d)

    for (iy, iw) in sorted(weeks):
        ds_in = weeks[(iy, iw)]
        parts.append("## %d 年第 %d 周（%s ～ %s）" % (
            iy, iw, ds_in[0].strftime("%m-%d"), ds_in[-1].strftime("%m-%d")))
        parts.append("")
        wrev = os.path.join(data_dir, "reviews", "%d-W%02d.md" % (iy, iw))
        if os.path.exists(wrev):
            with open(wrev, "r", encoding="utf-8") as f:
                _, body = lib.parse_frontmatter(f.read())
            parts.append("### 周记")
            parts.append(body.strip())
            parts.append("")
        for d in ds_in:
            entries = load_entry(data_dir, d)
            if not entries:
                missing.append(d.isoformat())
                continue
            parts.append("### %s %s" % (d.strftime("%m-%d"), lib.weekday_zh(d)))
            parts.append("")
            for meta, body, _ in entries:
                if meta.get("source") and len(entries) > 1:
                    parts.append("〔%s〕" % meta["source"])
                parts.append(body.strip())
                parts.append("")
    return "\n".join(parts).rstrip() + "\n", missing


def state_path(cfg):
    return os.path.join(cfg["data_dir"], "sync_state.json")


def load_sync_state(cfg):
    p = state_path(cfg)
    if os.path.exists(p):
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_sync_state(cfg, st):
    with open(state_path(cfg), "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", required=True)
    ap.add_argument("--doc", help="已知文档 token（否则查/建）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = lib.load_config()
    if cfg.get("role") != "personal":
        print("警告：config.role 不是 personal。个人飞书只在个人机写。")
    lib.ensure_data_dirs(cfg)

    md, missing = render_month(cfg["data_dir"], args.month)
    h = lib.body_hash(md)
    st = load_sync_state(cfg)
    rec = st.get(args.month, {})
    doc_id = args.doc or rec.get("doc_id")

    print("月份 %s：%d 字符，哈希 %s" % (args.month, len(md), h[:12]))
    if missing:
        print("缺条目日期（跳过）：", ", ".join(missing))
    if rec.get("body_hash") == h and doc_id:
        print("已是最新，无需写入。")
        return

    sync_dir = os.path.join(cfg["data_dir"], "reviews", "_sync")
    os.makedirs(sync_dir, exist_ok=True)
    fname = args.month + ".md"
    fpath = os.path.join(sync_dir, fname)
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(md)
    print("渲染稿：", fpath)

    if args.dry_run:
        print("DRY-RUN：将%s 文档「日记 %s」" % ("更新" if doc_id else "创建", args.month))
        if doc_id:
            print("  docs +update --doc %s --command block_replace --start-block-id 0 "
                  "--end-block-id -1 --doc-format markdown --content @./%s" % (doc_id, fname))
        return

    parent = cfg.get("feishu_parent", "my_library")
    if not doc_id:
        cmd = ["docs", "+create", "--doc-format", "markdown",
               "--content", "@./" + fname, "--title", "日记 " + args.month]
        if parent == "my_library":
            cmd += ["--parent-position", "my_library"]
        elif parent:
            cmd += ["--parent-token", parent]
        rc, out, err = lib.run_lark(cfg, cmd, cwd=sync_dir)
        obj = lib.parse_json_output(out) if rc == 0 else None
        doc_id = None
        if isinstance(obj, dict):
            doc = (obj.get("data") or {}).get("document") or {}
            doc_id = doc.get("document_id") or doc.get("docx_token")
        if not doc_id:
            print("创建文档失败。手动兜底：打开个人飞书 → 新建文档「日记 %s」→ 粘贴 %s" % (args.month, fpath))
            print("stderr: " + err[-400:])
            return
        print("已创建文档：", doc_id)

    cmd = ["docs", "+update", "--doc", doc_id, "--command", "block_replace",
           "--start-block-id", "0", "--end-block-id", "-1",
           "--doc-format", "markdown", "--content", "@./" + fname]
    rc, out, err = lib.run_lark(cfg, cmd, cwd=sync_dir, timeout=300)
    obj = lib.parse_json_output(out) if rc == 0 else None
    result = ((obj or {}).get("data") or {}).get("result", "")
    if rc == 0 and result in ("success", "partial_success"):
        st[args.month] = {"doc_id": doc_id, "body_hash": h,
                          "synced_at": datetime.now().isoformat(timespec="seconds"),
                          "result": result}
        save_sync_state(cfg, st)
        print("同步成功（%s）：%s" % (result, doc_id))
    else:
        print("写入失败（rc=%s result=%s）。手动兜底：打开文档「日记 %s」粘贴 %s" % (
            rc, result or "?", args.month, fpath))
        print("stderr: " + err[-400:])
        print("脚本可修：把上面报错发给 Claude 调 sync_feishu.py。")


if __name__ == "__main__":
    main()
