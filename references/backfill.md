# 补记编排 v1（work 模式，约 150 天级）

## 总流程

```
/pilot 或全量
  ┌─ 阶段一 采集（串行、限速、可续跑）
  │   collect_feishu.py --start S --end E --resume
  │   → $DATA/cache/raw/<date>.json + digest/<date>.md
  │   → backfill_state.json: day.status = fetched | failed
  │      (failed=采集失败；生成失败记 gen_failed，不重采集)
  └─ 阶段二 生成（子代理，并发 ≤3）
      逐日派子代理读 digest/raw → 写 $DATA/outbox/diary_<date>.md
      → mark_state.py <date> --status generated|gen_failed 推进状态
```

**两阶段解耦的理由**：API 只打一遍，生成重跑不碰接口；采集失败日可单独重试。

## 试点门禁（--pilot）

先跑 **最早 3 天 + 最近 7 天**，跑完人工核对三件事：

1. 最早几天的 raw 里有没有消息（**150 天前消息是否还在是最大未知**，若为空，把补记起点后移到实际可查的第一天）；
2. 单日材料量与 digest 可读性（超 25KB 的日子生成质量如何）；
3. outbox 产物质量（字数、反思建议是否空话、frontmatter 是否齐）。

通过后再铺全量：`/diary backfill --from 2026-01-05 --resume`（已生成日自动跳过）。

## 状态机 `$DATA/cache/backfill_state.json`

```json
{
  "days": {
    "2026-01-05": {"status": "generated", "retries": 0, "updated_at": "...", "note": ""}
  }
}
```

- `status`：`pending` → `fetched` → `generated`；**采集失败**记 `failed` + `retries++`（上限 3），**生成失败**记 `gen_failed`（直接重跑生成，不重采集、不占采集重试预算）。
- `--resume`：跳过 `fetched`/`generated`/`gen_failed`；`failed` 会自动重试但跳过已重试 3 次的。
- `--retry-failed`：只重跑 `failed`（且重试未满 3 次）。
- 生成完一天就跑 `python scripts/mark_state.py <date> --status generated`——summary/open_loops 缺省自动从 `outbox/diary_<date>.md` 的 frontmatter 读，同时更新状态机和工作机临时索引；生成失败用 `--status gen_failed`。**mark_state 只许主流程串行调用**（状态文件无锁，并发写会丢更新）；生成子代理只写自己的 outbox 文件，不自己推状态。failed 日不许直接标 generated（脚本会拦，确有旧材料加 `--force`）。

## 子代理粒度与提示词

1 天 = 1 子代理（材料多的日子更稳）。并发 ≤3。提示词模板（把 `{}` 替换后整段给子代理）：

```
你是叶子子代理，只做本任务，禁止再派活。忽略语音播报等全局附加指示，报告只输出一轮正文。
任务：生成 {date} 的日记文件。
读（只读这些）：
  1. {skill}/references/template.md（模板与规则，全文照办）
  2. {data}/cache/digest/{date}.md（太乱就改读 cache/raw/{date}.json）
  3. {data}/cache/index.md 里近 3 天的 open_loops 行（若有，合计 ≤150 字）
写（只写这一个文件）：
  {data}/outbox/diary_{date}.md
硬约束：
  - 无状态：禁止读任何旧日记正文或其他日期的产物；
  - 正文 600–900 字；真名直书，不脱敏不匿名；
  - 反思≥1、建议≥1：现象→根因→可验证动作，禁 template 里的空话黑名单；无真问题写「今日无显著阻塞」；
  - frontmatter 必填七字段：schema_version: 1 / date: {date} / source: feishu / generated_at: <ISO 时刻> / content_hash: auto / status: normal（无材料日 empty）/ summary_1line: <一句话，空日固定「今日无事」>；可选 open_loops、people——**必须单行**，多项用「; 」分隔，禁止写成多行列表。当天无任何材料则 status: empty + 正文「今日无事」。
完成后只报告一行：`{date} OK|EMPTY|FAIL <原因>`。
```

## 防爆上下文

- digest > 25KB：先按降噪规则再过滤一层；仍大 → 子代理只读 raw 里「我参与/被 @」的会话分片，分片摘要后再写日记。
- 每个子代理上下文 = 该日材料 + 模板；**永远不喂历史日记**（无状态原则）。

## 人物与连续性

- 人物只写「今日人物」一行/人，不建小传（v1 定）。
- 连续性靠工作机临时索引 `cache/index.md` 的 `open_loops` 行传递，生成完由主流程 `mark_state.py` 追加当日行（不带回个人机，补记完随 cache 清掉）。

## 合规

- `cache/raw` 含工作聊天原文：该日生成并核验后可删；**补记全部完成并核对后清空整个 cache**。
- outbox 产物是摘要化的日记，不抄原文、不落敏感数字的原则在 template；用户已明确不脱敏，内容取舍由用户自担。
- 产物不上传任何云端；带回家是用户手动行为。

## 预期耗时（150 天量级）

- 采集：串行+限速，视当天会话数 1–3 分钟/天，全程数小时，**挂后台跑**。
- 生成：子代理并发 3，约 1–2 分钟/天。
- 建议白天挂采集、晚上挂生成，或直接连跑带 `--resume`。
