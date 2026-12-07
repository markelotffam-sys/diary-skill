#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作机采集单日/多日飞书材料 → $DATA/cache/raw + digest。
用法：
  python collect_feishu.py --date 2026-01-05
  python collect_feishu.py --start 2026-01-05 --end 2026-01-11 [--resume] [--retry-failed] [--force] [--dry-run]
命令地图、降噪与兜底见 references/collect-map.md。raw 是事实源，digest 只是摘要。
状态语义：IM 发现全灭 / 会话拉取全败 / 全通道失败 → status=failed（--resume 会重试，至多 3 次）；
否则 fetched（真·空日也是 fetched）。生成失败另记 gen_failed（见 backfill.md，不重采集）。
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


def call(cfg, args, dry=False):
    cmd = [str(a) for a in args]
    if dry:
        print("DRY-RUN lark-cli " + " ".join(cmd))
        return 0, "{}", ""
    return lib.run_lark(cfg, cmd)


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
        if obj is None and out.strip():
            # 成功但解析不出 JSON：记为错误，别当空日
            return [], "messages-search-parse-error", out[-300:]
        chats = chat_pairs(obj) if obj else []
        return chats, ("messages-search" if chats else "messages-search-empty"), ""

    global _CHATLIST_CACHE
    if _CHATLIST_CACHE is None:
        rc2, out2, err2 = call(cfg, ["im", "+chat-list", "--sort", "active_time",
                                     "--types", "p2p,group", "--format", "json"], dry)
        if rc2 == 0:
            limit = int(cfg.get("max_chats_scan", 60))
            obj2 = lib.parse_json_output(out2)
            if obj2 is None and out2.strip():
                # 解析失败别缓存空表：保持 None 待下次重试
                return [], "none", ((err or "")[-200:] + " | chat-list解析失败: " + out2[-200:])
            _CHATLIST_CACHE = chat_pairs(obj2)[:limit] if obj2 else []
        else:
            # 失败保持 None：下次仍会重试，不让一次瞬断污染整个进程
            return [], "none", ((err or out or "")[-300:] + " | " + (err2 or out2 or "")[-300:])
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
                                  "--format", "json"], dry)
        data = lib.parse_json_output(out) if rc == 0 else None
        # rc=0 但非空输出解析不出 JSON：当失败，别把格式漂移当「0 条消息」
        parse_bad = rc == 0 and data is None and bool(out.strip())
        entry = {"name": name, "rc": rc, "data": data}
        if parse_bad:  # 解析失败才留原始输出备查
            entry["stdout"] = out[-20000:]
        raw["channels"]["chats"][cid] = entry
        if rc == 0 and not parse_bad:
            ok_ch += 1
            chat_pulls_ok += 1
        else:
            fail_ch += 1
            raw["errors"].append({"channel": "chat:" + cid,
                                  "err": ("解析失败: " + out[-100:]) if parse_bad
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
        parse_bad = rc == 0 and data is None and bool(out.strip())
        entry = {"rc": rc, "data": data}
        if parse_bad:
            entry["stdout"] = out[-20000:]
        raw["channels"][name] = entry
        if rc == 0 and not parse_bad:
            ok_ch += 1
        else:
            fail_ch += 1
            raw["errors"].append({"channel": name,
                                  "err": ("解析失败: " + out[-100:]) if parse_bad
                                  else (err or out or "")[-300:]})

    if dry:
        return "dry-run"

    # 失败语义：IM 发现全灭 / 会话拉取全败 / 全通道失败 → failed，别把故障日当空日
    status = "fetched" if ok_ch > 0 else "failed"
    if disc_err and not chats:
        status = "failed"
    if chat_pulls > 0 and chat_pulls_ok == 0:
        status = "failed"

    os.makedirs(os.path.dirname(raw_path), exist_ok=True)
    with open(raw_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=1)

    digest = build_digest(cfg, ds, raw)
    dg_path = os.path.join(cfg["data_dir"], "cache", "digest", ds + ".md")
    os.makedirs(os.path.dirname(dg_path), exist_ok=True)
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
        if not data:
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
    ap.add_argument("--resume", action="store_true", help="跳过已 fetched/generated 的日期")
    ap.add_argument("--retry-failed", action="store_true",
                    help="只重跑 failed 且重试未满 %d 次的日期" % RETRY_CAP)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cfg = lib.load_config()
    if cfg.get("role") != "work":
        print("警告：config.role 不是 work，采集通常在工作机做。")
    lib.ensure_data_dirs(cfg)

    if args.date:
        days = [lib.parse_date(args.date)]
    elif args.start and args.end:
        days = list(lib.daterange(args.start, args.end))
    else:
        sys.exit("需要 --date 或 --start+--end")

    st = lib.load_state(cfg)
    ok = skip = fail = 0
    for d in days:
        ds = d.isoformat()
        dayst = st.get("days", {}).get(ds, {}) or {}
        if args.retry_failed:
            if dayst.get("status") != "failed":
                skip += 1
                continue
            if int(dayst.get("retries", 0)) >= RETRY_CAP:
                print("%s 已重试 %d 次仍失败，跳过（看 note 人工处理）" % (ds, RETRY_CAP))
                skip += 1
                continue
        elif args.resume and not args.force:
            if dayst.get("status") in ("fetched", "generated", "gen_failed"):
                skip += 1
                continue
            if dayst.get("status") == "failed" and int(dayst.get("retries", 0)) >= RETRY_CAP:
                print("%s 已重试 %d 次仍失败，跳过（看 note 人工处理）" % (ds, RETRY_CAP))
                skip += 1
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
            prev = (lib.load_state(cfg).get("days", {}).get(ds, {}) or {}).get("retries", 0)
            lib.set_day_state(cfg, ds, status="failed",
                              retries=int(prev) + 1, note=str(e)[:200])
            print("%s 失败：%s" % (ds, e))
    print("—— 采集结束：成功 %d / 跳过 %d / 失败 %d" % (ok, skip, fail))
    if fail:
        sys.exit(1)  # 有失败日就非零退出，别让外层后台脚本当成功


if __name__ == "__main__":
    main()
