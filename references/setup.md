# 配置流程 v1

## 前置（两台机器共同）

1. **Claude Code** 已装，本 skill 放在 `~/.claude/skills/diary/`（从 GitHub clone/下载即为该目录）。
2. **lark-cli** 已装并登录目标账号：
   - work 机：工作租户账号（公司办公电脑上通常已就绪）；
   - personal 机：**个人**飞书账号（`lark-cli auth login`）。
   - 自检：`lark-cli auth status`（或 `whoami`）确认身份正确。
3. **Python 3.8+**（脚本零第三方依赖，只用标准库）。
4. 配置文件：复制 skill 目录下 `config.example.json` 为 `config.json`，按下表填写。**config.json 含个人信息，已在 .gitignore，禁止提交。**

## config.json 字段

| 字段 | 说明 | 示例 |
|---|---|---|
| role | `work` / `personal` | `"work"` |
| data_dir | 数据根目录（下节布局） | `"C:/Users/you/.diary"` |
| my_id | 自己的 open_id，降噪用（`lark-cli auth status` 可查） | `"ou_xxx"` |
| lark_bin | lark-cli 可执行名/路径 | `"lark-cli"` |
| lark_as_user | 调用是否加 `--as user` | `true` |
| timezone_offset | 采集时间窗偏移 | `"+08:00"` |
| api_delay_sec | 采集串行间隔 | `0.6` |
| ignored_chats | 降噪：群名/会话 id 关键字 | `["全员群","bot通知"]` |
| max_chats_scan | 兜底扫描会话数上限 | `60` |
| min/max_body_chars | 正文字数上下限 | `600` / `900` |
| wiki_space_name | sync 知识库名（不存在则创建） | `"日记"` |
| doc_title_prefix | sync 分类/月节点标题前缀（如「XX 工作日记 2026-07」） | `"工作日记"` |

`data_dir` 建好后：
- work 机会自动建 `cache/ outbox/`；
- personal 机会自动建 `entries/ reviews/ index.md inbox/`。

## work 机配置清单（明天到办公电脑照这个跑）

1. `git clone <repo> ~/.claude/skills/diary`（或下载 zip 解压到该目录）。
2. 复制 `config.example.json` → `config.json`：`role=work`、**`data_dir` 必须改成真实目录（示例里的 `C:/Users/YOU/.diary` 不能留）**、`my_id` 查好填入（留占位符则群聊降噪自动关闭）、`ignored_chats` 把不想进日记的群写上。
3. **跑通检查**：在 Claude Code 里 `/diary today`，看：
   - `cache/raw/<今天>.json` 是否有消息、日程、纪要；
   - raw 里的 `errors` 是否为空（`mail`/`minutes`/`vc` 若提示无权限/缺 scope，记下来，不影响 im 采集）；
   - `outbox/diary_<今天>.md` 字数与反思质量。
4. **试点补记**：`/diary backfill --from 2026-01-05 --pilot`，按 backfill.md 的门禁三条核对（尤其最早 3 天的消息留存！）。
5. **全量补记**：`/diary backfill --from 2026-01-05 --resume`，挂后台跑完；失败日用 `--retry-failed` 补。
6. 带走 `outbox/` 全部文件；`cache/` 不带（含工作机临时索引 `cache/index.md`，补记完随 cache 清掉）。

> 试点第 3 天消息若为空：说明历史消息有保留期/权限限制，把 `--from` 后移到实际可查的第一天，并如实告诉用户缺口。

## personal 机配置清单

1. skill 同样放 `~/.claude/skills/diary/`。
2. `config.json`：`role=personal`、`data_dir` 指到主库目录（如 `C:/Users/you/.diary`）。
3. 把 work 机带回的 md 放进 `$DATA/inbox/`，然后 `/diary ingest inbox/`。
4. **个人飞书链路首测**（wiki 树链路已实测通过，新装照跑一遍验证账号/权限）：
   ```
   /diary sync --month <带回文件里最早的一个月>
   ```
   先 `--dry-run` 看计划，再实跑。成功 = 个人飞书出现知识库 `<wiki_space_name>`，其下分类 `<doc_title_prefix>` 里有月节点与周节点（输出行尾带节点 URL，可点）。
5. 若建节点/写入失败：走脚本输出的手动兜底（渲染稿在 `$DATA/reviews/_sync/`，手动新建文档粘贴），并把报错发给 Claude 修 `sync_feishu.py`——**本地主库不受影响，日记不会丢**。节点建成但 token 解析失败时脚本留 `<key>.create.log`，直接重跑会按标题认领，不会重复建。

## 常见问题

- **lark-cli 报 99991400 / rate_limit**：等 hint 秒数重试；采集已串行，正常不会常态触发。
- **`python` 不是命令**：Windows 用 `py -3 scripts/xxx.py` 直接跑（config 里不需要配 python 路径）。
- **git clone 不了（网络/登录）**：下载 zip 照放目录也行，skill 不依赖 git 运行。
- **身份不对**：`lark-cli auth login` 重新登录对应账号；work/personal 两台机器各登各的，别混。
