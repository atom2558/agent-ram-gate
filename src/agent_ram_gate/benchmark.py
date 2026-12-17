"""Local allocation benchmark for `agent-ram-gate benchmark --help`.

Kamer96, v0.1.0. Reads host memory counters, uses private temporary gate state,
and optionally writes an SVG. Runs isolated Python children with bounded loads.
Only acknowledged, simultaneously held payload bytes count toward the peak.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from xml.sax.saxutils import escape

from .gate import RamGate
from .memory import MemorySnapshot, MockMemoryBackend, get_backend
from .models import BenchmarkResult, GateConfig, Profile

# Filling the buffer faults in every page. The child acknowledges the allocation
# only after filling it and releases on EOF, including when its parent exits.
_WORKER = """
import os
import sys
payload = bytearray(b'x') * (int(sys.argv[1]) << 20)
path = sys.argv[2]
with open(path + '.partial', 'xb') as report:
    report.write(str(len(payload)).encode('ascii'))
os.replace(path + '.partial', path)
sys.stdin.buffer.read(1)
"""


@contextmanager
def _payload(alloc_mb: int, ready: Path):
    command = [sys.executable, "-I", "-S", "-c", _WORKER, str(alloc_mb), ready.name]
    with subprocess.Popen(
        command, cwd=ready.parent, stdin=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as child:
        deadline = time.monotonic() + 15
        try:
            while not ready.exists():
                if child.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Benchmark worker failed to allocate memory in time")
                time.sleep(0.005)
            allocated = None
            while allocated is None:
                try:
                    allocated = int(ready.read_bytes())
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            if allocated != alloc_mb << 20:
                raise RuntimeError("Unexpected worker payload size")
            yield allocated >> 20
            if child.poll() is not None:
                raise RuntimeError("Benchmark worker exited before release")
            try:
                child.communicate(timeout=5)
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("Benchmark worker failed to release memory in time") from exc
            if child.returncode:
                raise RuntimeError("Benchmark worker failed during release")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait()


def _check_headroom(snapshot: MemorySnapshot, workers: int, alloc_mb: int) -> None:
    available = snapshot.available_gb
    if snapshot.commit_limit_gb is not None and snapshot.commit_used_gb is not None:
        available = min(available, snapshot.commit_limit_gb - snapshot.commit_used_gb)
    # Budget 32 MiB of interpreter overhead per worker and leave at least
    # half the current headroom (and at least 256 MiB) for other applications.
    budget = workers * (alloc_mb + 32)
    if available * 1024 < budget + max(budget, 256):
        raise ValueError("Insufficient memory headroom. Reduce --workers or --alloc-mb.")


def _scenario(
    workers: int, alloc_mb: int, hold_sec: float, cap_offset_mb: int, *, gated: bool
) -> BenchmarkResult:
    snapshot = get_backend().snapshot()
    _check_headroom(snapshot, workers, alloc_mb)
    live = peak = breaches = 0
    lock = threading.Lock()
    ready = threading.Event()
    cancelled = threading.Event()
    start = threading.Barrier(workers, timeout=20)
    first_wave = min(workers, cap_offset_mb // alloc_mb) if gated else workers

    with TemporaryDirectory(prefix=".ram-bench-", dir=".", ignore_cleanup_errors=True) as scratch:
        root = Path(scratch)
        engine = None
        if gated:
            # Freeze the measured baseline. Reservations then account for the
            # workload exactly once, independent of OS cache and host activity.
            config = GateConfig(
                state_dir=root,
                max_used_gb=snapshot.used_gb + cap_offset_mb / 1024,
                profiles={
                    "bench": Profile(est_gb=alloc_mb / 1024, rampup_sec=60, max_lease_sec=120)
                },
                poll_interval_sec=0.02,
            )
            engine = RamGate(
                config, backend=MockMemoryBackend(snapshot.total_gb, snapshot.available_gb)
            )

        def run_one(index: int) -> float:
            nonlocal live, peak, breaches
            try:
                start.wait()
                timeout = 20 + workers * (hold_sec + 1)
                context = engine.gate("bench", timeout=timeout) if engine else nullcontext()
                with context as slot:
                    if cancelled.is_set():
                        raise RuntimeError("Benchmark cancelled after worker failure")
                    with _payload(alloc_mb, root / f"{index}.ready") as held_mb:
                        with lock:
                            live += held_mb
                            peak = max(peak, live)
                            breaches += int(live > cap_offset_mb)
                            if live >= first_wave * alloc_mb:
                                ready.set()
                        try:
                            # Synchronize the first admitted wave in each run,
                            # so short holds still represent a real stampede.
                            if not ready.wait(20) or cancelled.wait(hold_sec):
                                raise RuntimeError("Benchmark wave failed to complete")
                        finally:
                            with lock:
                                live -= held_mb
                    return slot.wait_sec if slot else 0.0
            except BaseException:
                cancelled.set()
                ready.set()
                raise

        begin = time.monotonic()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            try:
                waits = sorted(pool.map(run_one, range(workers)))
            except BaseException:
                # Let outstanding workers drop their payloads on Ctrl+C.
                cancelled.set()
                ready.set()
                start.abort()
                raise
        elapsed = time.monotonic() - begin

    return BenchmarkResult(
        name="agent-ram-gate" if gated else "Ungated stampede",
        workers=workers,
        alloc_mb=alloc_mb,
        hold_sec=hold_sec,
        cap_offset_mb=cap_offset_mb,
        peak_mb=peak,
        breaches=breaches,
        completed=len(waits),
        p50_wait_sec=waits[math.ceil(0.50 * workers) - 1],
        p95_wait_sec=waits[math.ceil(0.95 * workers) - 1],
        throughput=len(waits) / elapsed,
        elapsed_sec=elapsed,
    )


def format_markdown(results: list[BenchmarkResult]) -> str:
    """Report the throughput cost alongside the change in peak payload."""
    spec = results[0]
    lines = [
        f"**{spec.workers} workers x {spec.alloc_mb} MiB** / {spec.hold_sec:g} s hold / "
        f"{spec.cap_offset_mb} MiB above baseline",
        "",
        "| Mode | Peak MiB | Breaches | Completed | P50 wait (s) | P95 wait (s) | Workers/s |",
        "|:-----|---------:|---------:|----------:|-------------:|-------------:|----------:|",
    ]
    for row in results:
        lines.append(
            f"| {row.name} | {row.peak_mb} | {row.breaches} | {row.completed}/{row.workers} "
            f"| {row.p50_wait_sec:.3f} | {row.p95_wait_sec:.3f} | {row.throughput:.2f} |"
        )
    lines.extend(
        [
            "",
            "Peak counts live worker payload only. Each allocation above the synthetic cap "
            "counts as one breach. Wait percentiles use nearest rank.",
        ]
    )
    return "\n".join(lines)


def format_json(results: list[BenchmarkResult]) -> str:
    """Serialize the raw scenario metrics as strict JSON."""
    return json.dumps(
        {"scenarios": [asdict(row) for row in results]}, allow_nan=False, sort_keys=True
    )


def _chart(results: list[BenchmarkResult]) -> str:
    before, after = results
    cap = before.cap_offset_mb
    unit = 490 / max(cap, before.peak_mb, after.peak_mb)
    marker = 255 + unit * cap
    change = after.peak_mb / before.peak_mb - 1
    rows = []
    for row, y in zip(results, (175, 255), strict=True):
        color = "#ffa571" if row.breaches else "#4bdfc0"
        events = "breach" if row.breaches == 1 else "breaches"
        rows.append(f"""
    <text x="34" y="{y + 18}" font-size="20" font-weight="600">{escape(row.name)}</text>
    <text x="34" y="{y + 44}" font-size="16" fill="{color}">{row.breaches} {events}</text>
    <rect x="255" y="{y}" width="490" height="44" rx="6" fill="#26354a"/>
    <rect x="255" y="{y}" width="{unit * row.peak_mb:.2f}" height="44" rx="6" fill="{color}"/>
    <text x="885" y="{y + 30}" text-anchor="end" font-size="23" font-weight="700">{row.peak_mb} MiB</text>""")
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="920" height="390"
  viewBox="0 0 920 390" role="img" aria-labelledby="title desc">
  <title id="title">Peak concurrent payload with and without agent-ram-gate</title>
  <desc id="desc">Ungated peak {before.peak_mb} MiB. Gated peak {after.peak_mb} MiB.
    The synthetic cap is {cap} MiB above baseline.</desc>
  <rect width="920" height="390" rx="16" fill="#101c2e"/>
  <g font-family="system-ui, sans-serif" fill="#f3f7fc">
    <text x="34" y="39" font-size="14" font-weight="700" fill="#4bdfc0" letter-spacing="2">LOCAL BENCHMARK</text>
    <text x="32" y="81" font-size="33" font-weight="700">Peak concurrent payload</text>
    <text x="34" y="112" font-size="18" fill="#c1cede">{before.workers} workers × {before.alloc_mb} MiB  ·  {before.hold_sec:g} s hold</text>
    <text x="885" y="72" text-anchor="end" font-size="40" font-weight="700" fill="#4bdfc0">{change:.0%}</text>
    <text x="885" y="100" text-anchor="end" font-size="15" fill="#c1cede">Peak change</text>
    <text x="{marker:.2f}" y="148" text-anchor="middle" font-size="16" fill="#ffda8b">Cap +{cap} MiB</text>
    {"".join(rows)}
    <path d="M{marker:.2f} 156V315" stroke="#101c2e" stroke-width="5"/>
    <path d="M{marker:.2f} 156V315" stroke="#ffda8b" stroke-width="2" stroke-dasharray="6 4"/>
    <path d="M34 331H885" stroke="#41516a"/>
    <text x="34" y="365" font-size="16" fill="#c1cede">Each allocation above the cap counts as one breach. Interpreter memory is excluded.</text>
  </g>
</svg>
"""


def run_benchmark(
    workers: int = 6,
    alloc_mb: int = 48,
    hold_sec: float = 0.5,
    cap_offset_mb: int = 120,
    svg: str | Path | None = None,
) -> list[BenchmarkResult]:
    """Compare two real allocation waves. Reject unsafe workloads before launch."""
    if type(workers) is not int or not 1 <= workers <= 16:
        raise ValueError("Choose 1 to 16 workers")
    if type(alloc_mb) is not int or not 1 <= alloc_mb <= 128 or workers * alloc_mb > 512:
        raise ValueError("Allocate 1 to 128 MiB per worker, at most 512 MiB in total")
    if type(cap_offset_mb) is not int or not alloc_mb <= cap_offset_mb <= 512:
        raise ValueError("Cap offset must fit at least one worker and be at most 512 MiB")
    if type(hold_sec) not in (int, float) or not 0 < hold_sec <= 5:
        raise ValueError("Hold duration must be positive and at most 5 seconds")
    target = Path(svg) if svg is not None else None
    if target and (
        target.suffix.lower() != ".svg"
        or target.is_symlink()
        or (target.exists() and not target.is_file())
    ):
        raise ValueError("Specify a regular .svg output file")

    results = [
        _scenario(workers, alloc_mb, hold_sec, cap_offset_mb, gated=gated)
        for gated in (False, True)
    ]
    if target:
        target.parent.mkdir(parents=True, exist_ok=True)
        out = NamedTemporaryFile(dir=target.parent, delete=False)
        temp = Path(out.name)
        try:
            with out:
                out.write(_chart(results).encode("utf-8"))
            for attempt in range(5):
                try:
                    temp.replace(target)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.05)
        finally:
            temp.unlink(missing_ok=True)
    return results
