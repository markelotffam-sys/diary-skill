#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""工作机采集单日/多日飞书材料 → $DATA/cache/raw + digest。
用法：
  python collect_feishu.py --date 2026-07-08
  python collect_feishu.py --start 2026-07-08 --end 2026-07-14 [--resume] [--force] [--dry-run]
命令地图、降噪与兜底见 references/collect-map.md。raw 是事实源，digest 只是摘要。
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


def discover_chats(cfg, d, dry=False):
    start, end, _ = day_window(cfg, d)
    rc, out, err = call(cfg, ["im", "+messages-search", "--query", "",
                              "--exclude-sender-type", "bot",
                              "--start", start, "--end", end,
                              "--page-all", "--no-reactions", "--format", "json"], dry)
    obj = lib.parse_json_output(out) if rc == 0 else None
    ids = lib.walk_collect(obj, "chat_id", []) if obj else []
    names = lib.walk_collect(obj, "chat_name", []) if obj else []
    chats = [{"chat_id": cid, "chat_name": names[i] if i < len(names) else cid}
             for i, cid in enumerate(ids)]
    method = "messages-search"
    if not chats:
        rc, out, err = call(cfg, ["im", "+chat-list", "--sort", "active_time",
                                  "--types", "p2p,group", "--format", "json"], dry)
        obj = lib.parse_json_output(out) if rc == 0 else None
        ids = lib.walk_collect(obj, "chat_id", []) if obj else []
        names = lib.walk_collect(obj, "name", []) if obj else []
        limit = int(cfg.get("max_chats_scan", 60))
        chats = [{"chat_id": cid, "chat_name": names[i] if i < len(names) else cid}
                 for i, cid in enumerate(ids[:limit])]
        method = "chat-list-fallback" if chats else "none"
    return chats, method


def collect_day(cfg, d, force=False, dry=False):
    ds = d.isoformat()
    raw_path = os.path.join(cfg["data_dir"], "cache", "raw", ds + ".json")
    if os.path.exists(raw_path) and not force:
        print("%s 已有 raw，跳过（--force 重抓）" % ds)
        return "skipped"

    start, end_incl, end_next = day_window(cfg, d)
    raw = {"date": ds, "fetched_at": datetime.now().isoformat(timespec="seconds"),
           "channels": {}, "errors": []}

    chats, method = discover_chats(cfg, d, dry)
    raw["channels"]["discover"] = {"method": method, "chats": chats}
    print("%s 发现 %d 个会话（%s）" % (ds, len(chats), method))

    raw["channels"]["chats"] = {}
    for ch in chats:
        cid = ch["chat_id"]
        rc, out, err = call(cfg, ["im", "+chat-messages-list", "--chat-id", cid,
                                  "--start", start, "--end", end_next, "--order", "asc",
                                  "--page-all", "--page-limit", "40", "--no-reactions",
                                  "--format", "json"], dry)
        data = lib.parse_json_output(out) if rc == 0 else None
        raw["channels"]["chats"][cid] = {"name": ch.get("chat_name"), "rc": rc,
                                         "data": data, "stdout": out}
        if rc != 0:
            raw["errors"].append({"channel": "chat:" + cid, "err": err[-300:]})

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
        raw["channels"][name] = {"rc": rc, "data": data, "stdout": out}
        if rc != 0:
            raw["errors"].append({"channel": name, "err": err[-300:]})

    if dry:
        return "dry-run"

    os.makedirs(os.path.dirname(raw_path), exist_ok=True)
    with open(raw_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=1)

    digest = build_digest(cfg, ds, raw)
    dg_path = os.path.join(cfg["data_dir"], "cache", "digest", ds + ".md")
    os.makedirs(os.path.dirname(dg_path), exist_ok=True)
    with open(dg_path, "w", encoding="utf-8") as f:
        f.write(digest)

    n_msg = sum(len(extract_messages(c.get("data")))
                for c in raw["channels"]["chats"].values())
    lib.set_day_state(cfg, ds, status="fetched", msgs=n_msg, chats=len(chats),
                      errors=len(raw["errors"]))
    print("%s 完成：%d 会话 / %d 消息 / 错误 %d → %s" % (ds, len(chats), n_msg,
                                                    len(raw["errors"]), dg_path))
    return "fetched"


def is_bot(m):
    s = m.get("sender") or {}
    if isinstance(s, dict):
        t = str(s.get("type", "")).lower()
        sid = str(s.get("id", "") or s.get("sender_id", ""))
        return t == "bot" or sid.startswith("cli_")
    return False


def build_digest(cfg, ds, raw):
    my_id = cfg.get("my_id", "") or ""
    ignored = [s.lower() for s in cfg.get("ignored_chats", []) if s]
    lines = ["# %s 材料摘要（自动生成）" % ds,
             "", "> 字段抽取尽力而为；以 cache/raw/%s.json 为准。" % ds, ""]
    stats_msgs = 0
    stats_skip = 0

    for cid, ch in raw["channels"].get("chats", {}).items():
        name = ch.get("name") or cid
        blob = (cid + " " + str(name)).lower()
        if any(s in blob for s in ignored):
            stats_skip += 1
            continue
        msgs = extract_messages(ch.get("data"))
        kept, my_seen, senders = [], False, set()
        for m in msgs:
            if is_bot(m):
                continue
            sid = lib.msg_sender_id(m)
            txt = lib.msg_text(m)[:MSG_TEXT_LIMIT]
            senders.add(sid)
            if my_id and (sid == my_id or my_id in txt):
                my_seen = True
            kept.append((m, sid, txt))
        # 群聊降噪：我没发言也没被 @ → 整会话不进 digest
        if my_id and not my_seen and len(senders - {my_id}) >= 2 and len(kept) >= 4:
            stats_skip += 1
            continue
        if not kept:
            continue
        stats_msgs += len(kept)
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

    header = [lines[0], lines[1], lines[2]]
    body = "\n".join(lines)
    if len(body) > DIGEST_CHAR_LIMIT:
        header.append("")
        header.append("> ⚠️ digest 超 %d 字符：生成前按 collect-map 降噪规则再过滤一层。" % DIGEST_CHAR_LIMIT)
        body = "\n".join(header + lines[3:])
    return body if body.endswith("\n") else body + "\n"


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--resume", action="store_true", help="跳过已 fetched 的日期")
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
        if args.resume and not args.force:
            status = (st.get("days", {}).get(ds, {}) or {}).get("status")
            if status in ("fetched", "generated"):
                skip += 1
                continue
        try:
            r = collect_day(cfg, d, force=args.force, dry=args.dry_run)
            if r == "fetched":
                ok += 1
            elif r == "skipped":
                skip += 1
        except Exception as e:  # noqa: BLE001
            fail += 1
            lib.set_day_state(cfg, ds, status="failed", note=str(e)[:200])
            print("%s 失败：%s" % (ds, e))
    print("—— 采集结束：成功 %d / 跳过 %d / 失败 %d" % (ok, skip, fail))


if __name__ == "__main__":
    main()
