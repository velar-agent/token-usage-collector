"""bin/openai-credits-collect.sh 와 collect-all.sh 의 SKIP 처리를 검사해요.

실제 OpenAI API·실제 키는 쓰지 않아요. 임시 디렉터리에 가짜 openai-billing-credit-grants.sh 를 만들고
AGENT_SCRIPTS_DIR 로 가리켜요. collect-all.sh 는 통째로 실행하지 않고 run() 함수만 떼어 내 검사해요.
"""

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
COLLECT = REPO / "bin" / "openai-credits-collect.sh"
COLLECT_ALL = REPO / "bin" / "collect-all.sh"
NOW = "2026-12-03T16:05:01+09:00"
FAKE_KEY = "sess-FAKEtestKEY0123456789abcdefXYZ"
KST = timezone(timedelta(hours=9))

# expires_at 은 agent-scripts --summary 처럼 expires 와 같은 날의 +09:00 시각이에요.
# 가장 이른 Available 만료는 2027-01-31T08:44:47+09:00 이에요(자정이 아니에요).
SUMMARY_OK = {
    "total": {"used_usd": 61.7, "granted_usd": 250.0, "used_percent": 24.68},
    "grants": [
        {"received": "2026-11-20", "state": "Pending", "expires": "2026-12-01",
         "expires_at": "2026-12-01T10:00:00+09:00",
         "used_usd": 0.0, "granted_usd": 100.0, "used_percent": 0.0},
        {"received": "2026-11-15", "state": "Available", "expires": "2027-03-01",
         "expires_at": "2027-03-01T15:30:00+09:00",
         "used_usd": 11.7, "granted_usd": 100.0, "used_percent": 11.7},
        {"received": "2026-10-01", "state": "Available", "expires": "2027-01-31",
         "expires_at": "2027-01-31T08:44:47+09:00",
         "used_usd": 0.0, "granted_usd": 50.0, "used_percent": 0.0},
        {"received": "2026-09-01", "state": "Inactive", "expires": "2026-12-05",
         "expires_at": "2026-12-05T23:59:59+09:00",
         "used_usd": 50.0, "granted_usd": 50.0, "used_percent": 100.0},
        {"received": "2026-06-01", "state": "Expired", "expires": "2026-09-01",
         "expires_at": "2026-09-01T00:00:01+09:00",
         "used_usd": 0.0, "granted_usd": 50.0, "used_percent": 0.0},
    ],
}


def summary_with(*grants):
    """SUMMARY_OK 의 total 에 주어진 grants 만 붙여요. 수집기는 grants 의 state·expires·expires_at 만 봐요."""
    return {"total": SUMMARY_OK["total"], "grants": list(grants)}


def log_raw_kst(value):
    """bin/log_raw.py 의 kst() 한 줄을 옮겨 왔어요(log_raw.py 는 대시보드로 전송까지 해서 import 하지 않아요)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(KST).replace(microsecond=0).isoformat()


# 받은 인자를 한 줄에 하나씩, stdin 이 터미널인지를 기록하고, --summary 일 때 테스트가 지정한 JSON을 내요.
FAKE_SCRIPT = r"""#!/usr/bin/env bash
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
printf '%s\n' "$@" > "$here/calls.args"
if [ -t 0 ]; then echo tty > "$here/calls.stdin"; else echo notty > "$here/calls.stdin"; fi
echo called >> "$here/calls.log"
if [ -f "$here/fake.stderr" ]; then cat "$here/fake.stderr" >&2; fi
code=$(cat "$here/fake.exit" 2>/dev/null || echo 0)
if [ "$code" != 0 ]; then exit "$code"; fi
if [ "${1:-}" = "--summary" ]; then cat "$here/fake.summary.json"; else echo '{"raw":true}'; fi
"""

EXPECTED_KEYS = [
    "collected_at", "service", "model", "period_start", "period_end",
    "input_tokens", "output_tokens", "total_tokens", "cost_usd",
    "used_percent", "limit_type", "reset_at", "source",
    "used_usd", "granted_usd", "next_expires",
]


class OpenAICreditsCollectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.script = self.dir / "openai-billing-credit-grants.sh"
        self.script.write_text(FAKE_SCRIPT)
        self.script.chmod(0o755)
        self.set_summary(SUMMARY_OK)

    def set_summary(self, obj):
        (self.dir / "fake.summary.json").write_text(json.dumps(obj, indent=2))

    def write_env(self, text):
        env_file = self.dir / ".env"
        env_file.write_text(text)
        env_file.chmod(0o600)

    def run_collect(self, env_key=None, **extra_env):
        env = {k: v for k, v in os.environ.items()
               if k not in ("OPENAI_SESSION_KEY", "OPENAI_ORG_ID")}
        env["AGENT_SCRIPTS_DIR"] = str(self.dir)
        env["NOW"] = NOW
        env.update(extra_env)
        if env_key is not None:
            env["OPENAI_SESSION_KEY"] = env_key
        proc = subprocess.run([str(COLLECT)], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
        # (7) 가짜 키는 어떤 경우에도 출력에 나오면 안 돼요.
        self.assertNotIn(FAKE_KEY, proc.stdout)
        self.assertNotIn(FAKE_KEY, proc.stderr)
        return proc

    def collect_record(self, summary, **extra_env):
        self.set_summary(summary)
        proc = self.run_collect(env_key=FAKE_KEY, **extra_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def called(self):
        return (self.dir / "calls.log").exists()

    def assert_skip(self, proc):
        self.assertEqual(proc.returncode, 78, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("skipping OpenAI credits", proc.stderr)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)

    # (1)
    def test_summary_becomes_one_record(self):
        proc = self.run_collect(env_key=FAKE_KEY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1)
        rec = json.loads(lines[0])
        self.assertEqual(list(rec), EXPECTED_KEYS)
        self.assertEqual(rec, {
            "collected_at": NOW, "service": "openai", "model": "Platform credit grants",
            "period_start": None, "period_end": None,
            "input_tokens": None, "output_tokens": None, "total_tokens": None, "cost_usd": None,
            "used_percent": 24.68, "limit_type": "credit", "reset_at": "2027-01-31T08:44:47+09:00",
            "source": "openai-billing-credit-grants.sh",
            "used_usd": 61.7, "granted_usd": 250.0, "next_expires": "2027-01-31",
        })
        self.assertIn('"used_percent":24.68', lines[0])  # 반올림하지 않은 숫자 그대로
        # log_raw.py 의 kst() 를 거쳐도 그대로예요.
        self.assertEqual(log_raw_kst(rec["reset_at"]), rec["reset_at"])
        self.assertEqual((self.dir / "calls.args").read_text(), "--summary\n")
        self.assertEqual((self.dir / "calls.stdin").read_text().strip(), "notty")

    def test_next_expires_null_without_available_expiry(self):
        summary = json.loads(json.dumps(SUMMARY_OK))
        for g in summary["grants"]:
            if g["state"] == "Available":
                g["expires"] = None
                g["expires_at"] = None
        self.set_summary(summary)
        proc = self.run_collect(env_key=FAKE_KEY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rec = json.loads(proc.stdout)
        self.assertIsNone(rec["next_expires"])
        self.assertIsNone(rec["reset_at"])

    # (a) expires_at 의 실제 시각을 그대로 써요. 자정으로 내리지 않아요.
    def test_reset_at_keeps_full_expiry_time(self):
        rec = self.collect_record(summary_with(
            {"state": "Available", "expires": "2026-12-13", "expires_at": "2026-12-13T08:44:47+09:00"}))
        self.assertEqual(rec["reset_at"], "2026-12-13T08:44:47+09:00")
        self.assertEqual(rec["next_expires"], "2026-12-13")
        self.assertEqual(log_raw_kst(rec["reset_at"]), rec["reset_at"])

    # (b) expires_at 이 없는 구버전 --summary 는 expires 날짜의 00:00:00+09:00 으로 폴백해요.
    def test_reset_at_falls_back_to_midnight_without_expires_at(self):
        summary = json.loads(json.dumps(SUMMARY_OK))
        for g in summary["grants"]:
            del g["expires_at"]
        rec = self.collect_record(summary)
        self.assertEqual(rec["reset_at"], "2027-01-31T00:00:00+09:00")
        self.assertEqual(rec["next_expires"], "2027-01-31")
        self.assertEqual(log_raw_kst(rec["reset_at"]), rec["reset_at"])

    # (c) Pending/Inactive/Expired 의 더 이른 만료는 무시하고 Available 만 봐요.
    def test_reset_at_ignores_earlier_expiry_of_other_states(self):
        rec = self.collect_record(summary_with(
            {"state": "Pending", "expires": "2026-12-04", "expires_at": "2026-12-04T01:00:00+09:00"},
            {"state": "Available", "expires": "2027-03-01", "expires_at": "2027-03-01T15:30:00+09:00"},
            {"state": "Inactive", "expires": "2026-12-05", "expires_at": "2026-12-05T02:00:00+09:00"},
            {"state": "Available", "expires": "2027-02-01", "expires_at": "2027-02-01T12:34:56+09:00"},
            {"state": "Expired", "expires": "2026-11-30", "expires_at": "2026-11-30T03:00:00+09:00"},
        ))
        self.assertEqual(rec["reset_at"], "2027-02-01T12:34:56+09:00")
        self.assertEqual(rec["next_expires"], "2027-02-01")

    # (d) 유닉스 초(소수 포함)도 +09:00 ISO 로 바꾸고, ISO 문자열과 섞여 있어도 가장 이른 시각을 골라요.
    #     1797119087 은 2026-12-12T23:44:47Z 라서 UTC 로 포맷하면 하루 이른 23:44:47 이 나와요.
    #     box 는 Asia/Seoul 이라 시스템 시간대를 바꿔 가며 확인해요.
    def test_unix_expires_at_becomes_kst_iso(self):
        for expires_at in (1797119087, 1797119087.75):
            for time_zone in ("UTC0", "EST5", "KST-9"):
                with self.subTest(expires_at=expires_at, time_zone=time_zone):
                    rec = self.collect_record(summary_with(
                        {"state": "Available", "expires": "2027-01-31",
                         "expires_at": "2027-01-31T08:44:47+09:00"},
                        {"state": "Available", "expires": "2026-12-13", "expires_at": expires_at},
                    ), TZ=time_zone)
                    self.assertEqual(rec["reset_at"], "2026-12-13T08:44:47+09:00")
                    self.assertEqual(rec["next_expires"], "2026-12-13")
                    self.assertEqual(log_raw_kst(rec["reset_at"]), rec["reset_at"])

    def test_invalid_available_expiry_is_failure(self):
        # log_raw.py 가 읽지 못하는 reset_at 을 raw 에 남기지 않도록, Available 건의 만료 형식이 이상하면 실패예요.
        cases = {
            "UTC Z": {"expires": "2027-01-31", "expires_at": "2027-01-30T23:44:47Z"},
            "fractional seconds": {"expires": "2027-01-31", "expires_at": "2027-01-31T08:44:47.5+09:00"},
            "date only": {"expires": "2027-01-31", "expires_at": "2027-01-31"},
            "empty string": {"expires": "2027-01-31", "expires_at": ""},
            "boolean": {"expires": "2027-01-31", "expires_at": True},
            "five-digit year": {"expires": "2027-01-31", "expires_at": 1e12},
            "malformed legacy expires": {"expires": "2027/01/31"},
        }
        for label, fields in cases.items():
            with self.subTest(label):
                self.set_summary(summary_with({"state": "Available", **fields}))
                proc = self.run_collect(env_key=FAKE_KEY)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("invalid expiry on an Available grant", proc.stderr)
                self.assertNotIn("skipping", proc.stderr)
                self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
        with self.subTest("other states are not checked"):
            rec = self.collect_record(summary_with(
                {"state": "Pending", "expires": "soon", "expires_at": "soon"},
                {"state": "Expired", "expires_at": True},
                {"state": "Available", "expires": "2027-01-31", "expires_at": "2027-01-31T08:44:47+09:00"},
            ))
            self.assertEqual(rec["reset_at"], "2027-01-31T08:44:47+09:00")

    # (2)
    def test_missing_key_skips(self):
        cases = {
            "no env, no .env": None,
            "empty assignment": "OPENAI_SESSION_KEY=\nOPENAI_ORG_ID=org-test\n",
            "empty quoted assignment": 'OPENAI_SESSION_KEY=""\n',
            "commented out only": f"# OPENAI_SESSION_KEY={FAKE_KEY}\n#export OPENAI_SESSION_KEY={FAKE_KEY}\n",
            "comment as value": "OPENAI_SESSION_KEY=   # paste here\n",
        }
        for label, env_text in cases.items():
            with self.subTest(label):
                env_file = self.dir / ".env"
                if env_file.exists():
                    env_file.unlink()
                if env_text is not None:
                    self.write_env(env_text)
                proc = self.run_collect()
                self.assert_skip(proc)
                self.assertIn("OPENAI_SESSION_KEY not set", proc.stderr)
                self.assertFalse(self.called())

    def test_exported_empty_key_skips_even_with_env_file(self):
        # 원 스크립트처럼 정의된 환경변수가 .env 보다 우선해요.
        self.write_env(f"OPENAI_SESSION_KEY={FAKE_KEY}\n")
        proc = self.run_collect(env_key="")
        self.assert_skip(proc)
        self.assertFalse(self.called())

    # (3)
    def test_key_from_environment_only(self):
        proc = self.run_collect(env_key=FAKE_KEY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(self.called())
        self.assertEqual(json.loads(proc.stdout)["service"], "openai")

    def test_key_from_env_file_only(self):
        for text in (f"OPENAI_SESSION_KEY={FAKE_KEY}\n",
                     f"  export OPENAI_SESSION_KEY = '{FAKE_KEY}'  # note\n",
                     f'OPENAI_ORG_ID=org-test\nOPENAI_SESSION_KEY="{FAKE_KEY}"\n'):
            with self.subTest(text=text.replace(FAKE_KEY, "<key>")):
                log = self.dir / "calls.log"
                if log.exists():
                    log.unlink()
                self.write_env(text)
                proc = self.run_collect()
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(self.called())
                self.assertEqual(len(proc.stdout.splitlines()), 1)

    # (4)
    def test_missing_or_non_executable_script_skips(self):
        self.script.chmod(0o644)
        proc = self.run_collect(env_key=FAKE_KEY)
        self.assert_skip(proc)
        self.assertIn("not found or not executable", proc.stderr)
        self.script.unlink()
        proc = self.run_collect(env_key=FAKE_KEY)
        self.assert_skip(proc)
        self.assertFalse(self.called())

    # (5)
    def test_null_total_skips(self):
        self.set_summary({"total": None, "grants": []})
        proc = self.run_collect(env_key=FAKE_KEY)
        self.assert_skip(proc)
        self.assertIn("total is null", proc.stderr)
        self.assertTrue(self.called())

    def test_malformed_total_is_failure(self):
        # total 이 null 이 아닌데 모양이 이상하면 건너뛰지 않고 실패예요.
        cases = {
            "used_percent null": {"used_usd": 1.0, "granted_usd": 10.0, "used_percent": None},
            "used_percent string": {"used_usd": 1.0, "granted_usd": 10.0, "used_percent": "10.0"},
            "used_percent missing": {"used_usd": 1.0, "granted_usd": 10.0},
            "total number": 12.5,
            "total array": [24.68],
            "total string": "24.68",
        }
        for label, total in cases.items():
            with self.subTest(label):
                log = self.dir / "calls.log"
                if log.exists():
                    log.unlink()
                self.set_summary({"total": total, "grants": []})
                proc = self.run_collect(env_key=FAKE_KEY)
                self.assertEqual(proc.returncode, 1, proc.stderr)
                self.assertEqual(proc.stdout, "")
                self.assertIn("used_percent is missing or not a number", proc.stderr)
                self.assertNotIn("skipping", proc.stderr)
                self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)
                self.assertTrue(self.called())

    # (6)
    def test_lookup_failure_is_failure(self):
        msg = ("Error: OpenAI returned HTTP 401 (invalid_api_key). "
               "Refresh the Credit grants page and use its current session key.")
        (self.dir / "fake.stderr").write_text(msg + "\n")
        (self.dir / "fake.exit").write_text("1")
        for env_key, env_text in ((FAKE_KEY, None), (None, f"OPENAI_SESSION_KEY={FAKE_KEY}\n")):
            with self.subTest(via="env" if env_key else ".env"):
                if env_text:
                    self.write_env(env_text)
                proc = self.run_collect(env_key=env_key)
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")
                self.assertIn(msg, proc.stderr)

    def test_invalid_summary_is_failure(self):
        (self.dir / "fake.summary.json").write_text("not json")
        proc = self.run_collect(env_key=FAKE_KEY)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stdout, "")


def _run_function_source():
    """collect-all.sh 에서 run(){ … } 정의만 떼어 내요."""
    lines = COLLECT_ALL.read_text().splitlines()
    start = lines.index("run(){")
    end = lines.index("}", start)
    return "\n".join(lines[start:end + 1])


class CollectAllRunTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name)

    def call_run(self, func_body):
        script = "\n".join([
            f"R={self.raw}", "ts=2026-12-03_1605", "now=" + NOW,
            "N='input_tokens:null,output_tokens:null,total_tokens:null,cost_usd:null'",
            "rc=0",
            _run_function_source(),
            f"svc(){{ {func_body}; }}",
            "run openai svc; crc=$?",
            'echo "RET=$crc RC=$rc"',
        ])
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)

    def files(self):
        return sorted(p.name for p in self.raw.iterdir())

    def test_exit_78_is_skip(self):
        proc = self.call_run("echo 'OPENAI_SESSION_KEY not set; skipping OpenAI credits' >&2; return 78")
        self.assertIn("SKIP openai: OPENAI_SESSION_KEY not set; skipping OpenAI credits", proc.stdout)
        self.assertNotIn("FAIL", proc.stdout)
        self.assertIn("RET=0 RC=0", proc.stdout)
        self.assertEqual(self.files(), [])

    def test_success_writes_file(self):
        proc = self.call_run("echo '{\"service\":\"openai\"}'")
        self.assertIn(f"OK {self.raw}/2026-12-03_1605_openai.jsonl", proc.stdout)
        self.assertIn("RET=0", proc.stdout)
        self.assertEqual(self.files(), ["2026-12-03_1605_openai.jsonl"])

    def test_empty_output_fails(self):
        proc = self.call_run("true")
        self.assertIn("FAIL openai:", proc.stdout)
        self.assertIn("RET=1", proc.stdout)
        self.assertEqual(self.files(), [])

    def test_exit_1_fails(self):
        proc = self.call_run("echo partial; echo 'Error: OpenAI returned HTTP 401.' >&2; return 1")
        self.assertIn("FAIL openai: Error: OpenAI returned HTTP 401.", proc.stdout)
        self.assertIn("RET=1", proc.stdout)
        self.assertEqual(self.files(), [])

    def test_collect_all_wires_openai(self):
        text = COLLECT_ALL.read_text()
        lines = text.splitlines()
        self.assertIn("run openai openai; crc=$?; [ $crc -ne 0 ] && rc=$crc", lines)
        self.assertIn('openai(){ NOW="$now" AGENT_SCRIPTS_DIR="$S" "$HERE/openai-credits-collect.sh"; }', lines)
        self.assertGreater(lines.index("run openai openai; crc=$?; [ $crc -ne 0 ] && rc=$crc"),
                           lines.index("run grok-bot grokbot; crc=$?; [ $crc -ne 0 ] && rc=$crc"))
        self.assertIn("openai", lines[1])

    def test_scripts_parse_and_are_executable(self):
        proc = subprocess.run(["bash", "-n", str(COLLECT_ALL), str(COLLECT)],
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stat.S_IMODE(COLLECT.stat().st_mode), 0o755)


if __name__ == "__main__":
    unittest.main()
