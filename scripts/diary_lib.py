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
from datetime import datetime, timedelta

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
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.setdefault("lark_bin", "lark-cli")
    cfg.setdefault("api_delay_sec", 0.6)
    cfg.setdefault("timezone_offset", "+08:00")
    cfg.setdefault("max_body_chars", 900)
    cfg.setdefault("min_body_chars", 600)
    if "data_dir" not in cfg:
        sys.exit("config.json 缺 data_dir")
    cfg["data_dir"] = os.path.expandvars(os.path.expanduser(cfg["data_dir"]))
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

def parse_frontmatter(text):
    """返回 (meta dict|None, body str)。"""
    if not text.startswith("---"):
        return None, text
    m = re.match(r"^---\r?\n(.*?)\r?\n---\r?\n?", text, re.S)
    if not m:
        return None, text
    meta = {}
    for line in m.group(1).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            return None, text
        k, v = line.split(":", 1)
        meta[k.strip()] = v.strip()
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


def run_lark(cfg, args, timeout=180, retries=3, cwd=None):
    """跑 lark-cli：限速、退避重试。返回 (rc, stdout, stderr)。"""
    delay = float(cfg.get("api_delay_sec", 0.6))
    cmd = [resolve_lark(cfg)] + [str(a) for a in args]
    if cfg.get("lark_as_user") and "--as" not in cmd:
        cmd += ["--as", "user"]
    last = ("1", "", "not run")
    for i in range(retries):
        if i:
            time.sleep(2 ** i * 2)
        elif delay:
            time.sleep(delay)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True,
                               encoding="utf-8", errors="replace",
                               timeout=timeout, cwd=cwd)
            last = (p.returncode, p.stdout or "", p.stderr or "")
        except Exception as e:  # noqa: BLE001
            last = (1, "", str(e))
        out = last[1] + last[2]
        if last[0] == 0 and "99991400" not in out and "rate_limit" not in out.lower():
            return last
    return last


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
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    return {"days": {}}


def save_state(cfg, st):
    p = state_path(cfg)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)


def set_day_state(cfg, date_str, **kw):
    st = load_state(cfg)
    day = st.setdefault("days", {}).setdefault(date_str, {"status": "pending", "retries": 0})
    day.update(kw)
    day["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_state(cfg, st)


# ---------- index ----------

def update_index(data_dir, date_str, source, summary, loops=""):
    idx = os.path.join(data_dir, "index.md")
    line = "- %s [%s] %s" % (date_str, source, summary or "")
    if loops:
        line += " | loops: %s" % loops
    lines = []
    if os.path.exists(idx):
        with open(idx, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    out, replaced = [], False
    pat = re.compile(r"^- %s \[" % re.escape(date_str))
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
    with open(idx, "w", encoding="utf-8") as f:
        f.write("\n".join(head + dated) + "\n")


# ---------- 宽容字段抽取（digest 用，raw 始终是事实源） ----------

def msg_time_str(m):
    for k in ("create_time", "created_at", "time", "timestamp"):
        v = m.get(k)
        if v is None:
            continue
        s = str(v)
        if s.isdigit() and len(s) >= 12:
            ts = int(s) / (1000 if len(s) >= 13 else 1)
            return datetime.fromtimestamp(ts).strftime("%H:%M")
        if "T" in s:
            return s[11:16]
        return s[:16]
    return "??:??"


def msg_sender_name(m):
    s = m.get("sender") or m.get("from") or {}
    if isinstance(s, dict):
        for k in ("name", "sender_name", "user_name"):
            if s.get(k):
                return str(s[k])
        for k in ("id", "sender_id", "open_id", "user_id"):
            if s.get(k):
                return str(s[k])
        return str(s.get("type", "unknown"))
    return str(s) if s else "unknown"


def msg_sender_id(m):
    s = m.get("sender") or m.get("from") or {}
    if isinstance(s, dict):
        for k in ("id", "sender_id", "open_id", "user_id", "union_id"):
            if s.get(k):
                return str(s[k])
    return ""


def msg_text(m):
    body = m.get("body")
    content = None
    if isinstance(body, dict):
        content = body.get("content")
    if content is None:
        content = m.get("content")
    if content is None:
        content = m.get("text") or m.get("message") or ""
    s = str(content)
    if s.startswith("{"):
        obj = parse_json_output(s)
        if isinstance(obj, dict):
            for k in ("text", "content", "title"):
                if obj.get(k):
                    return str(obj[k])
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
