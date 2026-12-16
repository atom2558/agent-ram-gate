# agent-ram-gate

**Run more AI coding agents on one machine without triggering OOM stampedes.**

`agent-ram-gate` is a zero-dependency, cross-platform **memory admission control** and **anti-thundering-herd FIFO scheduler** for parallel AI coding agents (`Claude Code`, `OpenAI Codex CLI`, local subagent swarms, test runners, and build workers).

When 5–10 agents check available RAM at the same millisecond, every single one sees the same free memory, launches simultaneously, and crashes the workstation minutes later once its runtime, MCP servers, or test suite finish allocating. `agent-ram-gate` solves this launch stampede with atomic cross-process memory reservations (`rampup_sec`), FIFO queuing with anti-starvation backfill, automatic dead-PID recovery, and a `<50 ms` non-blocking `check` command built specifically for `PreToolUse` hooks.

![Peak concurrent payload with and without agent-ram-gate](docs/benchmark.svg)

---

## Why `agent-ram-gate`?

- **Zero runtime dependencies** — pure Python 3.10+ standard library only.
- **Cross-platform memory backend** — Windows (`GlobalMemoryStatusEx` physical + commit limits), Linux (`/proc/meminfo` `MemAvailable` + `cgroups v2` `memory.max`/`memory.current`), macOS (`sysctl` + `vm_stat` + `memory_pressure`), and Docker/WSL limit awareness.
- **Anti-thundering-herd ramp-up reservations** — charges estimated memory (`est_gb`) for `rampup_sec` after launch so simultaneous spawns cannot double-spend the same free RAM.
- **Hook-safe `check` vs queuing `run`** — `check` exits immediately (`0` admitted, `2` denied) so `PreToolUse` hooks never hit client timeouts; `run` queues in FIFO order, renews leases via heartbeat, and releases cleanly on exit.
- **Built-in diagnostics & reproducible benchmark** — `explain` shows exactly why a job is waiting and which PID holds capacity; `benchmark` runs a safe local before/after comparison and outputs Markdown + SVG.

---

## Quickstart

```bash
# Run directly without permanent install (uvx)
uvx agent-ram-gate status

# Or install from PyPI / editable source
pip install agent-ram-gate
```

Inspect live host memory pressure and queue state:

```bash
agent-ram-gate status
agent-ram-gate explain
agent-ram-gate status --json
```

Run a memory-heavy agent or build command through the FIFO admission gate:

```bash
agent-ram-gate run --profile cli_agent --timeout 300 -- codex exec "..."
agent-ram-gate run --profile heavy_cmd --max-used-gb 48 -- pytest -n auto
```

Run a fast, non-blocking check inside a hook (exits `0` if admitted, `2` if over cap):

```bash
agent-ram-gate check --profile cli_agent --quiet
```

## Share one gate across CI workers

On a single host, configure both jobs with the same `AGENT_RAM_GATE_DIR` on a writable local volume and the same memory cap. Use a private directory for this demo. Save this as `gate-worker.py` and run `python gate-worker.py build` and `python gate-worker.py test` in separate jobs using the same settings. The estimates are reservations; the demo commands do not allocate those amounts of RAM.

```python
import os
import subprocess
import sys

workers = {
    "build": ("heavy_cmd", "1.6", "import time; time.sleep(5); print('build finished')"),
    "test": ("light_subagent", "0.8", "print('tests finished')"),
}
profile, estimate, code = workers[sys.argv[1]]
gate = [sys.executable, "-m", "agent_ram_gate"]
options = ["--profile", profile, "--est-gb", estimate]
env = dict(os.environ)

probe = subprocess.run(gate + ["check", *options, "--quiet"], env=env)
if probe.returncode == 2:
    print("Not admitted yet; inspecting the gate before queuing.", flush=True)
    subprocess.run(gate + ["explain", *options], env=env, check=True)
else:
    probe.check_returncode()

subprocess.run(
    gate + ["run", *options, "--timeout", "30", "--", sys.executable, "-c", code],
    env=env,
    check=True,
)
```

With about 2 GiB of headroom under the cap, start the build first. The test's `check` can exit 2 because both estimates do not fit. `explain` shows the active reservations, FIFO queue, and admission reason. The check itself does not reserve RAM or enter the queue; `run` does. Call `agent-ram-gate explain` from either job's environment while the test waits to see it in the queue.

---

## Built-in Profiles

| Profile | `est_gb` | `rampup_sec` | `max_lease_sec` | Intended use |
|---|---:|---:|---:|---|
| `light_subagent` | `0.5` | `15` | `600` | Lightweight LLM / research subagents |
| `browser_agent` | `1.2` | `25` | `900` | Headless browser / Playwright / CDP workers |
| `heavy_cmd` | `1.6` | `20` | `1800` | Compilers, test runners, renderers, bundlers |
| `cli_agent` | `2.2` | `30` | `1200` | Coding CLI agents (`claude`, `codex`) with child processes |

Override estimates or ceilings per command (`--est-gb`, `--max-used-gb`), via environment (`AGENT_RAM_GATE_CAP_GB`, `AGENT_RAM_GATE_DIR`), or via `~/.agent-ram-gate/config.json`.

---

## Hook Integration (Claude Code & OpenAI Codex CLI)

Generate ready-to-paste hook snippets or launch wrappers:

```bash
agent-ram-gate hook claude-code
agent-ram-gate hook codex --wrapper
```

Example `PreToolUse` hook for Claude Code (fast `check` prevents multi-minute hook timeouts):

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "Bash",
        "hooks": [
          {
            "type": "command",
            "command": "agent-ram-gate check --profile cli_agent --quiet",
            "timeout": 2
          }
        ]
      }
    ]
  }
}
```

---

## Python API

Use `agent-ram-gate` directly as a library inside custom orchestrators, MCP servers, or CI workers:

```python
from agent_ram_gate import RamGate, GateConfig, gate

# Context manager (acquires slot, renews heartbeat, releases on exit)
with gate("cli_agent", timeout=120, label="worker-1") as slot:
    run_my_agent_task()

# Explicit RamGate instance with custom cap
ram_gate = RamGate(GateConfig(max_used_gb=48.0))
decision = ram_gate.check("heavy_cmd")
if decision.admitted:
    slot = ram_gate.acquire("heavy_cmd", timeout=60)
    try:
        run_heavy_job()
    finally:
        ram_gate.release(slot.slot_id)
```

---

## Reproducible Local Benchmark

Verify admission control on your own machine with bounded, safe allocations:

```bash
agent-ram-gate benchmark --workers 6 --alloc-mb 48 --hold-sec 0.4 --cap-offset-mb 120 --svg docs/benchmark.svg
```

The benchmark spawns isolated child processes that fault real memory pages in two matched waves:
1. **Ungated stampede** — all workers launch together and exceed the synthetic cap.
2. **`agent-ram-gate`** — workers acquire FIFO reservations and stay within the cap with zero breaches.

---

## Architecture Overview

```text
  Agent / Hook / Worker
         │
         ▼
  ┌──────────────────────────┐
  │ agent-ram-gate check/run │
  └────────────┬─────────────┘
               │ atomic cross-platform file lock (O_CREAT|O_EXCL + stale recovery)
               ▼
  ┌──────────────────────────┐     ┌────────────────────────────────────────┐
  │  MemoryBackend.snapshot  │◄────┤ Win32 / Linux cgroups v2 / macOS vm_stat│
  └────────────┬─────────────┘     └────────────────────────────────────────┘
               │ effective_used = current_used + sum(active rampup reservations)
               ▼
  effective_used + est_gb <= cap_gb?
     ├── YES -> grant slot + start heartbeat lease -> release on exit / dead-PID prune
     └── NO  -> `check` exits 2 (retry hint) | `run` waits in FIFO + anti-starvation backfill
```

---

## Known Limitations & Honest Scope

- **Admission control, not a kernel hard kill switch:** `agent-ram-gate` coordinates *when* processes launch using cooperative reservations and OS memory telemetry. Once a process is running, enforcing a strict per-process memory ceiling requires kernel mechanisms such as Linux `cgroups v2` (`MemoryMax`) or Windows Job Objects.
- **Cooperative adoption:** Processes launched outside `agent-ram-gate` are still observed via host memory counters, but they do not queue behind waiting agents.
- **macOS memory accounting:** macOS aggressively caches reclaimable memory; `agent-ram-gate` combines `sysctl`, `vm_stat`, and `memory_pressure` where available, though macOS pressure signals remain inherently softer than Linux `cgroups v2`.
- **Single-host scope:** State is coordinated on a single machine via local atomic lockfiles (not distributed across hosts).

---

## Contributing & Security

- Read [CONTRIBUTING.md](CONTRIBUTING.md) and [GOOD_FIRST_ISSUES.md](GOOD_FIRST_ISSUES.md) for scoped first PRs (OS/container backends, client hook adapters, CI wrappers).
- Report security issues privately via [SECURITY.md](SECURITY.md).
- Licensed under the [MIT License](LICENSE).
