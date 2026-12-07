# 飞书采集命令地图 v1（`scripts/collect_feishu.py` 依据；手动兜底也用这份）

> 依据本机 lark-* skill 文档实测整理（2026-12-08）。命令输出以 JSON 为准（`--format json`），脚本解析是宽容抽取，raw 始终是事实源。

## 单日采集五通道

| 通道 | 命令 | 时间语义 | 备注 |
|---|---|---|---|
| 活跃会话发现 | `lark-cli im +messages-search --query "" --exclude-sender-type bot --start "2026-01-05T00:00:00+08:00" --end "2026-01-05T23:59:59+08:00" --page-all --no-reactions --format json` | 含头含尾 | 空 query 靠时间过滤；结果里抽 `chat_id`/`chat_name`。自动翻页上限 40 页（约 2000 条），大群单日可能截断——脚本检测到截断迹象（`has_more`/`page_token`）会并入 chat-list 补漏并在 errors 里明示 |
| 会话全文 | `lark-cli im +chat-messages-list --chat-id oc_xxx --start "2026-01-05T00:00:00+08:00" --end "2026-01-06T00:00:00+08:00" --order asc --page-all --page-limit 40 --no-reactions --format json` | 半开区间 [start, end) | 单聊可用 `--user-id ou_xxx`（需 `--as user`）；单页约 50 条 × `--page-limit` 40 页 ≈ 2000 条上限。截断迹象会按时间对半分片重拉合并（深度 ≤3），仍截断在 errors 明示 |
| 日程 | `lark-cli calendar +agenda --start D --end D` | `--end` 含当天 | |
| 视频会议 | `lark-cli vc +search --start D --end D` | `--end` 含当天 23:59:59 | 跨度上限 1 个月，按天查无碍 |
| 纪要/妙记 | `lark-cli minutes +search --start D --end D` | 同上 | lark-minutes 是空壳，实挂 lark-meeting |
| 邮件 | `lark-cli mail +triage --filter '{"time_range":{"start_time":"2026-01-05T00:00:00+08:00","end_time":"2026-01-05T23:59:59+08:00"}}'` | 显式区间 | 摘要含 date/from/subject |

「当天相关文档」暂无按时间检索的实测命令，v1 不采；材料里出现的文档链接原样保留在消息文本中。

## 发现失败的兜底链

1. `messages-search` 空 query 不可用 → `lark-cli im +chat-list --sort active_time --types p2p,group --page-all --format json`（旧版 CLI 不认 `--page-all` 时自动去参重试），取前 `max_chats_scan` 个会话，逐个 `chat-messages-list` 打日期过滤，空结果跳过。
2. 单会话拉取失败 → 记入当日 raw 的 `errors[]`，继续下一个，不中断全天。
3. 全部失败 → 按「手动兜底」整理。

**兜底即降级**：`chat-list` 无日期过滤、只覆盖当前活跃会话，历史群可能漏——所以兜底日一律标 `failed`（等重采/人工处理），不许标 `fetched` 混进生成队列。messages-search 的 rc=0 错误信封/解析失败/「成功壳」（看似成功的退化输出，如 `{"ok":true}`）同样走这条兜底（别指望重试能救格式问题）。

## 降噪规则（进 digest 前过滤，raw 全量保留）

- `config.ignored_chats` 命中（chat_id 或群名子串）→ 不进 digest（API 拉取前就预跳过，不浪费请求）。
- 发送者是机器人（`--exclude-sender-type bot` 已挡一层；再按 sender 字段特征兜一层）→ 不进 digest。
- 群聊里：我（`my_id`）当天没发过言、也没被 @，**且**当天有 ≥3 名其他发送者、≥4 条消息 → 整群不进 digest（p2p 恒保留；3 人小群最多 2 名对方，恒不触发——项目小组的静默日也是材料，宁多勿漏）。
- 单条消息截 500 字；digest 超 2.5 万字符在文件头警告「先降噪再生成」（阈值按字符数算，中文一个字算 1）。

## 限速与重试

- 调用间隔 `api_delay_sec`（默认 0.6s）；`--page-delay` 默认 200ms 由 CLI 自管。
- `run_lark` 每次调用最多 **4 次尝试**，失败后退避 2s/4s/8s；仅瞬态错误才续试（`99991400` / `rate_limit` / timeout / connection），其余错误立停。
- 补记采集**串行**（并发 1），宁慢勿触发风控；生成阶段才并发 ≤3。

## 状态把关（防静默丢数据）

- `rc=0` 但输出空/解析不出 JSON/载荷是错误信封（`ok:false` 或非 0 `code`）、「成功壳」（信封键 `ok/code/msg…` 之外没有任何内容字段，或 `data` 为空 `null`/`""`/`{}`、嵌套纯信封，如 `{"ok":true}`、`{"code":0,"data":{}}`、`{"code":0,"data":{"ok":true}}`；`data` 里有非信封键——哪怕不是结果列表，如 `{"code":0,"data":{"err":"…"}}`——不算壳、按有内容处理，digest 会显形）或空壳 `{}` → 按失败计，不许当「0 条消息」（`[]` 与「结果列表键存在但为空」才是合法空结果）。
- 上条对 **IM 发现/会话拉取**判定当日成败；辅助通道（日程/视频/纪要/邮件）的失败/成功壳只记 raw 的 `errors[]`，不单独判当日 `failed`（IM 是主料；全部通道皆失才 `failed`）。
- 会话拉取**过半失败** → 当日 `failed`（digest 残缺不许生成）；全部失败同理。
- 连续 5 天失败 → 脚本中断退 2（大概率鉴权过期/断网，先排障）。
- `--force` 重抓失败不动旧 raw/digest，本次结果存 `*.failed.json` / `*.failed.md` 备查。

## 手动兜底（脚本彻底不可用时）

让 Claude 直接按上表逐条调 lark-cli，把结果整理成 `$DATA/cache/digest/<date>.md`（分通道小节），raw 可省；然后走正常生成流程。digest 头部注明「手动整理」。

## 已知坑

- `im +chat-list` **无日期过滤**，只能按活跃时间排序，别指望它精确回答「今天哪些会话」。
- `--order` 是唯一排序轴，没有按发送者排序。
- 时间语义各命令不一致（im 半开、vc/minutes 含当天、mail 显式）——上表已按各自语义写好参数，别自己统一。
- lark CLI 输出格式以实际为准；脚本解析失败时看 `cache/raw/*.json` 里保留的原始 stdout。
