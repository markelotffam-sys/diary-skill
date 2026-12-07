#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""diary-skill 共享工具库。仅标准库，Python 3.8+。"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

SKILL_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

REQUIRED_FIELDS = ["schema_version", "date", "source", "generated_at",
                   "content_hash", "status", "summary_1line"]


def fix_stdio():
    """Windows 控制台默认 GBK；统一按 UTF-8 输出，避免中文乱码。"""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass


def load_config():
    path = os.environ.get("DIARY_CONFIG") or os.path.join(SKILL_ROOT, "config.json")
    if not os.path.isfile(path):
        sys.exit("缺少 config.json（见 references/setup.md）。已找：" + path)
    with open(path, "r", encoding="utf-8-sig") as f:  # utf-8-sig：兼容记事本另存的 BOM
        cfg = json.load(f)
    cfg.setdefault("lark_bin", "lark-cli")
    cfg.setdefault("api_delay_sec", 0.6)
    cfg.setdefault("timezone_offset", "+08:00")
    cfg.setdefault("max_body_chars", 900)
    cfg.setdefault("min_body_chars", 600)
    if "data_dir" not in cfg:
        sys.exit("config.json 缺 data_dir")
    cfg["data_dir"] = os.path.expandvars(os.path.expanduser(cfg["data_dir"]))
    if str(cfg.get("my_id", "")).lower() in ("", "ou_replace_me"):
        if cfg.get("my_id"):
            print("警告：my_id 还是占位符，群聊降噪（不在场过滤/@判定）已关闭。")
        cfg["my_id"] = ""
    return cfg


def ensure_data_dirs(cfg):
    d = cfg["data_dir"]
    if cfg.get("role") == "work":
        subs = ["cache/raw", "cache/digest", "outbox"]
    else:
        subs = ["entries/feishu", "entries/.bak", "reviews/_drafts", "reviews/_sync", "inbox"]
    for s in subs:
        os.makedirs(os.path.join(d, s), exist_ok=True)
    idx = os.path.join(d, "index.md")
    if cfg.get("role") == "personal" and not os.path.exists(idx):
        with open(idx, "w", encoding="utf-8") as f:
            f.write("# 日记索引\n\n")
    return d


# ---------- frontmatter / hash ----------

def read_text(path):
    """utf-8-sig 读入：兼容带 BOM 的文件。"""
    with open(path, "r", encoding="utf-8-sig") as f:
        return f.read()


def write_text_atomic(path, text):
    """tmp+os.replace 原子写：防写一半被 kill 留下半截文件（半截 raw 会被当好件跳过）。"""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def parse_frontmatter(text):
    """返回 (meta dict|None, body str)。容忍 BOM 与前导空白/空行（LLM 常见笔误）；
    值两端成对引号剥掉。"""
    text = (text or "").lstrip("﻿").lstrip()
    if not text.startswith("---"):
        return None, text
    m = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?", text, re.S)
    if not m:
        return None, text
    meta = {}
    last_k = None
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- ") and last_k:
            # 容忍 YAML 列表行：并入上一键，串成「; 」分隔（规范写法是单行 ; 分隔）
            item = line[2:].strip().strip("\"'")
            meta[last_k] = (meta[last_k] + "; " if meta[last_k] else "") + item
            continue
        if ":" not in line:
            return None, text
        k, v = line.split(":", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        meta[k.strip()] = v
        last_k = k.strip()
    return meta, text[m.end():].lstrip("\r\n")


def render_frontmatter(meta, body):
    order = ["schema_version", "date", "source", "generated_at", "content_hash",
             "status", "summary_1line", "open_loops", "people"]
    lines = ["---"]
    seen = set()
    for k in order:
        if k in meta and str(meta[k]).strip() != "":
            lines.append("%s: %s" % (k, meta[k]))
            seen.add(k)
    for k in sorted(meta):
        if k not in seen and str(meta[k]).strip() != "":
            lines.append("%s: %s" % (k, meta[k]))
    lines.append("---")
    return "\n".join(lines) + "\n\n" + body.strip() + "\n"


def body_hash(body):
    return hashlib.sha256(body.replace("\r\n", "\n").strip().encode("utf-8")).hexdigest()


# ---------- dates ----------

def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


def daterange(start, end):
    d = parse_date(start) if isinstance(start, str) else start
    e = parse_date(end) if isinstance(end, str) else end
    while d <= e:
        yield d
        d += timedelta(days=1)


WEEKDAY_ZH = ["一", "二", "三", "四", "五", "六", "日"]


def weekday_zh(d):
    return "周" + WEEKDAY_ZH[d.weekday()]


# ---------- lark-cli ----------

def resolve_lark(cfg):
    b = cfg.get("lark_bin", "lark-cli")
    return shutil.which(b) or b


def run_lark(cfg, args, timeout=180, retries=4, cwd=None):
    """跑 lark-cli：限速/瞬断退避重试。共 retries 次尝试，退避 2s/4s/8s。
    返回 (rc, stdout, stderr)。"""
    delay = float(cfg.get("api_delay_sec", 0.6))
    cmd = [resolve_lark(cfg)] + [str(a) for a in args]
    if cfg.get("lark_as_user") and "--as" not in cmd:
        cmd += ["--as", "user"]
    last = (1, "", "not run")
    for i in range(retries):
        if i:
            time.sleep(2 ** i)
        elif delay:
            time.sleep(delay)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=timeout, cwd=cwd)
            last = (p.returncode, p.stdout or "", p.stderr or "")
        except Exception as e:  # noqa: BLE001
            last = (1, "", str(e))
        # 瞬态痕迹（限速/超时/断网）只在失败路径起作用；正常载荷先返回，聊天正文提到
        # rate_limit 不会误触发
        combined = (last[1] + last[2]).lower()
        transient = any(t in combined for t in (
            "99991400", "rate_limit", "rate limit", "frequency",
            "timed out", "timeout", "connection"))
        if last[0] == 0:
            # rc=0 也可能是瞬态错误信封/限速伪装：只有「空输出或错误信封」且带瞬态字眼才续试；
            # 正常载荷、非瞬态错误信封一律原样返回（其余错误立停，别 4 倍退避白跑接口）
            obj = parse_json_output(last[1])
            if not transient or (obj is not None and not payload_bad(obj)):
                return last
        elif not transient:
            return last
    return last


def payload_empty_shell(obj):
    """完全空壳（零键 dict）：大概率是输出退化，不许当「0 条」。[] 是合法空结果。"""
    return isinstance(obj, dict) and len(obj) == 0


def payload_success_shell(obj):
    """「成功壳」：信封字段（ok/code/msg…）之外没有任何内容字段——看似成功实为退化输出。
    `{"code":0,"data":{}}`/`data:null` 也算壳（data 里连结果列表键都没有，与 collect-map
    文档口径一致）；`{"code":0,"data":[]}`/`{"data":{"items":[]}}` 是合法空结果，不算壳。
    辅助通道（日程/视频/纪要/邮件）拿壳当「无数据」会静默丢材料，按失败记 errors。"""
    if not isinstance(obj, dict) or not obj:
        return False
    envelope = {"ok", "code", "msg", "message", "success", "request_id", "trace_id"}
    for k, v in obj.items():
        if k in envelope:
            continue
        if k == "data" and (v is None or v == "" or v == {}
                           or (isinstance(v, dict) and v
                               and all(str(kk) in envelope for kk in v))):
            continue  # 空 data / 嵌套纯信封：没有任何结果列表，也算成功壳/降级
        return False
    return True


def payload_bad(obj):
    """rc=0 但载荷是错误信封（ok:false，或非 0 code）→ 按失败处理。
    防 lark-cli 以退出码 0 + 错误 JSON 把限速/鉴权失败伪装成「0 条消息」/成功。"""
    if not isinstance(obj, dict):
        return False
    if obj.get("ok") is False:
        return True
    code = obj.get("code")
    if isinstance(code, bool):
        return True  # {"code":false} 等畸形信封：bool 当 code（False==0 会混过放行）一律错误
    if code not in (None, 0, "0", ""):
        return True  # 顶层非 0 code 一律当错误信封（data 里的错误详情不算「有数据」）
    return False


def code_zero(obj):
    """code 字段是否表示 0：整数 0 与字符串 "0" 都认；bool 不认（False==0 会假成功）。
    与 payload_bad 同一套归一，sync 成功凭据等处共用。"""
    code = obj.get("code") if isinstance(obj, dict) else None
    return not isinstance(code, bool) and code in (0, "0")


def parse_json_output(s):
    """宽容解析 lark-cli 输出里的 JSON。"""
    s = (s or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:  # noqa: BLE001
        pass
    dec = json.JSONDecoder()
    for i, ch in enumerate(s):
        if ch in "{[":
            try:
                obj, _ = dec.raw_decode(s[i:])
                return obj
            except Exception:  # noqa: BLE001
                continue
    return None


# ---------- backfill state ----------

def state_path(cfg):
    return os.path.join(cfg["data_dir"], "cache", "backfill_state.json")


def load_state(cfg):
    p = state_path(cfg)
    if os.path.exists(p):
        try:
            with open(p, "r", encoding="utf-8-sig") as f:  # utf-8-sig：防运维手改留下 BOM 后崩 json.load
                st = json.load(f)
        except (ValueError, UnicodeDecodeError, OSError) as e:
            sys.exit("状态文件损坏（%s）：%s——删掉该文件让脚本重建（各日状态可从 "
                     "cache/raw 与产物核对后用 mark_state 补）" % (p, e))
        if not isinstance(st, dict) or not isinstance(st.get("days"), dict) \
                or any(not isinstance(v, dict) for v in st["days"].values()):
            # 合法 JSON 但根/days/日条目不是对象（[]、null、字符串、手改错结构）也走同一
            # 恢复指引，别让 .get() 裸 AttributeError 吓到运维
            sys.exit("状态文件损坏（%s）：根对象/days/日条目不是 JSON 对象——删掉该文件让脚本重建"
                     "（各日状态可从 cache/raw 与产物核对后用 mark_state 补）" % p)
        return st
    return {"days": {}}


def retries_of(dayst):
    """retries 读数：缺/None/非数字都当 0——手改状态文件不许把续跑卡死在 TypeError。"""
    try:
        return int((dayst or {}).get("retries") or 0)
    except (TypeError, ValueError):
        return 0


def save_state(cfg, st):
    p = state_path(cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    # tmp 带 pid：并发调用（Phase 2 子代理）时避免互相覆盖
    tmp = "%s.%d.tmp" % (p, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def drop_index_rows(data_dir, date_str):
    """清掉该日的工作机临时索引行（状态离开 generated 时用）：重做中的日子别被后 3 天当
    「最近已生成日」承接旧 open_loops（僵尸 loop 复活）。只动 cache/index.md——个人主库
    data_dir/index.md 是归档索引（ingest 维护），状态机无权删它的行。"""
    idx = os.path.join(data_dir, "cache", "index.md")
    if not os.path.exists(idx):
        return
    pat = re.compile(r"^- %s \[" % re.escape(date_str))
    lines = read_text(idx).splitlines()
    kept = [ln for ln in lines if not pat.match(ln)]
    if len(kept) != len(lines):
        write_text_atomic(idx, "\n".join(kept) + "\n")


def set_day_state(cfg, date_str, **kw):
    st = load_state(cfg)
    day = st.setdefault("days", {}).setdefault(date_str, {"status": "pending", "retries": 0})
    day.update(kw)
    day["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_state(cfg, st)
    if day.get("status") != "generated":
        # 状态离开 generated → 该日索引行作废（重做完成 mark_state 标 generated 时才重写行），
        # 防 stale 摘要/loop 被后续生成当「最近已生成日」承接
        drop_index_rows(cfg["data_dir"], date_str)


# ---------- index ----------

def update_index(data_dir, date_str, source, summary, loops="", index_dir=""):
    """幂等键 (source, date)：同日多来源各占一行。index_dir 给工作机用 cache/。"""
    idx = os.path.join(data_dir, index_dir, "index.md") if index_dir else os.path.join(data_dir, "index.md")
    os.makedirs(os.path.dirname(idx), exist_ok=True)
    line = "- %s [%s] %s" % (date_str, source, summary or "")
    if loops:
        line += " | loops: %s" % loops
    lines = []
    if os.path.exists(idx):
        lines = read_text(idx).splitlines()
    out, replaced = [], False
    pat = re.compile(r"^- %s \[%s\] " % (re.escape(date_str), re.escape(source)))
    for ln in lines:
        if pat.match(ln):
            out.append(line)
            replaced = True
        else:
            out.append(ln)
    if not replaced:
        out.append(line)
    head = [ln for ln in out if not re.match(r"^- \d{4}-\d{2}-\d{2} \[", ln)]
    dated = sorted([ln for ln in out if re.match(r"^- \d{4}-\d{2}-\d{2} \[", ln)])
    write_text_atomic(idx, "\n".join(head + dated) + "\n")


# ---------- 宽容字段抽取（digest 用，raw 始终是事实源） ----------

def _tz_from_offset(s):
    """'+08:00' → timezone 对象；解析不出返回 None（退回本地时区）。"""
    mt = re.match(r"^([+-])(\d{2}):?(\d{2})$", str(s or ""))
    if not mt:
        return None
    mins = (int(mt.group(2)) * 60 + int(mt.group(3))) * (1 if mt.group(1) == "+" else -1)
    return timezone(timedelta(minutes=mins))


def msg_time_str(m, tz_offset=None):
    """消息时间 HH:MM。tz_offset（如 '+08:00'，取 config.timezone_offset）优先，
    缺省退回进程本地时区——工作机 OS 时区不对时消息时间会整体偏移。"""
    tz = _tz_from_offset(tz_offset)
    for k in ("create_time", "created_at", "time", "timestamp"):
        v = m.get(k)
        if v is None:
            continue
        s = str(v)
        if s.isdigit() and len(s) >= 10:
            try:
                ts = int(s) / (1000 if len(s) >= 13 else 1)
                dt = datetime.fromtimestamp(ts, tz) if tz else datetime.fromtimestamp(ts)
                return dt.strftime("%H:%M")
            except (OSError, ValueError, OverflowError):
                return s
        if "T" in s:
            if tz:
                try:
                    s2 = s.replace("Z", "+00:00")  # 3.8–3.10 的 fromisoformat 不认尾 Z
                    dt = datetime.fromisoformat(s2)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=tz)  # 无偏移按目标时区理解
                    return dt.astimezone(tz).strftime("%H:%M")
                except ValueError:
                    pass
            return s[11:16]
        return s[:16]
    return "??:??"


def msg_sender_name(m):
    s = m.get("sender") or m.get("from") or {}
    if isinstance(s, dict):
        for k in ("name", "sender_name", "user_name"):
            if s.get(k):
                return str(s[k])
        sid = msg_sender_id(m)  # 嵌套 dict 壳也解得出
        if sid:
            return sid
        return str(s.get("type", "unknown"))
    return str(s) if s else "unknown"


def msg_sender_id(m):
    s = m.get("sender") or m.get("from") or {}
    if isinstance(s, dict):
        for k in ("id", "sender_id", "open_id", "user_id", "union_id"):
            v = s.get(k)
            if isinstance(v, dict):  # 嵌套 {"open_id": ...} 壳
                for k2 in ("id", "open_id", "user_id", "union_id", "value"):
                    if isinstance(v.get(k2), str) and v[k2]:
                        return v[k2]
            elif v:
                return str(v)
    return ""


def _msg_from_obj(obj):
    """从结构化消息体提取正文：text 优先，title 只兜底并与正文拼接。"""
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("zh_cn"), dict):  # post 富文本壳
        t = _msg_from_obj(obj["zh_cn"])
        if t:
            return t
    t = obj.get("text")
    if isinstance(t, str) and t.strip():
        return t
    body_txt = None
    c = obj.get("content")
    if isinstance(c, str) and c.strip():
        sub = parse_json_output(c) if c.lstrip()[:1] in "[{" else None
        if isinstance(sub, dict):
            body_txt = _msg_from_obj(sub)  # 嵌套 JSON 字符串：解一层再提
        elif isinstance(sub, list):
            parts = walk_collect(sub, "text", [])
            body_txt = " ".join(parts) if parts else None
        if not body_txt:
            body_txt = c  # 解析无果（如 "[1] 方案一"）就用原文，别丢正文
    elif c is not None:
        if isinstance(c, dict):
            body_txt = _msg_from_obj(c)
        if not body_txt:
            parts = walk_collect(c, "text", [])
            if parts:
                body_txt = " ".join(parts)
    ttl = obj.get("title") if isinstance(obj.get("title"), str) else ""
    if body_txt:
        return (ttl + "\n" + body_txt) if ttl.strip() else body_txt
    return ttl.strip() or None


def msg_text(m):
    body = m.get("body")
    content = None
    if isinstance(body, dict):
        content = body.get("content")
    if content is None:
        content = m.get("content")
    if content is None:
        content = m.get("text") or m.get("message") or ""
    if isinstance(content, (dict, list)):  # 结构化直接提取，别 str() 成单引号 repr
        t = _msg_from_obj(content) if isinstance(content, dict) else None
        if t:
            return t
        parts = walk_collect(content, "text", [])
        if parts:
            return " ".join(parts)
        # 无 text 键（文件/卡片等 dict）：再扫常见展示键，仍无则序列化，别静默丢
        parts = []
        for k in ("content", "title", "desc", "name"):
            walk_collect(content, k, parts)
        if parts:
            return " ".join(dict.fromkeys(parts))
        return json.dumps(content, ensure_ascii=False)
    s = str(content)
    if s.startswith("{") or s.startswith("["):
        obj = parse_json_output(s)
        if isinstance(obj, (dict, list)):
            t = _msg_from_obj(obj) if isinstance(obj, dict) else None
            if t:
                return t
            parts = walk_collect(obj, "text", [])
            if parts:
                return " ".join(parts)
            # 与 dict 分支同权兜底：再扫常见展示键（字符串化卡片/富文本），仍无则原样返回 JSON 串
            parts = []
            for k in ("content", "title", "desc", "name"):
                walk_collect(obj, k, parts)
            if parts:
                return " ".join(dict.fromkeys(parts))
    return s


def walk_collect(obj, key, out):
    """递归收集 dict 里出现的 key 值（去重保序）。"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and isinstance(v, (str, int)) and str(v) not in out:
                out.append(str(v))
            else:
                walk_collect(v, key, out)
    elif isinstance(obj, list):
        for it in obj:
            walk_collect(it, key, out)
    return out
