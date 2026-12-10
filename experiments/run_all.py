"""Run every experiment one after another and write results/SUMMARY.md.

Usage:  python experiments/run_all.py            # everything (~20 min)
        python experiments/run_all.py heartbeat authz   # only these

Experiments run sequentially on purpose: timing numbers must not be skewed by
another experiment competing for the same CPU.
"""

import json
import subprocess  # nosec B404
import sys
import time
from datetime import UTC, datetime

from lab import HERE, RESULTS

EXPERIMENTS = [
    ("heartbeat", []),
    ("watchdog_recovery", ["--profile", "fast", "--trials", "3"]),
    ("watchdog_recovery", ["--profile", "default", "--trials", "3"]),
    ("lease_fencing", []),
    ("delay_queue", []),
    ("leader_election", []),
    ("backpressure", []),
    ("postgres_restart", ["--runs", "3"]),
    ("ssrf_guard", []),
    ("pagination", []),
    ("authz", []),
    ("load_test", ["--profile", "realistic"]),
    ("load_test", ["--profile", "stress"]),
]

only = set(sys.argv[1:])
failed = []
for script, extra in EXPERIMENTS:
    if only and script not in only:
        continue
    t = time.monotonic()
    code = subprocess.call([sys.executable, str(HERE / f"{script}.py"), *extra], cwd=HERE)  # nosec B603
    print(f"--- {script} {' '.join(extra)}: {'ok' if code == 0 else 'FAILED'} in {time.monotonic() - t:.0f}s")
    if code:
        failed.append(script)

lines = ["# Experiment results", "",
         f"_Generated {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')} by `experiments/run_all.py`. "
         "Raw data: `results/*.json`._", "",
         "| Experiment | Proves | Checks | Key numbers |", "|---|---|---|---|"]
for f in sorted(RESULTS.glob("*.json")):
    d = json.loads(f.read_text(encoding="utf-8"))
    nums = "; ".join(f"{k} = {v['value']}{(' ' + v['unit']) if v['unit'] else ''}"
                     for k, v in d["numbers"].items() if not isinstance(v["value"], dict))
    # "before" snapshots (e.g. authz_before_timing_fix.json) carry a variant note
    # instead of the summary fields, so derive those from the checks.
    checks = d.get("checks", [])
    passed = d.get("checks_passed", sum(bool(c.get("pass")) for c in checks))
    total = d.get("checks_total", len(checks))
    ok = d.get("passed", passed == total)
    name = d["experiment"] + (f" ({f.stem})" if f.stem != d["experiment"] else "")
    lines.append(f"| `{name}` | {d.get('proves', d.get('variant', ''))} | {'✅' if ok else '❌'} "
                 f"{passed}/{total} | {nums} |")
(RESULTS / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
print(f"\nSummary: {RESULTS / 'SUMMARY.md'}")
sys.exit(1 if failed else 0)
