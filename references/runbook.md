# agent-watch 配置与运维参考

## 文件位置

```
~/.codebuddy/agent-watch/<task_id>/
  config.json     用户级配置，跨工作区/对话可见
  probe.json      自动生成的探测规格（自然语言 → setup 的产物）
  state.json      运行状态（tick 计数、指标、冷却、回调失败数）；原子写
  events.jsonl    每次事件一行 JSON
  pending.md      回调失败时的完整提示词与错误详情（人工兜底）
```

脚本：`skill/scripts/watchctl.sh`（Python 启动器）与 `skill/scripts/watch.py`（引擎）。`watchctl.sh` 优先 `py -3`，再 `python3`/`python`；可用 `AGENT_WATCH_PYTHON` 覆盖。

## 自然语言规格 spec.json（`watchctl.sh setup` 的输入）

AI 从用户一句话中抽取，不需要用户手写。`setup` 会生成 `probe.json` + `config.json`，并把 automation 参数打印到 stdout。

```json
{
  "name": "构建日志巡检",
  "description": "用户原话",
  "goal": "盯住构建，失败就修，成功就汇总",
  "analysis": "ERROR 视为失败信号；mtime 连续 3 次不变且无活跃进程视为卡死；BUILD SUCCESS 视为完成。",
  "target": {"kind": "log", "paths": ["D:/proj/build.log"], "tail": 50},
  "signals": [
    {"id": "error", "kind": "contains", "pattern": "ERROR", "countermeasure": "定位失败用例并修复"},
    {"id": "fresh", "kind": "regex", "pattern": "fresh_min=([0-9]|1[0-9]|20)\\b", "action": "log"},
    {"id": "stall", "kind": "metric_stall", "metric": "mtime", "pattern": "mtime=(\\d+)",
     "checks": 3, "require_not": ["fresh"], "countermeasure": "检查进程是否卡死并重启"}
  ],
  "completion": {"pattern": "BUILD SUCCESS", "countermeasure": "汇总并停止 automation"},
  "callback": {"model": "hy4flash-free"}
}
```

`countermeasure` 会被写进对应规则的回调提示词，是「用户说怎么办」的落点；没写则用 `description` 级兜底。`completion` 自动生成 `action: complete` 规则。`goal` 与 `analysis` 由 AI 在分析目标时填写，会随每次回调带回原对话，让被唤醒的 AI 拿到完整的判定理由；缺省时 `goal` 回退到 `description`/`name`，`analysis` 显示「（未记录）」。

### target.kind 与 probe.json

| kind | 必填字段 | 快照中的关键行 |
| --- | --- | --- |
| `log` | `paths`（或 `path`）、`tail` | 文件尾部内容、`fresh_min=N`、`size`、`mtime` |
| `http` | `url` | `status=N`、`latency_ms=N`、`body=...`；非 2xx 退出码 1 |
| `process` | `pid` 或 `name` | `alive=0/1`；不存活退出码 1 |
| `file` / `directory` | `path` | `exists`、`size`、`fresh_min`、`sha256` / `files`、`newest_min` |
| `git` | `repo`、`subcommand` | `git status --porcelain` 等输出、`probe_rc` |
| `ssh` | `argv` | 远端 stdout/stderr、`probe_rc`；裸 `bash` 在 Windows 会命中 WSL，用绝对路径 |
| `command` | `command` 或 `argv`、`shell` | 命令输出、`probe_rc` |

生成的 `config.json` 中 `probe` 是 `[python, watch.py, "probe", "--home", ..., "--task", id]`，不依赖 shell，因此跨平台可靠。

## config.json 字段

| 字段 | 默认 | 含义 |
| --- | --- | --- |
| `task_id` | 目录名 | 任务标识，用于回调与日志 |
| `name` | `task_id` | 人类可读名称 |
| `goal` | `description` / `name` | 用户目标原话，回调提示词首行 |
| `analysis` | 空 | AI 对目标的分析结论，回调提示词中展示，保证上下文不丢 |
| `session_id` | `CODEBUDDY_SESSION_ID` | 回调目标会话；`setup` / `init` 自动写入 |
| `probe` | 必填 | 字符串走 shell，数组走 argv；输出即快照 |
| `probe_shell` | 系统默认 | 显式 shell 可执行文件（Windows 上要用 Git Bash 绝对路径处理 `<` 重定向） |
| `probe_timeout_s` | 120 | 单次探测超时 |
| `cwd` | 配置目录 | 探测与回调的工作目录 |
| `interval_s` | 3600 | 供 `run` 循环使用；automation 的 rrule 另行设置 |
| `max_checks` | 0（不限） | 达到后状态置 `stopped` |
| `until` | 无 | ISO 时间，到期后置 `stopped` |
| `cooldown_s` | 1800 | 同一规则两次回调的最小间隔 |
| `tick_timeout_s` | 300 | 防重入窗口；超时后允许新 tick |
| `rules` | `[]` | 见下表 |
| `callback` | 见下 | 回调命令与参数 |

配置中所有字符串会展开 `${VAR}` 环境变量（不存在的变量原样保留）。

## 规则 kind

| kind | 命中条件 | 常用字段 |
| --- | --- | --- |
| `always` | 每次 tick 都命中 | 常配 `action: log` 做心跳 |
| `exit_nonzero` | 探测退出码非 0 | `equals: [2,3]` 限定码 |
| `contains` | 快照含字面量 | `pattern` |
| `not_contains` | 快照不含字面量 | `pattern` |
| `regex` / `not_regex` | 正则匹配 / 不匹配 | `pattern` |
| `metric_stall` | 同一指标连续 N 次相同 | `pattern`（含捕获组或命名组 `value`）、`checks`、`metric` |
| `metric_change` | 指标发生变化 | 同上 |
| `deadline` | 到达指定时间 | `at`（ISO 时间） |
| `completion` | 快照含字面量（同时默认 `action: complete`） | `pattern` |

通用字段：`id`、`action`（`callback` / `complete` / `log`）、`prompt`、`once`、`require: [rule_id]`、`require_not: [rule_id]`。所有规则先统一求值，再按 `require*` 过滤，因此可引用列表中任意位置的规则。

## 回调

默认：`codebuddy -p --resume <session_id> -y --allowedTools "Bash,Read,Grep,Glob,Edit,Write" --model hy4flash-free <prompt>`。

- `callback.command` 默认是 `codebuddy`，也可由 `CODEBUDDY_CLI` 覆盖。
- `callback.args` 显式给定 argv 模板时完全取代默认参数；用占位符拼接。
- 其他字段：`allowed_tools`、`model`、`timeout_s`（默认 600）、`max_failures`（默认 3）。
- 占位符：`${task_id}`、`${goal}`、`${analysis}`、`${rule}`、`${snapshot}`（截断 8000 字）、`${config}`、`${state}`、`${session_id}`、`${prompt}`。规则自带 `prompt` 优先；其次 `callback.prompt_template`；再次内置模板。
- 回调提示词明确告知 AI：处理完成后无需重启监督，automation 会继续巡检；只有任务真正完成时才停止 automation。
- 没有 `session_id` 时不带 `--resume`，提示词追加独立会话说明。
- 回调失败：写 `pending.md`，`callback_failures++`；达到 `max_failures` 后 `callback_disabled=true`，后续只记事件不回调。401 需要用户在终端 `codebuddy` → `/login`。

## 生命周期与调度

- 首选：`watchctl.sh setup <id> --spec <spec.json>` 自动生成 → `watchctl.sh probe <id>` 看快照 → `automation_update` 用 setup 输出的 `automation` 字段建 recurring automation（`FREQ=HOURLY;INTERVAL=1`，IDE 不支持分钟级）。
- 手工：`watchctl.sh init <id> --probe ...` 建脚手架 → 编辑 `config.json` → `watchctl.sh tick <id>` 验证 → 同样建 automation。
- tick 流程：跳过去重/完成态 → 探测 → 规则求值 → 冷却/组合条件过滤 → 回调 → 原子写状态 → 输出一行摘要。
- `complete` 动作会把状态置 `completed`，之后 tick 直接跳过；AI 被回调后应负责暂停/删除 automation。
- `run <id>` 是本地循环模式，仅适用于子进程不会被回收的环境；本环境不要用。

### automation_update 不可用时的交接模板（实测）

`automation_update` 是 deferred tool：主会话一般能用 `ToolSearch` 加载，但某些子智能体/会话的工具集里没有它。遇到时**不要**尝试 `nohup`/`setsid`/`schtasks`/后台 CLI 等替代方案（本环境都不持久或被沙箱拦截），按下面方式收尾：

1. 仍完成 `setup` → `probe` → `tick` 验证，保证 `~/.codebuddy/agent-watch/<task_id>/` 下配置完整。
2. 在回复里原样给出 `setup` 输出的 `automation` 字段（name / rrule / skills / cwds / prompt），并明确写「automation 尚未创建，需要你在主会话用 `automation_update` 建立」，不要让用户误以为监督已经在跑。
3. 给出手动巡检命令：
   ```bash
   bash "C:/Users/Amber/.skills-manager/skills/agent-watch/scripts/watchctl.sh" tick <task_id>
   ```
4. 不要删除或改动已生成的任务配置；用户在主会话建好 automation 后它会被自动读取。

## 环境陷阱（实测）

- 从工具调用启动的子进程随调用结束被回收；`nohup &`、Python `DETACHED_PROCESS` 都不持久。`setsid`、`flock` 不存在，`schtasks.exe` 在沙箱黑名单。持久化只有 IDE automation。
- Windows 上 subprocess 里裸 `bash` 会解析到 `C:\Windows\System32\bash.exe`（WSL，黑名单）；用 Git Bash 绝对路径，如 `D:/01-App/01_Dev_Tools/Git/usr/bin/bash.exe`。
- WindowsApps 的 `python`/`python3` 是占位程序（退出码 49）；用 `py -3`。
- 探测必须只读幂等；修复动作放在回调后的 AI 侧，避免 tick 重入造成重复副作用。
- 不要把「计数上升」直接当异常： KGTest 的 `rc1` 含 pause→resume 环路；停滞判定要叠加日志新鲜度（`require_not` 一个 `fresh` 规则）。
- **CodeBuddy 的 skill 加载器在当前环境不跟随符号链接**：Skills Manager 把 skill 部署成 `~/.codebuddy/skills/<name> -> ~/.skills-manager/skills/<name>` 的链接后，`Skill` 工具会报 `Can not find skill`（`academic-paper` 等所有链接 skill 同样受影响）。修复方式：在 `~/.codebuddy/skills/<name>` 放**真实目录**（从中央库复制），保留中央库/公开仓库为真相源；不要只靠 `skills deploy` 的符号链接。当前会话的 skill 列表是启动时快照，改完需新开会话才能验证 `Skill` 工具加载。
- 不要删除 `.codebuddy/`。
