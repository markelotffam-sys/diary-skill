#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""个人机：把日记渲染成知识库树并幂等写入个人飞书（只在个人机跑）。

用法：
  python sync_feishu.py --month 2026-07            # 同步一个月：月文档＋其下周文档
  python sync_feishu.py --month 2026-07..2026-12   # 区间逐月同步
  python sync_feishu.py --month 2026-07 --dry-run  # 只打印计划

结构（知识库树；节点标题带分类前缀，检索时聚在一起）：
  知识库 <wiki_space_name> → 分类节点 <doc_title_prefix>
    → 月节点「<prefix> YYYY-MM」（只放月记）
      → 周节点「YYYY-Www（MM-DD～MM-DD）」（周记＋每日日记，块间分割线）

跨月周按周四归属挂月，整周日记跟周文档；同步某月时连带刷新「月初日所在的上月周」
（月末日所在的下周留给下月同步补，避免提前建下月空节点）；未来日不写。
安全：role 必须 personal（防把日记写进工作租户云端）；block_replace 是整镜像，
上次同步过而本地已删的块会被删掉（云端可能是最后一份副本）——拦下，--force 才放行。
状态：$DATA/sync_state.json（_wiki 记空间/分类，YYYY-MM 记月节点，YYYY-Www 记周节点）。
节点建成但 token 解析失败时留 reviews/_sync/<key>.create.log；重跑会先按标题认领同名
节点再新建，不会重复建。
"""
import argparse
import glob
import os
import re
import sys
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import diary_lib as lib  # noqa: E402


# ---------- 文本工具（与旧版一致） ----------

def month_days(ym):
    y, m = [int(x) for x in ym.split("-")]
    d = datetime(y, m, 1).date()
    out = []
    while d.month == m:
        out.append(d)
        d += timedelta(days=1)
    return out


def demote_headings(text, shift=2):
    """把正文标题整体降 shift 级（封顶 6），嵌入时不抢上层大纲层级。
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
    开小节都不会跟上层大纲抢层级。正文若混写「# 大标题 + ## 小节」，先剥掉 # 自标题
    （该层标题由同步层加）再对齐。只剥「唯一 # 且在更深标题之前」；围栏内不碰。"""
    if text:
        h1_idxs, deeper_idxs, in_fence = [], [], False
        lines = text.splitlines()
        for i, ln in enumerate(lines):
            if ln.lstrip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            if re.match(r"^#\s", ln):
                h1_idxs.append(i)
            elif re.match(r"^#{2,6}\s", ln):
                deeper_idxs.append(i)
        if len(h1_idxs) == 1 and deeper_idxs and h1_idxs[0] < min(deeper_idxs):
            text = "\n".join(ln for i, ln in enumerate(lines) if i != h1_idxs[0])
    lvl = min_heading_level(text)
    if lvl is None:
        return text
    return demote_headings(text, max(target - lvl, 0))


def split_top_sections(text):
    """围栏感知地按「最高层级标题」把正文切成小节（每段自带标题行）。"""
    lvl = min_heading_level(text)
    if lvl is None:
        return [text.strip()] if (text or "").strip() else []
    parts, cur, in_fence = [], [], False
    for ln in text.splitlines():
        if ln.lstrip().startswith("```"):
            in_fence = not in_fence
        elif not in_fence and re.match(r"^#{%d}\s" % lvl, ln):
            if "".join(cur).strip():
                parts.append("\n".join(cur).rstrip())
            cur = [ln]
            continue
        cur.append(ln)
    if "".join(cur).strip():
        parts.append("\n".join(cur).rstrip())
    return parts


def load_entry(data_dir, d):
    """返回 (metas, failed)。failed=当天有文件但读失败/坏 frontmatter——占位内容不许
    block_replace 上云（云端可能是最后副本），调用方跳过云端写入；无 frontmatter 的
    条目不算损坏（meta 按 {}）。"""
    ds = d.isoformat()
    metas = []
    failed = False
    for p in sorted(glob.glob(os.path.join(glob.escape(data_dir), "entries", "*", ds + ".md"))):
        try:
            raw = lib.read_text(p)
            meta, body = lib.parse_frontmatter(raw)
        except (UnicodeDecodeError, OSError) as e:
            failed = True
            metas.append(({"source": "?", "summary_1line": "〔读取失败：%s〕" % os.path.basename(p)},
                          "〔读取失败（%s）：%s〕" % (type(e).__name__, os.path.basename(p)), p))
            continue
        if meta is None and raw.lstrip("﻿").lstrip().startswith("---"):
            failed = True  # 有 frontmatter 骨架却解析失败＝损坏
            meta = {"source": "?", "summary_1line": "〔frontmatter 损坏：%s〕" % os.path.basename(p)}
            body = "〔frontmatter 损坏：%s〕\n%s" % (os.path.basename(p), (body or "").strip())
        metas.append((meta or {}, body or "", p))
    return metas, failed


# ---------- 周/月渲染 ----------

def week_bounds(wlab):
    iy, iw = int(wlab[:4]), int(wlab[6:])
    mon = date.fromisocalendar(iy, iw, 1)
    return mon, mon + timedelta(days=6)


def week_label_of(d):
    iy, iw, _ = d.isocalendar()
    return "%d-W%02d" % (iy, iw)


def week_title(wlab):
    mon, sun = week_bounds(wlab)
    return "%s（%s～%s）" % (wlab, mon.strftime("%m-%d"), sun.strftime("%m-%d"))


def node_url(nt):
    """个人飞书 wiki 节点可点链接（my.feishu.cn 是个人版固定域名）。"""
    return ("https://my.feishu.cn/wiki/" + nt) if nt else ""


def read_review(path, label):
    """读 reviews 文件：返回 (body, failed)。带 frontmatter 只取正文；
    读失败/损坏 frontmatter → body 给可见占位、failed=True——调用方跳过云端写入
    （占位 block_replace 上云会覆盖云端可能的最后副本），占位只落本地渲染稿。"""
    try:
        raw = lib.read_text(path)
        meta, body = lib.parse_frontmatter(raw)
        body = (body or "").strip()
        if meta is None and raw.lstrip("﻿").lstrip().startswith("---"):
            return "〔%s frontmatter 损坏：%s〕" % (label, os.path.basename(path)), True
        return body, False
    except (UnicodeDecodeError, OSError) as e:
        return ("〔%s读取失败（%s）：%s〕" % (label, type(e).__name__, os.path.basename(path)), True)


def render_month_doc(data_dir, ym, title):
    """月文档正文：`# <节点标题>` ＋ 月记正文小节（小节间分割线）。
    首行 H1 是文档标题块的替换体（block_replace 0..-1 含标题块，缺标题会被拒写/刷错标题）。
    返回 (md, revs, read_failed)。"""
    p = os.path.join(data_dir, "reviews", ym + ".md")
    body, failed = "", False
    if os.path.exists(p):
        body, failed = read_review(p, "月记")
        if failed:
            print("  ⚠️ %s：%s（云端将保持原状，不写占位）" % (ym, body))
    if not body:
        return "# %s\n" % title, [], failed
    parts = split_top_sections(demote_to_level(body, 2))
    md = "# %s\n\n" % title + "\n\n---\n\n".join(parts) + "\n"
    return md, ([] if failed else [ym]), failed


def render_week_doc(data_dir, wlab, today, title):
    """周文档正文：`# <节点标题>` ＋ `## 周记` ＋ 周记正文；分割线；每日 `## MM-DD 周X` ＋ 日记正文。
    首行 H1 同月文档（标题块替换体）。返回 (md, present, rev_ids, read_failed)。"""
    mon, sun = week_bounds(wlab)
    blocks, present = [], []
    p = os.path.join(data_dir, "reviews", wlab + ".md")
    has_review, failed = False, False
    if os.path.exists(p):
        rb, failed = read_review(p, "周记")
        if failed:
            print("  ⚠️ %s：%s（云端将保持原状，不写占位）" % (wlab, rb))
        if rb:
            # 读失败时占位也进渲染稿（main 会跳过云端写入，占位只落本地 _sync 供排查）
            has_review = not failed
            blocks.append("## 周记\n\n" + demote_to_level(rb, 3))
    d = mon
    while d <= min(sun, today):
        day, d = d, d + timedelta(days=1)
        entries, day_bad = load_entry(data_dir, day)
        if day_bad:
            failed = True  # 坏日条目：整个文档跳过云端写入，防占位覆盖（与 read_review 同策略）
        if not entries:
            continue
        present.append(day.isoformat())
        blk = ["## %s %s" % (day.strftime("%m-%d"), lib.weekday_zh(day))]
        for meta, body, _ in entries:
            if meta.get("source") and len(entries) > 1:
                blk.append("〔%s〕" % meta["source"])
            blk.append(demote_to_level((body or "").strip(), 3))
        blocks.append("\n\n".join(blk))
    if not blocks:
        return "", present, [], failed
    md = "# %s\n\n" % title + "\n\n---\n\n".join(blocks) + "\n"
    return md, present, ([wlab] if has_review else []), failed


def weeks_of_month(data_dir, ym, today):
    """该月要同步的周文档：返回 [(wlab, owner_ym)]。
    范围＝与本月有交集、且周四归属月 ∈ {本月, 上月} 的周——月初日落在上月周里时，
    光同步本月会永远补不上那几天（上月同步时它们还是未来日），所以要连带刷新；
    月末日所在的下周留待下月同步（避免提前建下月空节点）。
    owner_ym＝周四所在月（挂树位置）。有周记或有日条目才算。"""
    y, m = [int(x) for x in ym.split("-")]
    prev = "%04d-%02d" % ((y - 1, 12) if m == 1 else (y, m - 1))
    out, seen = [], set()
    for d in month_days(ym):
        wlab = week_label_of(d)
        if wlab in seen:
            continue
        seen.add(wlab)
        mon, sun = week_bounds(wlab)
        thu = mon + timedelta(days=3)
        owner = "%04d-%02d" % (thu.year, thu.month)
        if owner not in (ym, prev):
            continue  # 月末日所在的下周，归下月同步
        has = False
        rp = os.path.join(data_dir, "reviews", wlab + ".md")
        if os.path.exists(rp):
            try:
                # 与 render 同口径：剥 frontmatter 看正文（只有 frontmatter 的空周记不算内容）
                _, rb = lib.parse_frontmatter(lib.read_text(rp))
                has = bool((rb or "").strip())  # 空文件不算内容
            except (UnicodeDecodeError, OSError):
                has = True  # 读失败按有内容算，别静默漏周
        if not has:
            e = mon
            while e <= min(sun, today):
                if load_entry(data_dir, e)[0]:  # 坏日条目也算有内容（别静默漏周；写入由 render 侧 failed 拦）
                    has = True
                    break
                e += timedelta(days=1)
        if has:
            out.append((wlab, owner))
    return out


# ---------- lark 解析 ----------

def get_key(d, *names):
    for n in names:
        v = d.get(n) if isinstance(d, dict) else None
        if isinstance(v, (str, int)) and str(v):
            return str(v)
    return None


def deep_all(obj, pred, out=None):
    if out is None:
        out = []
    if isinstance(obj, dict):
        if pred(obj):
            out.append(obj)
        for v in obj.values():
            deep_all(v, pred, out)
    elif isinstance(obj, list):
        for v in obj:
            deep_all(v, pred, out)
    return out


def extract_node(obj, title=None):
    """从 node-create / node-list 条目取 (node_token, obj_token, title)。
    传 title 时优先选标题匹配的命中（防把 parent/关联对象的 token 记成新节点）。"""
    hits = deep_all(obj, lambda x: get_key(x, "node_token", "nodeToken")
                    and get_key(x, "obj_token", "objToken"))
    if not hits:
        return None, None, None
    d = hits[0]
    if title:
        for cand in hits:
            if get_key(cand, "title", "name") == title:
                d = cand
                break
    return (get_key(d, "node_token", "nodeToken"),
            get_key(d, "obj_token", "objToken"),
            get_key(d, "title", "name"))


def extract_space_id(obj):
    hits = deep_all(obj, lambda x: get_key(x, "space_id", "spaceId"))
    return get_key(hits[0], "space_id", "spaceId") if hits else None


# ---------- wiki 树：空间/分类/节点 ----------

def list_payload_ok(obj):
    """列表查询载荷凭据（与 put_doc 的写入校验刻意不同）：
    - 零键 {} 是输出退化（payload_empty_shell），不许当「0 条」——那是重复建节点/库的根源；
    - {"code":0,"data":{}} 是成功信封＋空 data（Go omitempty 的 0 条），列表侧放行当空——
      拦它会让首次建库/建节点永久卡死；写入侧（put_doc）仍拒这种空壳。
    - {"data":{"nodes":[]}} / {"data":{"items":[]}} 有列表键，合法空列表，放行。
    - 末尾补成功凭据（ok/code=0 或列表键）：裸 {"code":0} 纯信封、{"foo":1} 无凭据
      杂音一律拒，别让退化输出混过当「0 条」。"""
    if not isinstance(obj, dict) or not obj:
        return False
    if lib.payload_bad(obj) or lib.payload_empty_shell(obj):
        return False
    env_ok = obj.get("ok") is True or lib.code_zero(obj)
    data = obj.get("data")
    has_list_key = isinstance(data, list) or any(
        (isinstance(data, dict) and isinstance(data.get(k), list))
        or isinstance(obj.get(k), list)
        for k in ("nodes", "items", "list"))
    if not (env_ok or has_list_key):
        return False  # 没有任何成功凭据：不是可放行的空列表
    if lib.payload_success_shell(obj):
        raw_data = obj.get("data")
        return isinstance(raw_data, dict) and not raw_data and env_ok
    return True


def find_child(cfg, space_id, parent_token, title):
    """在 parent（None=空间根）下按标题找子节点，返回 (node_token, obj_token) 或 None。
    查询失败≠不存在：列表接口出错/退化空壳时直接退出——把查询失败当「没有」会重复建节点。
    同名多命中优先 obj_type=docx（防把同名多维表格/相册等误认领）。"""
    cmd = ["wiki", "+node-list", "--space-id", space_id, "--page-all", "--format", "json"]
    if parent_token:
        cmd += ["--parent-node-token", parent_token]
    rc, out, err = lib.run_lark(cfg, cmd, retries=2, timeout=120)
    obj = lib.parse_json_output(out) if rc == 0 else None
    if not list_payload_ok(obj):
        sys.exit("查询子节点失败（不能当「不存在」，否则会重复建节点）。重跑即可；"
                 "仍失败看 stderr。rc=%s stdout=%s stderr=%s" % (rc, (out or "")[-200:], (err or "")[-200:]))
    hits = []
    for d in deep_all(obj, lambda x: get_key(x, "node_token", "nodeToken")):
        if get_key(d, "title", "name") == title:
            nt = get_key(d, "node_token", "nodeToken")
            ot = get_key(d, "obj_token", "objToken")
            if nt and ot:
                hits.append((nt, ot, (get_key(d, "obj_type", "objType") or "").lower()))
    if not hits:
        return None
    for nt, ot, t in hits:
        if t == "docx":
            return nt, ot
    return hits[0][0], hits[0][1]


def ensure_wiki_root(cfg, st, dry_run):
    """确保知识库＋分类节点；返回 (space_id, category_node_token)（dry-run 未建时返回 None）。"""
    w = dict(st.get("_wiki") or {})
    space_name = cfg.get("wiki_space_name") or "日记"
    cat_title = cfg.get("doc_title_prefix") or "工作日记"
    space_id = w.get("space_id")

    if not space_id and not dry_run:
        rc, out, err = lib.run_lark(cfg, ["wiki", "+space-list", "--page-all", "--format", "json"])
        obj = lib.parse_json_output(out) if rc == 0 else None
        if not list_payload_ok(obj):
            sys.exit("查询知识库列表失败（不能当「不存在」，否则会重复建库）。重跑即可。rc=%s" % rc)
        for d in deep_all(obj, lambda x: get_key(x, "space_id", "spaceId")
                          and (get_key(x, "name") or get_key(x, "title"))):
            if (get_key(d, "name") or get_key(d, "title")) == space_name:
                space_id = get_key(d, "space_id", "spaceId")
                print("复用知识库「%s」：%s" % (space_name, space_id))
                break
        if not space_id:
            rc, out, err = lib.run_lark(cfg, ["wiki", "+space-create", "--name", space_name,
                                              "--description", "个人日记知识库（本地生成）",
                                              "--format", "json"], retries=1, timeout=120)
            obj = lib.parse_json_output(out) if rc == 0 else None
            if rc != 0 or not isinstance(obj, dict) or lib.payload_bad(obj):
                sys.exit("创建知识库「%s」失败。stderr: %s\nstdout: %s"
                         % (space_name, (err or "")[-300:], (out or "")[-300:]))
            space_id = extract_space_id(obj)
            if not space_id:
                sys.exit("知识库可能已建成但 space_id 解析失败：直接重跑即可"
                         "（下次会通过 space-list 按名认领）。仍失败再跑 `lark-cli wiki +space-list` "
                         "找「%s」手写进 sync_state.json 的 _wiki.space_id。stdout: %s"
                         % (space_name, (out or "")[-300:]))
            print("已创建知识库「%s」：%s" % (space_name, space_id))
        w["space_id"] = space_id
        w["space_name"] = space_name
        st["_wiki"] = w
        save_sync_state(cfg, st)

    cat = dict(w.get("category") or {})
    if not (cat.get("obj_token") and cat.get("node_token")) and not dry_run:
        found = find_child(cfg, space_id, None, cat_title)
        if found:
            cat = {"node_token": found[0], "obj_token": found[1]}
            print("认领分类节点「%s」：%s" % (cat_title, cat["node_token"]))
        else:
            rc, out, err = lib.run_lark(cfg, ["wiki", "+node-create", "--space-id", space_id,
                                              "--title", cat_title, "--obj-type", "docx",
                                              "--format", "json"], retries=1, timeout=120)
            obj = lib.parse_json_output(out) if rc == 0 else None
            nt, ot, _ = (extract_node(obj, cat_title)
                         if isinstance(obj, dict) and not lib.payload_bad(obj)
                         else (None, None, None))
            if not (nt and ot):
                sync_dir = os.path.join(cfg["data_dir"], "reviews", "_sync")
                os.makedirs(sync_dir, exist_ok=True)
                log = os.path.join(sync_dir, "category.create.log")
                with open(log, "w", encoding="utf-8") as f:
                    f.write("rc=%s title=%s\n\n[stdout]\n%s\n\n[stderr]\n%s\n" % (rc, cat_title, out, err))
                sys.exit("创建分类节点「%s」失败或 token 解析失败（节点可能已建成，重跑会按标题认领）。"
                         "日志：%s\nstderr: %s\nstdout: %s"
                         % (cat_title, log, (err or "")[-300:], (out or "")[-300:]))
            cat = {"node_token": nt, "obj_token": ot}
            print("已创建分类节点「%s」：%s" % (cat_title, nt))
        w["category"] = cat
        st["_wiki"] = w
        save_sync_state(cfg, st)

    return space_id, (cat.get("node_token") if cat else None)


def ensure_node(cfg, st, key, space_id, parent_token, title, dry_run):
    """确保 <title> 节点存在（state 优先，缺了先按标题认领，再新建）。
    返回 (node_token, obj_token, is_new)；dry-run 未建时 token 为 None。"""
    rec = st.get(key) or {}
    if rec.get("node_token") and rec.get("obj_token"):
        return rec["node_token"], rec["obj_token"], False
    if dry_run:
        return None, None, True
    found = find_child(cfg, space_id, parent_token, title)
    if found:
        nt, ot = found
        print("  认领同名节点「%s」：%s" % (title, nt))
    else:
        rc, out, err = lib.run_lark(cfg, ["wiki", "+node-create", "--space-id", space_id,
                                          "--parent-node-token", parent_token,
                                          "--title", title, "--obj-type", "docx",
                                          "--format", "json"], retries=1, timeout=120)
        obj = lib.parse_json_output(out) if rc == 0 else None
        nt, ot, _ = (extract_node(obj, title)
                     if isinstance(obj, dict) and not lib.payload_bad(obj)
                     else (None, None, None))
        if not (nt and ot):
            sync_dir = os.path.join(cfg["data_dir"], "reviews", "_sync")
            os.makedirs(sync_dir, exist_ok=True)
            log = os.path.join(sync_dir, key + ".create.log")
            with open(log, "w", encoding="utf-8") as f:
                f.write("rc=%s title=%s\n\n[stdout]\n%s\n\n[stderr]\n%s\n" % (rc, title, out, err))
            sys.exit("创建节点「%s」失败或 token 解析失败（可能已建成：重跑会按标题认领同名节点）。日志：%s"
                     % (title, log))
        print("  已创建节点「%s」：%s %s" % (title, nt, node_url(nt)))
    # 认领/新建：body_hash 必须清空——旧 hash 对应的可能是别的节点/别的内容，继承会让
    # put_doc 误命中「已是最新」把空壳永久跳过。防删基线 days/reviews 只在旧记录是树结构
    # （有 node_token，清单本就是这个节点的）时继承；旧版 doc_id 记录的整月清单套到月节点
    # 会误触发删防呆，新建节点云端为空、基线也应为空。
    if found and rec.get("node_token"):
        base_days, base_revs = rec.get("days") or [], rec.get("reviews") or []
    else:
        base_days, base_revs = [], []
    st[key] = {"node_token": nt, "obj_token": ot,
               "body_hash": "",
               "days": base_days, "reviews": base_revs,
               "synced_at": datetime.now().isoformat(timespec="seconds"),
               "result": "created"}
    save_sync_state(cfg, st)
    return nt, ot, True


# ---------- 写入正文 ----------

def normalized_result(obj):
    """归一化 docs +update 的 result 字段。返回 "success"/"failed"/"partial_success"/
    其他小写状态/""（键缺失）/"unknown"（键存在但值不可信）。
    键缺失才允许 ""——老版本成功响应可能没有该字段，靠 ok/code 判；键存在就只认
    True/"success"，""/None/0/{}/缺 status 的 dict 一律 "unknown"：这些折叠成 ""
    会混过 result in ("", "success")，把空壳/异常响应固化成 body_hash（空文档永久跳过）。"""
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    if not ("result" in data or "result" in obj):
        return ""
    raw = data.get("result") if ("result" in data) else obj.get("result")
    if raw is True:
        return "success"
    if raw is False:
        return "failed"
    if isinstance(raw, dict):
        return str(raw.get("status") or "").strip().lower() or "unknown"
    if isinstance(raw, str) and raw.strip():
        return raw.strip().lower()
    return "unknown"  # ""/None/0/[] 等不可信值


def degraded_payload(obj):
    """响应里有没有非零 degrade_code（降级/拒写痕迹）：warnings 文本与 JSON 字段形态都扫。
    warnings 字符串包装成单元素（别逐字符迭代漏检）；obj/data 两处 warnings 合并
    （别 or 短路丢后者）；正则同时认 degrade_code=1002 与 "degrade_code": 1001 两种写法。"""
    if not isinstance(obj, dict):
        return False
    data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    warns = []
    for src in (obj.get("warnings"), data.get("warnings")):
        if isinstance(src, str) and src.strip():
            warns.append(src)
        elif isinstance(src, (list, tuple)):
            warns.extend(str(x) for x in src)
        elif src:
            warns.append(str(src))
    for w in warns:
        # finditer 全匹配：单条文本里先 degrade_code=0 后非零别只看首个
        for m in re.finditer(r"degrade_code['\"]?\s*[:=]\s*[\"']?(-?\d+)", w):
            if m.group(1) not in ("0", ""):
                return True
    for d in deep_all(obj, lambda x: "degrade_code" in x):
        v = d.get("degrade_code")
        if v is None or v is False or v == 0 or v == 0.0:
            continue  # 数值零/False/None 归一为非降级
        try:
            if int(str(v).strip()) == 0:
                continue
        except (TypeError, ValueError):
            pass  # 非数字 degrade_code：解析不了按降级保守处理
        return True
    return False


def put_doc(cfg, st, key, obj_token, md, days, reviews, sync_dir, dry_run, force):
    """幂等写入一个文档正文；返回 0（成功/已是最新）或 sys.exit(1)。"""
    h = lib.body_hash(md)
    rec = st.get(key) or {}
    fname = key + ".md"
    fpath = os.path.join(sync_dir, fname)
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(md)
    chars = len(md)
    if rec.get("body_hash") == h and rec.get("obj_token") == obj_token:
        print("  %s：已是最新（%d 字符），跳过" % (key, chars))
        return

    # 删云端防呆：block_replace 是整镜像，本地已无内容而云端有的块会被整块删掉
    # （云端可能是最后一份可读副本）。只拦「上次同步过、现在没了」的块。
    gone = sorted(set(rec.get("days") or []) - set(days))
    gone_revs = sorted(set(rec.get("reviews") or []) - set(reviews))
    if gone or gone_revs:
        labels = gone + [g + "（周/月记）" for g in gone_revs]
        if dry_run:
            print("  ⚠️ %s：%s——上次同步过的 %s 现在本地已无内容"
                  % (key, "实跑加 --force 会把云端这些删掉" if force
                     else "实跑会拒绝（确要删云端加 --force）", ", ".join(labels)))
        elif not force:
            sys.exit("拒绝：%s 上次同步过的 %s 现在本地已无内容——block_replace 整镜像会把云端"
                     "这些删掉（云端可能是最后一份副本）。补齐本地内容再跑；确要删云端加 --force。"
                     % (key, ", ".join(labels)))
        else:
            print("  ⚠️ %s：--force 将把云端 %s 删掉" % (key, ", ".join(labels)))
    if dry_run:
        print("  %s：%s（%d 字符）" % (key, "将更新" if rec.get("obj_token") else "将写入新节点", chars))
        return

    cmd = ["docs", "+update", "--doc", obj_token, "--command", "block_replace",
           "--start-block-id", "0", "--end-block-id", "-1",
           "--doc-format", "markdown", "--content", "@./" + fname,
           "--format", "json"]
    rc, out, err = lib.run_lark(cfg, cmd, cwd=sync_dir, retries=2, timeout=300)
    obj = lib.parse_json_output(out) if rc == 0 else None
    result = normalized_result(obj) if isinstance(obj, dict) else ""
    degraded = degraded_payload(obj)
    # 成功要凭据：非空 dict 信封（{}/[]/垃圾 JSON 不算）且 ok:true / code:0 / result:"success"
    # 三者之一，result 缺失也认；partial_success/未知值/degrade/成功壳按失败——rc=0 的空壳
    # 不许骗过「已是最新」（壳记了 hash 会把没写成的内容固化成已同步）。
    env_ok = (isinstance(obj, dict) and obj and not lib.payload_bad(obj)
              and not lib.payload_success_shell(obj) and not degraded
              and (obj.get("ok") is True or lib.code_zero(obj) or result == "success"))
    now = datetime.now().isoformat(timespec="seconds")
    if rc == 0 and env_ok and result in ("", "success"):
        st[key] = {"node_token": rec.get("node_token"), "obj_token": obj_token,
                   "body_hash": h, "days": days, "reviews": reviews,
                   "synced_at": now, "result": result or "success"}
        save_sync_state(cfg, st)
        print("  %s：同步成功（%s，%d 字符） %s" % (key, result or "success", chars,
                                                node_url(rec.get("node_token"))))
        return
    if rc == 0 and result == "partial_success":
        st[key] = {"node_token": rec.get("node_token"), "obj_token": obj_token,
                   "body_hash": "", "days": days, "reviews": reviews,
                   "synced_at": now, "result": result}
        save_sync_state(cfg, st)
        log = os.path.join(sync_dir, key + ".update.log")
        with open(log, "w", encoding="utf-8") as f:
            f.write("rc=0 result=partial_success\n\n[stdout]\n%s\n\n[stderr]\n%s\n" % (out, err))
        print("  %s：部分成功（内容不完整，下次重写）。日志 %s" % (key, log))
        sys.exit(1)
    st[key] = {"node_token": rec.get("node_token"), "obj_token": obj_token,
               "body_hash": "", "days": rec.get("days") or days,  # 失败不缩清单：云端状态未知，保守防删
               "reviews": rec.get("reviews") or reviews,
               "synced_at": now, "result": "update_failed"}
    save_sync_state(cfg, st)
    log = os.path.join(sync_dir, key + ".update.log")
    with open(log, "w", encoding="utf-8") as f:
        f.write("rc=%s result=%s\n\n[stdout]\n%s\n\n[stderr]\n%s\n" % (rc, result or "?", out, err))
    print("  %s：写入失败（rc=%s result=%s）。日志：%s" % (key, rc, result or "?", log))
    print("  手动兜底：打开节点「%s」粘贴 %s" % (key, fpath))
    sys.exit(1)  # 写入失败必须非零：云上是旧内容，别静默当成功


# ---------- sync_state ----------

def state_path(cfg):
    return os.path.join(cfg["data_dir"], "sync_state.json")


def load_sync_state(cfg):
    import json
    p = state_path(cfg)
    if not os.path.exists(p):
        return {}
    try:
        st = json.loads(lib.read_text(p))
    except (ValueError, UnicodeDecodeError, OSError) as e:
        sys.exit("sync_state.json 损坏（%s）：%s——删掉该文件让脚本重建（节点会按标题认领）" % (p, e))
    if not isinstance(st, dict):
        sys.exit("sync_state.json 损坏（%s）：根对象不是 JSON 对象——删掉该文件让脚本重建" % p)
    if any(not isinstance(v, dict) for v in st.values()):
        sys.exit("sync_state.json 损坏（%s）：记录不是 JSON 对象——删掉该文件让脚本重建" % p)
    # 月节点（YYYY-MM 键）正文只放月记、无日块，days 恒空；早期版本可能把日清单
    # 记到月键上，加载时清掉防误触发删防呆（周键 YYYY-Www 的 days 是正常日清单，不动）
    for k, v in st.items():
        if re.match(r"^\d{4}-\d{2}$", k) and v.get("days"):
            v["days"] = []
    return st


def save_sync_state(cfg, st):
    import json
    p = state_path(cfg)
    tmp = "%s.tmp.%d" % (p, os.getpid())  # 带 pid：并发跑别互相覆盖 tmp
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


# ---------- 主流程 ----------

def parse_months(s):
    s = (s or "").strip()

    def one(x, what):
        m2 = re.match(r"^(\d{4})-(\d{1,2})$", x)
        if not m2 or not (1 <= int(m2.group(2)) <= 12):
            sys.exit("--month %s 应为 YYYY-MM（月 01–12），现 %r" % (what, x))
        return int(m2.group(1)), int(m2.group(2))

    out = []
    for part in s.split(","):
        part = part.strip()
        if not part:
            continue
        if ".." in part:
            a, b = [x.strip() for x in part.split("..", 1)]
            ya, ma = one(a, "区间起点")
            yb, mb = one(b, "区间终点")
            if (ya, ma) > (yb, mb):
                sys.exit("--month 区间起点晚于终点：%s > %s（写反了？）" % (a, b))
            y, m = ya, ma
            while (y, m) <= (yb, mb):
                out.append("%04d-%02d" % (y, m))
                m += 1
                if m == 13:
                    y, m = y + 1, 1
        else:
            y, m = one(part, "格式")
            out.append("%04d-%02d" % (y, m))
    if not out:
        sys.exit("--month 需要 YYYY-MM 或 YYYY-MM..YYYY-MM")
    return out


def main():
    lib.fix_stdio()
    ap = argparse.ArgumentParser()
    ap.add_argument("--month", default=datetime.now().strftime("%Y-%m"),
                    help="YYYY-MM，或 YYYY-MM..YYYY-MM 区间，或逗号分隔；缺省当月")
    ap.add_argument("--force", action="store_true",
                    help="role 不是 personal 也硬跑、缺日镜像会删云端也放行（确认后果）")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    months = parse_months(args.month)
    cfg = lib.load_config()
    if cfg.get("role") != "personal":
        # 安全红线：工作机误跑 sync 会把日记写向工作租户云端
        if args.force:
            print("警告：config.role 不是 personal（%s），仍继续（--force）" % cfg.get("role"))
        else:
            sys.exit("拒绝：config.role=%r 不是 personal——sync 只能在个人机跑"
                     "（防止把日记写进工作租户云端）；确要跑加 --force。" % cfg.get("role"))
    lib.ensure_data_dirs(cfg)

    today = date.today()
    st = load_sync_state(cfg)
    sync_dir = os.path.join(cfg["data_dir"], "reviews", "_sync")
    os.makedirs(sync_dir, exist_ok=True)
    data_dir = cfg["data_dir"]
    prefix = cfg.get("doc_title_prefix") or "工作日记"

    print("计划：%s" % "、".join(months))
    space_id, cat_nt = ensure_wiki_root(cfg, st, args.dry_run)

    for ym in months:
        m_title = "%s %s" % (prefix, ym)
        md_m, revs_m, fail_m = render_month_doc(data_dir, ym, m_title)
        weeks = weeks_of_month(data_dir, ym, today)
        own_weeks = [w for w in weeks if w[1] == ym]
        m_nt, m_ot = None, None
        # 月节点只为「有月记或有挂本月的周」建；月初跨月周归上月连带刷新时，
        # 别为毫无内容的本月多建空月节点（空节点还抢大纲层级）
        if not revs_m and not own_weeks:
            if weeks:
                print("月份 %s：无月记也无本月周（%d 个跨月周归邻月），不建月节点。" % (ym, len(weeks)))
            else:
                print("月份 %s：无月记也无周内容，跳过。" % ym)
            if fail_m:
                fp = os.path.join(sync_dir, ym + ".md")
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(md_m)
                print("  ⚠️ %s：月记读取失败/损坏，云端保持原状；渲染稿 %s，修好文件重跑即补" % (ym, fp))
            elif st.get(ym):
                print("  （%s：state 里有旧记录，云端旧镜像未动）" % ym)
        else:
            print("月份 %s：月记 %d 字符 / %d 个周文档" % (ym, len(md_m), len(weeks)))
            m_nt, m_ot, _ = ensure_node(cfg, st, ym, space_id, cat_nt, m_title, args.dry_run)
            if fail_m:
                # 读失败跳过云端写入：占位 block_replace 会覆盖云端可能的最后副本
                fp = os.path.join(sync_dir, ym + ".md")
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(md_m)
                print("  ⚠️ %s：月记读取失败/损坏，跳过云端写入（云端保持原状，防占位覆盖）；渲染稿 %s" % (ym, fp))
            elif m_ot:
                put_doc(cfg, st, ym, m_ot, md_m, [], revs_m, sync_dir, args.dry_run, args.force)
            else:
                fp = os.path.join(sync_dir, ym + ".md")
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(md_m)
                print("  %s：dry-run，将新建节点「%s」（渲染稿 %s）" % (ym, m_title, fp))
        for wlab, owner in weeks:
            w_title = week_title(wlab)
            md_w, present, revs_w, fail_w = render_week_doc(data_dir, wlab, today, w_title)
            if not md_w:
                continue
            if fail_w:
                fp = os.path.join(sync_dir, wlab + ".md")
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(md_w)
                print("  ⚠️ %s：周记读取失败/损坏，跳过云端写入（云端保持原状，防占位覆盖）；"
                      "渲染稿 %s，修好文件重跑即补" % (wlab, fp))
                continue
            # 周挂「周四所在月」的月节点；月初日所在的上月周要连带刷新（owner != ym）
            if owner == ym:
                o_nt, o_ot = m_nt, m_ot
            else:
                o_title = "%s %s" % (prefix, owner)
                o_nt, o_ot, _ = ensure_node(cfg, st, owner, space_id, cat_nt, o_title, args.dry_run)
                if o_ot:  # 邻月月记一并补齐（hash 短路，重复跑几乎零成本）
                    md_o, revs_o, fail_o = render_month_doc(data_dir, owner, o_title)
                    if fail_o:
                        fp = os.path.join(sync_dir, owner + ".md")
                        with open(fp, "w", encoding="utf-8") as f:
                            f.write(md_o)
                        print("  ⚠️ %s：月记读取失败/损坏，跳过云端写入（云端保持原状）；渲染稿 %s"
                              % (owner, fp))
                    else:
                        put_doc(cfg, st, owner, o_ot, md_o, [], revs_o, sync_dir, args.dry_run, args.force)
            w_nt, w_ot, _ = ensure_node(cfg, st, wlab, space_id, o_nt, w_title, args.dry_run)
            if w_ot:
                put_doc(cfg, st, wlab, w_ot, md_w, present, revs_w, sync_dir, args.dry_run, args.force)
            else:
                fp = os.path.join(sync_dir, wlab + ".md")
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(md_w)
                print("  %s：dry-run，将新建节点「%s」（%d 天，渲染稿 %s）" % (wlab, w_title, len(present), fp))


if __name__ == "__main__":
    main()
