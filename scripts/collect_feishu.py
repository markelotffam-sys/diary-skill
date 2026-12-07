#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作机采集单日/多日飞书材料 → $DATA/cache/raw + digest。
用法：
  python collect_feishu.py --date 2026-01-05
  python collect_feishu.py --start 2026-01-05 --end 2026-01-11 [--resume] [--retry-failed] [--force] [--dry-run]
命令地图、降噪与兜底见 references/collect-map.md。raw 是事实源，digest 只是摘要。
状态语义：IM 发现全灭 / 会话拉取全败或过半失败 / 发现降级（chat-list 兜底）/ 全通道失败
→ status=failed（--resume 会重试，至多 3 次）；否则 fetched（真·空日也是 fetched）。
生成失败另记 gen_failed（见 backfill.md，不重采集）。
失败时不动旧 raw/digest（好件），本次结果存 *.failed.json 备查。
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diary_lib as lib  # noqa: E402

DIGEST_CHAR_LIMIT = 25000
MSG_TEXT_LIMIT = 500
RETRY_CAP = 3
_CHATLIST_CACHE = None


def day_window(cfg, d):
    tz = cfg.get("timezone_offset", "+08:00")
    return (d.isoformat() + "T00:00:00" + tz,
            d.isoformat() + "T23:59:59" + tz,
            (d + timedelta(days=1)).isoformat() + "T00:00:00" + tz)


def call(cfg, args, dry=False, timeout=180):
    cmd = [str(a) for a in args]
    if dry:
        print("DRY-RUN lark-cli " + " ".join(cmd))
        return 0, "{}", ""
    return lib.run_lark(cfg, cmd, timeout=timeout)


def payload_bad(obj):
    return lib.payload_bad(obj)


def extract_messages(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("messages", "items", "list", "data"):
            v = data.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                for k2 in ("messages", "items", "list"):
                    if isinstance(v.get(k2), list):
                        return v[k2]
    return []


def chat_pairs(obj):
    """递归收集 (chat_id, name) 配对；同 id 后到的好名字可覆盖占位名。"""
    names, order = {}, []

    def rec(o):
        if isinstance(o, dict):
            cid = o.get("chat_id") or o.get("chatId")
            if cid:
                cid = str(cid)
                name = ""
                for k in ("chat_name", "name", "chatName", "title"):
                    if o.get(k):
                        name = str(o[k])
                        break
                if cid not in names:
                    names[cid] = name
                    order.append(cid)
                elif name and (not names[cid] or names[cid] == cid):
                    names[cid] = name
            for v in o.values():
                rec(v)
        elif isinstance(o, list):
            for it in o:
                rec(it)

    rec(obj)
    return [{"chat_id": c, "chat_name": names[c] or c} for c in order]


def discover_chats(cfg, d, dry=False):
    """返回 (chats, method, err)。仅当 messages-search 报错才回退 chat-list。"""
    start, end, _ = day_window(cfg, d)
    rc, out, err = call(cfg, ["im", "+messages-search", "--query", "",
                              "--exclude-sender-type", "bot",
                              "--start", start, "--end", end,
                              "--page-all", "--no-reactions", "--format", "json"], dry)
    if rc == 0:
        obj = lib.parse_json_output(out)
        if obj is None or payload_bad(obj) or (lib.payload_empty_shell(obj) and not dry):
            # 空输出/解析不出/错误信封/空壳 {}：都记为错误，别把故障当空日（[] 才是合法空结果）
            return [], "messages-search-parse-error", ((out or err or "")[-300:] or "空输出")
        chats = chat_pairs(obj) if obj else []
        if extract_messages(obj) and not chats:
            # 有消息条目却抽不到 chat_id：字段漂移，当错误别当空日（否则 150 天全成假空日）
            return [], "messages-search-parse-error", "有消息条目但抽不到 chat_id: " + (out or "")[-200:]
        return chats, ("messages-search" if chats else "messages-search-empty"), ""

    global _CHATLIST_CACHE
    if _CHATLIST_CACHE is None:
        rc2, out2, err2 = call(cfg, ["im", "+chat-list", "--sort", "active_time",
                                     "--types", "p2p,group", "--page-all",
                                     "--format", "json"], dry)
        if rc2 != 0 and not dry:
            # 旧版 lark-cli 不认 --page-all：去掉再试一次（否则兜底整个失效）
            rc2, out2, err2 = call(cfg, ["im", "+chat-list", "--sort", "active_time",
                                         "--types", "p2p,group", "--format", "json"], dry)
        if rc2 == 0:
            limit = int(cfg.get("max_chats_scan", 60))
            obj2 = lib.parse_json_output(out2)
            if obj2 is None or payload_bad(obj2):
                # 解析失败/错误信封别缓存空表：保持 None 待下次重试
                return [], "none", ((err or "")[-200:] + " | chat-list解析失败: " + (out2 or "")[-200:])
            _CHATLIST_CACHE = chat_pairs(obj2)[:limit] if obj2 else []
        else:
            # 失败保持 None：下次仍会重试，不让一次瞬断污染整个进程
            return [], "none", ((err or out or "")[-300:] + " | " + (err2 or out2 or "")[-300:])
    # 兜底成功：err 带回 messages-search 的报错，collect_day 记入 errors（降级是事实）
    return list(_CHATLIST_CACHE), "chat-list-fallback", (err or out or "")[-300:]


def is_bot(m):
    s = m.get("sender") or {}
    if isinstance(s, dict):
        t = str(s.get("type", "") or s.get("sender_type", "")).lower()
        sid = str(s.get("id", "") or s.get("sender_id", ""))
        return t in ("bot", "app") or sid.startswith("cli_")
    return str(m.get("sender_type", "")).lower() in ("bot", "app")


def mentioned_ids(m):
    """递归收集 mentions 里的用户 id；兼容字符串或嵌套 dict。"""
    out = []

    def rec(o):
        if isinstance(o, str):
            if o:
                out.append(o)
        elif isinstance(o, dict):
            for k, v in o.items():
                if k in ("id", "open_id", "user_id", "union_id") and isinstance(v, str):
                    out.append(v)
                else:
                    rec(v)
        elif isinstance(o, list):
            for it in o:
                rec(it)

    rec(m.get("mentions") or [])
    return out


def collect_day(cfg, d, force=False, dry=False):
    ds = d.isoformat()
    raw_path = os.path.join(cfg["data_dir"], "cache", "raw", ds + ".json")
    if os.path.exists(raw_path) and not force:
        dayst = lib.load_state(cfg).get("days", {}).get(ds, {}) or {}
        if dayst.get("status") in ("fetched", "generated", "gen_failed"):
            print("%s 已采集，跳过（--force 重抓）" % ds)
            return "skipped"

    start, end_incl, end_next = day_window(cfg, d)
    raw = {"date": ds, "fetched_at": datetime.now().isoformat(timespec="seconds"),
           "channels": {}, "errors": []}
    ok_ch = fail_ch = 0
    ignored = [s.lower() for s in cfg.get("ignored_chats", []) if s]

    chats, method, disc_err = discover_chats(cfg, d, dry)
    raw["channels"]["discover"] = {"method": method, "chats": chats}
    if disc_err:
        raw["errors"].append({"channel": "discover", "err": disc_err})
    # discover 计入通道成败：有发现结果（含真·空日）算成功，彻底发现不了才算失败
    if disc_err and not chats:
        fail_ch += 1
    else:
        ok_ch += 1
    print("%s 发现 %d 个会话（%s）" % (ds, len(chats), method))

    chat_pulls = chat_pulls_ok = 0
    raw["channels"]["chats"] = {}
    for ch in chats:
        cid = ch["chat_id"]
        name = ch.get("chat_name") or cid
        blob = (cid + " " + str(name)).lower()
        if any(s in blob for s in ignored):
            raw["channels"]["chats"][cid] = {"name": name, "skipped": "ignored"}
            continue
        chat_pulls += 1
        rc, out, err = call(cfg, ["im", "+chat-messages-list", "--chat-id", cid,
                                  "--start", start, "--end", end_next, "--order", "asc",
                                  "--page-all", "--page-limit", "40", "--no-reactions",
                                  "--format", "json"], dry, timeout=300)
        data = lib.parse_json_output(out) if rc == 0 else None
        # rc=0 但输出不是 JSON（含空输出）或是错误信封/空壳 {}：都当失败，
        # 别把格式漂移/限速失败当「0 条消息」（静默丢数据）；[] 才是合法空结果
        parse_bad = rc == 0 and (data is None or payload_bad(data)
                                 or (lib.payload_empty_shell(data) and not dry))
        entry = {"name": name, "rc": rc, "data": data}
        if parse_bad:  # 解析失败/错误信封才留原始输出备查
            entry["stdout"] = out[-20000:]
        raw["channels"]["chats"][cid] = entry
        if rc == 0 and not parse_bad:
            ok_ch += 1
            chat_pulls_ok += 1
        else:
            fail_ch += 1
            raw["errors"].append({"channel": "chat:" + cid,
                                  "err": ("解析失败/错误载荷: " + (out or "")[-100:]) if parse_bad
                                  else (err or out or "")[-300:]})

    for name, args in (
        ("calendar", ["calendar", "+agenda", "--start", ds, "--end", ds, "--format", "json"]),
        ("vc", ["vc", "+search", "--start", ds, "--end", ds, "--format", "json"]),
        ("minutes", ["minutes", "+search", "--start", ds, "--end", ds, "--format", "json"]),
        ("mail", ["mail", "+triage", "--filter",
                  json.dumps({"time_range": {"start_time": start, "end_time": end_incl}},
                             ensure_ascii=False), "--format", "json"]),
    ):
        rc, out, err = call(cfg, args, dry)
        data = lib.parse_json_output(out) if rc == 0 else None
        parse_bad = rc == 0 and (data is None or payload_bad(data)
                                 or (lib.payload_empty_shell(data) and not dry))
        entry = {"rc": rc, "data": data}
        if parse_bad:
            entry["stdout"] = out[-20000:]
        raw["channels"][name] = entry
        if rc == 0 and not parse_bad:
            ok_ch += 1
        else:
            fail_ch += 1
            raw["errors"].append({"channel": name,
                                  "err": ("解析失败/错误载荷: " + (out or "")[-100:]) if parse_bad
                                  else (err or out or "")[-300:]})

    if dry:
        return "dry-run"

    # 失败语义：发现全灭 / 会话拉取全败或过半失败 / 发现降级 / 全通道失败 → failed，
    # 别把故障日/残缺日当空日（150 天批量下静默丢数据是最大风险）
    status = "fetched" if ok_ch > 0 else "failed"
    if disc_err and not chats:
        status = "failed"
    if chat_pulls > 0 and chat_pulls_ok == 0:
        status = "failed"
    if chat_pulls > 1 and chat_pulls_ok * 2 < chat_pulls:
        status = "failed"  # 过半会话拉取失败：digest 残缺，宁可重试
    if method == "chat-list-fallback":
        status = "failed"  # 发现降级（chat-list 无日期过滤）→ 历史会话不全

    # --force 重抓失败但旧好件在：保留旧状态（别把 generated 日降级成 failed 卡住 mark_state），
    # 只记 note 提示重抓失败
    prev_st = (lib.load_state(cfg).get("days", {}).get(ds, {}) or {}).get("status", "")
    if status == "failed" and prev_st in ("generated", "gen_failed") and os.path.exists(raw_path):
        lib.set_day_state(cfg, ds, status=prev_st,
                          errors=len(raw["errors"]),
                          note="重抓失败（%d 错误），保留旧材料与旧状态；要重来先 --retry-failed" % len(raw["errors"]))
        print("%s 重抓失败：保留旧材料与旧状态 %s（%d 错误）" % (ds, prev_st, len(raw["errors"])))
        return "failed"

    # 写 raw/digest：失败且已有旧好件时保留旧件，本次结果存 .failed.* 备查
    os.makedirs(os.path.dirname(raw_path), exist_ok=True)
    if status == "failed" and os.path.exists(raw_path):
        fail_raw = raw_path[:-5] + ".failed.json"
        with open(fail_raw, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=1)
        print("⚠️ %s 重抓失败：保留旧 raw，本次结果存 %s" % (ds, fail_raw))
    else:
        with open(raw_path, "w", encoding="utf-8") as f:
            json.dump(raw, f, ensure_ascii=False, indent=1)

    digest = build_digest(cfg, ds, raw)
    dg_path = os.path.join(cfg["data_dir"], "cache", "digest", ds + ".md")
    os.makedirs(os.path.dirname(dg_path), exist_ok=True)
    if status == "failed" and os.path.exists(dg_path):
        with open(dg_path[:-3] + ".failed.md", "w", encoding="utf-8") as f:
            f.write(digest)
    else:
        with open(dg_path, "w", encoding="utf-8") as f:
            f.write(digest)

    n_msg = sum(len(extract_messages(c.get("data")))
                for c in raw["channels"]["chats"].values() if "data" in c)
    prev = (lib.load_state(cfg).get("days", {}).get(ds, {}) or {}).get("retries", 0)
    kw = {"status": status, "msgs": n_msg, "chats": len(chats),
          "errors": len(raw["errors"])}
    if status == "failed":
        kw["retries"] = int(prev) + 1
        kw["note"] = "采集失败（发现/拉取/通道有失败），--retry-failed 重试"
    else:
        kw["note"] = ""  # 重试成功后清掉旧报错
    lib.set_day_state(cfg, ds, **kw)
    print("%s %s：%d 会话 / %d 消息 / 错误 %d → %s" % (
        ds, status, len(chats), n_msg, len(raw["errors"]), dg_path))
    return status


def shelf_empty(data):
    """「空架」判断：None/空列表/全空字段的 dict 都跳过，别在 digest 里堆空 ```json```。"""
    if data is None:
        return True
    if isinstance(data, (list, tuple)):
        return len(data) == 0
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, (list, dict)) and v:
                return False
            if isinstance(v, str) and v.strip():
                return False
            if isinstance(v, (int, float, bool)) and v:
                return False
        return True
    return False


def build_digest(cfg, ds, raw):
    my_id = cfg.get("my_id", "") or ""
    lines = ["# %s 材料摘要（自动生成）" % ds,
             "", "> 字段抽取尽力而为；以 cache/raw/%s.json 为准。" % ds, ""]
    errs = raw.get("errors") or []
    if errs:
        lines.append("> ⚠️ %d 个通道失败（生成时注意材料不全）：" % len(errs))
        for e in errs[:8]:
            lines.append("> - %s：%s" % (e.get("channel"), e.get("err", "")[:120]))
        lines.append("")

    for cid, ch in raw["channels"].get("chats", {}).items():
        if ch.get("skipped") == "ignored":
            continue
        name = ch.get("name") or cid
        msgs = extract_messages(ch.get("data"))
        kept, my_seen, senders = [], False, set()
        for m in msgs:
            if is_bot(m):
                continue
            sid = lib.msg_sender_id(m)
            txt = lib.msg_text(m)[:MSG_TEXT_LIMIT]
            senders.add(sid)
            if my_id:
                if sid == my_id or my_id in mentioned_ids(m):
                    my_seen = True
            kept.append((m, sid, txt))
        # 群聊降噪：我没发言也没被 @ → 整会话不进 digest
        if my_id and not my_seen and len(senders - {my_id}) >= 2 and len(kept) >= 4:
            continue
        if not kept:
            continue
        lines.append("## 会话：%s（%s）" % (name, cid))
        for m, sid, txt in kept:
            lines.append("### %s %s" % (lib.msg_time_str(m), lib.msg_sender_name(m)))
            lines.append(txt)
        lines.append("")

    for key, title in (("calendar", "日程"), ("vc", "视频会议"),
                       ("minutes", "纪要"), ("mail", "邮件")):
        ch = raw["channels"].get(key) or {}
        data = ch.get("data")
        if shelf_empty(data):
            continue
        lines.append("## " + title)
        lines.append("```json")
        lines.append(json.dumps(data, ensure_ascii=False, indent=1)[:8000])
        lines.append("```")
        lines.append("")

    body = "\n".join(lines)
    if len(body) > DIGEST_CHAR_LIMIT:
        lines.insert(4, "> ⚠️ digest 超 %d 字符：生成前按 collect-map 降噪规则再过滤一层。" % DIGEST_CHAR_LIMIT)
        body = "\n".join(lines)
    return body if body.endswith("\n") else body + "\n"


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--resume", action="store_true",
                    help="跳过已 fetched/generated/gen_failed 的日期（failed 超限也跳）")
    ap.add_argument("--retry-failed", action="store_true",
                    help="只重跑 failed 且重试未满 %d 次的日期（配 --force 可越过上限）" % RETRY_CAP)
    ap.add_argument("--force", action="store_true",
                    help="强制重抓。配区间需再加 --force-range（防止误把 generated 日全量重置）")
    ap.add_argument("--force-range", action="store_true",
                    help="允许 --force 搭配 --start/--end 区间（确认后果再用）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = lib.load_config()
    if cfg.get("role") != "work":
        print("警告：config.role 不是 work，采集通常在工作机做。")
    lib.ensure_data_dirs(cfg)

    if args.date:
        days = [lib.parse_date(args.date)]
    elif args.start and args.end:
        s_, e_ = lib.parse_date(args.start), lib.parse_date(args.end)
        if s_ > e_:
            sys.exit("--start 晚于 --end：%s > %s（日期写反了）" % (args.start, args.end))
        days = list(lib.daterange(s_, e_))
    else:
        sys.exit("需要 --date 或 --start+--end")
    # 闸门只防「--force 区间重置 generated 日」；--retry-failed 只碰 failed 日、--dry-run 不写状态，都不拦
    if args.force and not args.retry_failed and not args.date and not args.force_range and not args.dry_run:
        sys.exit("拒绝：--force 配区间会把区间内 generated 日重置重抓。"
                 "单日补抓用 --date <D> --force；确认要区间重抓再加 --force-range"
                 "（--retry-failed --force 不受限，放心用）")

    st = lib.load_state(cfg)
    ok = skip = fail = stuck = 0
    consec_fail = 0
    for d in days:
        ds = d.isoformat()
        dayst = st.get("days", {}).get(ds, {}) or {}
        raw_ok = os.path.exists(os.path.join(cfg["data_dir"], "cache", "raw", ds + ".json"))
        if args.retry_failed:
            if dayst.get("status") != "failed":
                skip += 1
                continue
            if int(dayst.get("retries", 0)) >= RETRY_CAP and not args.force:
                print("%s 已重试 %d 次仍失败，跳过（--retry-failed --force 可强推；或看 note 人工处理）" % (ds, RETRY_CAP))
                skip += 1
                stuck += 1
                continue
        elif args.resume and not args.force:
            if dayst.get("status") in ("generated", "gen_failed"):
                skip += 1
                continue
            if dayst.get("status") == "fetched":
                if raw_ok:
                    skip += 1
                    continue
                # 状态是 fetched 但 raw 丢了：别永久跳过，重采兜底
                print("%s 状态 fetched 但 raw 缺失，重采" % ds)
            if dayst.get("status") == "failed" and int(dayst.get("retries", 0)) >= RETRY_CAP:
                print("%s 已重试 %d 次仍失败，跳过（看 note 人工处理）" % (ds, RETRY_CAP))
                skip += 1
                stuck += 1
                continue
        try:
            r = collect_day(cfg, d,
                            force=args.force or args.retry_failed,
                            dry=args.dry_run)
            if r in ("fetched", "failed"):
                if r == "failed":
                    fail += 1
                else:
                    ok += 1
            elif r == "skipped":
                skip += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            r = "failed"
            prev = (lib.load_state(cfg).get("days", {}).get(ds, {}) or {}).get("retries", 0)
            lib.set_day_state(cfg, ds, status="failed",
                              retries=int(prev) + 1, note=str(e)[:200])
            print("%s 失败：%s" % (ds, e))
        consec_fail = 0 if r in ("fetched", "skipped", "dry-run") else consec_fail + 1
        if consec_fail >= 5:
            print("—— 采集中断：连续 %d 天失败，疑似 lark-cli 鉴权过期/网络故障。"
                  "先排障（lark-cli 登录态），已采结果保留，再 --resume 续跑。" % consec_fail)
            sys.exit(2)
    print("—— 采集结束：成功 %d / 跳过 %d / 失败 %d" % (ok, skip, fail))
    if stuck:
        print("—— 其中 %d 个 failed 日重试超限未处理（--retry-failed --force 强推，或看 note 人工修）" % stuck)
    if fail or stuck:
        sys.exit(1)  # 有失败/卡住日就非零退出，别让外层后台脚本当成功


if __name__ == "__main__":
    main()
