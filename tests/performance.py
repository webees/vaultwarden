#!/usr/bin/env python3
"""Run bounded, same-host performance checks against the built image."""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import dataclass, replace
import ipaddress
import json
import math
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts/ci"), *sys.path]):
    import cloudflare_ranges

DEFAULT_SAMPLES = 7
FIXTURE_ROWS = 4096
ROW_PAYLOAD = bytes(range(256)) * 8
LOG_KIB = 600
CIDR_FILE = ROOT / "config/cloudflare_ips.caddy"


def finite_number(value: object) -> bool:
    # Avoid float conversion of arbitrarily large integers from JSON.
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


def positive(value: object) -> bool:
    return finite_number(value) and value > 0


def valid_bytes(value: object) -> bool:
    return type(value) is int and 0 < value <= sys.maxsize


@dataclass(frozen=True)
class Result:
    name: str
    baseline_median_ms: float | None
    median_ms: float
    p95_ms: float
    peak_bytes: int
    peak_budget_bytes: int
    budget_ms: float
    baseline_delta_percent: float | None
    memory_source: str = "tracemalloc"

    @property
    def passed(self) -> bool:
        return (
            positive(self.budget_ms)
            and positive(self.median_ms)
            and positive(self.p95_ms)
            and self.median_ms <= self.budget_ms
            and self.median_ms <= self.p95_ms
            and self.p95_ms <= self.budget_ms * 1.5
            and valid_bytes(self.peak_bytes)
            and valid_bytes(self.peak_budget_bytes)
            and self.peak_bytes <= self.peak_budget_bytes
            and self.baseline_within_tolerance
        )

    @property
    def baseline_within_tolerance(self) -> bool:
        if self.baseline_median_ms is None:
            return self.baseline_delta_percent is None
        if not positive(self.baseline_median_ms) or not positive(self.median_ms):
            return False
        delta = self.baseline_delta_percent
        if delta is not None and not finite_number(delta):
            return False
        tolerance_ms = max(2.0, self.baseline_median_ms * 0.10)
        return self.median_ms <= self.baseline_median_ms + tolerance_ms


@dataclass(frozen=True)
class Sample:
    elapsed_ms: float
    peak_bytes: int


def p95(values: list[float]) -> float:
    if not values or not all(map(positive, values)):
        raise ValueError("timings must be finite and positive")
    ordered = sorted(values)
    return ordered[math.ceil(len(ordered) * 0.95) - 1]


def measure(operation, samples: int, *, cleanup=lambda: None) -> list[Sample]:
    if type(samples) is not int or samples < 1:
        raise ValueError("expected a positive integer sample count")
    if tracemalloc.is_tracing():
        raise RuntimeError("disable allocation tracing before timing benchmarks")
    for _ in range(2):
        operation()
        cleanup()
    timings = []
    for _ in range(max(5, samples)):
        started = time.perf_counter_ns()
        operation()
        timings.append((time.perf_counter_ns() - started) / 1_000_000)
        cleanup()

    # Repeat separately so allocation tracing and earlier samples never enter the timings.
    measured = []
    for elapsed in timings:
        tracemalloc.start()
        try:
            operation()
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        measured.append(Sample(elapsed, peak))
        cleanup()
    return measured


def summarize(
    name: str,
    measured: list[Sample],
    budget_ms: float,
    peak_budget_bytes: int,
    baseline_median_ms: float | None = None,
    memory_source: str = "tracemalloc",
) -> Result:
    if any(not valid_bytes(item.peak_bytes) for item in measured):
        raise ValueError("missing or invalid memory value")
    timings = [item.elapsed_ms for item in measured]
    percentile = p95(timings)
    result = Result(
        name=name,
        baseline_median_ms=None,
        baseline_delta_percent=None,
        median_ms=statistics.median(timings),
        p95_ms=percentile,
        budget_ms=budget_ms,
        peak_bytes=max(item.peak_bytes for item in measured),
        peak_budget_bytes=peak_budget_bytes,
        memory_source=memory_source,
    )
    return result if baseline_median_ms is None else apply_baseline(result, {name: baseline_median_ms})


def baseline_metadata(samples: int) -> dict[str, str | int | None]:
    return {
        "script_version": 2, "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
        "machine": platform.machine(), "system": platform.system(), "cpu_count": os.cpu_count(),
        "samples": samples, "fixture_rows": FIXTURE_ROWS, "payload_bytes": len(ROW_PAYLOAD),
        "log_kib": LOG_KIB, "cidr_bytes": CIDR_FILE.stat().st_size,
    }


def load_baseline(path: Path, samples: int = DEFAULT_SAMPLES) -> dict[str, float]:
    def entries(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs) or any(not key.strip() for key in fields):
            raise ValueError("baseline keys must be unique and nonempty")
        return fields

    document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=entries)
    if not isinstance(document, dict) or document.keys() != {"metadata", "medians_ms"}:
        raise ValueError("legacy or invalid baseline, regenerate with --write-baseline")
    metadata = document["metadata"]
    expected = baseline_metadata(samples)
    if metadata != expected or any(type(metadata[key]) is not type(value) for key, value in expected.items()):
        raise ValueError("baseline metadata mismatch, use the same host, script, samples and fixtures")
    medians = document["medians_ms"]
    if not isinstance(medians, dict) or not medians or not all(map(positive, medians.values())):
        raise ValueError("baseline requires finite positive medians")
    return {name: float(value) for name, value in medians.items()}


def apply_baseline(result: Result, baseline: dict[str, float]) -> Result:
    if result.name not in baseline:
        raise ValueError(f"baseline is missing scenario: {result.name}")
    reference = baseline[result.name]
    if not positive(reference) or not positive(result.median_ms):
        raise ValueError("baseline and median must be finite positive numbers")
    delta = (result.median_ms - reference) / reference * 100
    if not math.isfinite(delta):
        raise ValueError("baseline delta must be finite")
    return replace(result, baseline_median_ms=reference, baseline_delta_percent=delta)


def require_temporary_path(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    roots = {Path("/tmp"), Path(os.environ.get("TMPDIR", "/tmp"))}
    if not any(resolved.is_relative_to(root.resolve()) for root in roots):
        raise ValueError("baseline files must stay under the system temporary directory")
    return resolved


def temporary_root() -> tempfile.TemporaryDirectory[str]:
    return tempfile.TemporaryDirectory(prefix="vaultwarden-audit-", dir=os.environ.get("TMPDIR", "/tmp"))


def cloudflare_ranges_from_config() -> tuple[str, str]:
    values = [
        line.split(maxsplit=1)[1]
        for line in CIDR_FILE.read_text(encoding="utf-8").splitlines()
        if line.startswith("client_ip ")
    ]
    ipv4 = [value for value in values if ipaddress.ip_network(value).version == 4]
    ipv6 = [value for value in values if ipaddress.ip_network(value).version == 6]
    if len(ipv4) < cloudflare_ranges.MIN_IPV4_RANGES or len(ipv6) < cloudflare_ranges.MIN_IPV6_RANGES:
        raise AssertionError("checked-in Cloudflare ranges no longer satisfy parser minimums")
    return "\n".join(ipv4) + "\n", "\n".join(ipv6) + "\n"


def benchmark_cidr(samples: int) -> Result:
    ipv4, ipv6 = cloudflare_ranges_from_config()
    expected = len(ipv4.splitlines()) + len(ipv6.splitlines())

    def parse() -> None:
        parsed = cloudflare_ranges._parse_range_list(ipv4, 4, "audit-ipv4")
        parsed += cloudflare_ranges._parse_range_list(ipv6, 6, "audit-ipv6")
        if len(parsed) != expected:
            raise AssertionError("CIDR parser lost a checked-in range")

    measured = measure(parse, samples)
    return summarize("Cloudflare CIDR parse", measured, 10.0, 32 * 1024**2)


def build_database(path: Path) -> None:
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE audit(id INTEGER PRIMARY KEY, payload BLOB NOT NULL)")
        rows = ((ROW_PAYLOAD,) for _ in range(FIXTURE_ROWS))
        connection.executemany("INSERT INTO audit(payload) VALUES (?)", rows)
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.execute("PRAGMA journal_mode=DELETE")


def benchmark_sqlite(samples: int) -> Result:
    with temporary_root() as temporary:
        root = Path(temporary)
        source = root / "source.sqlite3"
        backup = root / "backup.sqlite3"
        build_database(source)

        def run() -> None:
            with (
                closing(sqlite3.connect(source)) as source_connection,
                closing(sqlite3.connect(backup)) as target_connection,
            ):
                source_connection.backup(target_connection)
                integrity = target_connection.execute("PRAGMA integrity_check").fetchone()
                rows = target_connection.execute("SELECT count(*) FROM audit").fetchone()
            if integrity != ("ok",) or rows != (FIXTURE_ROWS,):
                raise AssertionError("SQLite backup or integrity check is incomplete")

        measured = measure(run, samples, cleanup=backup.unlink)
    return summarize("SQLite backup + integrity", measured, 1500.0, 64 * 1024**2)


def benchmark_isolated_restore(samples: int) -> Result:
    with temporary_root() as temporary:
        root = Path(temporary)
        source = root / "source.sqlite3"
        restore_root = root / "restore"
        build_database(source)

        def run() -> None:
            restore_root.mkdir()
            restored = restore_root / "db.sqlite3"
            shutil.copyfile(source, restored)
            with closing(sqlite3.connect(f"file:{restored}?mode=ro", uri=True)) as connection:
                integrity = connection.execute("PRAGMA integrity_check").fetchone()
                rows = connection.execute("SELECT count(*) FROM audit").fetchone()
            if integrity != ("ok",) or rows != (FIXTURE_ROWS,) or source.samefile(restored):
                raise AssertionError("isolated restore did not produce an independent database")

        measured = measure(run, samples, cleanup=lambda: shutil.rmtree(restore_root))
    return summarize("Isolated restore plan", measured, 1000.0, 64 * 1024**2)


def docker(*args: str, timeout: float = 30, check: bool = True) -> str:
    try:
        result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"docker {args[0]} exceeded {timeout}s") from None
    if check and result.returncode:
        raise RuntimeError(f"docker {args[0]} failed (exit {result.returncode})")
    return result.stdout.strip()


def parse_docker_memory(output: str) -> int:
    if not isinstance(output, str) or len(output.strip().splitlines()) != 1:
        raise ValueError("expected a single Docker memory value")
    usage = output.partition("/")[0].strip()
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)[ \t]*(B|KiB|MiB|GiB)", usage)
    if not match:
        raise ValueError("missing or malformed Docker memory value")
    scale = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
    amount = float(match[1]) if "." in match[1] else int(match[1])
    value = amount * scale[match[2]]
    if not positive(value) or not valid_bytes(int(value)):
        raise ValueError("out-of-range Docker memory value")
    return int(value)


# The private cgroup records the entire container lifetime through this read, including setup.
READ_PEAK = r"""
file=/sys/fs/cgroup/memory.peak
if [ ! -r "$file" ]; then
    file=/sys/fs/cgroup/memory/memory.max_usage_in_bytes
fi
read -r peak < "$file"
printf '%sB\n' "$peak"
"""


def container_samples(samples: int, run) -> list[Sample]:
    measured = []
    for _ in range(samples):
        name = f"vaultwarden-audit-{secrets.token_hex(6)}"
        options = (
            "run", "--pull=never", "--network=none", "--cgroupns=private", "--memory=256m", "--name", name,
        )
        try:
            measured.append(run(name, options))
        finally:
            docker("rm", "-fv", name, check=sys.exc_info()[0] is None)
    return measured


def benchmark_readiness(image: str, samples: int) -> Result:
    probe = r"""
until status=$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' --max-time 1 http://127.0.0.1:8080/alive) &&
      [ "$status" = 200 ]; do
    sleep 0.05
done
"""

    def run(name, options):
        started = time.perf_counter_ns()
        docker(
            *options, "--detach",
            "--env", "CADDY_DOMAINS=example.com",
            "--env", "DOMAIN=https://example.com",
            "--env", "SIGNUPS_ALLOWED=false",
            "--env", "I_REALLY_WANT_VOLATILE_STORAGE=true",
            "--env", f"ADMIN_TOKEN={'A' * 64}", image,
        )
        docker("exec", name, "sh", "-c", probe, timeout=15)
        elapsed = (time.perf_counter_ns() - started) / 1_000_000
        peak = docker("exec", name, "sh", "-ec", READ_PEAK)
        return Sample(elapsed, parse_docker_memory(peak))

    measured = container_samples(samples, run)
    return summarize("Container readiness", measured, 10_000.0, 192 * 1024**2, memory_source="cgroup")


def benchmark_log_trim(image: str, samples: int) -> Result:
    script = rf"""
log=/data/restic-logs/audit.log
mkdir -p /data/restic-logs
dd if=/dev/zero of="$log" bs=1024 count={LOG_KIB} 2>/dev/null
chown -R vaultwarden:vaultwarden /data
export RESTIC_LOG_MAX_BYTES=262144 RESTIC_LOG_DIR_MAX_BYTES=1048576 BACKUP_MAX_USAGE_PERCENT=100
export LC_ALL=C
TIMEFORMAT=%3R
exec 2>&1
time /restic.sh check-disk >/dev/null 2>&1
[ "$(wc -c < "$log")" -eq "$RESTIC_LOG_MAX_BYTES" ]
"""

    def run(_name, options):
        output = docker(*options, image, "/bin/bash", "-euc", script + READ_PEAK, timeout=60)
        fields = output.splitlines()
        if len(fields) != 2 or not re.fullmatch(r"[0-9]+\.[0-9]+", fields[0]):
            raise ValueError("missing or malformed log trim measurements")
        return Sample(float(fields[0]) * 1000, parse_docker_memory(fields[1]))

    measured = container_samples(samples, run)
    return summarize("Log truncation", measured, 3000.0, 192 * 1024**2, memory_source="cgroup")


def print_result(result: Result) -> None:
    baseline = "n/a" if result.baseline_median_ms is None else f"{result.baseline_median_ms:.3f}ms"
    delta = "n/a" if result.baseline_delta_percent is None else f"{result.baseline_delta_percent:+.1f}%"
    print(
        f"{result.name}: baseline={baseline} "
        f"median={result.median_ms:.3f}ms p95={result.p95_ms:.3f}ms "
        f"delta={delta} peak={result.peak_bytes}/"
        f"{result.peak_budget_bytes} memory_source={result.memory_source} "
        f"budget={result.budget_ms:.0f}ms {'PASS' if result.passed else 'FAIL'}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="Docker image built from this repository")
    parser.add_argument("--samples", type=int, default=DEFAULT_SAMPLES)
    baseline_group = parser.add_mutually_exclusive_group()
    baseline_group.add_argument("--baseline", type=Path, help="compare medians with a same-host JSON baseline")
    baseline_group.add_argument("--write-baseline", type=Path, help="write measured medians for a later comparison")
    args = parser.parse_args()
    if args.samples < 5:
        parser.error("--samples must be at least 5")
    try:
        baseline = load_baseline(require_temporary_path(args.baseline), args.samples) if args.baseline else None
        if args.write_baseline:
            args.write_baseline = require_temporary_path(args.write_baseline)
    except OSError:
        parser.error("cannot read baseline")
    except ValueError as error:
        parser.error(str(error))
    if not shutil.which("docker"):
        print("docker is required for black-box performance checks", file=sys.stderr)
        return 2
    print(f"host={platform.platform()} cpu_count={os.cpu_count()} samples={args.samples}")
    results = [
        benchmark_cidr(args.samples),
        benchmark_sqlite(args.samples),
        benchmark_isolated_restore(args.samples),
        benchmark_readiness(args.image, args.samples),
        benchmark_log_trim(args.image, args.samples),
    ]
    if baseline is not None:
        results = [apply_baseline(result, baseline) for result in results]
    for result in results:
        print_result(result)
    if not all(result.passed for result in results):
        return 1
    if args.write_baseline:
        medians = {result.name: result.median_ms for result in results}
        payload = {"metadata": baseline_metadata(args.samples), "medians_ms": medians}
        data = json.dumps(payload, indent=2, sort_keys=True, allow_nan=False)
        with tempfile.TemporaryDirectory(dir=args.write_baseline.parent) as temporary:
            staged = Path(temporary) / "medians.json"
            staged.write_text(data + "\n", encoding="utf-8")
            staged.replace(args.write_baseline)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, ValueError, AssertionError) as error:
        sys.exit(f"benchmark failed: {error}")
    except (OSError, sqlite3.Error) as error:
        sys.exit(f"benchmark failed: {type(error).__name__}")
