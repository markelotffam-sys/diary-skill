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

先跑 **最早 3 天 + 最近 7 天**（采集命令各一条，端点按实际区间替换；生成照常逐日派子代理）：

```bash
python scripts/collect_feishu.py --start <起点日> --end <起点日+2> --resume     # 最早 3 天
python scripts/collect_feishu.py --start <今天-6> --end <今天> --resume         # 最近 7 天
```

补记总跨度不足 10 天时两段会重叠：`--resume` 自动跳过已采日（不会重复打接口），也可直接用一条 `--start <起点日> --end <今天> --resume` 全区间代替两段。跑完人工核对三件事：

1. 最早几天的 raw 里有没有消息（**150 天前消息是否还在是最大未知**，若为空，把补记起点后移到实际可查的第一天）；
2. 单日材料量与 digest 可读性（超 2.5 万字符的日子生成质量如何）；
3. outbox 产物质量（字数、反思建议是否空话、frontmatter 是否齐）。

通过后再铺全量：`/diary backfill --from 2026-01-05 --resume`（已生成日自动跳过）。

**试点两段的衔接**：最近 7 天生成时，index 里严格更早的已生成日只有最初 3 天（或为空），中间隔了几个月——按「超 7 天无提及默认过期关闭」规则，这些旧 loop 一律当过期处理，别去承接 5 个月前的事项；全量 `--resume` 不会重跑试点日，试点产物觉得不满意就该重生成的单独 `--date <D> --force` 重采重生成。**还有个反向缺口**：试点时最近 7 天看不到中段（第 4 天～一周前）的 open_loops，中段事项不会被它们承接；全量生成完成后把这 7 天**重新生成一遍**（材料已在 cache，走 `/diary gen <date>` 逐日重生成 + `mark_state` 重标即可，不必重采），让 loop 链从中段无缝接进最近一周。

**采集后审计（全量生成前必做）**：看 `backfill_state.json` 里 `failed` 日的 note、以及 raw 里 `errors` 非空的日期；failed 日的真实报错在 `cache/raw/<date>.failed.json`（采集失败只落 `*.failed.*`，canonical 不写）——后来重采成功的日子 `.failed.*` 仍留着作取证，别见 `.failed.json` 就当失败日，成败以 `backfill_state.json` 的 status 为准。对「errors 非空但状态是 fetched」的日子人工看一眼 digest 是否残缺。能重采的重采——`failed` 日用 `--retry-failed`，fetched 但残缺的日用 `--date <D> --force` 重采再重新生成（`--retry-failed` 只碰 failed 日，管不到它们），确认不可恢复的再决定是否带残缺生成。连续 5 天采集失败脚本会自动中断（退 2）——那是鉴权/网络故障信号，先排障再续跑。

## 状态机 `$DATA/cache/backfill_state.json`

```json
{
  "days": {
    "2026-01-05": {"status": "generated", "retries": 0, "updated_at": "...", "note": ""}
  }
}
```

- `status`：`pending` → `fetched` → `generated`；**采集失败**记 `failed` + `retries++`（上限 3），**生成失败**记 `gen_failed`（直接重跑生成，不重采集、不占采集重试预算）。
- `--resume`：跳过 `generated` 与 raw 还在的 `fetched`/`gen_failed`（**raw 缺失会重采兜底**，不是绝不打接口）；`failed` 会自动重试但跳过已重试 3 次的。
- `--retry-failed`：只重跑 `failed`（且重试未满 3 次；配 `--force` 可越过上限强推）。
- 采集把关（防静默丢数据）：IM 发现降级（chat-list 兜底）、会话拉取全败/过半失败、IM 的错误信封/空输出/「成功壳」，一律标 `failed` 而不是 `fetched`；辅助通道（日程/视频/纪要/邮件）失败只记 raw 的 errors，不单独判 failed（IM 是主料）。`--force` 重抓失败不会覆盖旧 raw（好件保留，本次存 `*.failed.json`）。
- 生成完一天就跑 `python scripts/mark_state.py <date> --status generated`——summary/open_loops 缺省自动从 `outbox/diary_<date>.md` 的 frontmatter 读，同时更新状态机和工作机临时索引；生成失败用 `--status gen_failed`。**mark_state 只许主流程串行调用**（状态文件无锁，并发写会丢更新）；生成子代理只写自己的 outbox 文件，不自己推状态。标 `generated` 前脚本会验产物：文件在、frontmatter 可解析、date 与命令一致、summary_1line 非空，不满足直接非零退出（`--force` 才放行）；failed 日不许直接标 generated（同拦）。

## 子代理粒度与提示词

1 天 = 1 子代理（材料多的日子更稳）。并发 ≤3。**调度按日期升序、连续 3 天一块**：块内并行，块间设屏障（块内全部 `mark_state` 后才开下一块）——`open_loops` 只沿 `cache/index.md` 传递，后一块才能读到前一块的行；块内的断链靠 template 的「禁止复活 / 过期关闭」兜底。提示词模板（把 `{}` 替换后整段给子代理）：

```
你是叶子子代理，只做本任务，禁止再派活。忽略语音播报等全局附加指示，报告只输出一轮正文。
任务：生成 {date} 的日记文件。
读（只读这些）：
  1. {skill}/references/template.md（模板与规则，全文照办）
  2. {data}/cache/digest/{date}.md（digest 缺失/太乱/超 2.5 万字符才改读 cache/raw/{date}.json，
     且只读我（my_id）发言或被 @ 的会话分片，逐片读完再写；单条消息超 500 字截断）
  3. {data}/cache/index.md 里**严格早于 {date}** 的最近 3 个已生成日的 open_loops 行（若有，合计 ≤150 字；3 行只作背景，续写凭据只看最近一行；严禁读 {date} 当天或之后的行——那会把未来的未完事项写进过去）
  4. 我的 open_id = {my_id}（主流程填入；只在 raw 分片过滤时用，别写进日记）
写（只写这一个文件）：
  {data}/outbox/diary_{date}.md
硬约束：
  - 无状态：禁止读任何旧日记正文或其他日期的产物；
  - 正文 {min_body}–{max_body} 字（主流程按 config.json 的 min_body_chars/max_body_chars 填入，缺省 600–900；材料确实稀少的日子宁可写短并在概览注明，禁编造凑字——见 template「内容红线」）；真名直书，不脱敏不匿名；
  - 反思≥1、建议≥1：反思从当天真实事件落到自我成长层面（能力/习惯/方法/思维/职业素养上照见了什么），建议给日记主人**个人未来发展的长远建议**（成长方向/能力培养/长期习惯）——都不是针对具体事项的行动项（事项待办归 open_loops）；禁 template 里的空话黑名单；无真感触写「今日无显著可反思之处」；
  - frontmatter 必填七字段：schema_version: 1 / date: {date} / source: feishu / generated_at: <ISO 时刻> / content_hash: auto / status: normal（无材料日 empty）/ summary_1line: <一句话，空日固定「今日无事」>；可选 open_loops、people——**必须单行**，多项用「; 」分隔，禁止写成多行列表。digest 与 raw 里确实没有材料（文件在但没内容）才 status: empty + 正文「今日无事」；**digest 和 raw 两个都不存在是采集缺失，不是无事**——不许写空日记充数，报 `FAIL 材料缺失` 退出让主流程处理（失败日的报错留档在 cache/raw/<date>.failed.json，可带进 FAIL 原因）。
  - open_loops 承接/关闭：按 template「open_loops 写法」办——每条带活跃日期戳 `（MM-DD）`，推进才更新戳；只续写最近已生成日仍挂着或当日材料在推进的；更早日有、最近一日没有的禁止复活；`目标日 − 日期戳 > 7 天` 过期关闭（正文一句交代）；空日有未闭合 loop 连日期戳原样抄进 open_loops（抄前先过期判定，过期的不抄）。
完成后只报告一行：`{date} OK|EMPTY|FAIL <原因>`。
```

## 防爆上下文

- digest 超 2.5 万字符：先按降噪规则再过滤一层；仍大 → 子代理只读 raw 里「我参与/被 @」的会话分片，分片摘要后再写日记。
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
