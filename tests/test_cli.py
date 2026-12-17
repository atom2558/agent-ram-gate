"""Kamer96 | pytest tests/test_cli.py | Real CLI processes, isolated state only."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_ram_gate import __version__

# Keep the cap independent of ambient load, but retain real physical checks.
SMALL = ["--max-used-gb", "999999", "--est-gb", "0.001"]


@pytest.fixture
def cli(tmp_path):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["AGENT_RAM_GATE_DIR"] = str(tmp_path)
    env.pop("AGENT_RAM_GATE_CAP_GB", None)

    def invoke(*args, expected=0, stdin=None):
        result = subprocess.run(
            [sys.executable, "-m", "agent_ram_gate", *args],
            text=True,
            input=stdin,
            cwd=tmp_path,
            capture_output=True,
            env=env,
            timeout=15,
        )
        assert result.returncode == expected, (result.stderr, result.stdout)
        return result

    return invoke


def test_status_explain_and_version(cli):
    report = json.loads(cli("status", "--json").stdout)
    assert report["memory"]["total_gb"] > 0
    assert report["slots"] == report["queue"] == []
    assert report["reserved_gb"] == 0
    assert "FIFO queue" in cli("explain").stdout
    assert "decision" in json.loads(cli("explain", "--json").stdout)
    assert cli("version").stdout.strip() == __version__ == "0.1.1"


def test_check_denial_has_retry_advice_and_no_side_effects(cli, tmp_path):
    denial = cli("check", "--max-used-gb", "0.001", "--json", expected=2)
    result = json.loads(denial.stdout)
    assert not result["admitted"] and "cap" in result["reason"]
    assert result["retry_after_sec"] > 0
    assert not (tmp_path / "state.json").exists()
    assert json.loads(cli("check", *SMALL, "--json").stdout)["admitted"]
    assert not cli("check", *SMALL, "--quiet", stdin="{}").stdout
    quiet = cli("check", "--quiet", "--max-used-gb", "0.001", expected=2)
    assert not quiet.stdout and "Retry" in quiet.stderr and "explain" in quiet.stderr


def test_run_uses_literal_arguments_and_propagates_exit(cli):
    code = "import sys; print(sys.argv[1]); sys.exit(17)"
    result = cli(
        "run",
        *SMALL,
        "--timeout",
        "2",
        "--",
        sys.executable,
        "-c",
        code,
        "literal & | --json",
        expected=17,
    )
    assert result.stdout.strip() == "literal & | --json"
    assert not json.loads(cli("status", "--json").stdout)["slots"]


def test_run_holds_slot_during_execution(cli):
    code = (
        "import os,json,pathlib; "
        "state=pathlib.Path(os.environ['AGENT_RAM_GATE_DIR'])/'state.json'; "
        "print(json.loads(state.read_bytes())['slots'][0]['label'])"
    )
    result = cli("run", *SMALL, "--label", "build", "--", sys.executable, "-c", code)
    assert result.stdout.strip() == "build"


def test_run_denied_does_not_launch_and_failures_release(cli):
    denial = cli(
        "run",
        "--max-used-gb",
        "0.0001",
        "--timeout",
        "0",
        "--",
        sys.executable,
        "-c",
        "print('unexpected')",
        expected=2,
    )
    assert not denial.stdout
    cli("run", *SMALL, "--", "no-such-agent-gate-executable", expected=1)
    assert not json.loads(cli("status", "--json").stdout)["slots"]
    result = cli("run", *SMALL, "--dry-run", "--", "no-such-agent-gate-executable")
    assert "ADMIT" in result.stdout


@pytest.mark.parametrize("explicit_pid", [True, False])
def test_acquire_explain_release_prune(cli, explicit_pid):
    owner = ["--pid", str(os.getpid())] if explicit_pid else []
    slot = json.loads(cli("acquire", *SMALL, *owner, "--label", "build", "--json").stdout)
    assert slot["pid"] == os.getpid()
    report = json.loads(cli("explain", "--json").stdout)
    assert report["reservations"] == [slot]
    assert 0 < report["next_expiry_sec"] <= 30
    assert f"PID {os.getpid()}  build" in cli("explain").stdout
    assert json.loads(cli("release", slot["id"], "--json").stdout)["released"]
    assert not json.loads(cli("release", slot["id"], "--json", expected=1).stdout)["released"]
    assert json.loads(cli("prune", "--json").stdout) == {"removed": 0}


@pytest.mark.parametrize("client, program", [("claude-code", "claude"), ("codex", "codex")])
def test_hooks_are_nonblocking_and_config_only(cli, client, program, tmp_path):
    data = json.loads(cli("hook", client).stdout)
    hook = data["hooks"]["PreToolUse"][0]["hooks"][0]
    assert hook["type"] == "command" and hook["timeout"] == 2
    assert hook["command"] == "agent-ram-gate check --profile cli_agent --quiet"
    wrapper = cli("hook", client, "--wrapper").stdout.strip()
    assert wrapper.startswith("agent-ram-gate run ") and wrapper.endswith("-- " + program)
    assert not cli("hook", client, "--profile", "x && echo", expected=1).stdout
    assert not (tmp_path / "config.json").exists()


def test_benchmark_command_writes_valid_svg(cli, tmp_path):
    result = cli(
        "benchmark",
        "--workers",
        "2",
        "--alloc-mb",
        "1",
        "--hold-sec",
        "0.02",
        "--cap-offset-mb",
        "1",
        "--svg",
        "example.svg",
    )
    assert "Ungated stampede" in result.stdout and "agent-ram-gate" in result.stdout
    assert (tmp_path / "example.svg").read_text(encoding="utf-8").startswith("<svg")


def test_invalid_config_fails_closed(cli, tmp_path):
    (tmp_path / "config.json").write_text('{"profiles":{"new":{"est_gb":4}}}', encoding="utf-8")
    result = cli("check", "--json", expected=2)
    assert not json.loads(result.stdout)["admitted"]
    assert "Traceback" not in result.stderr


def test_benchmark_json_reports_both_scenarios(cli, tmp_path):
    result = cli(
        "benchmark",
        "--json",
        "--workers",
        "2",
        "--alloc-mb",
        "1",
        "--hold-sec",
        "0.02",
        "--cap-offset-mb",
        "1",
        "--svg",
        "example.svg",
    )
    before, after = json.loads(result.stdout)["scenarios"]
    assert (before["peak_mb"], before["breaches"]) == (2, 1)
    assert (after["peak_mb"], after["breaches"]) == (1, 0)
    assert 0 <= after["p50_wait_sec"] <= after["p95_wait_sec"]
    assert after["completed"] == after["workers"] == 2
    assert (tmp_path / "example.svg").is_file()


def test_benchmark_json_dry_run_does_not_write_svg(cli, tmp_path):
    result = cli("benchmark", "--json", "--dry-run", "--workers", "2", "--svg", "plan.svg")
    assert json.loads(result.stdout) == {"dry_run": True, "workers": 2, "payload_mb_per_wave": 96}
    assert not (tmp_path / "plan.svg").exists()
