# KGTest 领域预设（源自 kgtest-experiment-watch）

这是原先 `kgtest-experiment-watch` skill 的 runbook，现在作为 agent-watch 的一个领域预设保留。通用机制见 `SKILL.md` 与 `references/runbook.md`；配置模板见 `presets/kgtest.json`。

## 核心事实

- 远端：`gw@gw-computer`；实验根 `/home/gw/bench/runs_rust_amd`
- 队列：`~/bench/data/rust_ablation/jobqueue_priority.tsv`（143 cells）、`jobqueue_amd_retry.tsv`、`jobqueue_resume5.tsv`
- cell 路径：`runs_rust_amd/<instance>/<arm>_s0/{report.json,status.json,run.log,kg.db}`
- **完成判据 = `report.json` 存在**，不是 `status.json`
- 网关：8630（amd，配置 `/home/gw/codebuddy_gateway/config.json`，**不是** `gw_hy4_config.json`，后者绑定 8631）；8632（amd-gxp，`gw_gxp_config.json` + `gw_gxp_endpoints.json`），均用 `/home/gw/codebuddy_gateway/.venv/bin/python app.py` 启动
- 已知反复 pause 根因：网关转发 `timeout=120s` 而客户端允许 300s → `httpx.ReadTimeout` → `exit=3 paused`。远端 `app.py:631` 已改为 `ep.get("timeout_s", None)`；若复发先查这里
- worker：`worker_amd.sh`(8630) / `worker_gxp_wait.sh`(8632)，靠 `locks/<instance>__<arm>.lock` 防重
- 恢复：paused run 的 `run_state.status='paused'`，`kg_cell.py` 见 `status.json.status == "paused"` 自动 `--resume`；**不要删 status.json**，那会全量重跑

## 网关重启（精确命令）

```bash
# 8630：必须用默认 config，不传 CBFWD_CONFIG=gw_hy4_config.json
ssh gw@gw-computer 'cd /home/gw/codebuddy_gateway && \
  setsid nohup env CBFWD_CONFIG=/home/gw/codebuddy_gateway/config.json \
  /home/gw/codebuddy_gateway/.venv/bin/python app.py \
  >> /home/gw/codebuddy_gateway/gateway.log 2>&1 < /dev/null &'
# 验证：curl -m 5 http://127.0.0.1:8630/v1/models → 200；chat smoke（model=Hy4-flash）

# 8632
ssh gw@gw-computer 'cd /home/gw/codebuddy_gateway && \
  setsid nohup env CBFWD_CONFIG=/home/gw/bench/gw_gxp_config.json \
  CBFWD_ENDPOINTS=/home/gw/bench/gw_gxp_endpoints.json \
  CBFWD_EXPERIMENTS_DB=/home/gw/bench/gw_gxp_experiments.db \
  /home/gw/codebuddy_gateway/.venv/bin/python app.py \
  >> /home/gw/bench/gw_gxp.log 2>&1 < /dev/null &'
```

补丁改完必须重启进程并核对进程启动时间晚于补丁时间。2026-12-03 的 8630 进程比补丁早 7 秒，继续产生 923 次 ReadTimeout；重启后归零。`app.py.bak_20261127` 是干净备份，`app.py.bak-restore-20261130` 已损坏（含 `/n` 字面量），不要用。

## 恢复 paused cell

```bash
# 1. 验证 kg.db 中 run_state=paused
python3 -c "import sqlite3;c=sqlite3.connect('$D/kg.db');print(c.execute('SELECT * FROM run_state LIMIT 1').fetchall())"
# 2. 确保 status.json 含 paused（不要删）
printf '{"run_id":"%s__%s__s0","status":"paused","exit":3}\n' "$I" "$A" > "$D/status.json"
# 3. 仅在没有 worker 运行时清陈旧锁
rm -f locks/${I}__${A}.lock
# 4. 重跑对应 worker（worker_amd.sh / worker_gxp_wait.sh）
```

`rc=1` 但无 pause 行：清陈旧 `status.json` 与锁后重跑一次。**绝不重跑已有 report.json 的 cell。**

## 检测口径（误报教训）

只在三类情况告警：网关非 200、ssh 失败、**done 连续 30 分钟无进展且 worker 日志也陈旧（fresh_min>20）**。`rc1` 上升包含 pause→resume 环路，不是失败数；22:33 曾因健康 resume 触发误报。只有既无 `report.json`、又无 `paused` 状态、且无 worker/容器在跑，才算真实失败。

## 其他坑

- `remote_progress.sh` 用 `bash -s < script` 调用时，同一 ssh 会话若已占用 stdin，第二次不会执行——每个脚本单独一次 ssh 调用。
- `pkill -f "auto_monitor.sh"` 可能杀掉自己的 ssh 会话；用 `ps` + 精确 PID。
- 不要 `bash -c "python3 -c '...'"` 嵌引号；写 `.py` 文件再 scp。scp 可能静默失败，传完双侧 `md5sum`。
- 两个网关共享 AMD 上游，3+3 并发提高 ReadTimeout 概率。
- `worker_amd.sh` 的 `$CTL` 曾未定义（展开成 `/run_cell_amd.sh`），已修为 `$B/data/rust_ablation/run_cell_amd.sh`。
- 单 seed=0；每个 cell 经 `exp_archive.wrap`；配对统计前不宣称结论，单实例 <±5pp 视作噪声。
