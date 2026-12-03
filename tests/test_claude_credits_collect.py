"""bin/claude-credits-collect.sh 와 collect-all.sh 의 claude-credits 연결을 검사해요.

실제 Claude Platform API·실제 키는 쓰지 않아요. 임시 디렉터리에 가짜 claude-organizations-prepaid-credits.sh 를 만들고
AGENT_SCRIPTS_DIR 로 가리켜요. collect-all.sh 는 통째로 실행하지 않고 run() 함수와 claude_credits() 만 떼어 내 검사해요.
log_raw.py 는 실행하지 않아요. BASE 경로가 고정이라 실제 /workspace/token-usage 에 쓰고, .post_enabled 가 있으면
실제 대시보드로 보내요. 대신 레코드가 log_raw.py 가 읽는 필드와 형식을 갖췄는지만 확인해요.
"""

import copy
import json
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
COLLECT = REPO / "bin" / "claude-credits-collect.sh"
COLLECT_ALL = REPO / "bin" / "collect-all.sh"
NOW = "2026-12-03T16:05:01+09:00"  # = 2026-12-03T07:05:01Z
FAKE_KEY = "sk-ant-sid99-FAKEtestKEY0123456789abcdefXYZ"
FAKE_ORG = "00000000-1111-4222-8333-444444444444"
SESSION_VAR, ORG_VAR = KEY_VARS = ("CLAUDE_PLATFORM_SESSION_KEY", "CLAUDE_PLATFORM_ORG_ID")
BOTH_KEYS = {SESSION_VAR: FAKE_KEY, ORG_VAR: FAKE_ORG}
ENV_FILE_OK = f"{SESSION_VAR}={FAKE_KEY}\n{ORG_VAR}={FAKE_ORG}\n"

# 실제 응답(2026-12-03 조회)을 그대로 옮겼어요. promo_tranches[0].id 만 "x" 로 가렸어요.
SAMPLE = json.loads(r"""
{"amount": 6006, "currency": "USD", "balance": {"money": null, "credits": {"amount_minor": 6006, "exponent": 2}},
 "balance_credits": 60, "amount_without_scoped_credits": 0, "auto_reload_settings": null,
 "auto_reload_disabled_reason": null, "auto_reload_stripe_error_code": null, "pending_invoice_amount_cents": null,
 "last_paid_purchase_cents": 2000, "expiry_policy_months": null, "credit_expiry_policy": null,
 "auto_reload_terms_banner": null, "tranches": [],
 "promo_tranches": [
  {"remaining_amount_minor_units": 6005, "currency": "USD", "expires_at": "2026-12-09T00:00:00Z",
   "shown_expires_at": null, "granted_amount_minor_units": 10000, "granted_at": "2026-11-06T08:02:31.461000Z",
   "remaining": {"money": null, "credits": {"amount_minor": 6005, "exponent": 2}},
   "granted": {"money": null, "credits": {"amount_minor": 10000, "exponent": 2}},
   "program_id": "subscription_api_credit", "name": "API credit (Max)", "id": "x",
   "scope": {"kind": "scoped", "applies_to": [
     {"product": "agent_sdk", "model_family": null, "model_version": null},
     {"product": "api", "model_family": null, "model_version": null},
     {"product": "batch", "model_family": null, "model_version": null},
     {"product": "console", "model_family": null, "model_version": null},
     {"product": "managed-agents", "model_family": null, "model_version": null},
     {"product": "managed-agents-onprem", "model_family": null, "model_version": null}]}}],
 "next_expires_at": "2026-12-09T00:00:00Z"}
""")

# 인자 개수와 인자를 한 줄에 하나씩, stdin 이 터미널인지를 기록하고, 테스트가 지정한 응답을 내요.
# --summary 로 부르면 진짜처럼 사람이 읽는 텍스트를 내요(JSON 이 아니라 수집이 실패해요).
FAKE_SCRIPT = r"""#!/usr/bin/env bash
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
printf '%s\n' "$#" "$@" > "$here/calls.args"
if [ -t 0 ]; then echo tty > "$here/calls.stdin"; else echo notty > "$here/calls.stdin"; fi
echo called >> "$here/calls.log"
if [ -f "$here/fake.stderr" ]; then cat "$here/fake.stderr" >&2; fi
code=$(cat "$here/fake.exit" 2>/dev/null || echo 0)
if [ "$code" != 0 ]; then exit "$code"; fi
if [ "${1:-}" = "--summary" ]; then
  echo 'API credit (Max), 39.95% used, $60.05 of $100.00 remaining, Expires: December 9, 2026, 09:00'
  exit 0
fi
cat "$here/fake.response.json"
"""

EXPECTED_KEYS = [
    "collected_at", "service", "model", "period_start", "period_end",
    "input_tokens", "output_tokens", "total_tokens", "cost_usd",
    "used_percent", "limit_type", "reset_at", "source",
    "used_usd", "granted_usd", "next_expires",
]

SAMPLE_RECORD = {
    "collected_at": NOW, "service": "claude", "model": "Platform promotional credits",
    "period_start": None, "period_end": None,
    "input_tokens": None, "output_tokens": None, "total_tokens": None, "cost_usd": None,
    "used_percent": 39.95, "limit_type": "credit", "reset_at": "2026-12-09T09:00:00+09:00",
    "source": "claude-organizations-prepaid-credits.sh",
    "used_usd": 39.95, "granted_usd": 100, "next_expires": "2026-12-09",
}


class _Missing:
    def __repr__(self):
        return "MISSING"


MISSING = _Missing()  # tranche() 에 넘기면 그 키를 지워요.


def tranche(**fields):
    """실제 응답의 크레딧 하나를 복사해 필드를 바꿔요."""
    t = copy.deepcopy(SAMPLE["promo_tranches"][0])
    for key, value in fields.items():
        if value is MISSING:
            t.pop(key, None)
        else:
            t[key] = value
    return t


def response(*tranches):
    """실제 응답을 복사해 promo_tranches 만 바꿔요."""
    body = copy.deepcopy(SAMPLE)
    body["promo_tranches"] = list(tranches)
    return body


class ClaudeCreditsCollectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.env_file = self.dir / ".env"
        self.script = self.dir / "claude-organizations-prepaid-credits.sh"
        self.script.write_text(FAKE_SCRIPT)
        self.script.chmod(0o755)
        self.set_response(SAMPLE)

    def set_response(self, obj):
        self.set_raw_response(json.dumps(obj, indent=2))

    def set_raw_response(self, text):
        (self.dir / "fake.response.json").write_text(text)

    def write_env(self, text):
        self.env_file.write_text(text)
        self.env_file.chmod(0o600)

    def remove_env(self):
        if self.env_file.exists():
            self.env_file.unlink()

    def reset_calls(self):
        log = self.dir / "calls.log"
        if log.exists():
            log.unlink()

    def called(self):
        return (self.dir / "calls.log").exists()

    def run_collect(self, keys=None, now=NOW, path_prefix=None):
        env = {k: v for k, v in os.environ.items() if k not in KEY_VARS}
        env["AGENT_SCRIPTS_DIR"] = str(self.dir)
        env["NOW"] = now
        env.update(keys or {})
        if path_prefix is not None:
            env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run([str(COLLECT)], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
        # 가짜 키와 조직 ID 는 어떤 경우에도 출력에 나오면 안 돼요.
        for secret in (FAKE_KEY, FAKE_ORG):
            self.assertNotIn(secret, proc.stdout)
            self.assertNotIn(secret, proc.stderr)
        return proc

    def run_ok(self, keys=BOTH_KEYS):
        proc = self.run_collect(keys=keys)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout)
        self.assertEqual(proc.stdout, lines[0] + "\n")
        rec = json.loads(lines[0])
        self.assertEqual(list(rec), EXPECTED_KEYS)
        return rec, lines[0]

    def assert_skip(self, proc, reason):
        self.assertEqual(proc.returncode, 78, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("skipping Claude credits", proc.stderr)
        self.assertIn(reason, proc.stderr)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)

    def assert_fail(self, proc, reason):
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertTrue(proc.stderr.startswith("Error: "), proc.stderr)
        self.assertIn(reason, proc.stderr)
        self.assertNotIn("skipping", proc.stderr)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)

    # (1) 실제 응답
    def test_sample_becomes_one_record(self):
        rec, line = self.run_ok()
        self.assertEqual(rec, SAMPLE_RECORD)
        # 숫자는 따옴표 없는 숫자예요. 정수 USD 는 100(100.0 아님), 나머지는 소수 둘째 자리까지예요.
        for text in ('"used_percent":39.95,', '"used_usd":39.95,', '"granted_usd":100,',
                     '"reset_at":"2026-12-09T09:00:00+09:00",', '"next_expires":"2026-12-09"}'):
            self.assertIn(text, line)
        # --summary(사람이 읽는 텍스트) 없이 인자 없이 불러요. stdin 은 터미널이 아니에요.
        self.assertEqual((self.dir / "calls.args").read_text(), "0\n")
        self.assertEqual((self.dir / "calls.stdin").read_text().strip(), "notty")

    # (2) 여러 크레딧은 합치고, reset_at 은 가장 이른 만료 시각이에요.
    def test_multiple_tranches_are_summed(self):
        self.set_response(response(
            tranche(),  # 10000 중 6005 남음, 2026-12-09T00:00:00Z
            tranche(name="Promo B", granted_amount_minor_units=5000, remaining_amount_minor_units=5000,
                    expires_at="2026-12-05T20:00:00Z"),  # KST 로는 12월 6일이에요.
            tranche(name="No expiry", granted_amount_minor_units=2500, remaining_amount_minor_units=1,
                    expires_at=None),
        ))
        rec, line = self.run_ok()
        # 지급 17500, 잔액 11006, 사용 6494 → 37.108…% 를 37.1 로 버려요.
        self.assertEqual(rec["granted_usd"], 175)
        self.assertEqual(rec["used_usd"], 64.94)
        self.assertEqual(rec["used_percent"], 37.1)
        self.assertEqual(rec["reset_at"], "2026-12-06T05:00:00+09:00")
        self.assertEqual(rec["next_expires"], "2026-12-06")
        self.assertIn('"used_percent":37.1,', line)
        self.assertIn('"used_usd":64.94,"granted_usd":175,', line)

    def test_earliest_expiry_compares_instants_not_strings(self):
        # 문자열로는 2026-12-08T20:00:00-05:00 이 가장 앞이지만, 실제로 가장 이른 시각은 2026-12-09T08:00:00+09:00 이에요.
        self.set_response(response(
            tranche(expires_at="2026-12-09T00:00:00Z"),       # KST 2026-12-09 09:00
            tranche(expires_at="2026-12-08T20:00:00-05:00"),  # KST 2026-12-09 10:00
            tranche(expires_at="2026-12-09T08:00:00+09:00"),  # KST 2026-12-09 08:00
        ))
        rec, _ = self.run_ok()
        self.assertEqual(rec["reset_at"], "2026-12-09T08:00:00+09:00")
        self.assertEqual(rec["next_expires"], "2026-12-09")
        self.assertEqual((rec["granted_usd"], rec["used_usd"], rec["used_percent"]), (300, 119.85, 39.95))

    # (3) 만료된 크레딧은 청구 페이지처럼 빼요. 금액·통화가 이상해도 보지 않아요.
    def test_expired_tranches_are_ignored(self):
        cases = {
            "valid": tranche(granted_amount_minor_units=50000, remaining_amount_minor_units=0,
                             expires_at="2026-12-01T00:00:00Z"),
            "garbage amounts and EUR": tranche(granted_amount_minor_units="lots", remaining_amount_minor_units=None,
                                               currency="EUR", expires_at="2026-11-30T23:59:59.999Z"),
        }
        for label, expired in cases.items():
            with self.subTest(label):
                self.set_response(response(expired, tranche()))
                rec, _ = self.run_ok()
                self.assertEqual(rec, SAMPLE_RECORD)

    def test_expiry_must_be_strictly_after_now(self):
        extra = {"granted_amount_minor_units": 1000, "remaining_amount_minor_units": 0}
        for expires in ("2026-12-03T07:05:01Z", "2026-12-03T16:05:01+09:00"):  # NOW 와 같은 시각은 만료예요.
            with self.subTest(expired=expires):
                self.set_response(response(tranche(), tranche(expires_at=expires, **extra)))
                rec, _ = self.run_ok()
                self.assertEqual(rec, SAMPLE_RECORD)
        for expires, reset_at in (("2026-12-03T07:05:02Z", "2026-12-03T16:05:02+09:00"),
                                  ("2026-12-03T07:05:01.5Z", "2026-12-03T16:05:01+09:00")):  # 0.5초 뒤도 남아 있어요.
            with self.subTest(active=expires):
                self.set_response(response(tranche(), tranche(expires_at=expires, **extra)))
                rec, _ = self.run_ok()
                self.assertEqual(rec["granted_usd"], 110)
                self.assertEqual(rec["reset_at"], reset_at)
                self.assertEqual(rec["next_expires"], "2026-12-03")

    # (4) 쓸 수 있는 크레딧이 없으면 건너뛰어요.
    def test_no_active_credits_skip(self):
        cases = {
            "null": None,
            "empty list": [],
            "all expired": [tranche(expires_at="2026-12-01T00:00:00Z"), tranche(expires_at="2026-12-03T07:05:01Z")],
        }
        for label, tranches in cases.items():
            with self.subTest(label):
                self.reset_calls()
                body = copy.deepcopy(SAMPLE)
                body["promo_tranches"] = tranches
                self.set_response(body)
                proc = self.run_collect(keys=BOTH_KEYS)
                self.assert_skip(proc, "No active Claude Platform promotional credits")
                self.assertTrue(self.called())

    # (5) 키가 하나라도 없으면 원 스크립트를 부르지 않고 건너뛰어요.
    def test_missing_keys_skip_without_calling_upstream(self):
        S, O = KEY_VARS
        cases = [
            # (설명, 환경변수, .env 내용, 메시지에 나올 변수)
            ("no env, no .env", {}, None, S),
            (".env with the session key only", {}, f"{S}={FAKE_KEY}\n", O),
            (".env with the org id only", {}, f"{O}={FAKE_ORG}\n", S),
            ("empty assignments like .env.example", {}, f"{S}=\n{O}=\n", S),
            ("empty quoted session key", {}, f'{S}=""\n{O}={FAKE_ORG}\n', S),
            ("empty single-quoted org id", {}, f"{S}={FAKE_KEY}\n{O}=''\n", O),
            ("commented out", {}, f"# {S}={FAKE_KEY}\n#export {O}={FAKE_ORG}\n", S),
            ("comment as value", {}, f"{S}=   # paste here\n{O}={FAKE_ORG}\n", S),
            ("session key in env only", {S: FAKE_KEY}, None, O),
            ("org id in env only", {O: FAKE_ORG}, None, S),
            ("session key in env, empty org id in .env", {S: FAKE_KEY}, f"{O}=\n", O),
        ]
        for label, keys, env_text, missing in cases:
            with self.subTest(label):
                self.remove_env()
                if env_text is not None:
                    self.write_env(env_text)
                proc = self.run_collect(keys=keys)
                self.assert_skip(proc, f"{missing} not set in env or {self.env_file}")
                self.assertFalse(self.called())

    def test_empty_env_value_skips_even_with_env_file(self):
        # 원 스크립트처럼 변수마다 정의된 환경변수가 .env 보다 우선해요. 빈 값이면 .env 를 보지 않으니 건너뛰어요.
        self.write_env(ENV_FILE_OK)
        for var in KEY_VARS:
            for empty in ("", "   "):
                with self.subTest(var=var, value=repr(empty)):
                    proc = self.run_collect(keys={var: empty})
                    self.assert_skip(proc, f"{var} is set but empty in env")
                    self.assertFalse(self.called())

    # (6) 키를 어디서 읽든(환경변수, .env, 둘을 섞어서) 원 스크립트를 불러요.
    def test_keys_from_env_or_env_file(self):
        S, O = KEY_VARS
        cases = [
            ("both in env", BOTH_KEYS, None),
            ("both in .env", {}, ENV_FILE_OK),
            ("export, spaces and quotes", {}, f"  export {S} = '{FAKE_KEY}'  # note\nexport {O}=\"{FAKE_ORG}\"\n"),
            ("among other lines", {}, f"OPENAI_SESSION_KEY=\n{O}={FAKE_ORG}\n\n# comment\n{S}=\"{FAKE_KEY}\"\n"),
            ("session key in env, org id in .env", {S: FAKE_KEY}, f"{O}={FAKE_ORG}\n"),
            ("org id in env, session key in .env", {O: FAKE_ORG}, f"{S}={FAKE_KEY}\n"),
            # 환경변수가 있으면 .env 의 빈 대입은 보지 않아요.
            ("env wins over empty .env", BOTH_KEYS, f"{S}=\n{O}=\n"),
        ]
        for label, keys, env_text in cases:
            with self.subTest(label):
                self.reset_calls()
                self.remove_env()
                if env_text is not None:
                    self.write_env(env_text)
                rec, _ = self.run_ok(keys=keys)
                self.assertEqual(rec, SAMPLE_RECORD)
                self.assertTrue(self.called())

    @unittest.skipIf(os.geteuid() == 0, "root can read a chmod 000 file")
    def test_unreadable_env_file_is_left_to_upstream(self):
        # 읽을 수 없는 .env 는 건너뛰지 않고 원 스크립트에 맡겨요(원 스크립트가 "Could not read" 로 실패해요).
        self.write_env(f"{SESSION_VAR}=\n{ORG_VAR}=\n")
        self.env_file.chmod(0)
        msg = f"Error: Could not read env file: {self.env_file}"
        (self.dir / "fake.stderr").write_text(msg + "\n")
        (self.dir / "fake.exit").write_text("1")
        proc = self.run_collect()
        self.assert_fail(proc, msg)
        self.assertTrue(self.called())

    # (7) 원 스크립트가 없거나 실행할 수 없으면 건너뛰어요.
    def test_missing_or_non_executable_script_skips(self):
        self.script.chmod(0o644)
        proc = self.run_collect(keys=BOTH_KEYS)
        self.assert_skip(proc, "not found or not executable")
        self.script.unlink()
        proc = self.run_collect(keys=BOTH_KEYS)
        self.assert_skip(proc, "not found or not executable")
        self.assertFalse(self.called())

    # (8) 키가 있는데 조회가 실패하면 실패예요. 원 스크립트의 stderr 를 그대로 둬요.
    def test_lookup_failure_is_failure(self):
        msg = ("Error: Claude Platform returned HTTP 403 (permission_error). Replace CLAUDE_PLATFORM_SESSION_KEY "
               "with a fresh session key from an account that can view billing "
               "(see claude-organizations-prepaid-credits.md).")
        (self.dir / "fake.stderr").write_text(msg + "\n")
        # 원 스크립트가 78 로 끝나도 건너뜀이 아니라 실패예요.
        for code in ("1", "78"):
            for keys, env_text in ((BOTH_KEYS, None), ({}, ENV_FILE_OK)):
                with self.subTest(exit=code, via="env" if keys else ".env"):
                    self.remove_env()
                    if env_text:
                        self.write_env(env_text)
                    (self.dir / "fake.exit").write_text(code)
                    proc = self.run_collect(keys=keys)
                    self.assert_fail(proc, msg)

    def test_timeout_is_failure(self):
        # 60초를 기다리지 않도록 PATH 앞에 124 로 끝나는 가짜 timeout 을 둬요.
        bindir = self.dir / "bin"
        bindir.mkdir()
        fake_timeout = bindir / "timeout"
        fake_timeout.write_text("#!/bin/sh\nexit 124\n")
        fake_timeout.chmod(0o755)
        proc = self.run_collect(keys=BOTH_KEYS, path_prefix=bindir)
        self.assert_fail(proc, "claude-organizations-prepaid-credits.sh timed out after 60s.")

    def test_invalid_now_is_failure(self):
        proc = self.run_collect(keys=BOTH_KEYS, now="not a time")
        self.assert_fail(proc, "NOW is not a valid timestamp")
        self.assertFalse(self.called())

    # (9) 응답이 예상과 다르면 실패예요.
    def test_invalid_response_is_failure(self):
        without_promo = {k: v for k, v in SAMPLE.items() if k != "promo_tranches"}
        cases = {
            "not json": ("not json", "not valid JSON"),
            "summary text": ("API credit (Max), 39.95% used", "not valid JSON"),
            "empty output": ("", "unexpected response"),
            "two objects": ('{"promo_tranches": []}\n{"promo_tranches": []}', "unexpected response"),
            "array": ("[]", "unexpected response"),
            "string": ('"ok"', "unexpected response"),
            "null": ("null", "unexpected response"),
            "missing promo_tranches": (json.dumps(without_promo), "unexpected response"),
            "promo_tranches object": ('{"promo_tranches": {}}', "unexpected response"),
            "promo_tranches string": ('{"promo_tranches": "none"}', "unexpected response"),
            "promo_tranches false": ('{"promo_tranches": false}', "unexpected response"),
            "null entry": ('{"promo_tranches": [null]}', "not an object"),
            "number entry": ('{"promo_tranches": [1]}', "not an object"),
        }
        for label, (text, reason) in cases.items():
            with self.subTest(label):
                self.set_raw_response(text)
                proc = self.run_collect(keys=BOTH_KEYS)
                self.assert_fail(proc, reason)

    def test_invalid_amount_is_failure(self):
        cases = {
            "granted missing": {"granted_amount_minor_units": MISSING},
            "granted null": {"granted_amount_minor_units": None},
            "granted string": {"granted_amount_minor_units": "10000"},
            "granted bool": {"granted_amount_minor_units": True},
            "granted zero": {"granted_amount_minor_units": 0, "remaining_amount_minor_units": 0},
            "granted negative": {"granted_amount_minor_units": -100, "remaining_amount_minor_units": 0},
            "remaining missing": {"remaining_amount_minor_units": MISSING},
            "remaining null": {"remaining_amount_minor_units": None},
            "remaining string": {"remaining_amount_minor_units": "6005"},
            "remaining negative": {"remaining_amount_minor_units": -1},
            "remaining above granted": {"remaining_amount_minor_units": 10001},
        }
        for label, fields in cases.items():
            with self.subTest(label):
                self.set_response(response(tranche(), tranche(**fields)))
                proc = self.run_collect(keys=BOTH_KEYS)
                self.assert_fail(proc, "invalid credit amount")

    def test_currency(self):
        # 통화가 없으면 USD 로 봐요. 레코드에는 USD 필드만 있어서 다른 통화는 실패예요.
        for currency in ("USD", "usd", "Usd", None, MISSING):
            with self.subTest(accepted=repr(currency)):
                self.set_response(response(tranche(currency=currency)))
                rec, _ = self.run_ok()
                self.assertEqual(rec, SAMPLE_RECORD)
        for currency in ("EUR", "", " USD", "US D", 840, ["USD"]):
            with self.subTest(rejected=repr(currency)):
                self.set_response(response(tranche(), tranche(currency=currency)))
                proc = self.run_collect(keys=BOTH_KEYS)
                self.assert_fail(proc, "only USD is supported")

    def test_unreadable_expires_at_is_failure(self):
        # 만료 여부를 알 수 없으니 건너뛰지 않고 실패예요. jq 가 넘겨 버리는 2월 30일 같은 날짜도 실패예요.
        for expires in ("tomorrow", "2026-13-01T00:00:00Z", "2026-02-30T00:00:00Z", "2026-12-09T24:00:00Z",
                        "2026-12-09T00:60:00Z", "2026-12-09T00:00:60Z", "2026-12-09T00:00:00+24:00",
                        "2026-12-09T00:00:00ZZ", "12/09/2026", " 2026-12-09",
                        20261209, True, ["2026-12-09"], {"at": "2026-12-09"}):
            with self.subTest(expires=expires):
                self.set_response(response(tranche(), tranche(expires_at=expires)))
                proc = self.run_collect(keys=BOTH_KEYS)
                self.assert_fail(proc, "unreadable expires_at")

    def test_expiry_formats(self):
        nine = "2026-12-09T09:00:00+09:00"
        cases = {
            "2026-12-09T00:00:00Z": nine,
            "2026-12-09T00:00:00.123Z": nine,
            "2026-12-09T00:00:00.461000Z": nine,
            "2026-12-09T00:00:00.123456789Z": nine,
            "2026-12-09T00:00:00+00:00": nine,
            "2026-12-09T09:00:00+09:00": nine,
            "2026-12-08T19:00:00-05:00": nine,
            "2026-12-09T05:30:00+0530": nine,
            "2026-12-09 00:00:00Z": nine,
            "2026-12-09T00:00:00": nine,  # 오프셋이 없으면 UTC 예요.
            "2026-12-09T00:00": nine,
            "2026-12-09": nine,  # 날짜만 있으면 UTC 자정이에요.
            "2026-12-09T20:00:00Z": "2026-12-10T05:00:00+09:00",  # KST 로는 다음 날이에요.
            "2026-12-09T23:59:59.999Z": "2026-12-10T08:59:59+09:00",  # 소수 초는 버려요.
        }
        for expires, reset_at in cases.items():
            with self.subTest(expires=expires):
                self.set_response(response(tranche(expires_at=expires)))
                rec, _ = self.run_ok()
                self.assertEqual(rec["reset_at"], reset_at)
                self.assertEqual(rec["next_expires"], reset_at[:10])
        # 만료 시각이 없으면(null·빈 문자열·키 없음) 만료되지 않는 크레딧이고 reset_at 도 없어요.
        for expires in (None, "", MISSING):
            with self.subTest(expires=repr(expires)):
                self.set_response(response(tranche(expires_at=expires)))
                rec, _ = self.run_ok()
                self.assertEqual(rec, {**SAMPLE_RECORD, "reset_at": None, "next_expires": None})

    def test_used_percent_is_floored_and_usd_has_no_float_noise(self):
        cases = [
            # (지급, 잔액, used_percent, used_usd, granted_usd, raw 줄에 있어야 할 텍스트)
            (30000, 1, 99.99, 299.99, 300, '"used_percent":99.99,'),  # 잔액이 남으면 100 이 아니에요.
            (10000, 0, 100, 100, 100, '"used_percent":100,'),
            (10000, 10000, 0, 0, 100, '"used_percent":0,'),
            # 0.3 - 0.1 = 0.19999999999999998 처럼 되지 않게 최소 단위 정수로 계산해요.
            (30, 10, 66.66, 0.2, 0.3, '"used_usd":0.2,"granted_usd":0.3,'),
        ]
        for granted, remaining, pct, used, total, text in cases:
            with self.subTest(granted=granted, remaining=remaining):
                self.set_response(response(tranche(granted_amount_minor_units=granted,
                                                   remaining_amount_minor_units=remaining)))
                rec, line = self.run_ok()
                self.assertEqual((rec["used_percent"], rec["used_usd"], rec["granted_usd"]), (pct, used, total))
                self.assertIn(text, line)

    # (10) log_raw.py 는 실행하지 않고, 그 파일이 읽는 필드와 형식만 확인해요.
    def test_record_is_acceptable_to_log_raw(self):
        rec, _ = self.run_ok()
        for key in ("collected_at", "service", "model", "source", "limit_type", "used_percent", "reset_at",
                    "input_tokens", "output_tokens", "total_tokens", "cost_usd"):
            self.assertIn(key, rec)
        # limit_type=credit 이면 log_raw.py 가 metric credit_used_pct 로 바꿔요.
        self.assertEqual(rec["limit_type"], "credit")
        self.assertIsInstance(rec["used_percent"], (int, float))
        self.assertNotIsInstance(rec["used_percent"], bool)
        # 토큰·비용은 null 이라 log_raw.py 가 다른 지표 줄을 만들지 않아요.
        for key in ("input_tokens", "output_tokens", "total_tokens", "cost_usd"):
            self.assertIsNone(rec[key])
        # log_raw.py 의 kst() 와 같은 방식으로 읽혀야 해요.
        for key in ("collected_at", "reset_at"):
            moment = datetime.fromisoformat(rec[key].replace("Z", "+00:00"))
            self.assertEqual(moment.utcoffset(), timedelta(hours=9))


def _run_function_source():
    """collect-all.sh 에서 run(){ … } 정의만 떼어 내요."""
    lines = COLLECT_ALL.read_text().splitlines()
    start = lines.index("run(){")
    end = lines.index("}", start)
    return "\n".join(lines[start:end + 1])


def _function_line(name):
    """collect-all.sh 에서 한 줄짜리 함수 정의 name(){ … } 를 찾아요."""
    found = [line for line in COLLECT_ALL.read_text().splitlines() if line.startswith(name + "(){")]
    if len(found) != 1:
        raise AssertionError(f"expected one {name}() definition in collect-all.sh, found {len(found)}")
    return found[0]


CLAUDE_CREDITS_FUNC = 'claude_credits(){ NOW="$now" AGENT_SCRIPTS_DIR="$S" "$HERE/claude-credits-collect.sh"; }'
CLAUDE_CREDITS_RUN = "run claude-credits claude_credits; crc=$?; [ $crc -ne 0 ] && rc=$crc"
OPENAI_FUNC = 'openai(){ NOW="$now" AGENT_SCRIPTS_DIR="$S" "$HERE/openai-credits-collect.sh"; }'
OPENAI_RUN = "run openai openai; crc=$?; [ $crc -ne 0 ] && rc=$crc"
# 사용량 수집(claude-usage.sh, raw 파일 _claude.jsonl)은 그대로예요. 크레딧은 _claude-credits.jsonl 에 따로 남아요.
CLAUDE_USAGE_FUNC = r'''claude(){ { $S/claude-usage.sh 2>/dev/null || { (cd /tmp && timeout 90 claude -p hi >/dev/null 2>&1); $S/claude-usage.sh; }; } | jq -c --arg now "$now" ".limits[] | {collected_at:\$now,service:\"claude\",model:(.scope.model.display_name // .scope.model.id // (if .kind==\"weekly_scoped\" then \"scoped\" else \"all models\" end)),period_start:null,period_end:.resets_at,$N,used_percent:(.percent|floor),limit_type:.kind,reset_at:.resets_at,source:\"claude-usage.sh\"}"; }'''
CLAUDE_USAGE_RUN = "run claude claude; crc=$?; [ $crc -ne 0 ] && rc=$crc"


class CollectAllClaudeCreditsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir()
        self.agent = Path(tmp.name) / "agent-scripts"
        self.agent.mkdir()

    def call_run(self, func_def, func_name):
        script = "\n".join([
            f"R='{self.raw}'", f"S='{self.agent}'", f"HERE='{REPO / 'bin'}'",
            "ts=2026-12-03_1605", "now=" + NOW,
            "N='input_tokens:null,output_tokens:null,total_tokens:null,cost_usd:null'",
            "rc=0",
            _run_function_source(),
            func_def,
            f"run claude-credits {func_name}; crc=$?",
            'echo "RET=$crc"',
        ])
        env = {k: v for k, v in os.environ.items() if k not in KEY_VARS}
        proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
        self.assertNotIn(FAKE_KEY, proc.stdout + proc.stderr)
        return proc

    def files(self):
        return sorted(p.name for p in self.raw.iterdir())

    def test_exit_78_is_skip(self):
        proc = self.call_run("svc(){ echo 'CLAUDE_PLATFORM_ORG_ID not set; skipping Claude credits' >&2; return 78; }",
                             "svc")
        self.assertIn("SKIP claude-credits: CLAUDE_PLATFORM_ORG_ID not set; skipping Claude credits", proc.stdout)
        self.assertNotIn("FAIL", proc.stdout)
        self.assertIn("RET=0", proc.stdout)
        self.assertEqual(self.files(), [])

    def test_success_writes_file(self):
        proc = self.call_run("svc(){ echo '{\"service\":\"claude\"}'; }", "svc")
        self.assertIn(f"OK {self.raw}/2026-12-03_1605_claude-credits.jsonl", proc.stdout)
        self.assertIn("RET=0", proc.stdout)
        self.assertEqual(self.files(), ["2026-12-03_1605_claude-credits.jsonl"])

    def test_exit_1_fails(self):
        proc = self.call_run("svc(){ echo partial; echo 'Error: Claude Platform returned HTTP 403.' >&2; return 1; }",
                             "svc")
        self.assertIn("FAIL claude-credits: Error: Claude Platform returned HTTP 403.", proc.stdout)
        self.assertIn("RET=1", proc.stdout)
        self.assertEqual(self.files(), [])

    def test_claude_credits_function_end_to_end(self):
        # collect-all.sh 의 claude_credits() 를 그대로 써서, 가짜 agent-scripts 로 수집기까지 돌려요.
        func = _function_line("claude_credits")
        script = self.agent / "claude-organizations-prepaid-credits.sh"
        script.write_text(FAKE_SCRIPT)
        script.chmod(0o755)
        (self.agent / "fake.response.json").write_text(json.dumps(SAMPLE))
        env_file = self.agent / ".env"
        env_file.write_text(ENV_FILE_OK)
        env_file.chmod(0o600)

        proc = self.call_run(func, "claude_credits")
        out = self.raw / "2026-12-03_1605_claude-credits.jsonl"
        self.assertIn(f"OK {out}", proc.stdout)
        self.assertIn("RET=0", proc.stdout)
        self.assertEqual([json.loads(line) for line in out.read_text().splitlines()], [SAMPLE_RECORD])

        out.unlink()
        env_file.unlink()
        proc = self.call_run(func, "claude_credits")
        self.assertIn(f"SKIP claude-credits: {SESSION_VAR} not set in env or {env_file}; skipping Claude credits",
                      proc.stdout)
        self.assertIn("RET=0", proc.stdout)
        self.assertEqual(self.files(), [])

        env_file.write_text(ENV_FILE_OK)
        (self.agent / "fake.stderr").write_text("Error: Claude Platform returned HTTP 404 (not_found_error). "
                                                "Check CLAUDE_PLATFORM_ORG_ID.\n")
        (self.agent / "fake.exit").write_text("1")
        proc = self.call_run(func, "claude_credits")
        self.assertIn("FAIL claude-credits: Error: Claude Platform returned HTTP 404 (not_found_error).", proc.stdout)
        self.assertIn("RET=1", proc.stdout)
        self.assertEqual(self.files(), [])

    def test_collect_all_wires_claude_credits(self):
        lines = COLLECT_ALL.read_text().splitlines()
        self.assertEqual(_function_line("claude_credits"), CLAUDE_CREDITS_FUNC)
        self.assertEqual(lines.count(CLAUDE_CREDITS_RUN), 1)
        self.assertGreater(lines.index(CLAUDE_CREDITS_FUNC), lines.index(OPENAI_FUNC))
        self.assertLess(lines.index(CLAUDE_CREDITS_FUNC), lines.index("rc=0"))
        self.assertGreater(lines.index(CLAUDE_CREDITS_RUN), lines.index(OPENAI_RUN))
        self.assertLess(lines.index(CLAUDE_CREDITS_RUN), lines.index("exit $rc"))
        self.assertIn("claude-credits", lines[1])
        # 기존 claude 사용량 수집은 바뀌지 않았어요.
        self.assertEqual(_function_line("claude"), CLAUDE_USAGE_FUNC)
        self.assertEqual(lines.count(CLAUDE_USAGE_RUN), 1)

    def test_scripts_parse_and_are_executable(self):
        # bash -n 은 첫 파일만 검사해요(뒤는 인자예요). 그래서 파일마다 따로 돌려요.
        for path in (COLLECT_ALL, COLLECT):
            with self.subTest(path=path.name):
                proc = subprocess.run(["bash", "-n", str(path)], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stat.S_IMODE(COLLECT.stat().st_mode), 0o755)


if __name__ == "__main__":
    unittest.main()
