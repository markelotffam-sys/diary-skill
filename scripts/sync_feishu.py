#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人机：渲染月文档并幂等写入个人飞书（只在个人机跑）。
用法：
  python sync_feishu.py [--month 2026-01] [--dry-run] [--doc TOKEN]
结构：文档标题「日记 YYYY-MM」，开头可有 `# 月记`，`##` 分周、`###` 到日。
嵌入正文的标题按内容最小层级对齐目标（月记 `##`、周/日 `####`），避免和周/日标题抢大纲层级。
建文档失败时走手动兜底（渲染稿留在 reviews/_sync/），本地主库不受影响。
"""
import argparse
import glob
import json
import os
import re
import sys
from datetime import date, datetime, timedelta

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


def demote_headings(text, shift=2):
    """把正文标题整体降 shift 级（封顶 6），嵌入月文档时不抢周/日层级。
    代码围栏内的 # 注释行不动，免得被当标题误降。"""
    out = []
    in_fence = False
    for ln in (text or "").splitlines():
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
            out.append(ln)
            continue
        m = None if in_fence else re.match(r"^(#{1,6})\s", ln)
        if m:
            lvl = min(len(m.group(1)) + shift, 6)
            ln = "#" * lvl + ln[len(m.group(1)):]
        out.append(ln)
    return "\n".join(out)


def min_heading_level(text):
    """正文里出现过的最高层级标题（数字最小的 # 数）；无标题返回 None。围栏内不算。"""
    lvl, in_fence = None, False
    for ln in (text or "").splitlines():
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        m = None if in_fence else re.match(r"^(#{1,6})\s", ln)
        if m:
            n = len(m.group(1))
            lvl = n if lvl is None else min(lvl, n)
    return lvl


def demote_to_level(text, target):
    """把正文标题整体平移，使正文最高层级标题落在 target 级——写手不管用 # 还是 ##
    开小节都不会跟上层大纲抢层级（此前固定 shift 会让 ## 小节与 ### 日条目同级）。
    正文若混写「# 大标题 + ## 小节」，先剥掉 # 自标题（该层标题由同步层加）再对齐——
    否则 ## 小节会被压到 ###，与日条目同级（template「##/# 都不抢层级」靠这里兑现）。
    剥离只动正文行：代码围栏里的 # 注释不碰（与 demote_headings 同规则）。"""
    if text:
        has_h1 = has_deeper = in_fence = False
        for ln in text.splitlines():
            if ln.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if re.match(r"^# ", ln):
                has_h1 = True
            elif re.match(r"^#{2,6} ", ln):
                has_deeper = True
        if has_h1 and has_deeper:
            kept, in_fence = [], False
            for ln in text.splitlines():
                if ln.lstrip().startswith("```"):
                    in_fence = not in_fence
                    kept.append(ln)
                    continue
                if not in_fence and re.match(r"^# ", ln):
                    continue  # 剥 # 自标题
                kept.append(ln)
            text = "\n".join(kept)
    lvl = min_heading_level(text)
    if lvl is None:
        return text
    return demote_headings(text, max(target - lvl, 0))


def load_entry(data_dir, d):
    ds = d.isoformat()
    metas = []
    for p in sorted(glob.glob(os.path.join(data_dir, "entries", "*", ds + ".md"))):
        meta, body = lib.parse_frontmatter(lib.read_text(p))
        if meta is None:
            # 坏 frontmatter 显式标记（与 rollup 一致）：别把裸 frontmatter 无标记渲进云文档
            meta = {"source": "?", "summary_1line": "〔frontmatter 损坏：%s〕" % os.path.basename(p)}
            body = "〔frontmatter 损坏：%s〕\n%s" % (os.path.basename(p), (body or "").strip())
        metas.append((meta, body or "", p))
    return metas


def render_month(data_dir, ym):
    days = month_days(ym)
    missing, parts, n_entries = [], [], 0
    month_review = os.path.join(data_dir, "reviews", ym + ".md")
    if os.path.exists(month_review):
        _, body = lib.parse_frontmatter(lib.read_text(month_review))
        parts.append("# 月记")
        parts.append("")
        parts.append(demote_to_level(body.strip(), 2))  # 月记正文小节落 ##（与周标题同级，不抢 ### 日条目）
        parts.append("")

    weeks = {}
    for d in days:
        iso = d.isocalendar()
        weeks.setdefault((iso[0], iso[1]), []).append(d)
    month_num = int(ym.split("-")[1])
    present = []

    for (iy, iw) in sorted(weeks):
        ds_in = weeks[(iy, iw)]
        wparts = []
        wrev = os.path.join(data_dir, "reviews", "%d-W%02d.md" % (iy, iw))
        # 跨月周只在「周四所在月」渲染周记（一周归属按 ISO 惯例）：否则同一周记会在
        # 相邻两个月文档各整段出现一次，早月日条目被晚月重复
        wk_mon = date.fromisocalendar(iy, iw, 1)
        if os.path.exists(wrev) and (wk_mon + timedelta(days=3)).month == month_num:
            _, body = lib.parse_frontmatter(lib.read_text(wrev))
            wparts.append("### 周记")
            wparts.append("")
            wparts.append(demote_to_level(body.strip(), 4))
            wparts.append("")
        for d in ds_in:
            entries = load_entry(data_dir, d)
            if not entries:
                if d <= date.today():
                    missing.append(d.isoformat())  # 未来日不算缺（当月跑月文档别虚报一堆缺失）
                continue
            n_entries += 1
            present.append(d.isoformat())
            wparts.append("### %s %s" % (d.strftime("%m-%d"), lib.weekday_zh(d)))
            wparts.append("")
            for meta, body, _ in entries:
                if meta.get("source") and len(entries) > 1:
                    wparts.append("〔%s〕" % meta["source"])
                wparts.append(demote_to_level(body.strip(), 4))
                wparts.append("")
        if wparts:  # 整周既无周记又无日条目：别输出空「## 第 N 周」小节（月中跑 sync 的尾部空壳）
            parts.append("## %d 年第 %d 周（%s ～ %s）" % (
                iy, iw, ds_in[0].strftime("%m-%d"), ds_in[-1].strftime("%m-%d")))
            parts.append("")
            parts.extend(wparts)
    return "\n".join(parts).rstrip() + "\n", missing, n_entries, present


def state_path(cfg):
    return os.path.join(cfg["data_dir"], "sync_state.json")


def load_sync_state(cfg):
    p = state_path(cfg)
    if os.path.exists(p):
        try:
            st = json.loads(lib.read_text(p))
        except (ValueError, UnicodeDecodeError, OSError) as e:
            sys.exit("sync_state.json 损坏（%s）：%s——删掉该文件让脚本重建"
                     "（各月 doc_id 会丢，需要 --doc <TOKEN> 重挂，别裸重跑 create）" % (p, e))
        if not isinstance(st, dict):
            sys.exit("sync_state.json 损坏（%s）：根对象不是 JSON 对象——删掉该文件让脚本重建"
                     "（各月 doc_id 会丢，需要 --doc <TOKEN> 重挂，别裸重跑 create）" % p)
        return st
    return {}


def save_sync_state(cfg, st):
    p = state_path(cfg)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default=datetime.now().strftime("%Y-%m"),
                    help="YYYY-MM，缺省当月")
    ap.add_argument("--doc", help="已知文档 token（否则用 sync_state 记录的）")
    ap.add_argument("--force", action="store_true",
                    help="role 不是 personal 也硬跑、缺日镜像会删云端也放行（确认后果）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    m = re.match(r"^(\d{4})-(\d{1,2})$", args.month or "")
    if not m or not 1 <= int(m.group(2)) <= 12:
        sys.exit("--month 格式应为 YYYY-MM（如 2026-12），现 %r" % args.month)
    args.month = "%s-%02d" % (int(m.group(1)), int(m.group(2)))  # 归一化 2026-1 → 2026-01（与 rollup 一致）

    cfg = lib.load_config()
    if cfg.get("role") != "personal":
        # 安全红线：工作机误跑 sync 会把日记写向工作租户云端
        if args.force:
            print("警告：config.role 不是 personal（%s），仍继续（--force）" % cfg.get("role"))
        else:
            sys.exit("拒绝：config.role=%r 不是 personal。sync 只许个人机跑"
                     "（防止把日记写进工作租户云端）；确要跑加 --force。" % cfg.get("role"))
    lib.ensure_data_dirs(cfg)

    md, missing, n_entries, present = render_month(cfg["data_dir"], args.month)
    if n_entries == 0:
        print("%s 无任何条目，跳过（不建空文档）。" % args.month)
        return
    h = lib.body_hash(md)
    st = load_sync_state(cfg)
    rec = st.get(args.month, {})
    doc_id = args.doc or rec.get("doc_id")

    print("月份 %s：%d 天有条目 / %d 字符 / 哈希 %s" % (args.month, n_entries, len(md), h[:12]))
    if missing:
        print("缺条目日期（跳过）：", ", ".join(missing))
    if rec.get("body_hash") == h and doc_id and rec.get("doc_id") == doc_id:
        print("已是最新，无需写入。")
        print("（若云文档已被删/移走：删 sync_state.json 里该月记录再 sync 强制重建，"
              "或 --doc <新TOKEN> 指到新文档）")
        return
    # 删云端防呆：block_replace 是整月镜像，本地已无条目而云端有的天会被整块删掉
    # （云端可能是最后一份可读副本）。只拦「上次同步过、现在没了」的天——没同步过的
    # 新缺日不拦（到一天同步一天的增量流程不受影响）；--force 才放行真删
    prev_days = set(rec.get("days") or [])
    gone = sorted(prev_days - set(present))
    if gone:
        if not args.dry_run and not args.force:
            sys.exit("拒绝：%s 上次同步过的 %s 现在本地已无条目——block_replace 整月镜像"
                     "会把云端这些天删掉（云端可能是最后一份副本）。补齐本地条目再跑；"
                     "确要删云端加 --force。" % (args.month, ", ".join(gone)))
        print("⚠️ 警告：上次同步过的 %s 本地已无条目，%s将把云端这些天删掉"
              % (", ".join(gone), "实跑" if args.dry_run else "本次"))

    sync_dir = os.path.join(cfg["data_dir"], "reviews", "_sync")
    os.makedirs(sync_dir, exist_ok=True)
    fname = args.month + ".md"
    fpath = os.path.join(sync_dir, fname)
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(md)
    print("渲染稿：", fpath)

    if args.dry_run:
        print("DRY-RUN：将%s 文档「日记 %s」" % ("更新" if doc_id else "创建", args.month))
        return

    parent = cfg.get("feishu_parent", "my_library")
    if not doc_id:
        # 首次建档：--content 直接带内容，成功立刻落盘 doc_id，不再重复 +update
        cmd = ["docs", "+create", "--doc-format", "markdown",
               "--content", "@./" + fname, "--title", "日记 " + args.month,
               "--format", "json"]
        if parent == "my_library":
            cmd += ["--parent-position", "my_library"]
        elif parent:
            cmd += ["--parent-token", parent]
        rc, out, err = lib.run_lark(cfg, cmd, cwd=sync_dir, retries=1, timeout=300)
        obj = lib.parse_json_output(out) if rc == 0 else None
        new_id = None
        result = ""
        if isinstance(obj, dict) and not lib.payload_bad(obj):
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            doc = data.get("document") if isinstance(data.get("document"), dict) else {}
            new_id = (doc.get("document_id") or doc.get("docx_token") or doc.get("doc_id")
                      or doc.get("token")
                      or data.get("document_id") or data.get("doc_token") or data.get("doc_id")
                      or data.get("docx_token") or data.get("token")
                      or obj.get("document_id") or obj.get("doc_token") or obj.get("doc_id")
                      or obj.get("docx_token") or obj.get("token"))
            result = str(data.get("result") or obj.get("result") or "").strip().lower()
        if not new_id:
            # 建文档可能已成功只是解析不出 token：把 stdout 留档，人工捞 token 后 --doc 续跑，
            # 别直接重跑（会重复建「日记 YYYY-MM」）
            log = os.path.join(sync_dir, args.month + ".create.log")
            with open(log, "w", encoding="utf-8") as f:
                f.write("rc=%s\n\n[stdout]\n%s\n\n[stderr]\n%s\n" % (rc, out, err))
            print("创建文档失败（或 token 解析失败）。日志：%s" % log)
            print("手动兜底：打开个人飞书 → 新建文档「日记 %s」→ 粘贴 %s" % (args.month, fpath))
            print("若文档其实已建好：从飞书复制文档 token，再跑 --month %s --doc <TOKEN>，别裸重跑（会重复建）" % args.month)
            print("stdout: " + out[-400:])
            print("stderr: " + err[-400:])
            sys.exit(1)
        # result 只认 ""/success 为完整成功（与 update 路径对齐）；partial_success 及一切
        # 未知非空值都按首版不完整处理：body_hash 记空、留 create.log、退 1，别让哈希骗过自检
        ok_result = result in ("", "success")
        st[args.month] = {"doc_id": new_id,
                          "body_hash": h if ok_result else "",
                          "days": present,  # 本次镜像覆盖的日子（删云端防呆用，见下）
                          "synced_at": datetime.now().isoformat(timespec="seconds"),
                          "result": result or "created"}
        save_sync_state(cfg, st)
        if not ok_result:
            log = os.path.join(sync_dir, args.month + ".create.log")
            with open(log, "w", encoding="utf-8") as f:
                f.write("rc=%s result=%s\n\n[stdout]\n%s\n\n[stderr]\n%s\n" % (rc, result or "?", out, err))
            print("已创建文档但首版不完整/异常（result=%s）：%s；下次 sync 会整月重写补齐；日志 %s"
                  % (result or "?", new_id, log))
            sys.exit(1)
        print("已创建文档并同步首版：%s" % new_id)
        return

    cmd = ["docs", "+update", "--doc", doc_id, "--command", "block_replace",
           "--start-block-id", "0", "--end-block-id", "-1",
           "--doc-format", "markdown", "--content", "@./" + fname,
           "--format", "json"]
    rc, out, err = lib.run_lark(cfg, cmd, cwd=sync_dir, retries=2, timeout=300)
    obj = lib.parse_json_output(out) if rc == 0 else None
    result = ""
    if isinstance(obj, dict) and not lib.payload_bad(obj):
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        result = str(data.get("result") or obj.get("result") or "").strip().lower()  # result 兜顶层
    # 成功要凭据：非空 dict 信封（{}/[]/垃圾 JSON 不算）且 ok:true / code:0 / result:"success"
    # 三者之一，result 缺失也认（CLI 可能不带 result 字段，否则陷入「云端已写好但每次退 1
    # 重写」的假失败循环）；partial_success/未知值仍按失败——rc=0 的空壳不许骗过「已是最新」。
    # code 归一走 lib.code_zero（整数 0/字符串 "0" 都认，bool 不认——False==0 会假成功）
    env_ok = (isinstance(obj, dict) and obj and not lib.payload_bad(obj)
              and (obj.get("ok") is True or lib.code_zero(obj) or result == "success"))
    if rc == 0 and env_ok and result in ("", "success"):
        st[args.month] = {"doc_id": doc_id, "body_hash": h,
                          "days": present,
                          "synced_at": datetime.now().isoformat(timespec="seconds"),
                          "result": result or "success"}
        save_sync_state(cfg, st)
        print("同步成功（%s）：%s" % (result or "success", doc_id))
    elif rc == 0 and result == "partial_success":
        # 内容不完整：body_hash 清空（不是保留旧值——否则本地回退时会误判「已是最新」），
        # 下次 sync 必重写；退 1 让外层感知残缺
        st[args.month] = {"doc_id": doc_id, "body_hash": "",
                          "days": present,
                          "synced_at": datetime.now().isoformat(timespec="seconds"),
                          "result": result}
        save_sync_state(cfg, st)
        log = os.path.join(sync_dir, args.month + ".update.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write("rc=0 result=partial_success\n\n[stdout]\n%s\n\n[stderr]\n%s\n" % (out, err))
        print("部分成功（partial_success）：%s 内容不完整，下次 sync 整月重写；日志 %s" % (doc_id, log))
        sys.exit(1)
    else:
        log = os.path.join(sync_dir, args.month + ".update.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write("rc=%s result=%s\n\n[stdout]\n%s\n\n[stderr]\n%s\n" % (rc, result or "?", out, err))
        # 失败也先记 doc_id（--doc 修复时 state 可能没记录）：下次 sync 走 update 而不是
        # 再 create 一篇重复「日记 YYYY-MM」；body_hash 记空强制下次重写。
        # 但原来已有合法 doc_id 时不许被误传的 --doc 顶掉（只在原记录无 doc_id 时回填）
        st[args.month] = {"doc_id": rec.get("doc_id") or doc_id, "body_hash": "",
                          "days": rec.get("days") or [],  # 失败不缩清单：云端实际状态未知，保守防删
                          "synced_at": datetime.now().isoformat(timespec="seconds"),
                          "result": "update_failed"}
        save_sync_state(cfg, st)
        print("写入失败（rc=%s result=%s）。日志：%s" % (rc, result or "?", log))
        print("手动兜底：打开文档「日记 %s」粘贴 %s" % (args.month, fpath))
        print("stderr: " + err[-400:])
        print("脚本可修：把上面报错发给 Claude 调 sync_feishu.py。")
        sys.exit(1)  # 写入失败必须非零：云上是旧内容，别静默当成功


if __name__ == "__main__":
    main()
