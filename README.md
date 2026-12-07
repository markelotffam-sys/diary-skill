# diary-skill — 双机日记

从飞书聊天/日程/会议/纪要/邮件生成每日日记（600–900 字 + 反思 + 建议），支持从入职日起全量补记；换公司换采集适配器即可继续用。

**双机模式**：工作机（公司租户）只读采集 + 无状态生成日记 md；文件手动带到个人机；个人机归档（本地主库 = 唯一事实源）并脚本同步到个人飞书在线版（按月一篇文档，周分节、日条目）。全程不脱敏、不匿名、真名直书。

## 快速上手

1. 本仓库放到 `~/.claude/skills/diary/`（clone 或下载解压）。
2. 按 [`references/setup.md`](references/setup.md) 配 `config.json`（含个人信息，**不进 git**）。
3. 对 Claude Code 说：`/diary today` 或 `/diary backfill --from 2026-07-08`。

| 机器 | 命令 |
|---|---|
| 工作机 | `/diary today`、`/diary backfill --from … [--pilot]` |
| 个人机 | `/diary ingest <文件>`、`/diary rollup …`、`/diary sync --month …` |

补记前**强烈建议**先 `--pilot`（最早 3 天 + 最近 7 天）验证消息留存与质量，再全量。

## 目录

- `SKILL.md` — 入口与命令
- `references/` — 模板、归档规则、采集命令地图、补记编排、配置流程
- `scripts/` — 采集 / 归档 / 聚合 / 同步（Python 标准库，无第三方依赖）
- `config.example.json` — 配置样例

## 隐私

本仓库零个人信息：账号、租户、群名、日记内容一律不入库。日记正文只存本机 `data_dir` 与你的个人飞书。
