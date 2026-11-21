"""Muse live-usage collection, logging, and exhausted fallback rules."""

import json
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
COLLECT = REPO / "bin" / "muse-collect.py"
KST = timezone(timedelta(hours=9))

RESET_UTC = "2026-11-23T00:00:00Z"  # 2026-11-23 09:00 KST
BEFORE = "2026-11-21T07:20:00+09:00"
AFTER = "2026-11-23T09:00:00+09:00"
# Snapshot matching a live `muse usage --json` at 2026-11-22 08:33:01 KST.
ASOF_MS = 1795303981149
WINDOW_RESET_MS = 1795321091000
WEEKLY_RESET_MS = 1795392000000
NO_USAGE = {
    "allowance": None,
    "hint": "the server sent no usage data for this subscription; this can happen before your first use in a new window",
    "reason": "server_sent_no_usage",
    "schemaVersion": 1,
}
USAGE_OK = {
    "schemaVersion": 1,
    "allowance": {
        "tier": "Muse Code Everyday Usage",
        "weekly": {"usedPercent": 12.9, "resetsAtMs": WEEKLY_RESET_MS},
        "window": {"usedPercent": 0, "resetsAtMs": 1795100107000},
        "asOfMs": 1795074000000,
        "source": "mint",
    },
    "reason": None,
    "hint": None,
}
USAGE_NEAR_LIMIT = {
    "schemaVersion": 1,
    "allowance": {
        "tier": "Muse Code Everyday Usage",
        "window": {"usedPercent": 0, "resetsAtMs": WINDOW_RESET_MS},
        "weekly": {"usedPercent": 99, "resetsAtMs": WEEKLY_RESET_MS},
        "asOfMs": ASOF_MS,
        "source": "mint",
    },
    "reason": None,
    "hint": None,
}


def weekly_row(used=99, collected="2026-11-19T23:50:01+09:00", model="Muse Code Everyday Usage",
               reset=RESET_UTC, **extra):
    row = {
        "collected_at": collected,
        "service": "muse",
        "model": model,
        "period_start": None,
        "period_end": reset,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "cost_usd": None,
        "used_percent": used,
        "limit_type": "weekly",
        "reset_at": reset,
        "source": "muse-usage.sh",
    }
    row.update(extra)
    return row


def write_raw(directory: Path, name: str, rows: list) -> Path:
    path = directory / name
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def write_json(directory: Path, name: str, payload) -> Path:
    path = directory / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def write_executable(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def run_collect(raw: Path, now: str, usage: Path | None = None, env: dict | None = None,
                skip_warmup: bool = True) -> subprocess.CompletedProcess:
    cmd = [ "python3", str(COLLECT), "--raw-dir", str(raw), "--now", now ]
    if skip_warmup:
        cmd.append("--skip-warmup")
    if usage is not None:
        cmd.extend(["--usage-json", str(usage)])
    return subprocess.run(cmd, capture_output=True, text=True, env={**os.environ, **(env or {})})


def rows_from(proc: subprocess.CompletedProcess) -> list[dict]:
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


class MuseCollectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.raw = Path(self.tmp.name) / "raw"
        self.raw.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_live_usage_even_when_previous_weekly_is_99(self):
        write_raw(self.raw, "2026-11-19_2350_muse.jsonl", [
            weekly_row(99),
            {**weekly_row(99), "limit_type": "window", "used_percent": 65,
             "reset_at": "2026-11-19T14:55:07Z", "period_end": "2026-11-19T14:55:07Z"},
        ])
        warmup_flag = Path(self.tmp.name) / "warmup-ran"
        warmup = write_executable(Path(self.tmp.name), "warmup.sh", f"#!/bin/bash\necho ran > '{warmup_flag}'\n")
        usage = write_json(Path(self.tmp.name), "usage.json", USAGE_NEAR_LIMIT)
        env = {"MUSE_WARMUP_CMD": str(warmup)}
        proc = run_collect(self.raw, "2026-11-22T08:33:01+09:00", usage=usage, env=env, skip_warmup=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(warmup_flag.exists(), "warmup must stay off when live usage works")
        self.assertNotIn("exhausted", proc.stderr)
        rows = rows_from(proc)
        self.assertEqual([r["limit_type"] for r in rows], ["weekly", "window"])
        self.assertEqual(rows[0]["used_percent"], 99)
        self.assertEqual(rows[0]["reset_at"], RESET_UTC)
        self.assertEqual(rows[0]["period_end"], RESET_UTC)
        self.assertEqual(rows[0]["model"], "Muse Code Everyday Usage")
        self.assertEqual(rows[0]["source"], "muse-usage-json")
        self.assertEqual(rows[1]["used_percent"], 0)
        self.assertEqual(rows[1]["reset_at"], "2026-11-22T04:18:11Z")
        self.assertIn(
            "OK muse allowance=" + json.dumps(USAGE_NEAR_LIMIT["allowance"], ensure_ascii=False, separators=(",", ":")),
            proc.stderr,
        )
        self.assertIn(
            "OK muse window=0% reset=2026-11-22 13:18 KST(4h 45m 후) "
            "weekly=99% reset=2026-11-23 09:00 KST(1d 0h 후) source=muse-usage-json",
            proc.stderr,
        )

    def test_live_usage_is_preferred_over_previous_exhausted_record(self):
        write_raw(self.raw, "2026-11-21_0710_muse.jsonl", [
            weekly_row(100, collected="2026-11-21T07:10:01+09:00", source="muse-exhausted", status="exhausted"),
        ])
        usage = write_json(Path(self.tmp.name), "usage.json", USAGE_NEAR_LIMIT)
        proc = run_collect(self.raw, "2026-11-22T08:33:01+09:00", usage=usage)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = rows_from(proc)
        self.assertEqual([r["used_percent"] for r in rows], [99, 0])
        self.assertNotIn("exhausted", proc.stderr)

    def test_after_weekly_reset_records_fresh_usage_without_warmup(self):
        write_raw(self.raw, "2026-11-19_2350_muse.jsonl", [weekly_row(99)])
        usage = write_json(Path(self.tmp.name), "usage.json", USAGE_OK)
        warmup_flag = Path(self.tmp.name) / "warmup-ran"
        warmup = write_executable(Path(self.tmp.name), "warmup.sh", f"#!/bin/bash\necho ran > '{warmup_flag}'\n")
        env = {"MUSE_WARMUP_CMD": str(warmup)}
        proc = run_collect(self.raw, AFTER, usage=usage, env=env, skip_warmup=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse(warmup_flag.exists(), "warmup is not needed for muse usage --json")
        self.assertNotIn("exhausted", proc.stderr)
        rows = rows_from(proc)
        self.assertEqual([r["limit_type"] for r in rows], ["weekly", "window"])
        self.assertEqual(rows[0]["used_percent"], 12)
        self.assertEqual(rows[0]["source"], "muse-usage-json")
        self.assertEqual(rows[0]["reset_at"], "2026-11-23T00:00:00Z")
        self.assertEqual(rows[1]["used_percent"], 0)
        self.assertIn("OK muse allowance=", proc.stderr)
        self.assertIn("window=0%", proc.stderr)
        self.assertIn("weekly=12%", proc.stderr)
        self.assertIn("source=muse-usage-json", proc.stderr)

    def test_unexpected_no_usage_is_a_failure_with_reason(self):
        write_raw(self.raw, "2026-11-19_1850_muse.jsonl", [weekly_row(50)])
        usage = write_json(Path(self.tmp.name), "usage.json", NO_USAGE)
        proc = run_collect(self.raw, BEFORE, usage=usage)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")
        self.assertIn("server_sent_no_usage", proc.stderr)
        self.assertIn("the server sent no usage data", proc.stderr)
        self.assertNotIn("OK muse exhausted", proc.stderr)

    def test_no_last_reading_and_no_usage_is_a_failure(self):
        usage = write_json(Path(self.tmp.name), "usage.json", NO_USAGE)
        proc = run_collect(self.raw, BEFORE, usage=usage)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("server_sent_no_usage", proc.stderr)

    def test_no_usage_falls_back_to_exhausted_only_when_weekly_was_99(self):
        write_raw(self.raw, "2026-11-19_2350_muse.jsonl", [weekly_row(98)])
        usage = write_json(Path(self.tmp.name), "usage.json", NO_USAGE)
        proc = run_collect(self.raw, BEFORE, usage=usage)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("server_sent_no_usage", proc.stderr)

        write_raw(self.raw, "2026-11-19_2350_muse.jsonl", [weekly_row(99)])
        proc = run_collect(self.raw, BEFORE, usage=usage)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK muse exhausted until 2026-11-23 09:00 KST", proc.stderr)
        self.assertIn("weekly=100%", proc.stderr)
        self.assertIn("source=muse-exhausted", proc.stderr)
        self.assertIn("reason=server_sent_no_usage", proc.stderr)
        row = rows_from(proc)[0]
        self.assertEqual(row["used_percent"], 100)
        self.assertEqual(row["source"], "muse-exhausted")
        self.assertEqual(row["status"], "exhausted")

    def test_falls_back_to_muse_usage_script_when_json_cli_fails(self):
        fail = write_executable(Path(self.tmp.name), "fail.sh", "#!/bin/bash\necho cli failed >&2\nexit 1\n")
        usage = write_json(Path(self.tmp.name), "usage.json", USAGE_NEAR_LIMIT)
        ok = write_executable(
            Path(self.tmp.name), "ok.sh",
            f"#!/bin/bash\ncat '{usage}'\n",
        )
        env = {"MUSE_USAGE_JSON_CMD": str(fail), "MUSE_USAGE_CMD": str(ok)}
        proc = run_collect(self.raw, "2026-11-22T08:33:01+09:00", env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rows = rows_from(proc)
        self.assertEqual([r["source"] for r in rows], ["muse-usage.sh", "muse-usage.sh"])
        self.assertEqual([r["used_percent"] for r in rows], [99, 0])
        self.assertIn("source=muse-usage.sh", proc.stderr)
        self.assertIn("OK muse allowance=", proc.stderr)
        self.assertIn("window=0% reset=2026-11-22 13:18 KST(4h 45m 후)", proc.stderr)


class CollectAllRunTests(unittest.TestCase):
    """collect-all.sh run() should surface muse stderr on OK and propagate FAIL."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.raw = self.root / "raw"
        self.raw.mkdir()
        write_raw(self.raw, "2026-11-19_2350_muse.jsonl", [weekly_row(99)])

    def tearDown(self):
        self.tmp.cleanup()

    def _run_only_muse(self):
        env = {
            **os.environ,
            "TOKEN_USAGE_RAW": str(self.raw),
            "PATH": str(HERE) + ":" + os.environ.get("PATH", ""),
            "HOME": self.root.as_posix(),
        }
        script = r'''
set -u
R="$TOKEN_USAGE_RAW"
ts=$(date +%Y-%m-%d_%H%M)
HERE="''' + str(REPO / "bin") + r'''"
run(){
  name=$1; shift
  out=$R/${ts}_$name.jsonl
  if "$@" > $out.tmp 2>$out.err && [ -s $out.tmp ]; then
    mv $out.tmp $out
    echo "OK $out"
    if [ -s $out.err ]; then cat "$out.err"; fi
    rm -f $out.err
    return 0
  else
    rm -f $out.tmp
    echo "FAIL $name: $(head -c 300 $out.err)"
    rm -f $out.err
    return 1
  fi
}
muse(){ python3 "$HERE/muse-collect.py" --raw-dir "$R" --now "2026-11-22T08:33:01+09:00" "$@"; }
'''
        return script, env

    def test_run_logs_live_usage_ok_and_exits_zero(self):
        usage = write_json(self.root, "usage.json", USAGE_NEAR_LIMIT)
        script, env = self._run_only_muse()
        proc = subprocess.run(
            ["bash", "-c", script + f'run muse muse --usage-json "{usage}"; echo rc=$?'],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK muse window=0% reset=2026-11-22 13:18 KST(4h 45m 후)", proc.stdout)
        self.assertIn("weekly=99% reset=2026-11-23 09:00 KST(1d 0h 후) source=muse-usage-json", proc.stdout)
        self.assertIn("OK muse allowance=", proc.stdout)
        self.assertRegex(proc.stdout, r"OK .*/\d{4}-\d{2}-\d{2}_\d{4}_muse\.jsonl")
        files = list(self.raw.glob("*_muse.jsonl"))
        new_files = [p for p in files if p.name != "2026-11-19_2350_muse.jsonl"]
        self.assertEqual(len(new_files), 1)
        written = [json.loads(l) for l in new_files[0].read_text().splitlines() if l.strip()]
        self.assertEqual([r["limit_type"] for r in written], ["weekly", "window"])
        self.assertEqual([r["used_percent"] for r in written], [99, 0])
        self.assertNotIn("rc=1", proc.stdout)
        self.assertIn("rc=0", proc.stdout)

    def test_run_fail_is_nonzero_and_includes_reason(self):
        write_raw(self.raw, "2026-11-19_2350_muse.jsonl", [weekly_row(40)])
        usage = write_json(self.root, "usage.json", NO_USAGE)
        script, env = self._run_only_muse()
        proc = subprocess.run(
            ["bash", "-c", script + f'run muse muse --usage-json "{usage}"; echo rc=$?'],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(proc.returncode, 0)  # echo keeps the shell at 0
        self.assertIn("FAIL muse: server_sent_no_usage", proc.stdout)
        self.assertIn("rc=1", proc.stdout)
        new_files = [p for p in self.raw.glob("*_muse.jsonl") if p.name != "2026-11-19_2350_muse.jsonl"]
        self.assertEqual(new_files, [])


if __name__ == "__main__":
    unittest.main()
