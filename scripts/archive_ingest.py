#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人机归档：把带回的日记 md 幂等入库。
用法：
  python archive_ingest.py <file.md | 目录> [--force] [--dry-run]
规则见 references/archive-rules.md。
"""
import argparse
import glob
import os
import re
import shutil
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diary_lib as lib  # noqa: E402


def _loops_for_index(meta):
    """索引里 open_loops 占位 []/无/- 按空处理（与 mark_state 一致，别写进 index.md）。"""
    lp = str(meta.get("open_loops") or "").strip()
    return "" if lp in ("[]", "无", "-") else lp


def ingest_file(cfg, path, force=False, dry_run=False):
    text = lib.read_text(path)
    meta, body = lib.parse_frontmatter(text)
    if meta is None:
        return "REJECT", "frontmatter 无法解析（检查文首 --- 成对）"
    # content_hash 不强制携带：缺失时由本脚本按正文计算补上
    required = [k for k in lib.REQUIRED_FIELDS if k != "content_hash"]
    missing = [k for k in required if k not in meta or not str(meta[k]).strip()]
    if missing:
        return "REJECT", "缺必填字段: " + ",".join(missing)
    # 与 mark_state / archive-rules 对齐：schema_version 只认 1、status 只认 normal/empty，
    # 手改异常件不进个人主库（与空正文一样硬拒，--force 不放行）
    if str(meta.get("schema_version", "")).strip() != "1":
        return "REJECT", "schema_version 只认 1（现 %r）" % meta.get("schema_version")
    if str(meta.get("status", "")).strip() not in ("normal", "empty"):
        return "REJECT", "status 只认 normal/empty（现 %r）" % meta.get("status")
    date_str = meta["date"]
    source = meta["source"]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        return "REJECT", "date 非法（应 YYYY-MM-DD，现 %r）" % date_str
    try:
        lib.parse_date(date_str)
    except ValueError:
        return "REJECT", "date 非真实日期（%r）" % date_str
    fn = re.search(r"(\d{4}-\d{2}-\d{2})", os.path.basename(path))
    if fn and fn.group(1) != date_str:
        return "REJECT", "文件名日期 %s 与 frontmatter date=%s 不一致（改名或改 frontmatter）" % (
            fn.group(1), date_str)
    if not re.match(r"^[A-Za-z0-9_\-]+$", source):
        return "REJECT", "source 含非法字符（只许字母数字_-，现 %r）" % source
    if not (body or "").strip():
        return "REJECT", "正文为空（半成品不入库；补正文再归档）"
    h = lib.body_hash(body)
    meta["content_hash"] = h
    dest_dir = os.path.join(cfg["data_dir"], "entries", source)
    dest = os.path.join(dest_dir, date_str + ".md")
    new_text = lib.render_frontmatter(meta, body)

    if os.path.exists(dest):
        with open(dest, "r", encoding="utf-8-sig") as f:
            old_text = f.read()
        old_meta, old_body = lib.parse_frontmatter(old_text)
        old_meta = old_meta or {}
        # 哈希一律按旧件正文重算，不信 frontmatter 里的旧值（人工改过正文但没改哈希时，
        # 信旧值会把不同内容误判成 SKIP）
        old_h = lib.body_hash(old_body or "")
        # 人工只改 frontmatter（摘要/loop/人物）也要入库：正文哈希不变但元数据变了 → 走覆盖
        meta_same = all(str(old_meta.get(k, "")) == str(meta.get(k, ""))
                        for k in ("summary_1line", "open_loops", "people", "status"))
        if old_h == h and meta_same and not force:
            if not dry_run:
                # 幂等命中也刷索引：索引缺失/被手改时回填
                lib.update_index(cfg["data_dir"], date_str, source,
                                 meta.get("summary_1line", ""), _loops_for_index(meta))
            return "SKIP", "已录入且内容一致（%s）" % dest
        if dry_run:
            return "BACKUP", "将覆盖 %s（旧哈希 %s → 新 %s%s）" % (
                dest, (old_h or "")[:8], h[:8], "" if meta_same else "，且 frontmatter 有变")
        bak_dir = os.path.join(cfg["data_dir"], "entries", ".bak")
        os.makedirs(bak_dir, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d%H%M%S%f")
        bak = os.path.join(bak_dir, "%s.%s.%s.md" % (date_str, source, ts))
        shutil.copy2(dest, bak)  # 先备份后原子替换（write_text_atomic）：move-then-write 被 kill 会留主库缺件窗口
        action = "REPLACED"
        note = "旧件已备份 %s" % bak
    else:
        action = "NEW"
        note = dest
        if dry_run:
            return "NEW", "将新建 %s" % dest

    os.makedirs(dest_dir, exist_ok=True)
    lib.write_text_atomic(dest, new_text)  # 原子写：防中途被杀留半截主库条目
    lib.update_index(cfg["data_dir"], date_str, source,
                     meta.get("summary_1line", ""), _loops_for_index(meta))
    return action, note


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("path", help="文件/目录；相对路径找不到时自动从 $DATA 下找")
    ap.add_argument("--force", action="store_true", help="内容相同也强制重录（仍留 .bak）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = lib.load_config()
    if cfg.get("role") != "personal":
        if args.force:
            print("警告：config.role 不是 personal（%s），仍继续（--force）" % cfg.get("role"))
        else:
            sys.exit("拒绝：config.role=%r 不是 personal。归档只许个人机跑"
                     "（防止把工作租户数据落到个人库）；确要跑加 --force。" % cfg.get("role"))
    lib.ensure_data_dirs(cfg)

    path = os.path.abspath(args.path)
    if not os.path.exists(path):
        alt = os.path.join(cfg["data_dir"], args.path)
        if os.path.exists(alt):
            path = os.path.abspath(alt)
    if os.path.isdir(path):
        files = sorted(glob.glob(os.path.join(path, "**", "*.md"), recursive=True))
        files = [f for f in files if os.sep + ".bak" + os.sep not in f]
    elif os.path.isfile(path):
        files = [path]
    else:
        sys.exit("找不到文件/目录：" + path)

    if not files:
        sys.exit("没有可归档的 .md 文件")

    ok = bad = 0
    for f in files:
        try:
            status, note = ingest_file(cfg, f, force=args.force, dry_run=args.dry_run)
        except Exception as e:  # noqa: BLE001  坏编码/IO 错误不许中断整批（一个坏文件挡住其余 149 天）
            status, note = "ERROR", str(e)[:200]
        print("%-9s %-28s %s" % (status, os.path.basename(f), note))
        if status in ("NEW", "REPLACED", "SKIP", "BACKUP"):
            ok += 1
        else:
            bad += 1
    print("—— 共 %d 个文件，入库/已录 %d 个，拒收/出错 %d 个" % (len(files), ok, bad))
    if bad:
        sys.exit(1)  # 有拒收就非零退出：缺日要被人看见，别静默


if __name__ == "__main__":
    main()
