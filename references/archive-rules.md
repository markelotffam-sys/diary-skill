# 归档规则 v1（个人机，`scripts/archive_ingest.py` 实现）

## frontmatter 字段表

| 字段 | 必填 | 说明 |
|---|---|---|
| schema_version | 是 | 固定 `1` |
| date | 是 | `YYYY-MM-DD` |
| source | 是 | `feishu` / `wechat` / `mail` …（决定 `entries/<source>/`） |
| generated_at | 是 | ISO 8601 |
| content_hash | 是 | 生成时写 `auto`，ingest 计算并回填 |
| status | 是 | `normal` / `empty` |
| summary_1line | 是 | 一行摘要（index 用） |
| open_loops | 否 | 未收尾事项，`;` 分隔 |
| people | 否 | 今日人物，`;` 分隔 |

## 幂等与覆盖

- 幂等键 = `(source, date)` → `entries/<source>/<date>.md`
- body 哈希 = sha256(统一 `\n`、去首尾空白后的正文)
- 目标已存在：同哈希 → 跳过（提示已录入）；不同哈希 → 旧文件移入 `entries/.bak/<date>.<source>.<ts>.md` 再写新文件，**严禁静默覆盖人工修订**（`.bak` 可回滚）
- 缺必填字段 → 拒入库，报错并列出缺什么
- `index.md` 日期行格式：`- <date> [<source>] <summary_1line> | loops: <open_loops>`，全表按日期排序，同 `(source, date)` 行替换

## 目录布局（个人机主库 = 唯一事实源）

```
$DATA/
  config.json           # 在 skill 目录下（DIARY_CONFIG 环境变量可覆盖）
  entries/feishu/2026-01-05.md
  entries/.bak/
  reviews/2026-W28.md
  reviews/2026-01.md
  reviews/_drafts/
  reviews/_sync/        # sync 手动兜底渲染稿
  index.md
  inbox/                # 手动带回的原件冷备，勿删
  sync_state.json
```

## 排错

- 「缺必填字段」：补 frontmatter 后重跑。
- 「无法解析 frontmatter」：检查文首 `---` 是否成对、键名拼写。
- 想强制重录：`archive_ingest.py <file> --force`（仍会留 `.bak`）。
- 工作机 outbox 文件与主库不一致时：**以主库为准**，outbox 只是暂存副本。
