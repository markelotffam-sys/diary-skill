# 归档规则 v1（个人机，`scripts/archive_ingest.py` 实现）

## frontmatter 字段表

| 字段 | 必填 | 说明 |
|---|---|---|
| schema_version | 是 | 固定 `1` |
| date | 是 | `YYYY-MM-DD` |
| source | 是 | `feishu` / `wechat` / `mail` …（决定 `entries/<source>/`） |
| generated_at | 是 | ISO 8601 |
| content_hash | 可缺省 | 生成时写 `auto`，ingest 计算并回填；缺失不拒收 |
| status | 是 | `normal` / `empty` |
| summary_1line | 是 | 一行摘要（index 用） |
| open_loops | 否 | 未收尾事项，`;` 分隔 |
| people | 否 | 今日人物，`;` 分隔 |

## 幂等与覆盖

- 幂等键 = `(source, date)` → `entries/<source>/<date>.md`
- body 哈希 = sha256(统一 `\n`、去首尾空白后的正文)
- 目标已存在：同哈希且 frontmatter 相同 → 跳过（提示已录入，但**仍会刷新 index 行**，防索引缺失/被手改）；只改了 frontmatter（摘要/loop/人物/状态）→ 按覆盖处理（旧件进 `.bak` 再写新件，人工修订不丢）；不同哈希 → 旧文件移入 `entries/.bak/<date>.<source>.<ts>.md` 再写新文件，**严禁静默覆盖人工修订**（`.bak` 可回滚）
- 文件名带日期的（如 `diary_2026-01-15.md`）须与 frontmatter `date` 一致，不一致拒收（防子代理写错日期混日）
- 缺必填字段 → 拒入库，报错并列出缺什么；有任一 REJECT/ERROR 就非零退出（缺日要被人看见），单个坏文件不中断整批
- `config.role` 不是 `personal` 拒跑（防把工作租户数据落进个人库），确要跑加 `--force`
- `index.md` 日期行格式：`- <date> [<source>] <summary_1line> | loops: <open_loops>`，全表按日期排序，同 `(source, date)` 行替换

## 目录布局（个人机主库 = 唯一事实源）

```
$DATA/                  # config.json 不在这里，在 skill 目录（DIARY_CONFIG 环境变量可覆盖）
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
- 工作机 outbox 文件与主库不一致时：**主库是唯一事实源**；outbox 只是暂存副本，想更新主库就正常 ingest（旧主库件自动进 `.bak`），只想保主库就别 ingest 那份旧件。注意：重新 ingest 旧件会覆盖主库的新修订（旧修订在 `.bak` 可找回），拿不准先比哈希。
