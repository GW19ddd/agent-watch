#!/usr/bin/env python3
"""Generic background task watcher: probe -> rules -> AI callback.

One tick = one probe, one rule evaluation, zero or more callbacks. Ticks are
designed to be driven by an IDE recurring automation, so no daemon is needed.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from string import Template

DEFAULT_HOME = Path.home() / ".codebuddy" / "agent-watch"
EVENTS = "events.jsonl"
PENDING = "pending.md"


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default if default is not None else {}


def config_path(task_id):
    return DEFAULT_HOME / task_id / "config.json"


def state_path(cfg_dir):
    return cfg_dir / "state.json"


def render(template, ctx):
    return Template(str(template)).safe_substitute(ctx)


def expand(value):
    """Expand ${VAR} in strings (works on Windows and POSIX)."""
    if isinstance(value, str):
        return Template(value).safe_substitute(os.environ)
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    return value


def extract_metric(pattern, text):
    m = re.search(pattern, text, re.M)
    if not m:
        return None
    try:
        return m.group("value")
    except (IndexError, KeyError):
        pass
    try:
        return m.group(1)
    except IndexError:
        return m.group(0)


def probe_once(cfg, cwd):
    probe = cfg["probe"]
    kwargs = dict(
        capture_output=True,
        text=True,
        errors="replace",
        timeout=cfg.get("probe_timeout_s", 120),
        cwd=cwd,
    )
    if isinstance(probe, list):
        result = subprocess.run([str(x) for x in probe], **kwargs)
    else:
        if cfg.get("probe_shell"):
            kwargs["executable"] = cfg["probe_shell"]
        result = subprocess.run(probe, shell=True, **kwargs)
    out = result.stdout or ""
    err = result.stderr or ""
    return out, (out + ("\n" + err if err else "")), result.returncode


def evaluate_rule(rule, cfg, state, text, rc):
    kind = rule.get("kind", "always")
    if kind == "always":
        return True, None
    if kind == "exit_nonzero":
        if "equals" in rule:
            return rc in rule["equals"], None
        return rc != 0, None
    if kind in ("contains", "completion"):
        return str(rule.get("pattern", "")) in text, None
    if kind == "not_contains":
        return str(rule.get("pattern", "")) not in text, None
    if kind in ("regex", "not_regex"):
        hit = bool(re.search(rule.get("pattern", ""), text, re.M))
        return (hit if kind == "regex" else not hit), None
    if kind in ("metric_stall", "metric_change"):
        value = extract_metric(rule.get("pattern", ""), text)
        key = rule.get("metric") or rule.get("id") or kind
        previous = state.setdefault("metrics", {}).get(key)
        state.setdefault("streaks", {})[key] = (
            state["streaks"].get(key, 0) + 1 if value is not None and value == previous else 1
        )
        state["metrics"][key] = value
        if value is None:
            return False, None
        if kind == "metric_change":
            return previous is not None and value != previous, value
        return state["streaks"][key] >= rule.get("checks", 3), value
    if kind == "deadline":
        at = rule.get("at")
        if not at:
            return False, None
        return datetime.now().astimezone() >= datetime.fromisoformat(at), None
    return False, None


def callback(cfg, state, cfg_dir, rule, snapshot, prompt_override=None):
    cb = cfg.get("callback", {})
    if state.get("callback_disabled"):
        return "disabled"
    sid = cfg.get("session_id") or os.environ.get("CODEBUDDY_SESSION_ID") or ""
    prompt = prompt_override or rule.get("prompt") or cfg.get("callback", {}).get(
        "prompt_template",
        "【后台监督告警】任务 ${task_id} 的规则 ${rule} 触发。\n目标：${goal}\n分析：${analysis}\n快照：\n${snapshot}\n\n"
        "请按目标与分析立即诊断并继续处理（可读取配置 ${config} 与状态 ${state} 了解上下文），"
        "修复后汇报结果。不要重跑已成功完成的单元；处理完成后无需重启监督，automation 会继续巡检，"
        "只有任务真正完成时才停止对应 automation。",
    )
    ctx = {
        "task_id": cfg.get("task_id", "task"),
        "rule": rule.get("id", ""),
        "goal": str(cfg.get("goal") or cfg.get("name") or ""),
        "analysis": str(cfg.get("analysis") or ""),
        "snapshot": snapshot.strip()[:8000],
        "config": str(cfg_dir / "config.json"),
        "state": str(state_path(cfg_dir)),
        "session_id": sid,
        "prompt": "",
    }
    ctx["prompt"] = render(prompt, ctx)
    if not sid:
        ctx["prompt"] += "\n\n（注意：无 session_id，本次为独立会话；详情见上述配置与状态文件。）"

    command = cb.get("command") or os.environ.get("CODEBUDDY_CLI") or "codebuddy"
    args = cb.get("args")
    if args:
        argv = [render(a, ctx) for a in args]
    else:
        argv = ["-p"]
        if sid:
            argv += ["--resume", sid]
        argv += [
            "-y",
            "--allowedTools",
            cb.get("allowed_tools", "Bash,Read,Grep,Glob,Edit,Write"),
            "--model",
            cb.get("model", "hy4flash-free"),
            ctx["prompt"],
        ]
    try:
        result = subprocess.run(
            [command] + argv,
            timeout=cb.get("timeout_s", 600),
            capture_output=True,
            text=True,
            errors="replace",
            cwd=cfg.get("cwd") or str(cfg_dir),
        )
        rc = result.returncode
        detail = (result.stdout or "")[-2000:] + (result.stderr or "")[-2000:]
    except (OSError, subprocess.TimeoutExpired) as exc:
        rc, detail = -1, str(exc)[:2000]

    state["callback_failures"] = state.get("callback_failures", 0)
    if rc != 0:
        state["callback_failures"] += 1
        with open(cfg_dir / PENDING, "a", encoding="utf-8") as f:
            f.write(f"\n## {now_iso()} {ctx['rule']} (exit={rc})\n\n{ctx['prompt']}\n\n```\n{detail}\n```\n")
        if state["callback_failures"] >= cb.get("max_failures", 3):
            state["callback_disabled"] = True
        return f"fail:{rc}"
    state["callback_failures"] = 0
    return "ok"


def log_event(cfg_dir, event):
    with open(cfg_dir / EVENTS, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def do_tick(cfg_dir):
    cfg = expand(load_json(cfg_dir / "config.json", {}))
    if not cfg:
        raise SystemExit(f"missing config: {cfg_dir / 'config.json'}")
    state = load_json(state_path(cfg_dir), {})
    if state.get("status") in ("completed", "stopped"):
        print(f"task={cfg.get('task_id')} status={state['status']} skipped")
        return 0
    if cfg.get("until") and datetime.now().astimezone() >= datetime.fromisoformat(cfg["until"]):
        state["status"] = "stopped"
        atomic_json(state_path(cfg_dir), state)
        print(f"task={cfg.get('task_id')} status=stopped reason=until skipped")
        return 0
    if cfg.get("max_checks") and state.get("checks", 0) >= cfg["max_checks"]:
        state["status"] = "stopped"
        atomic_json(state_path(cfg_dir), state)
        print(f"task={cfg.get('task_id')} status=stopped reason=max_checks skipped")
        return 0

    started = time.time()
    if started - state.get("tick_started_at", 0) < cfg.get("tick_timeout_s", 300):
        print(f"task={cfg.get('task_id')} tick already running, skipped")
        return 0
    state["tick_started_at"] = started
    state["task_id"] = cfg.get("task_id", cfg_dir.name)
    state.setdefault("created_at", now_iso())
    state["status"] = "running"
    atomic_json(state_path(cfg_dir), state)

    cwd = cfg.get("cwd") or str(cfg_dir)
    try:
        out, text, rc = probe_once(cfg, cwd)
    except (OSError, subprocess.TimeoutExpired) as exc:
        out, text, rc = "", f"probe error: {exc}", -1

    state["checks"] = state.get("checks", 0) + 1
    state["updated_at"] = now_iso()
    state["last_snapshot"] = out.strip()[:8000]
    state["last_exit_code"] = rc
    state.pop("tick_started_at", None)

    raw = {}
    for rule in cfg.get("rules", []):
        rid = rule.get("id") or rule.get("kind", "rule")
        raw[rid] = evaluate_rule(rule, cfg, state, text, rc)

    cooldown = cfg.get("cooldown_s", 1800)
    fired, results = [], []
    for rule in cfg.get("rules", []):
        rid = rule.get("id") or rule.get("kind", "rule")
        if not raw[rid][0]:
            continue
        if any(not raw.get(dep, (False, None))[0] for dep in rule.get("require", [])):
            continue
        if any(raw.get(dep, (False, None))[0] for dep in rule.get("require_not", [])):
            continue
        if rule.get("once") and rid in state.setdefault("fired_once", []):
            continue
        if time.time() - state.setdefault("last_fired", {}).get(rid, 0) < cooldown:
            continue
        action = rule.get("action") or ("complete" if rule.get("kind") == "completion" else "callback")
        if action == "log":
            results.append(f"{rid}:log")
            continue
        if action == "complete":
            state["status"] = "completed"
        state["last_fired"][rid] = time.time()
        if rule.get("once"):
            state["fired_once"].append(rid)
        outcome = callback(cfg, state, cfg_dir, rule, out, rule.get("prompt"))
        fired.append(rid)
        results.append(f"{rid}:{action}:{outcome}")
        log_event(
            cfg_dir,
            {
                "at": now_iso(),
                "task": cfg.get("task_id"),
                "rule": rid,
                "action": action,
                "callback": outcome,
                "exit_code": rc,
                "snapshot": out.strip()[:2000],
            },
        )

    atomic_json(state_path(cfg_dir), state)
    print(
        f"task={cfg.get('task_id')} check={state['checks']} exit={rc} "
        f"fired={','.join(fired) or '-'} result={' '.join(results) or '-'} "
        f"snapshot={out.strip()[:300]!r}"
    )
    return 0


def do_init(task_id, probe, name):
    cfg_dir = DEFAULT_HOME / task_id
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "config.json"
    if path.exists() and not probe:
        print(f"exists: {path}")
        return 0
    cfg = {
        "task_id": task_id,
        "name": name or task_id,
        "goal": name or task_id,
        "analysis": "",
        "session_id": os.environ.get("CODEBUDDY_SESSION_ID", ""),
        "probe": probe or "echo 'AGENT_WATCH: fill in probe'",
        "interval_s": 3600,
        "max_checks": 0,
        "cooldown_s": 1800,
        "rules": [],
        "callback": {"model": "hy4flash-free", "timeout_s": 600, "max_failures": 3},
    }
    atomic_json(path, cfg)
    print(f"created: {path}")
    return 0


def do_status(task_id):
    cfg_dir = config_path(task_id).parent
    state = load_json(state_path(cfg_dir), {})
    print(json.dumps({"task_id": task_id, "config": str(config_path(task_id)), "state": state}, ensure_ascii=False, indent=2))
    return 0


def do_list():
    if not DEFAULT_HOME.exists():
        print("(no tasks)")
        return 0
    for path in sorted(DEFAULT_HOME.glob("*/config.json")):
        cfg = load_json(path, {})
        state = load_json(path.parent / "state.json", {})
        print(f"{path.parent.name}\t{state.get('status', 'new')}\t{cfg.get('name', '')}\t{cfg.get('interval_s', 3600)}s\t{path}")
    return 0


def do_run(cfg_dir, once=False):
    cfg = expand(load_json(cfg_dir / "config.json", {}))
    while True:
        do_tick(cfg_dir)
        state = load_json(state_path(cfg_dir), {})
        if once or state.get("status") in ("completed", "stopped"):
            return 0
        if cfg.get("max_checks") and state.get("checks", 0) >= cfg["max_checks"]:
            return 0
        time.sleep(cfg.get("interval_s", 3600))


def emit_probe_output(out, err):
    if out:
        sys.stdout.write(out if out.endswith("\n") else out + "\n")
    if err:
        sys.stdout.write("probe_stderr=" + err.strip().replace("\n", " | ")[:1000] + "\n")


def _run_argv(argv, spec):
    return subprocess.run(
        [str(x) for x in argv], capture_output=True, text=True, errors="replace",
        timeout=spec.get("timeout_s", 120), cwd=spec.get("cwd") or None,
    )


def run_probe_spec(spec):
    """Emit a readable snapshot to stdout; return a process-style exit code."""
    kind = spec.get("kind", "command")
    if kind in ("command", "ssh", "git"):
        try:
            if kind == "command" and spec.get("argv"):
                p = _run_argv(spec["argv"], spec)
            elif kind == "command":
                kw = dict(capture_output=True, text=True, errors="replace",
                          timeout=spec.get("timeout_s", 120), cwd=spec.get("cwd") or None)
                if spec.get("shell"):
                    kw["executable"] = spec["shell"]
                p = subprocess.run(spec.get("command", ""), shell=True, **kw)
            elif kind == "ssh":
                p = _run_argv(spec.get("argv", []), spec)
            else:
                sub = spec.get("subcommand", "status --porcelain")
                p = _run_argv(["git", "-C", spec.get("repo", ".")] + sub.split(), spec)
            emit_probe_output(p.stdout, p.stderr)
            print(f"probe_rc={p.returncode}")
            return p.returncode
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"probe_error={str(exc)[:500]}")
            return 1
    if kind == "log":
        paths = [expand(str(p)) for p in spec.get("paths", [])]
        tail = int(spec.get("tail", 50))
        newest = 0
        print(f"probe_kind=log files={len(paths)}")
        for path in paths:
            print(f"=== {path} ===")
            try:
                st = os.stat(path)
                newest = max(newest, st.st_mtime)
                print(f"size={st.st_size} mtime={int(st.st_mtime)}")
                with open(path, encoding="utf-8", errors="replace") as f:
                    print("".join(f.readlines()[-tail:]), end="")
            except OSError as exc:
                print(f"error={str(exc)[:200]}")
        age = int((time.time() - newest) / 60) if newest else 9999
        print(f"fresh_min={age}")
        return 0
    if kind == "http":
        try:
            req = urllib.request.Request(spec.get("url", ""), headers=spec.get("headers", {}))
            started = time.time()
            with urllib.request.urlopen(req, timeout=spec.get("timeout_s", 10)) as resp:
                body = resp.read(2000).decode("utf-8", "replace")
                code = resp.status
            print(f"status={code} latency_ms={int((time.time() - started) * 1000)}")
            print("body=" + body.replace("\n", " ")[:1000])
            return 0 if 200 <= code < 300 else 1
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"status=000 error={str(exc)[:300]}")
            return 1
    if kind == "process":
        pid, name = spec.get("pid"), spec.get("name")
        try:
            if pid:
                if os.name == "nt":
                    p = _run_argv(["tasklist", "/FI", f"PID eq {pid}"], spec)
                    alive = str(pid) in p.stdout
                else:
                    os.kill(int(pid), 0)
                    alive = True
            elif os.name == "nt":
                p = _run_argv(["tasklist", "/FI", f"IMAGENAME eq {name}"], spec)
                alive = str(name).lower() in p.stdout.lower()
            else:
                p = _run_argv(["pgrep", "-f", str(name)], spec)
                alive = p.returncode == 0
            print(f"alive={1 if alive else 0} pid={pid or '-'} name={name or '-'}")
            return 0 if alive else 1
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            print(f"alive=0 error={str(exc)[:200]}")
            return 1
    if kind in ("file", "directory"):
        path = expand(str(spec.get("path", "")))
        exists = os.path.isdir(path) if kind == "directory" else os.path.isfile(path)
        print(f"exists={1 if exists else 0} path={path}")
        if not exists:
            return 1
        st = os.stat(path)
        print(f"size={st.st_size} mtime={int(st.st_mtime)} fresh_min={int((time.time() - st.st_mtime) / 60)}")
        if kind == "directory":
            entries = list(os.scandir(path))
            files = [e for e in entries if e.is_file()]
            newest = max((e.stat().st_mtime for e in files), default=0)
            print(f"files={len(files)} newest_min={int((time.time() - newest) / 60) if newest else 9999}")
        else:
            digest = hashlib.sha256()
            with open(path, "rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    digest.update(chunk)
            print(f"sha256={digest.hexdigest()[:16]}")
        return 0
    print(f"probe_error=unknown kind {kind}")
    return 1


def do_probe(home, task_id):
    cfg_dir = Path(home) / task_id
    spec = expand(load_json(cfg_dir / "probe.json", {}))
    if not spec:
        raise SystemExit(f"missing probe spec: {cfg_dir / 'probe.json'}")
    return run_probe_spec(spec)


def derive_probe_spec(target):
    kind = target.get("kind", "command")
    if kind == "log":
        return {"kind": "log", "paths": target.get("paths") or [target["path"]], "tail": target.get("tail", 50)}
    if kind == "http":
        return {"kind": "http", "url": target["url"], "timeout_s": target.get("timeout_s", 10)}
    if kind == "process":
        return {"kind": "process", "pid": target.get("pid"), "name": target.get("name")}
    if kind in ("file", "directory"):
        return {"kind": kind, "path": target["path"]}
    if kind == "git":
        return {"kind": "git", "repo": target.get("repo", "."),
                "subcommand": target.get("subcommand", "status --porcelain")}
    if kind == "ssh":
        return {"kind": "ssh", "argv": target["argv"], "timeout_s": target.get("timeout_s", 120)}
    return {"kind": "command", "command": target.get("command", ""), "argv": target.get("argv"),
            "shell": target.get("shell"), "timeout_s": target.get("timeout_s", 120)}


def rule_prompt(spec, signal):
    name = str(spec.get("name") or spec.get("task_id", "任务")).replace("$", "$$")
    goal = str(spec.get("goal") or spec.get("description") or name).replace("$", "$$")
    analysis = str(spec.get("analysis", "")).replace("$", "$$")
    counter = str(signal.get("countermeasure") or spec.get("countermeasure") or
                  "请诊断原因并采取修复动作，完成后汇报。").replace("$", "$$")
    return (
        "【后台监督】任务「${task_id}」的规则 ${rule} 命中。\n"
        f"目标：{goal}\n分析：{analysis or '（未记录）'}\n快照：\n${{snapshot}}\n\n"
        f"对策：{counter}\n\n"
        "请按对策立即处理（可读取 ${config}、${state} 了解上下文），完成后汇报结果；"
        "不要重跑已成功完成的单元；处理完成后无需重启监督，automation 会继续巡检，"
        "只有任务真正完成时才停止对应 automation。"
    )


def do_setup(task_id, spec_file):
    spec = expand(load_json(Path(spec_file), {}))
    if not spec:
        raise SystemExit(f"invalid spec: {spec_file}")
    cfg_dir = DEFAULT_HOME / task_id
    cfg_dir.mkdir(parents=True, exist_ok=True)
    atomic_json(cfg_dir / "probe.json", spec.get("probe_spec") or derive_probe_spec(spec.get("target", {})))

    rules = []
    for sig in spec.get("signals", []):
        rule = {k: v for k, v in sig.items() if k in (
            "id", "kind", "pattern", "checks", "metric", "equals", "at",
            "action", "once", "require", "require_not")}
        rule.setdefault("id", sig.get("kind", "rule"))
        rule["prompt"] = rule_prompt(spec, sig)
        rules.append(rule)
    if spec.get("completion"):
        comp = spec["completion"]
        rules.append({
            "id": comp.get("id", "complete"),
            "kind": "completion",
            "pattern": comp.get("pattern", ""),
            "action": "complete",
            "prompt": rule_prompt(spec, comp),
        })

    watchctl = str(Path(__file__).with_name("watchctl.sh").resolve())
    cfg = {
        "task_id": task_id,
        "name": spec.get("name") or task_id,
        "description": spec.get("description", ""),
        "goal": spec.get("goal") or spec.get("description") or spec.get("name") or task_id,
        "analysis": spec.get("analysis", ""),
        "session_id": spec.get("session_id") or os.environ.get("CODEBUDDY_SESSION_ID", ""),
        "probe": [sys.executable, str(Path(__file__).resolve()), "probe",
                  "--home", str(DEFAULT_HOME), "--task", task_id],
        "probe_timeout_s": spec.get("probe_timeout_s", 120),
        "interval_s": spec.get("interval_s", 3600),
        "cooldown_s": spec.get("cooldown_s", 1800),
        "max_checks": spec.get("max_checks", 0),
        "until": spec.get("until", ""),
        "rules": rules,
        "callback": spec.get("callback", {"model": "hy4flash-free", "timeout_s": 600, "max_failures": 3}),
    }
    atomic_json(cfg_dir / "config.json", cfg)
    print(json.dumps({
        "task_id": task_id,
        "config": str(cfg_dir / "config.json"),
        "probe_spec": str(cfg_dir / "probe.json"),
        "rules": [r["id"] for r in rules],
        "watchctl": watchctl,
        "automation": {
            "name": f"watch:{task_id}",
            "rrule": "FREQ=HOURLY;INTERVAL=1",
            "skills": ["agent-watch"],
            "cwds": [str(Path.cwd())],
            "prompt": (
                f"加载 agent-watch skill，执行 `bash {watchctl} tick {task_id}` 检查任务「{cfg['name']}」。"
                "事件命中时按配置中的目标/分析/对策诊断处理并汇报，处理后 automation 会继续监督；"
                "正常只记录不打扰。@skill:agent-watch"
            ),
        },
    }, ensure_ascii=False, indent=2))
    return 0


def main():
    global DEFAULT_HOME
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("init", help="create a config scaffold")
    p.add_argument("task_id")
    p.add_argument("--probe", default="")
    p.add_argument("--name", default="")
    p.add_argument("--home", default=str(DEFAULT_HOME))
    p = sub.add_parser("tick", help="one probe + rule evaluation + callbacks")
    p.add_argument("task_id")
    p.add_argument("--home", default=str(DEFAULT_HOME))
    p = sub.add_parser("status", help="print state")
    p.add_argument("task_id")
    p.add_argument("--home", default=str(DEFAULT_HOME))
    p = sub.add_parser("list", help="list all tasks")
    p.add_argument("--home", default=str(DEFAULT_HOME))
    p = sub.add_parser("run", help="local loop (only where detached processes survive)")
    p.add_argument("task_id")
    p.add_argument("--once", action="store_true")
    p.add_argument("--home", default=str(DEFAULT_HOME))
    p = sub.add_parser("probe", help="run the generated probe for a task")
    p.add_argument("task_id", nargs="?")
    p.add_argument("--task", dest="task_opt")
    p.add_argument("--home", default=str(DEFAULT_HOME))
    p = sub.add_parser("setup", help="generate probe + config + automation spec from a spec JSON")
    p.add_argument("task_id")
    p.add_argument("--spec", required=True)
    p.add_argument("--home", default=str(DEFAULT_HOME))
    args = ap.parse_args()
    if hasattr(args, "home"):
        DEFAULT_HOME = Path(args.home).expanduser()
    task_id = getattr(args, "task_opt", None) or getattr(args, "task_id", None)
    cfg_dir = DEFAULT_HOME / task_id if task_id else None
    if args.cmd == "init":
        return do_init(args.task_id, args.probe, args.name)
    if args.cmd == "tick":
        return do_tick(cfg_dir)
    if args.cmd == "status":
        return do_status(args.task_id)
    if args.cmd == "list":
        return do_list()
    if args.cmd == "run":
        return do_run(cfg_dir, args.once)
    if args.cmd == "probe":
        return do_probe(args.home, task_id)
    if args.cmd == "setup":
        return do_setup(args.task_id, args.spec)
    return 2


if __name__ == "__main__":
    sys.exit(main())
