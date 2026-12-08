---
name: diary
version: 1.0.0
description: "双机日记：工作机从飞书采集当日/历史痕迹生成日记 md，个人机归档入库、生成周记/月记并同步个人飞书在线版。当用户要写日记、补日记、录入日记、同步日记、生成周记/月记时使用。"
metadata:
  requires:
    bins: ["python", "lark-cli"]
---

# diary — 双机日记 (v1)

一句话架构：**工作机**（公司租户）只读采集 + 无状态生成日记 md；文件由人手动带到**个人机**；个人机归档（本地主库 = 唯一事实源）+ 脚本写个人飞书在线版。生成不脱敏、不匿名、真名直书（用户定）。

## 0. 先识别模式

读本 skill 目录下 `config.json` 的 `role`：`work` | `personal`。没有 config → 按 [`references/setup.md`](references/setup.md) 引导配置后再干活。真实账号/租户/上限只放本机 `config.json`，**禁止写进本仓库任何文件**。

| 模式 | 机器 | 能做 |
|---|---|---|
| work | 公司办公电脑（工作租户 lark-cli） | today / backfill / collect / gen |
| personal | 自己电脑（个人租户 lark-cli） | ingest / rollup / sync |

路径约定（下文 `$DATA` = config 的 `data_dir`）：

- work：`$DATA/cache/raw|digest/`（材料）、`$DATA/cache/backfill_state.json`（补记状态）、`$DATA/outbox/`（产物）
- personal：`$DATA/entries/`（主库）、`$DATA/reviews/`、`$DATA/index.md`、`$DATA/inbox/`（原件冷备）、`$DATA/sync_state.json`

## 1. 生成规则（work 模式一切生成任务通用）——先读 [`references/template.md`](references/template.md)

1. **无状态**：只许依赖 ①当天材料（`cache/raw/<date>.json` 或 `cache/digest/<date>.md`）②template 与 config 上限 ③可选 `cache/index.md`（工作机临时索引，`mark_state.py --summary/--loops` 维护）里**严格早于目标日期**的最近 3 个已生成日的 `open_loops` 行（合计 ≤150 字；3 行只作背景，**续写凭据只看其中最近一日的那一行**，见 template「open_loops 写法」）。**禁止读旧日记正文，禁止读任何人物小传，禁止读目标日期当天或之后的 index 行**。
2. 正文 600–900 字（config `min/max_body_chars`）；真名直书；不脱敏、不匿名。
3. 反思 ≥1、建议 ≥1：反思从当天真实事件落到**自我成长**层面（能力/习惯/方法/思维/职业素养上照见了什么），建议是**个人未来发展的长远建议**（成长方向/能力培养/长期习惯）——都不是针对具体事项的行动项（事项待办归 open_loops）；空话黑名单见 template；无真感触写「今日无显著可反思之处」。
4. frontmatter 必填字段见 [`references/archive-rules.md`](references/archive-rules.md)；无痕迹日 `status: empty` + 正文「今日无事」。
5. 产物写 `$DATA/outbox/diary_<date>.md`，**只落本地，不上传任何云端**。把路径报给用户。

## 2. work 模式命令

### `/diary today`
```
python scripts/collect_feishu.py --date <今天> --force   # --force：当天可反复跑刷新最新材料，否则已 fetched 会跳过
```
然后按生成规则写 `$DATA/outbox/diary_<今天>.md`（材料读 digest，乱就读 raw），生成完跑 `python scripts/mark_state.py <今天> --status generated` 推进状态（当天 open_loops 才会进 index 供明天承接；生成失败用 `--status gen_failed`）。收尾提醒用户把 outbox 文件带回个人机录入。

### `/diary backfill --from 2026-01-05 [--to <今天>] [--pilot]`
**先完整读 [`references/backfill.md`](references/backfill.md)** 再动手。要点：
- 两阶段：先 `collect_feishu.py --start --end`（顺序、限速、续跑），再逐日派子代理生成（并发 ≤3）；每生成完一天跑 `python scripts/mark_state.py <date> --status generated` 推状态（summary/open_loops 自动从产物 frontmatter 读），生成失败用 `--status gen_failed`；
- `--pilot` = 只跑最早 3 天 + 最近 7 天，**全量前强烈建议先跑**（验证 150 天前消息是否还在、单日材料量、生成质量）；具体采集命令、两段重叠处理见 backfill.md「试点门禁」；
- 状态机 `$DATA/cache/backfill_state.json`，支持中断续跑；失败日 `--retry-failed` 重跑（上限 3 次，配 `--force` 可越过）；`failed` 的判定（IM 主料通道）包括发现降级、会话拉取全败/过半失败、错误信封/空输出/「成功壳」——残缺日不会被标成 `fetched` 混过去；辅助通道（日程/视频/纪要/邮件）失败只记 raw errors 不单独判 failed；标 `generated` 前 `mark_state.py` 会验产物存在且 frontmatter/date 对得上；
- 长任务用后台方式跑，定期报进度；完成后汇总成功/失败清单。

### `/diary collect <date>` / `/diary gen <date>`
细分入口：只采集 / 只生成（读已有 cache，不打 API）。

## 3. personal 模式命令

### `/diary ingest <文件或目录>`
```
python scripts/archive_ingest.py <path>
```
脚本按 [`references/archive-rules.md`](references/archive-rules.md) 幂等归档（同哈希跳过；不同哈希覆盖留 `.bak`）。看输出确认结果；报错按 archive-rules 排错。建议用户把带回的原件复制进 `$DATA/inbox/` 留冷备。

### `/diary rollup --week 2026-W02 | --month 2026-01`
```
python scripts/rollup.py --month 2026-01
```
脚本出草稿 `$DATA/reviews/_drafts/` → 你按 template 的周记/月记格式补写正文 → 存 `$DATA/reviews/`。空话黑名单同样适用。

### `/diary sync [--month 2026-01]`
```
python scripts/sync_feishu.py --month 2026-01 --dry-run        # 先看计划
python scripts/sync_feishu.py --month 2026-01                  # 实跑（--month 缺省当月）
python scripts/sync_feishu.py --month 2026-01..2026-06         # 区间逐月
```
在线版结构（知识库树）：知识库 `<wiki_space_name>` → 分类节点 `<doc_title_prefix>` → 月节点「<doc_title_prefix> YYYY-MM」（**只放月记**）→ 周节点「YYYY-Www（MM-DD～MM-DD）」（周记＋该周每日日记，块间 `---` 分割线）；跨月周按周四归属挂月。**每个文档正文首行必须是 `# <节点标题>`**（lark 整段替换含标题块，缺标题会被拒写或刷错节点标题）。**只在个人机写个人飞书**（`role` 不是 personal 时脚本直接拒绝，`--force` 才放行）。节点 token 记入 `sync_state.json`（`_wiki`＋月＋周三级）；幂等：正文 hash 相同跳过，状态丢失按标题认领既有节点（重跑不重复建）；上次同步过而现在本地没有的日/review 会拒覆盖（`--force` 才放行）。同步某月时连带刷新月初日所在的上月周。建节点失败 → 退 1 并留档 `reviews/_sync/<key>.create.log`，重跑按标题认领；渲染稿在 `$DATA/reviews/_sync/` 可手动导入兜底，本地主库不受影响。输出行尾带节点 URL。

## 4. 安全红线

- **work 机**：只读工作租户；不写任何云端、不配个人凭据；`cache/raw` 该日生成核验后可删，补记全部完成并核对后清空 cache（材料不外带、不长留）。
- **personal 机**：只写本地主库与个人飞书；覆盖必留 `.bak`。
- **角色互斥**：`sync_feishu.py` / `archive_ingest.py` 在 `role != personal` 时直接拒绝（防工作机误写云端/误落库）；`collect_feishu.py` 在 `role != work` 时告警。误配 config 时脚本先挡，不靠人记。
- **本仓库零个人信息**：账号、租户、my_id、ignored_chats 等只在本机 `config.json`（已被 .gitignore）。
- 生成的日记内容不在本仓库、不进 git。

## 5. 故障自愈

脚本报错：读 traceback → 查 [`references/collect-map.md`](references/collect-map.md)（lark 命令、限速、兜底）→ 小改脚本重试（脚本是普通 Python，直接修）→ 仍不行按 collect-map「手动兜底」直接调 lark-cli 把材料整理进 cache/digest。
