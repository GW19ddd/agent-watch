---
name: agent-watch
description: 通用后台任务监督与 AI 回调闭环（Agent Watch）。任何对话中给定一个目标，即自动分析该目标、生成探测与判定规则、建立后台巡检；发现异常时把问题带回原对话让 AI 继续处理，处理完继续监督。Use when a user asks to watch/monitor/巡检 any log, service, process, file, directory, git repo, remote host or command, or says 出问题叫我 / 失败了自动修 / 后台盯着 / 继续监督. Triggers: "监控这个任务", "后台盯着", "任务失败叫我", "开始巡检", "自动修复", "盯着这个日志/服务/进程", "给定目标自动分析并监督", "background monitor", "watch this task", "alert me when".
---

# agent-watch — 目标驱动的通用后台监督

把任意对话中的一句目标，变成「探测 → 判定 → 回调原对话 → AI 处理 → 继续监督」的闭环。领域无关：日志、HTTP、进程、文件、目录、git、ssh、任意命令都可作为被监督对象。

## 何时使用

- 用户要求盯住/监控/巡检任何后台任务，并在异常时继续处理。
- 用户说「出问题叫我 / 失败了自动修 / 好了再告诉我 / 别停，继续盯着」。
- 需要查看、调整、停止已有监督任务。

## 核心机制（不要重新推导）

- **无守护进程**：工具调用启动的子进程随调用结束被回收，`setsid`/`flock` 不可用，Windows 计划任务被沙箱拦截。持久化只能靠 **IDE recurring automation** 周期调用 `watchctl.sh tick`，tick 短命且幂等。
- **状态真相源**：`~/.codebuddy/agent-watch/<task_id>/{config,probe,state}.json`、`events.jsonl`、`pending.md`（用户级，跨对话可见）。不要删 `.codebuddy/`。
- **回调**：`codebuddy -p --resume <session_id> -y --allowedTools ... --model ... <prompt>`，写回发起对话。`setup` 自动写入当前 `CODEBUDDY_SESSION_ID`；401 表示终端未登录，需用户执行 `codebuddy` → `/login`。
- **防骚扰**：同规则默认冷却 1800s；只有规则命中才回调，正常状态只记日志；回调失败写 `pending.md`，连续失败 3 次后停止回调但不丢事件。
- **闭环不中断**：回调只是把问题带回原对话；修复动作在 AI 侧执行，automation 下一 tick 自动继续监督。AI 不需要重启监控；只有任务完成时才用 `automation_update` 停止对应 automation。

## 工作流：给定目标 → 自动分析 → 后台监督

1. **分析目标（必须做，不要让用户填 JSON）**。从用户原话直接推导一份分析结论，至少覆盖四件事：
   - 被监督对象是什么、在哪 (`target.kind` 与路径/URL/进程/命令)；
   - 什么状态算正常、什么算异常，逐条写成 `signals[]`，每条都必须带 `countermeasure`（对策）；
   - 什么状态算完成 (`completion`)；
   - 检查频率、冷却、是否需要持续监督。
   把这份结论写进 `spec.analysis`（一句话到数段皆可），它会随每次回调带回原对话，让被回调的 AI 知道当初为什么这么判。只有关键信息确实缺失（例如没说盯哪个文件）才追问一句；其余用合理默认。
2. **生成配置**。写临时 `spec.json` 后执行：
   ```bash
   bash <skill>/scripts/watchctl.sh setup <task_id> --spec <spec.json>
   ```
   `setup` 自动生成 `probe.json`、带对策提示词的 `config.json`，并打印建议的 automation 参数。先跑 `watchctl.sh probe <task_id>` 确认快照可读、能区分正常与异常。
3. **建立后台监督**。用户说「开启后台/自动监控/继续监督」即明确授权，用 `automation_update` 的 `suggested create` 创建：
   - `name`: `watch:<task_id>`、`rrule`: `FREQ=HOURLY;INTERVAL=1`（IDE 不支持分钟级；用户要求更密时说明该限制）、`skills`: `["agent-watch"]`、`cwds` 用 `setup` 输出的值；
   - `prompt` 用 `setup` 输出的那段（含 `watchctl.sh tick <task_id>` 绝对路径）。
   - **工具不可用时的降级路径**：`automation_update` 是 deferred tool，必须先 `ToolSearch` 拿到 schema 再调用。若当前会话/子智能体的工具检索里确实没有它，不要用 `nohup`/`setsid`/`schtasks`/后台 CLI 等方式绕过（这些在本环境都不持久或被黑名单拦截）；把 `setup` 输出的 `automation` 字段原样交给用户，明确说明「配置与探测已就绪，但 automation 尚未创建」，请用户在主会话用 `automation_update` 创建。任务配置保留在 `~/.codebuddy/agent-watch/<task_id>/`，用户建好 automation 后自动接管。完整交接模板见 `references/runbook.md`。
4. **回报**：task_id、automation id（若未创建则明确标注「未创建，待用户在主会话建立」）、探测到什么、每条规则对应的对策、停止方式。
5. **被回调时**（监督发现问题，原对话被唤醒）：读取 prompt 里的目标/分析/快照/对策 → 诊断并执行对策 → `watchctl.sh status <task_id>` 确认 → 视情况更新规则；**不要停止 automation，除非任务已完成**。绝不重跑已成功完成的单元。
6. **完成**：`completion` 规则命中会把状态置 `completed`，AI 收到回调后汇总结果并用 `automation_update` 停止 automation。

## 常用命令

```bash
SK=<skill>/scripts/watchctl.sh
bash "$SK" setup <task_id> --spec <spec.json>   # 目标规格 → probe+config+automation 参数
bash "$SK" probe <task_id>                      # 只跑探测，看快照
bash "$SK" tick <task_id>                       # 探测+判定+回调（automation 调这个）
bash "$SK" status <task_id>
bash "$SK" list
bash "$SK" init <task_id> --name "名称" --probe "命令"   # 手工模式（少用）
```

## 规格要点（完整 schema 与探测类型见 `references/runbook.md`）

- 探测类型：`log`（文件尾部 + `fresh_min`）、`http`（状态码/延迟/正文）、`process`（存活）、`file`/`directory`（存在性/大小/新鲜度/hash）、`git`（status/log）、`ssh`（argv 远程命令）、`command`（argv 或 shell 命令）。
- 规则 `kind`：`always`、`exit_nonzero`、`contains`、`not_contains`、`regex`、`not_regex`、`metric_stall`、`metric_change`、`deadline`、`completion`。
- 动作 `action`：`callback`（默认）、`complete`（回调并停止）、`log`。支持 `require` / `require_not`、`once`。停滞判定常用 `require_not` 排除「日志仍新鲜 / 仍有活跃进程」这类假阳性。
- 占位符 `${task_id}`、`${goal}`、`${analysis}`、`${rule}`、`${snapshot}`、`${config}`、`${state}`、`${session_id}`；配置字符串还会展开环境变量 `${VAR}`。
- 回调默认 `codebuddy`；`callback.args` 可完全自定义 argv。`spec.analysis` 会进入回调提示词，保证被唤醒的 AI 拿到完整分析上下文。
- 所有 `spec` / `config` 字符串中的 `$` 在写入提示词时会转义，避免被模板引擎当成占位符。

## 误报防线（实测教训）

- 不要把「计数上升」直接当异常：KGTest 的 `rc1` 含 pause→resume 环路。
- 不要用日志新鲜度单判停滞：一次 LLM 调用可能 400s 不写日志但进程仍活着。停滞应叠加「无活跃进程」的 `require_not` 条件。
- 规则首次命中先 `probe` 看真实快照，再决定是否建 automation；宁可漏报一次，不要每次 tick 都把 AI 叫醒。

## 领域预设

- KGTest 远端实验（ssh + 双网关 + paused cell 恢复）：`references/kgtest.md` 与 `presets/kgtest.json`，自带只读探针 `scripts/kgtest_remote_progress.sh`。
- 其他领域按第 1 步分析后直接写 `spec.json`，无需新增文件。

## 约束

- 探测只读幂等；修复只在回调后的 AI 侧执行。
- 任务完成后暂停 automation，不要让 tick 空转。
- KGTest 领域仍遵守：单 seed=0、每个 cell 经 `exp_archive.wrap`、配对统计前不宣称结论、绝不重跑已有 `report.json` 的 cell。
- 旧名 `task-watch` 与 `kgtest-experiment-watch` 仅作兼容别名，新任务一律用 `agent-watch`。
