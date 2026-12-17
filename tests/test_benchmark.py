"""Kamer96 | pytest tests/test_benchmark.py | Small isolated child processes and SVG."""

import json
import xml.etree.ElementTree as ET
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_ram_gate import benchmark
from agent_ram_gate.memory import MemorySnapshot, get_backend


@pytest.mark.parametrize(
    "options",
    [
        {"workers": 0},
        {"workers": 17},
        {"alloc_mb": 0},
        {"alloc_mb": 129},
        {"workers": 16, "alloc_mb": 33},
        {"hold_sec": float("nan")},
        {"hold_sec": 6},
        {"cap_offset_mb": 47},
        {"cap_offset_mb": 513},
        {"svg": "existing.txt"},
    ],
)
def test_invalid_parameters_never_launch(options, monkeypatch):
    def unexpected_probe():
        pytest.fail("Invalid workloads must be rejected before the host probe")

    monkeypatch.setattr(benchmark, "get_backend", unexpected_probe)
    with pytest.raises(ValueError):
        benchmark.run_benchmark(**options)


@pytest.mark.parametrize(
    "snapshot",
    [
        MemorySnapshot(2.0, 0.1),
        MemorySnapshot(8.0, 6.0, commit_limit_gb=10.0, commit_used_gb=9.9),
    ],
)
def test_low_headroom_includes_commit(snapshot, monkeypatch):
    monkeypatch.setattr(
        benchmark, "get_backend", lambda: SimpleNamespace(snapshot=lambda: snapshot)
    )
    with pytest.raises(ValueError, match="headroom"):
        benchmark.run_benchmark(workers=2, alloc_mb=1, hold_sec=0.01)


def test_real_allocation_waves_and_reports(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    try:
        benchmark._check_headroom(get_backend().snapshot(), 3, 2)
    except ValueError:
        pytest.skip("Not enough memory headroom for real workers")

    output = tmp_path / "docs" / "benchmark.svg"
    results = benchmark.run_benchmark(
        workers=3, alloc_mb=2, hold_sec=0.03, cap_offset_mb=4, svg=output
    )
    before, after = results
    assert (before.peak_mb, before.breaches) == (6, 1)
    assert (after.peak_mb, after.breaches) == (4, 0)
    assert before.p95_wait_sec == 0
    assert 0 <= after.p50_wait_sec <= after.p95_wait_sec
    assert after.p95_wait_sec > 0
    for row in results:
        assert row.completed == 3
        assert row.throughput == pytest.approx(3 / row.elapsed_sec)
    report = benchmark.format_markdown(results)
    assert "| Ungated stampede | 6 | 1 | 3/3 |" in report
    assert "| agent-ram-gate | 4 | 0 | 3/3 |" in report
    assert "P95 wait" in report

    scenarios = json.loads(benchmark.format_json(results))["scenarios"]
    assert [row["name"] for row in scenarios] == ["Ungated stampede", "agent-ram-gate"]
    assert [(row["peak_mb"], row["breaches"]) for row in scenarios] == [(6, 1), (4, 0)]
    assert scenarios[1]["p95_wait_sec"] == after.p95_wait_sec

    root = ET.parse(output).getroot()
    assert root.tag == "{http://www.w3.org/2000/svg}svg"
    assert root.attrib["role"] == "img"
    description = root.findtext("{*}desc")
    assert "Ungated peak 6 MiB" in description and "Gated peak 4 MiB" in description
    assert not root.findall(".//{*}script")
    assert not list(tmp_path.glob(".ram-bench-*"))


def test_worker_failure_aborts_and_preserves_output(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(benchmark, "_WORKER", "raise SystemExit(1)")
    output = tmp_path / "chart.svg"
    output.write_text("original", encoding="utf-8")
    with pytest.raises((RuntimeError, ValueError), match="worker|headroom"):
        benchmark.run_benchmark(workers=1, alloc_mb=1, hold_sec=0.01, svg=output)
    assert output.read_text(encoding="utf-8") == "original"
    assert not list(tmp_path.glob(".ram-bench-*"))


@pytest.mark.parametrize("invalid", [float("nan"), float("inf"), -float("inf")])
def test_json_formatter_rejects_nonfinite_metrics(invalid):
    row = benchmark.BenchmarkResult("test", 1, 1, 0.01, 1, 1, 0, 1, 0, 0, 100, 0.01)
    with pytest.raises(ValueError, match="JSON compliant"):
        benchmark.format_json([replace(row, p95_wait_sec=invalid)])
