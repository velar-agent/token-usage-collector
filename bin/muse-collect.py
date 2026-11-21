#!/usr/bin/env python3
"""Collect Muse subscription usage as JSONL on stdout.

Always try to read live usage first, preferring `muse usage --json` and
falling back to `muse-usage.sh --json`. Weekly and window rows are built
from that JSON. If the live read fails and the last successful Muse weekly
reading was >= 99% with a reset still in the future, emit a weekly 100%
`muse-exhausted` record instead of failing.

On success, log the raw allowance JSON and a human-readable summary
(window/weekly percents, KST reset times, time remaining) to stderr.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shlex
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
HERE = Path(__file__).resolve().parent
DEFAULT_RAW = Path(os.environ.get("TOKEN_USAGE_RAW", "/workspace/token-usage/raw"))
USAGE_SCRIPT = Path(os.environ.get("MUSE_USAGE_CMD", "/workspace/agent-scripts/muse-usage.sh"))
DEFAULT_USAGE_JSON_CMD = "muse usage --json"
WARMUP = HERE / "muse-tui-warmup.py"
EXHAUSTED_MIN = 99
SOURCE_JSON = "muse-usage-json"
SOURCE_SCRIPT = "muse-usage.sh"
SOURCE_EXHAUSTED = "muse-exhausted"


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def format_reset_kst(value: str) -> str:
    moment = parse_iso(value).astimezone(KST).replace(microsecond=0)
    return moment.strftime("%Y-%m-%d %H:%M KST")


def to_utc_z(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def asof_datetime(payload: dict | None, fallback: datetime) -> datetime:
    if not isinstance(payload, dict):
        return fallback
    allowance = payload.get("allowance") if isinstance(payload.get("allowance"), dict) else payload
    if not isinstance(allowance, dict):
        return fallback
    as_of = allowance.get("asOfMs")
    if isinstance(as_of, bool) or not isinstance(as_of, (int, float)):
        return fallback
    return datetime.fromtimestamp(as_of / 1000, tz=timezone.utc)


def format_remaining(reset: datetime, now: datetime) -> str:
    seconds = int((reset - now).total_seconds())
    if seconds <= 0:
        return "지남"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h 후"
    if hours > 0:
        return f"{hours}h {minutes}m 후"
    return f"{minutes}m 후"


def last_weekly(raw_dir: Path) -> dict | None:
    """Newest weekly Muse row in raw `*_muse.jsonl` files, or None."""
    files = sorted(raw_dir.glob("*_muse.jsonl"), reverse=True)
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        weekly = None
        for line in lines:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("service") != "muse":
                continue
            if (row.get("limit_type") or "weekly") != "weekly":
                continue
            if row.get("used_percent") is None or not row.get("reset_at"):
                continue
            weekly = row
        if weekly is not None:
            return weekly
    return None


def is_exhausted(last: dict | None, now: datetime) -> bool:
    if not last:
        return False
    try:
        used = float(last["used_percent"])
        reset = parse_iso(str(last["reset_at"]))
    except (KeyError, TypeError, ValueError):
        return False
    if used < EXHAUSTED_MIN:
        return False
    if now.tzinfo is None:
        now = now.replace(tzinfo=KST)
    return now < reset


def exhausted_record(last: dict, collected_at: str) -> dict:
    reset_at = last["reset_at"]
    return {
        "collected_at": collected_at,
        "service": "muse",
        "model": last.get("model") or "muse",
        "period_start": None,
        "period_end": reset_at,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "cost_usd": None,
        "used_percent": 100,
        "limit_type": "weekly",
        "reset_at": reset_at,
        "source": SOURCE_EXHAUSTED,
        "status": "exhausted",
    }


def allowance_records(payload: dict, collected_at: str, source: str) -> list[dict]:
    allowance = payload.get("allowance")
    if not isinstance(allowance, dict):
        return []
    tier = allowance.get("tier") or "muse"
    rows = []
    for key in ("weekly", "window"):
        limit = allowance.get(key)
        if not isinstance(limit, dict) or limit.get("usedPercent") is None:
            continue
        used = limit["usedPercent"]
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        resets = limit.get("resetsAtMs")
        if isinstance(resets, bool) or not isinstance(resets, (int, float)):
            continue
        stamp = to_utc_z(resets)
        rows.append({
            "collected_at": collected_at,
            "service": "muse",
            "model": tier,
            "period_start": None,
            "period_end": stamp,
            "input_tokens": None,
            "output_tokens": None,
            "total_tokens": None,
            "cost_usd": None,
            "used_percent": math.floor(used),
            "limit_type": key,
            "reset_at": stamp,
            "source": source,
        })
    return rows


def no_usage_message(payload: dict | None, fallback: str = "") -> str:
    if not isinstance(payload, dict):
        return fallback or "no Muse usage data"
    reason = str(payload.get("reason") or "").strip()
    hint = str(payload.get("hint") or "").strip()
    if reason and hint:
        return f"{reason}; {hint}"
    return reason or hint or fallback or "no Muse usage data"


def emit(rows: list[dict]) -> None:
    for row in rows:
        print(json.dumps(row, ensure_ascii=False, separators=(",", ":")))


def log(message: str) -> None:
    print(message, file=sys.stderr)


def log_success(payload: dict, rows: list[dict], now: datetime, source: str) -> None:
    allowance = payload.get("allowance") if isinstance(payload, dict) else None
    if isinstance(allowance, dict):
        log("OK muse allowance=" + json.dumps(allowance, ensure_ascii=False, separators=(",", ":")))
    as_of = asof_datetime(payload, now)
    parts = []
    by_type = {row.get("limit_type"): row for row in rows}
    for key in ("window", "weekly"):
        row = by_type.get(key)
        if not row or row.get("used_percent") is None or not row.get("reset_at"):
            continue
        try:
            reset = parse_iso(str(row["reset_at"]))
            reset_text = format_reset_kst(str(row["reset_at"]))
            remaining = format_remaining(reset, as_of)
        except (TypeError, ValueError):
            continue
        parts.append(f"{key}={int(row['used_percent'])}% reset={reset_text}({remaining})")
    summary = " ".join(parts)
    if summary:
        log(f"OK muse {summary} source={source}")
    else:
        log(f"OK muse source={source}")


def log_exhausted_fallback(last: dict, reason: str) -> None:
    reset_text = format_reset_kst(last["reset_at"])
    detail = reason.strip() or "live usage read failed"
    log(f"OK muse exhausted until {reset_text} weekly=100% source={SOURCE_EXHAUSTED} reason={detail}")


def command_argv(value: str) -> list[str]:
    return shlex.split(value)


def run_usage_command(argv: list[str]) -> tuple[int, dict | None, str]:
    try:
        proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=60)
    except FileNotFoundError:
        return 1, None, f"{argv[0]} was not found in PATH."
    except subprocess.TimeoutExpired:
        return 1, None, "muse usage timed out"
    err = (proc.stderr or "").strip()
    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        return proc.returncode, None, err or f"Could not get Muse usage (exit {proc.returncode})."
    if not out:
        return 1, None, err or "muse usage returned no output"
    try:
        return 0, json.loads(out), err
    except json.JSONDecodeError as exc:
        return 1, None, err or f"invalid Muse usage JSON: {exc}"


def parse_usage_file(path: Path) -> tuple[int, dict | None, str]:
    text = path.read_text(encoding="utf-8")
    try:
        return 0, json.loads(text), ""
    except json.JSONDecodeError as err:
        return 1, None, f"invalid Muse usage JSON: {err}"


def usage_script_argv() -> list[str]:
    cmd = os.environ.get("MUSE_USAGE_CMD", str(USAGE_SCRIPT))
    argv = command_argv(cmd) if " " in cmd else [cmd]
    if argv and Path(argv[0]).name == "muse-usage.sh" and argv[-1] != "--json":
        argv = argv + ["--json"]
    return argv


def read_usage(usage_json: Path | None) -> tuple[int, dict | None, str, str]:
    """Return (exit_code, parsed_json_or_None, stderr_text, source)."""
    if usage_json is not None:
        status, payload, err = parse_usage_file(usage_json)
        return status, payload, err, SOURCE_JSON

    errors: list[str] = []
    json_cmd = os.environ.get("MUSE_USAGE_JSON_CMD", DEFAULT_USAGE_JSON_CMD)
    status, payload, err = run_usage_command(command_argv(json_cmd))
    if status == 0 and payload is not None:
        return 0, payload, err, SOURCE_JSON
    if err:
        errors.append(err)

    status, payload, err = run_usage_command(usage_script_argv())
    if status == 0 and payload is not None:
        return 0, payload, err, SOURCE_SCRIPT
    if err:
        errors.append(err)
    return 1, None, " | ".join(errors) or "Could not get Muse usage.", SOURCE_JSON


def run_warmup() -> None:
    cmd = os.environ.get("MUSE_WARMUP_CMD")
    if cmd:
        argv = command_argv(cmd)
    else:
        argv = [sys.executable, str(WARMUP), "10"]
    try:
        subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        pass


def collect(raw_dir: Path, now: datetime, skip_warmup: bool, usage_json: Path | None) -> int:
    collected_at = now.astimezone(KST).isoformat(timespec="seconds")
    # Live usage works without a TUI warmup; skip it unless explicitly forced.
    if not skip_warmup and os.environ.get("MUSE_FORCE_WARMUP") == "1":
        run_warmup()

    status, payload, err, source = read_usage(usage_json)
    if status == 0 and payload is not None:
        rows = allowance_records(payload, collected_at, source)
        if rows:
            emit(rows)
            log_success(payload, rows, now, source)
            return 0
        message = no_usage_message(payload)
    else:
        message = err or "Could not get Muse usage."

    last = last_weekly(raw_dir)
    if is_exhausted(last, now):
        emit([exhausted_record(last, collected_at)])
        log_exhausted_fallback(last, message)
        return 0

    log(message)
    return 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Collect Muse usage as JSONL on stdout.")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW,
                        help="Directory of raw *_muse.jsonl files")
    parser.add_argument("--now", help="Collection time (ISO 8601). Default: now in Asia/Seoul")
    parser.add_argument("--skip-warmup", action="store_true",
                        help="Do not open the Muse TUI (kept for compatibility; warmup is off by default)")
    parser.add_argument("--usage-json", type=Path,
                        help="Read muse usage JSON from a file instead of calling muse usage --json")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.now:
        now = parse_iso(args.now)
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
    else:
        now = datetime.now(KST)
    skip = args.skip_warmup or os.environ.get("MUSE_SKIP_WARMUP") == "1" or os.environ.get("MUSE_FORCE_WARMUP") != "1"
    return collect(args.raw_dir, now, skip, args.usage_json)


if __name__ == "__main__":
    sys.exit(main())
