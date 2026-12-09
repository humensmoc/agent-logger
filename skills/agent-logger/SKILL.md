---
name: agent-logger
description: 为已启用的项目逐回合记录 AI 对话；用户要求安装对话日志时配置本机目录、记录字段与项目规则。
---

# 对话日志

此 Skill 记录 Agent 被触发后的用户回合。安装和启用是两回事：把 Skill 放入用户目录仅提供能力；项目中的 `AGENTS.override.md`、`CLAUDE.local.md` 或 Cursor 规则才要求每轮运行。无会话时不会自行生成日志。

采用**单日一文件 + 内部按 Session 分块原地插入 + 脚本零读取落盘**：
- **单日文件**：`<log_root>/YYYY/MM/YYYY-MM-DD.md`。顶部放 YAML frontmatter 与标题，下方按当日首次开始时间排列各个 `## <原生会话名>`，每个会话块内用 `### N | HH:mm | <摘要>` 记录各轮对话（`N` 为当日跨会话全局递增序号）。并行会话的新回合由脚本按 `<!-- session:id=... -->` 锚点自动插入到对应老会话末尾，不再交错打断。
- **跨天续聊**：按天切片 + 双向 Obsidian wikilink 续接（新一天建 `## <标题>（续 MM-DD）` 并附 `续接前文`，脚本自动在前一天对应会话末尾补 `后续续聊`）。
- **LLM 零读取写入**：普通每轮记录无需读日文件、无需单独跑 `resolve`、无需查模型/标题/引用原文、无需管文件锁——只需把结构化 JSON 交给 `scripts/log_turn.py`，其余由代码自动完成（含本机 `routes.json` 与 `excluded_fields` 读取、各客户端原生标题与模型识别、Antigravity `@[Quote]` 自动展开、本机 `~/.agent-logger/locks/` 加锁与回读校验）。

## 本机日志位置

日志写入 `<log_root>/YYYY/MM/YYYY-MM-DD.md`。`<log_root>` 是现有日志文件夹的绝对路径，不再自动拼接“对话日志”。`scripts/log_turn.py` 内部自动调用 `scripts/logger_setup.py resolve`，以输出的 `log_root` 和 `excluded_fields` 为准，不从仓库路径推测。

只读取**实际使用的 Skill 目录**中的 `routes.json`，按当前设备名读取日志路径和排除字段；结构见 `routes.example.json`。设备名由 `hostname()` 取得，转小写并去掉末尾 `.local`。本发布仓库忽略真实的 `routes.json`，不要把私人路径写入示例文件。安装脚本会把当前设备的路由写入目标 Skill 副本，并在目标仓库的本地 Git exclude 中忽略该文件。

当前设备在 `routes.json` 中没有路径时，询问用户这台设备的日志根目录；用户提供或确认后再运行 `configure` 写入该文件。路径不存在或不可写时报告具体错误并询问用户，不自行选用其他设备的路径。

## 首次启用或换设备

给用户说明默认记录内容，并逐项询问是否排除。默认保留用户消息原文，包括粘贴的代码、链接和文本；附件用占位符，图片可附简短客观说明。其他默认字段为回复摘要、设备、项目、来源绝对路径、时区、文件改动、所用 Skill、AI 名称及模型。日期、时间和日内回合号是日志结构，无法关闭。可排除字段名见下表。

| 字段 | 含义 |
|---|---|
| `user` | 用户输入原文 |
| `image_description` | 图片说明 |
| `reply` | AI 回复摘要 |
| `device` | 设备名 |
| `project` | 项目名 |
| `source` | 来源工作区或仓库绝对路径 |
| `timezone` | 时区（兼容保留字段） |
| `files` | 本轮文件改动 |
| `skills` | 本轮使用的 Skill |
| `ai` | Agent 产品名称 |
| `model` | 模型 ID |

1. 当前设备在 `routes.json` 中没有路径时，问用户日志根目录的绝对路径。建议放在公开仓库外；若放在仓库内，单独询问是否要在本地 Git exclude 中忽略。不得自行改用别的目录。
2. 向用户展示上表，问有没有不想记录的字段。不要只根据个人判断关闭原文；按用户回答传给 `--exclude-fields`。
3. 单独询问用户是否要把 Skill 文件、`AGENTS.override.md`、`CLAUDE.local.md` 和 Cursor 规则留在本地。规则的 `local` 模式将这些路径写入该仓库的 `.git/info/exclude`；`shared` 模式允许主动提交和团队共享。日志目录在目标仓库内时，另用日志的 `local` 或 `shared` 选择控制是否忽略。说明 `.git/info/exclude` 不影响已跟踪文件或其他克隆。不要替用户默认选择。
4. 用户提供或确认现有目录后，从实际 Skill 目录运行 `python scripts/logger_setup.py configure --path <绝对路径> --exclude-fields <字段列表>`。Mac 可用 `python3`（若系统自带 Python < 3.10，使用 Homebrew 的 `/opt/homebrew/bin/python3`）。只有用户明确要求创建目录时才加 `--create`。然后运行 `install --repo <目标仓库路径> --visibility local|shared --log-visibility local|shared`，最后运行目标副本的 `resolve` 并检查输出。

安装脚本仅保存当前设备的路由，不会移动旧日志。当前仓库已跟踪日志、生成的规则，或受 Git 跟踪的 `AGENTS.md` 已含日志约束，而用户选择 `local` 时，脚本拒绝宣称它们已被隐藏；需由用户决定如何处理 Git 索引和公开历史。Codex 在同目录优先读取 `AGENTS.override.md`，Cursor 使用本地规则。`.git/info/exclude` 只忽略未跟踪文件。

## 每轮执行（LLM 零读取模式）

普通回合记录**不需要**读取历史日文件、不需要单独跑 `resolve`、不需要手动查模型或展开 `@[Quote]`：

1. **组装极简 JSON 并调用 `scripts/log_turn.py`**（使用当前实际读取的 `SKILL.md` 所在目录下的 `scripts/log_turn.py`，从 stdin 读 JSON 或传 `--json-file`）：
   - 必填字段：`user`（按「用户原文规则」逐字照录；Antigravity 中的 `@[Quote]` 占位符可原样保留，脚本会自动从本会话 `transcript.jsonl` 展开原文，也可显式传 `"quotes": [...]`）、`reply`（1–2 句概括实际完成工作与结论）。若 `routes.json` 已排除对应字段，脚本会自动省略。
   - 可选字段：`image_notes`（有图片时补充）、`files`（本轮文件改动列表，不含日志自身）、`skills`（本轮实际使用的 Skill 列表）、`tool_calls`（本轮调用工具的大致次数，不含日志写入本身；省略时自动估算为 `~N`）、`llm_iters`（本轮 LLM 请求迭代次数；默认由脚本自动从各客户端原生 transcript / `state.db` 统计并在环境字段记为 `迭代=N`，无原生记录时再读取此字段或按 `tool_calls` 估算记为 `迭代=~N`）、`session_title`（若客户端无原生标题时可提供短标题）。
2. **确认返回 `"ok": true`** 后即可发送最终回复；若报错（如设备未配置 `routes.json`、目录无效或权限不足），在最终回复中明确说明原因，不无限重试，也不阻止原任务回复。

`log_turn.py` 输入 JSON 示例：

```json
{
  "user": "用户原文（保留换行，Antigravity 的 @[Quote] 由脚本自动展开）",
  "image_notes": "可选：图 1：...",
  "reply": "AI 实际输出与完成事项概括",
  "files": ["修改 path/to/a.md：说明"],
  "skills": ["agent-logger"],
  "tool_calls": 3
}
```

> 定时任务（scheduled task）启动的会话（首条消息以 `[定时任务` 开头或声明“本会话是定时任务运行”）不记录对话日志。

## 记录格式

未排除字段时，`log_turn.py` 生成的日文件格式如下；被排除的字段由脚本自动省略：

```markdown
---
date: 2026-01-02
sessions: 1
turns: 1
summary_done: false
projects:
  - example
ai_clients:
  - Codex
updated_at: 2026-01-02 09:30:00
---

# 2026-01-02 每日记录

---

<!-- session:id=fd273067-df19-49e8-82f7-7b7df44ab1ce | short=fd273067 | started=2026-01-02 09:30 -->
## README Review
> **项目**：`example` | **时间**：09:30–09:30（1 回合） | **环境**：Codex / gpt-5 | **ID**：`fd273067`
> **来源**：`/home/example/project`

### 1 | 09:30 | 请帮我检查 README
- **用户**：
  > 请帮我检查 README
- **回复**：检查了 README 并指出安装步骤中缺少目录配置。
- **Skill**：agent-logger
- **环境**：AI=Codex | 模型=gpt-5 | 设备=laptop | 项目=example | 工具=2 | 迭代=2
```

- 序号 `N` 为当日全天跨会话递增序号；文件路径相对来源项目，项目外路径写绝对路径；无文件改动时省略 `文件` 字段。

## 用户原文规则

启用 `user` 时，用户输入必须完整保留，不概括、不删减、不润色；错别字、口语、标点和中英混写都照原样写。只有 `reply` 字段做概括。

- 粘贴的长文本、代码、日志、链接同样全文照录；用户通过斜杠命令调用 Skill 时，记录实际输入的命令及参数原文。
- 图片、文件附件等无法以文本记录的内容，在对应位置写 `[图片]`、`[附件：文件名]`。不把客户端或 hook 自动注入的提醒、环境信息当成用户原文。
- 若启用 `image_description` 且本轮含图片，通过 `image_notes` 补充说明。按出现顺序标“图 1”“图 2”等，每张用 1 至 2 句客观描述可见内容，必要时摘录确实清晰可辨的关键文字或数值。只根据实际可见内容描述，不反推；无法辨认时写“图 N：图片内容无法辨认”。

## 环境字段

`log_turn.py` 自动识别实际运行客户端（`Hermes`、`Antigravity`、`DSH（DeepSeek Harness）`、`Codex`、`Claude Code`、`Pi`）与当前会话的原生模型 ID 和会话标题；无法可靠定位时分别写 `未知 AI`、`未知模型`，不拿默认配置或无关会话兜底。若用户排除了 `ai` 或 `model`，脚本不写入对应字段。

## 可选：每日与月度总结

默认情况下 `agent-logger` 只记录对话回合，不自动强制生成总结。若希望按日/按月沉淀摘要：

- 调用 `scripts/log_turn.py --check-summaries` 会顺带扫描近 14 天尚未完成总结的过去日文件及上月月度总结，并在返回 JSON 中附带 `pending_daily_summaries` / `pending_monthly_summaries`。
- **每日总结**（进入次日后补写）：将日文件 frontmatter 的 `summary_done` 改为 `true`，标题更新为 `# YYYY-MM-DD 每日总结（关键词1、关键词2）`，并在顶部补充 `## 当日总结`（按项目概括“做了什么 / 结论 / 产出 / 遗留”）。
- **月度总结**（进入次月后补写）：在同一月份目录生成 `_YYYY-MM 月度总结.md`，依据各日 `## 当日总结` 汇总「本月概览」「按项目」「每日要点」。

## 串行写入与边界

- 锁文件统一放在本机 `~/.agent-logger/locks/`，不写入日志目录，避免污染 Git 与云盘同步。写入采用临时文件原子替换并回读校验。云同步设备间仍不具备跨设备锁。
- 配置路径不会赋予文件系统权限；遇到权限或沙箱阻止时说明实际路径与错误，不擅自改目录或放宽权限。路径或权限问题只阻止日志步骤，不能无限重试或阻止原任务回复。
- 低价值对话仍按回合记录；对历史文件只追加或按同 `session_id` 原地插入新回合，不改写旧对话。
- 不创建没有 AI 会话的日期日志，也不运行 Git 活动统计。
