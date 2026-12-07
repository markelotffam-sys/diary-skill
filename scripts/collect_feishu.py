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
                sub = extract_messages(v)  # 递归下潜：信封层级漂移（data→messages→items）也抽得出
                if sub:
                    return sub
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


def truncation_flags(o):
    """找翻页截断迹象（--page-all 有约 40 页上限）。
    只在信封 dict 层找（不进列表——消息对象里的同名键不算）；同层 has_more 显式为假时
    该层 page_token（末页游标）不算截断。假定信封只出现在 dict 层——若 CLI 把信封塞进
    list 元素（如 {list:[{has_more:true}]}）本检测会漏，extract_messages 同形状也抽不出。"""
    hits = []

    def rec(x):
        if not isinstance(x, dict):
            return
        kl_map = {str(k).lower(): v for k, v in x.items()}
        hm = kl_map.get("has_more", kl_map.get("hasmore"))
        hm_false = hm is False or str(hm).lower() == "false"
        for kl in ("has_more", "hasmore"):
            if kl in kl_map and (kl_map[kl] is True or str(kl_map[kl]).lower() == "true"):
                hits.append(kl)
        if not hm_false:
            for kl in ("page_token", "pagetoken", "next_page_token", "nextpagetoken"):
                v = kl_map.get(kl)
                if isinstance(v, str) and v.strip():
                    hits.append(kl)
        for k, v in x.items():
            if isinstance(v, dict):
                rec(v)

    rec(o)
    return hits


def found_msg_key(o):
    """递归看有没有消息列表键（区分「消息列表为空」与「根本没找到列表」）。
    顶层 list 本身就是结果列表（[] 是合法空结果）；只沿 extract_messages 认识的
    键（messages/items/list/data）下潜，探测范围与抽取范围一致。"""
    if isinstance(o, list):
        return True
    if isinstance(o, dict):
        for k in ("messages", "items", "list", "data"):
            v = o.get(k)
            if isinstance(v, list):
                return True
            if isinstance(v, dict) and found_msg_key(v):
                return True
    return False


def _chatlist_fetch(cfg, dry):
    """chat-list 兜底会话表（进程内缓存；解析坏/调用失败不缓存，下次重试）。
    返回 (chats, err)。"""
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
            pairs = chat_pairs(obj2) if obj2 else []
            if obj2 is None or payload_bad(obj2) or (not dry and not found_msg_key(obj2) and not pairs):
                # 解析失败/错误信封/成功壳（无结果列表也抽不出会话）别缓存空表：保持 None 待下次重试
                return [], ((err2 or "")[-200:] + " | chat-list解析失败: " + (out2 or "")[-200:])
            _CHATLIST_CACHE = pairs[:limit]
        else:
            # 失败保持 None：下次仍会重试，不让一次瞬断污染整个进程
            return [], ((err2 or out2 or "")[-300:])
    return list(_CHATLIST_CACHE), ""


def discover_chats(cfg, d, dry=False):
    """返回 (chats, method, err)。messages-search 失败/解析坏 → 回退 chat-list（降级，
    该日会标 failed）；发现结果翻页截断 → 并入 chat-list 补漏会话（不降级，err 明示）。"""
    start, end, _ = day_window(cfg, d)
    rc, out, err = call(cfg, ["im", "+messages-search", "--query", "",
                              "--exclude-sender-type", "bot",
                              "--start", start, "--end", end,
                              "--page-all", "--no-reactions", "--format", "json"], dry)
    disc_err = ""
    if rc == 0:
        obj = lib.parse_json_output(out)
        if obj is None or payload_bad(obj) or (lib.payload_empty_shell(obj) and not dry):
            # 空输出/解析不出/错误信封/空壳 {}：都记为错误（[] 才是合法空结果）。
            # 不直接死：继续走 chat-list 兜底——CLI 可能用 rc=0 错误 JSON 报「空 query 不可用」
            disc_err = "messages-search解析失败/错误载荷: " + ((out or err or "")[-2000:] or "空输出")
        else:
            chats = chat_pairs(obj) if obj else []
            if not dry and not found_msg_key(obj) and not chats:
                # 非零键「成功壳」（{"ok":true} / {"code":0,"data":{}}）：既无结果列表也
                # 抽不出会话，别当「0 会话的空日」——走兜底降级（该日会标 failed），
                # 防限流/字段漂移把 150 天批量静默写成假空日
                disc_err = "messages-search 成功壳/无结果列表: " + ((out or "")[-2000:] or "空输出")
            elif extract_messages(obj) and not chats:
                # 有消息条目却抽不到 chat_id：字段漂移，当错误别当空日（否则 150 天全成假空日）
                disc_err = "有消息条目但抽不到 chat_id: " + (out or "")[-2000:]
            elif truncation_flags(obj):
                # 发现翻页截断（约 40 页/2000 条上限）：并入 chat-list 补漏群，err 明示覆盖不全
                extra, lerr = _chatlist_fetch(cfg, dry)
                have = {c["chat_id"] for c in chats}
                added = [c for c in extra if c["chat_id"] not in have]
                note = ("发现结果翻页截断（40 页上限），已并入 chat-list 补 %d 个会话（覆盖不保证）%s"
                        % (len(added), ("；" + lerr) if lerr else ""))
                if lerr:
                    # 补漏本身失败：覆盖确定不全，标 failed 让 --retry-failed 接住，
                    # 别把缺尾巴的大群日当 fetched 放进生成队列
                    return (chats + added), "messages-search-cover-incomplete", note
                return (chats + added), "messages-search", note
            else:
                return chats, ("messages-search" if chats else "messages-search-empty"), ""
    else:
        disc_err = (err or out or "")[-2000:]

    # 兜底（含 rc=0 错误信封/抽取异常）：err 带回 messages-search 的报错（降级是事实）
    fb, lerr = _chatlist_fetch(cfg, dry)
    if fb:
        return fb, "chat-list-fallback", ((disc_err or lerr or "")[-2000:])
    return [], "none", (((disc_err or err or out or "")[-1000:] + " | " + (lerr or "")[-1000:]))


def pull_chat_window(cfg, cid, start, end, dry, depth=0):
    """拉单会话消息；见翻页截断迹象（--page-all 约 40 页/2000 条上限）就按时间对半
    分片重拉合并去重（深度 ≤3，约切到 3 小时片），防尾部消息静默丢弃。
    返回 (rc, data, out, err, warn)；warn 非空表示仍有截断/分片失败风险，调用方记 errors。"""
    rc, out, err = call(cfg, ["im", "+chat-messages-list", "--chat-id", cid,
                              "--start", start, "--end", end, "--order", "asc",
                              "--page-all", "--page-limit", "40", "--no-reactions",
                              "--format", "json"], dry, timeout=300)
    data = lib.parse_json_output(out) if rc == 0 else None
    if not (rc == 0 and data is not None and not payload_bad(data)):
        return rc, data, out, err, ""
    if not truncation_flags(data):
        return rc, data, out, err, ""
    if depth >= 3:
        return rc, data, out, err, ("翻页截断：分片重拉后仍有 has_more/page_token，"
                                    "尾部可能缺失（%s~%s）" % (start, end))
    try:
        s_, e_ = datetime.fromisoformat(start), datetime.fromisoformat(end)
        # 中点取整到秒：isoformat 带微秒（.500000）可能不被 lark-cli 认，分片会整体空转
        mid = (s_ + (e_ - s_) / 2).replace(microsecond=0)
        mid_s = mid.isoformat()
    except ValueError:
        return rc, data, out, err, "翻页截断且时间戳无法解析再分（%s~%s），尾部可能缺失" % (start, end)
    if not (s_ < mid < e_):
        return rc, data, out, err, "翻页截断且区间无法再分（%s~%s），尾部可能缺失" % (start, end)
    rc1, d1, o1, e1, w1 = pull_chat_window(cfg, cid, start, mid_s, dry, depth + 1)
    rc2, d2, o2, e2, w2 = pull_chat_window(cfg, cid, mid_s, end, dry, depth + 1)
    if (rc1 != 0 or rc2 != 0 or d1 is None or d2 is None
            or payload_bad(d1) or payload_bad(d2)
            or not found_msg_key(d1) or not found_msg_key(d2)):
        # 分片有失败：保留全量原结果 + 明示风险（宁可截断可见，别静默丢一半）
        return rc, data, out, err, ("翻页截断，分片重拉失败（rc %s/%s），保留原结果，尾部可能缺失"
                                    % (rc1, rc2))
    msgs = extract_messages(d1) + extract_messages(d2)
    seen, merged = set(), []
    for m in msgs:
        if not isinstance(m, dict):
            key = json.dumps(m, ensure_ascii=False, sort_keys=True)[:200]
        else:
            key = str(m.get("message_id") or m.get("msg_id") or m.get("id") or "")
            if not key:
                key = json.dumps(m, ensure_ascii=False, sort_keys=True)[:200]
        if key in seen:
            continue
        seen.add(key)
        merged.append(m)
    merged.sort(key=lambda m: str((m or {}).get("create_time") or (m or {}).get("created_at")
                                  or (m or {}).get("timestamp") or "") if isinstance(m, dict) else "")
    return 0, {"messages": merged}, out, err, "; ".join(x for x in (w1, w2) if x)


def is_bot(m):
    if not isinstance(m, dict):
        return False  # 字段漂移混进非 dict 条目：不当机器人也不抛错（调用方跳过即可）
    s = m.get("sender") or {}
    if isinstance(s, dict):
        t = str(s.get("type", "") or s.get("sender_type", "")).lower()
        sid = lib.msg_sender_id(m)  # 嵌套 dict 壳也解得出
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
    if not force:
        dayst = lib.load_state(cfg).get("days", {}).get(ds, {}) or {}
        if dayst.get("status") == "generated":
            # 生成日无条件跳过（raw 可能已按「核验后可删」清掉，别拿文件存在性当判据）；
            # 重采重生成走 --date <D> --force
            print("%s 已生成，跳过（重采重生成用 --date %s --force）" % (ds, ds))
            return "skipped"
        if dayst.get("status") in ("fetched", "gen_failed") and os.path.exists(raw_path):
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
        rc, data, out, err, warn = pull_chat_window(cfg, cid, start, end_next, dry)
        if warn:
            # 截断/分片风险明示进 errors：生成时 digest 头会警告，采集后审计能看到
            raw["errors"].append({"channel": "chat:" + cid, "err": warn})
        # rc=0 但输出不是 JSON（含空输出）、是错误信封，或整份载荷找不到消息列表键
        # （{"ok":true} / {"code":0,"data":{}} 之类的「成功壳」也算）：都当失败，
        # 别把格式漂移/限速降级当「0 条消息」（静默丢数据）。[] 与「结果列表键存在
        # 但为空」才是合法 0 条；辅助列表（warnings/members 等）不算数
        parse_bad = rc == 0 and (data is None or payload_bad(data)
                                 or (not dry and not found_msg_key(data)))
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
        # 辅助通道失败/成功壳只记 errors 不单独判当日 failed（IM 是主料，见 collect-map）；
        # 但「成功壳」（{"ok":true} 之类纯信封）不许当「无数据」——静默丢材料
        parse_bad = rc == 0 and (data is None or payload_bad(data)
                                 or (lib.payload_empty_shell(data) and not dry)
                                 or (not dry and lib.payload_success_shell(data)))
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
    if method == "messages-search-cover-incomplete":
        status = "failed"  # 发现截断且补漏失败 → 覆盖确定不全，等重采

    # --force 重抓失败但旧状态是 generated：无条件保留旧状态（产物在，raw 可能已按「核验后
    # 可删」清掉，别拿文件存在性当判据）；gen_failed 仅在 raw 还在时保留（raw 也没了就如实
    # 标 failed，让 --retry-failed 接得住）。本次结果落 .failed.* 留现场，note 指 --date <D>
    # --force（--retry-failed 只碰 failed 日，对保留状态的日子不生效）
    prev_st = (lib.load_state(cfg).get("days", {}).get(ds, {}) or {}).get("status", "")
    if status == "failed" and (prev_st == "generated"
                               or (prev_st == "gen_failed" and os.path.exists(raw_path))):
        os.makedirs(os.path.dirname(raw_path), exist_ok=True)
        fail_raw = raw_path[:-5] + ".failed.json"
        lib.write_text_atomic(fail_raw, json.dumps(raw, ensure_ascii=False, indent=1))
        dg_path0 = os.path.join(cfg["data_dir"], "cache", "digest", ds + ".md")
        os.makedirs(os.path.dirname(dg_path0), exist_ok=True)
        lib.write_text_atomic(dg_path0[:-3] + ".failed.md", build_digest(cfg, ds, raw))
        lib.set_day_state(cfg, ds, status=prev_st,
                          errors=len(raw["errors"]),
                          note="重抓失败（%d 错误），保留旧材料与旧状态；现场在 *.failed.*，要重来用 --date %s --force"
                               % (len(raw["errors"]), ds))
        print("%s 重抓失败：保留旧材料与旧状态 %s（%d 错误，现场 %s）" % (ds, prev_st, len(raw["errors"]), fail_raw))
        return "failed"

    # 写 raw/digest：失败一律只落 *.failed.*（不写 canonical），成功才写 canonical。
    # 两者当一个整体，别出现「旧 raw + 新失败 digest」的混装被生成当好件。
    # 原子写（tmp+replace）：防 kill 在写一半时留下半截 raw 被 --resume 当好件跳过
    os.makedirs(os.path.dirname(raw_path), exist_ok=True)
    digest = build_digest(cfg, ds, raw)
    dg_path = os.path.join(cfg["data_dir"], "cache", "digest", ds + ".md")
    os.makedirs(os.path.dirname(dg_path), exist_ok=True)
    keep_old = status == "failed" and (os.path.exists(raw_path) or os.path.exists(dg_path))
    if status == "failed":
        # 失败日一律只落 *.failed.*（首次失败、无旧件也不写 canonical）：canonical=可用材料、
        # *.failed.*=失败现场，一刀切——gen/人工都别把最旧一次失败现场当好件读
        fail_raw = raw_path[:-5] + ".failed.json"
        lib.write_text_atomic(fail_raw, json.dumps(raw, ensure_ascii=False, indent=1))
        lib.write_text_atomic(dg_path[:-3] + ".failed.md", digest)
        print("⚠️ %s 采集失败%s：现场 %s（canonical 未写，勿生成）" % (
            ds, "，旧 raw/digest 整体保留" if keep_old else "", fail_raw))
    else:
        lib.write_text_atomic(raw_path, json.dumps(raw, ensure_ascii=False, indent=1))
        lib.write_text_atomic(dg_path, digest)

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
    out_dg = dg_path if status != "failed" else dg_path[:-3] + ".failed.md"  # 失败日没写 canonical
    print("%s %s：%d 会话 / %d 消息 / 错误 %d → %s" % (
        ds, status, len(chats), n_msg, len(raw["errors"]), out_dg))
    return status


# 信封键：这些键的值（含 msg/message 等非空字符串）都是回执元数据，不当「内容」
ENVELOPE_KEYS = frozenset(("ok", "code", "msg", "message", "success",
                           "request_id", "trace_id"))


def shelf_empty(data):
    """「空架」判断：None/空列表/全空（递归）的 dict 都跳过，别在 digest 里堆空 ```json```。
    bool 是信封旗标（ok/has_more 等）不算内容；信封键（msg/message/request_id 等字符串）
    也不算内容；{"code":0,"msg":"success","data":{"items":[]}} 也算空架。"""
    if data is None:
        return True
    if isinstance(data, (list, tuple)):
        return len(data) == 0
    if isinstance(data, dict):
        for k, v in data.items():
            if str(k).lower() in ENVELOPE_KEYS:
                continue  # 信封键（含 msg/message 字符串）不当内容
            if isinstance(v, bool):
                continue  # 信封旗标不当内容
            if isinstance(v, dict):
                if not shelf_empty(v):
                    return False
                continue
            if isinstance(v, (list, tuple)) and v:
                return False
            if isinstance(v, str) and v.strip():
                return False
            if isinstance(v, (int, float)) and v:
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
            if not isinstance(m, dict) or is_bot(m):
                continue
            sid = lib.msg_sender_id(m)
            txt = lib.msg_text(m)[:MSG_TEXT_LIMIT]
            if sid:
                senders.add(sid)  # 空 sid 别当独立发言人（降噪判定会误凑人数）
            if my_id:
                if sid == my_id or my_id in mentioned_ids(m):
                    my_seen = True
            kept.append((m, sid, txt))
        # 群聊降噪：我没发言也没被 @ → 整会话不进 digest。阈值取 ≥3 名其他发送者：
        # 3 人小群（我 + 2 同事）是最小的「我该关心」单元，静默丢弃就是丢数据（宁多勿漏）
        if my_id and not my_seen and len(senders - {my_id}) >= 3 and len(kept) >= 4:
            continue
        if not kept:
            continue
        lines.append("## 会话：%s（%s）" % (name, cid))
        for m, sid, txt in kept:
            lines.append("### %s %s" % (lib.msg_time_str(m, cfg.get("timezone_offset", "+08:00")),
                                        lib.msg_sender_name(m)))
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
        blob = json.dumps(data, ensure_ascii=False, indent=1)
        if len(blob) > 8000:
            # 截断必留痕：围栏看起来完整会让生成以为 JSON 就这么多，后半段静默消失
            blob = (blob[:8000] +
                    "\n…〔已截断：digest 只留前 8000 字符，完整见 cache/raw/%s.json〕" % ds)
        lines.append(blob)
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
                skip += 1  # 跳过对断路器中性（不清零）：数的是「连续尝试失败」
                continue
            if int(dayst.get("retries", 0)) >= RETRY_CAP and not args.force:
                print("%s 已重试 %d 次仍失败，跳过（--retry-failed --force 可强推；或看 note 人工处理）" % (ds, RETRY_CAP))
                skip += 1
                stuck += 1
                continue
        elif args.resume and not args.force:
            if dayst.get("status") == "generated":
                skip += 1
                continue
            if dayst.get("status") in ("fetched", "gen_failed"):
                if raw_ok:
                    skip += 1
                    consec_fail = 0
                    continue
                # 状态是 fetched/gen_failed 但 raw 丢了：别永久跳过（gen_failed 没材料就
                # 再也生成不了，成缺日），重采兜底
                print("%s 状态 %s 但 raw 缺失，重采" % (ds, dayst.get("status")))
            if dayst.get("status") == "failed" and int(dayst.get("retries", 0)) >= RETRY_CAP:
                print("%s 已重试 %d 次仍失败，跳过（看 note 人工处理）" % (ds, RETRY_CAP))
                skip += 1
                stuck += 1
                continue
        elif dayst.get("status") == "failed" and int(dayst.get("retries", 0)) >= RETRY_CAP \
                and not args.force:
            # 裸 --start/--end 也守重试上限（与文档「上限 3 次，--force 越过」一致），
            # 别让已判死的故障日反复白打接口
            print("%s 已重试 %d 次仍失败，跳过（--force 可强推；或看 note 人工处理）" % (ds, RETRY_CAP))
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
            day = lib.load_state(cfg).get("days", {}).get(ds, {}) or {}
            prev_st = day.get("status", "")
            raw_p = os.path.join(cfg["data_dir"], "cache", "raw", ds + ".json")
            if prev_st == "generated" or (prev_st == "gen_failed" and os.path.exists(raw_p)):
                # 意外异常也不许把生成中的日子打回 failed（会连索引行一起清掉）：
                # 保旧状态，异常现场进 note
                lib.set_day_state(cfg, ds, status=prev_st,
                                  note="重采意外异常已保旧状态：%s" % str(e)[:150])
                print("%s 重采异常：%s（保留旧状态 %s）" % (ds, e, prev_st))
            else:
                lib.set_day_state(cfg, ds, status="failed",
                                  retries=int(day.get("retries", 0)) + 1, note=str(e)[:200])
                print("%s 失败：%s" % (ds, e))
        if r == "fetched":
            consec_fail = 0  # 只有真采成功才清零；跳过/试跑中性——散落补跑遇鉴权死，
            # 中间夹多少正常跳过日都救不了它，连续 5 次尝试失败照样熔断
        elif r not in ("skipped", "dry-run"):
            consec_fail += 1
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
