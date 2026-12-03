"""bin/claude-credits-collect.sh 와 collect-all.sh 의 claude-credits 연결을 검사해요.

실제 Claude Platform API·실제 키는 쓰지 않아요. 임시 디렉터리에 가짜 claude-organizations-prepaid-credits.sh 를 만들고
AGENT_SCRIPTS_DIR 로 가리켜요. collect-all.sh 는 통째로 실행하지 않고 run() 함수와 claude_credits() 만 떼어 내 검사해요.
log_raw.py 는 실행하지 않아요. BASE 경로가 고정이라 실제 /workspace/token-usage 에 쓰고, .post_enabled 가 있으면
실제 대시보드로 보내요. 대신 레코드가 log_raw.py 가 읽는 필드와 형식을 갖췄는지, 크레딧마다 대시보드 시리즈(note)가
갈리는지만 확인해요(log_raw.py 는 ast 로 읽기만 해요).
"""

import ast
import copy
import itertools
import json
import os
import random
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
COLLECT = REPO / "bin" / "claude-credits-collect.sh"
COLLECT_ALL = REPO / "bin" / "collect-all.sh"
LOG_RAW = REPO / "bin" / "log_raw.py"
NOW = "2026-12-03T16:05:01+09:00"  # = 2026-12-03T07:05:01Z
KST = timezone(timedelta(hours=9))
FAKE_KEY = "sk-ant-sid99-FAKEtestKEY0123456789abcdefXYZ"
FAKE_ORG = "00000000-1111-4222-8333-444444444444"
# 크레딧 id 는 모두 이 접두사를 가진 가짜 UUID 예요. id 는 라벨에 넣지 않으니 출력에 나오면 안 돼요.
FAKE_ID_PREFIX = "fa4e0000-0000-4000-8000-"
SESSION_VAR, ORG_VAR = KEY_VARS = ("CLAUDE_PLATFORM_SESSION_KEY", "CLAUDE_PLATFORM_ORG_ID")
BOTH_KEYS = {SESSION_VAR: FAKE_KEY, ORG_VAR: FAKE_ORG}
ENV_FILE_OK = f"{SESSION_VAR}={FAKE_KEY}\n{ORG_VAR}={FAKE_ORG}\n"

# 실제 응답(2026-12-03 조회)을 그대로 옮겼어요. promo_tranches[0].id 만 가짜 UUID 로 바꿨어요.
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
   "program_id": "subscription_api_credit", "name": "API credit (Max)", "id": "fa4e0000-0000-4000-8000-000000000000",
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
    "used_usd", "granted_usd", "granted_at", "expires",
    "total_used_percent", "total_used_usd", "total_granted_usd",
]

# 크레딧 기록의 service 는 open-bot 이에요(OpenAI 크레딧과 같은 서비스). 구독 사용량(_claude.jsonl)은 그대로 claude 예요.
# note(= model) 앞에는 출처 제공자가 붙어요. 가운뎃점은 U+00B7 로 못 박아서 비슷하게 생긴 다른 점이면 실패해요.
NOTE_PREFIX = "anthropic \u00b7 "
# 접두사는 맨 앞, 겹침 접미사(" (exp …)", " #n")는 맨 뒤라 f"{SAMPLE_MODEL} (exp …)" 처럼 이어 붙여 써요.
SAMPLE_MODEL = "anthropic · API credit (Max) 2026-11-06 $100"
SAMPLE_RESET = "2026-12-09T09:00:00+09:00"
SAMPLE_TOTALS = (39.95, 39.95, 100)  # (total_used_percent, total_used_usd, total_granted_usd)
FALLBACK_MODEL = "anthropic · Platform promotional credits"

# 실제 응답 한 건이면 줄도 한 줄이고, 합계는 그 크레딧 값과 같아요.
SAMPLE_RECORD = {
    "collected_at": NOW, "service": "open-bot", "model": SAMPLE_MODEL,
    "period_start": None, "period_end": None,
    "input_tokens": None, "output_tokens": None, "total_tokens": None, "cost_usd": None,
    "used_percent": 39.95, "limit_type": "credit", "reset_at": SAMPLE_RESET,
    "source": "claude-organizations-prepaid-credits.sh",
    "used_usd": 39.95, "granted_usd": 100, "granted_at": "2026-11-06", "expires": "2026-12-09",
    "total_used_percent": 39.95, "total_used_usd": 39.95, "total_granted_usd": 100,
}


def totals_fields(totals):
    total_pct, total_used, total_granted = totals
    return {"total_used_percent": total_pct, "total_used_usd": total_used, "total_granted_usd": total_granted}


def expected_record(model, used_percent, used_usd, granted_usd, reset_at, granted_at, totals):
    """기대 레코드를 키 순서대로 만들어요. model 은 접두사까지 넣은 값, expires 는 reset_at 의 KST 날짜,
    totals 는 (사용률, 사용액, 지급액) 합계예요."""
    return {"collected_at": NOW, "service": "open-bot", "model": model,
            "period_start": None, "period_end": None,
            "input_tokens": None, "output_tokens": None, "total_tokens": None, "cost_usd": None,
            "used_percent": used_percent, "limit_type": "credit", "reset_at": reset_at,
            "source": "claude-organizations-prepaid-credits.sh",
            "used_usd": used_usd, "granted_usd": granted_usd, "granted_at": granted_at,
            "expires": reset_at[:10] if reset_at else None,
            **totals_fields(totals)}


def total_record(totals):
    """크레딧이 모두 만료됐을 때 내는 합계 한 줄이에요."""
    return expected_record(FALLBACK_MODEL, *totals, None, None, totals)


def log_raw_kst(value):
    """bin/log_raw.py 의 kst() 한 줄을 옮겨 왔어요(log_raw.py 는 대시보드로 전송까지 해서 import 하지 않아요)."""
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(KST).replace(microsecond=0).isoformat()


def log_raw_note_map():
    """log_raw.py 를 실행하지 않고 ast 로 읽기만 해서 NOTE_MAP(model → note 바꿈표)을 꺼내요."""
    for node in ast.parse(LOG_RAW.read_text()).body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == ["NOTE_MAP"]:
            return ast.literal_eval(node.value)
    raise AssertionError("NOTE_MAP not found in bin/log_raw.py; update log_raw_note_map() in this test")


def dashboard_series(rec, note_map):
    """log_raw.py 와 같은 규칙으로 대시보드 시리즈 키(service|metric|note)를 만들어요.

    log_raw.py: note = NOTE_MAP.get(model, model), metric = f"{limit_type}_used_pct"(credit → credit_used_pct).
    ingest 중복 제거 키(ts+service+metric+note)도 한 번 실행한 줄끼리는 ts 가 같아서 이 키로 갈려요.
    """
    lt = rec.get("limit_type") or "weekly"
    lt = {"weekly_all": "weekly", "5h": "session", "window": "session"}.get(lt, lt)
    note = note_map.get(rec.get("model"), rec.get("model"))
    return f"{rec['service']}|{lt}_used_pct|{note}"


class _Missing:
    def __repr__(self):
        return "MISSING"


MISSING = _Missing()  # tranche() 에 넘기면 그 키를 지워요.
_fake_ids = itertools.count(1)


def tranche(**fields):
    """실제 응답의 크레딧 하나를 복사해 필드를 바꿔요. id 는 따로 주지 않으면 새 가짜 UUID 예요."""
    t = copy.deepcopy(SAMPLE["promo_tranches"][0])
    t["id"] = f"{FAKE_ID_PREFIX}{next(_fake_ids):012x}"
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

    def run_collect(self, keys=None, now=NOW, path_prefix=None, extra_env=None):
        env = {k: v for k, v in os.environ.items() if k not in KEY_VARS}
        env["AGENT_SCRIPTS_DIR"] = str(self.dir)
        env["NOW"] = now
        env.update(keys or {})
        env.update(extra_env or {})
        if path_prefix is not None:
            env["PATH"] = f"{path_prefix}{os.pathsep}{env.get('PATH', '')}"
        proc = subprocess.run([str(COLLECT)], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, timeout=30)
        # 가짜 키·조직 ID·크레딧 id 는 어떤 경우에도 출력에 나오면 안 돼요.
        for secret in (FAKE_KEY, FAKE_ORG, FAKE_ID_PREFIX):
            self.assertNotIn(secret, proc.stdout)
            self.assertNotIn(secret, proc.stderr)
        return proc

    def run_records(self, keys=BOTH_KEYS, extra_env=None):
        """성공한 실행의 줄을 모두 읽어요. 줄마다 키 순서가 같고, model 은 줄마다 달라야 해요."""
        proc = self.run_collect(keys=keys, extra_env=extra_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, "")
        lines = proc.stdout.splitlines()
        self.assertGreaterEqual(len(lines), 1, proc.stdout)
        self.assertEqual(proc.stdout, "".join(line + "\n" for line in lines))
        recs = [json.loads(line) for line in lines]
        for rec in recs:
            self.assertEqual(list(rec), EXPECTED_KEYS)
            # 성공한 줄(합계 줄 포함)은 모두 서비스 open-bot 의 크레딧 줄이고, note(= model)가 출처 제공자로 시작해요.
            self.assertEqual(rec["service"], "open-bot")
            self.assertEqual(rec["limit_type"], "credit")
            self.assertTrue(rec["model"].startswith(NOTE_PREFIX), rec["model"])
            self.assertGreater(len(rec["model"]), len(NOTE_PREFIX), rec["model"])
        models = [rec["model"] for rec in recs]
        self.assertEqual(len(set(models)), len(models), models)
        return recs, lines

    def run_ok(self, keys=BOTH_KEYS):
        """한 줄만 나와야 하는 실행이에요."""
        recs, lines = self.run_records(keys=keys)
        self.assertEqual(len(lines), 1, lines)
        return recs[0], lines[0]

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

    # (1) 실제 응답: 크레딧 한 건이라 한 줄이에요.
    def test_sample_becomes_one_record(self):
        rec, line = self.run_ok()
        self.assertEqual(rec, SAMPLE_RECORD)
        # 숫자는 따옴표 없는 숫자예요. 정수 USD 는 100(100.0 아님), 나머지는 소수 둘째 자리까지예요.
        # jq 는 가운뎃점을 JSON 이스케이프 없이 UTF-8 문자 그대로 써요(대시보드 "원본" 링크에도 그대로 보여요).
        # 아래 기대 문자열의 \u00b7 은 Python 이스케이프라 같은 문자예요.
        for text in ('"service":"open-bot","model":"anthropic \u00b7 API credit (Max) 2026-11-06 $100",',
                     '"used_percent":39.95,',
                     '"used_usd":39.95,"granted_usd":100,', '"reset_at":"2026-12-09T09:00:00+09:00",',
                     '"granted_at":"2026-11-06","expires":"2026-12-09",',
                     '"total_used_percent":39.95,"total_used_usd":39.95,"total_granted_usd":100}'):
            self.assertIn(text, line)
        self.assertNotIn("next_expires", line)
        # --summary(사람이 읽는 텍스트) 없이 인자 없이 불러요. stdin 은 터미널이 아니에요.
        self.assertEqual((self.dir / "calls.args").read_text(), "0\n")
        self.assertEqual((self.dir / "calls.stdin").read_text().strip(), "notty")

    # (2) 만료되지 않은 크레딧마다 한 줄이에요. 사용률·금액·reset_at 은 그 크레딧 값이고, 합계는 모든 줄에 같아요.
    #     줄은 만료가 이른 순이고 만료가 없는 크레딧은 맨 뒤예요. 시스템 시간대와 상관없이 KST 로 계산해요.
    def test_each_active_tranche_becomes_one_record(self):
        self.set_response(response(
            tranche(),  # 10000 중 6005 남음, 2026-12-09T00:00:00Z 만료
            tranche(name="Promo B", granted_amount_minor_units=5000, remaining_amount_minor_units=5000,
                    expires_at="2026-12-05T20:00:00Z",  # KST 로는 12월 6일 05:00 이에요.
                    granted_at="2026-11-20T01:00:00Z"),
            tranche(name="No expiry", granted_amount_minor_units=2500, remaining_amount_minor_units=1,
                    expires_at=None, granted_at="2026-10-01T00:00:00Z"),
        ))
        totals = (37.1, 64.94, 175)  # 지급 17500, 잔액 11006, 사용 6494 → 37.108…% 를 37.1 로 버려요.
        expected = [
            expected_record("anthropic · Promo B 2026-11-20 $50", 0, 0, 50, "2026-12-06T05:00:00+09:00", "2026-11-20",
                            totals),
            expected_record(SAMPLE_MODEL, 39.95, 39.95, 100, SAMPLE_RESET, "2026-11-06", totals),
            # 2500 중 2499 사용 → 99.96%(잔액이 남아서 100 이 아니에요)
            expected_record("anthropic · No expiry 2026-10-01 $25", 99.96, 24.99, 25, None, "2026-10-01", totals),
        ]
        for time_zone in (None, "UTC0", "EST5", "KST-9"):
            with self.subTest(TZ=time_zone):
                recs, lines = self.run_records(extra_env={"TZ": time_zone} if time_zone else None)
                self.assertEqual(recs, expected)
                self.assertIn('"used_percent":0,', lines[0])
                self.assertIn('"used_percent":99.96,', lines[2])
                for line in lines:
                    self.assertIn('"total_used_percent":37.1,"total_used_usd":64.94,"total_granted_usd":175}', line)
                for rec in recs[:2]:
                    # log_raw.py 의 kst() 를 거쳐도 그대로예요.
                    self.assertEqual(log_raw_kst(rec["reset_at"]), rec["reset_at"])

    def test_rows_are_ordered_by_expiry_instant_not_string(self):
        # 문자열로는 2026-12-08T20:00:00-05:00 이 가장 앞이지만, 실제 시각은 셋 중 가장 늦어요.
        # 세 건은 이름·지급 날짜·금액·만료 날짜가 같아서 라벨에 (exp …) #n 이 붙고, 번호는 만료 시각 순이에요.
        tranches = [
            tranche(expires_at="2026-12-09T00:00:00Z"),       # KST 2026-12-09 09:00
            tranche(expires_at="2026-12-08T20:00:00-05:00"),  # KST 2026-12-09 10:00
            tranche(expires_at="2026-12-09T08:00:00+09:00"),  # KST 2026-12-09 08:00
        ]
        totals = (39.95, 119.85, 300)
        expected = [
            expected_record(f"{SAMPLE_MODEL} (exp 2026-12-09) #1", 39.95, 39.95, 100,
                            "2026-12-09T08:00:00+09:00", "2026-11-06", totals),
            expected_record(f"{SAMPLE_MODEL} (exp 2026-12-09) #2", 39.95, 39.95, 100,
                            "2026-12-09T09:00:00+09:00", "2026-11-06", totals),
            expected_record(f"{SAMPLE_MODEL} (exp 2026-12-09) #3", 39.95, 39.95, 100,
                            "2026-12-09T10:00:00+09:00", "2026-11-06", totals),
        ]
        for label, order in (("as given", tranches), ("reversed", tranches[::-1])):
            with self.subTest(label):
                self.set_response(response(*order))
                recs, _ = self.run_records()
                self.assertEqual(recs, expected)

    # (3) 만료된 크레딧은 청구 페이지처럼 줄을 내지 않아요. 금액이 맞고 USD 면 합계(total_*)에는 넣고,
    #     금액·통화가 이상하면 합계에서도 빼요. 지난 크레딧 때문에 실패하지 않도록 다른 필드는 검사하지 않아요.
    def test_expired_tranches_have_no_row_but_count_in_totals(self):
        expired = {"expires_at": "2026-12-01T00:00:00Z"}
        spent = {"granted_amount_minor_units": 50000, "remaining_amount_minor_units": 0}
        with_spent = (89.99, 539.95, 600)  # 지급 60000, 잔액 6005, 사용 53995 → 89.991…% 를 89.99 로 버려요.
        cases = {
            "valid": (tranche(**spent, **expired), with_spent),
            "valid, granted_at and name not checked": (
                tranche(**spent, **expired, granted_at=None, name=None, currency="usd"), with_spent),
            "garbage amounts, EUR, unreadable granted_at": (
                tranche(granted_amount_minor_units="lots", remaining_amount_minor_units=None, currency="EUR",
                        granted_at="someday", expires_at="2026-11-30T23:59:59.999Z"), SAMPLE_TOTALS),
            "remaining above granted": (tranche(remaining_amount_minor_units=10001, **expired), SAMPLE_TOTALS),
            "valid amounts in EUR": (tranche(**spent, **expired, currency="EUR"), SAMPLE_TOTALS),
        }
        for label, (old, totals) in cases.items():
            with self.subTest(label):
                self.set_response(response(old, tranche()))
                rec, _ = self.run_ok()
                self.assertEqual(rec, {**SAMPLE_RECORD, **totals_fields(totals)})

    def test_expiry_must_be_strictly_after_now(self):
        extra = {"granted_amount_minor_units": 1000, "remaining_amount_minor_units": 0}
        totals = (45.4, 49.95, 110)  # 지급 11000, 잔액 6005 → 45.409…% 를 45.4 로 버려요.
        for expires in ("2026-12-03T07:05:01Z", "2026-12-03T16:05:01+09:00"):  # NOW 와 같은 시각은 만료예요.
            with self.subTest(expired=expires):
                self.set_response(response(tranche(), tranche(expires_at=expires, **extra)))
                rec, _ = self.run_ok()
                self.assertEqual(rec, {**SAMPLE_RECORD, **totals_fields(totals)})
        for expires, reset_at in (("2026-12-03T07:05:02Z", "2026-12-03T16:05:02+09:00"),
                                  ("2026-12-03T07:05:01.5Z", "2026-12-03T16:05:01+09:00")):  # 0.5초 뒤도 남아 있어요.
            with self.subTest(active=expires):
                self.set_response(response(tranche(), tranche(expires_at=expires, **extra)))
                recs, _ = self.run_records()
                self.assertEqual(recs, [
                    expected_record("anthropic · API credit (Max) 2026-11-06 $10", 100, 10, 10, reset_at, "2026-11-06",
                                    totals),
                    expected_record(SAMPLE_MODEL, 39.95, 39.95, 100, SAMPLE_RESET, "2026-11-06", totals),
                ])

    # (4) 크레딧이 있는데 모두 만료됐으면 건너뛰지 않고 합계 한 줄(reset_at 없음)을 내요.
    def test_all_expired_emits_one_total_line(self):
        cases = {
            "valid amounts": ([tranche(expires_at="2026-12-01T00:00:00Z"),
                               tranche(expires_at="2026-12-03T07:05:01Z", granted_amount_minor_units=1000,
                                       remaining_amount_minor_units=0)],
                              (45.4, 49.95, 110)),
            "garbage amounts are left out": ([tranche(expires_at="2026-12-01T00:00:00Z"),
                                              tranche(expires_at="2026-11-01", granted_amount_minor_units=None,
                                                      currency="EUR")],
                                             SAMPLE_TOTALS),
            # 합계에 넣을 크레딧이 하나도 없으면 값은 null 이에요(log_raw.py 는 used_percent 가 null 인 줄은 보내지 않아요).
            "no valid amounts": ([tranche(expires_at="2026-12-01T00:00:00Z", granted_amount_minor_units=None)],
                                 (None, None, None)),
        }
        for label, (tranches, totals) in cases.items():
            with self.subTest(label):
                self.reset_calls()
                self.set_response(response(*tranches))
                rec, line = self.run_ok()
                self.assertEqual(rec, total_record(totals))
                # 합계 한 줄에도 출처 제공자 접두사가 붙어요.
                self.assertIn('"service":"open-bot","model":"anthropic \u00b7 Platform promotional credits",', line)
                self.assertTrue(self.called())

    # (5) 지급된 크레딧이 없으면(promo_tranches 가 null·빈 목록) 건너뛰어요.
    def test_no_tranches_skip(self):
        for label, tranches in (("null", None), ("empty list", [])):
            with self.subTest(label):
                self.reset_calls()
                body = copy.deepcopy(SAMPLE)
                body["promo_tranches"] = tranches
                self.set_response(body)
                proc = self.run_collect(keys=BOTH_KEYS)
                self.assert_skip(proc, "No Claude Platform promotional credits issued (promo_tranches is null or empty)")
                self.assertTrue(self.called())

    # (6) 라벨(model)은 "anthropic · <이름> <지급 날짜> $<지급액>" 이에요. 겹치면 (exp 만료일)/(no expiry) 를,
    #     그래도 겹치면 줄 순서(만료 이른 순, 같으면 지급 날짜·이름 순)대로 #1, #2 를 붙여요.
    #     출처 제공자 "anthropic · " 는 접미사까지 붙인 라벨 맨 앞에 붙어요. 응답 순서를 바꿔도 줄 순서와 라벨은 같아요.
    def test_labels_are_distinct_and_stable(self):
        max_credit = {"granted_amount_minor_units": 10000, "remaining_amount_minor_units": 10000}
        promo = {"name": "Promo", "granted_amount_minor_units": 1250, "remaining_amount_minor_units": 1250}
        tranches = [
            tranche(**max_credit, expires_at="2027-01-09T00:00:00Z"),
            tranche(**promo, granted_at="2026-11-10T03:00:00Z", expires_at="2026-12-20T12:00:00Z"),
            tranche(**max_credit, expires_at=None),
            tranche(name="Promo", granted_amount_minor_units=725, remaining_amount_minor_units=725,
                    granted_at="2026-11-10T03:00:00Z", expires_at="2026-12-21T00:00:00Z"),
            tranche(**max_credit, expires_at="2026-12-09T00:00:00Z"),
            tranche(**{**promo, "remaining_amount_minor_units": 1000},
                    granted_at="2026-11-10T10:00:00Z", expires_at="2026-12-20T01:00:00Z"),
            # KST 로는 11월 11일 00:00 에 받아서 위 두 Promo 와 지급 날짜가 달라 겹치지 않아요.
            tranche(**promo, granted_at="2026-11-10T15:00:00Z", expires_at="2026-12-20T12:00:00Z"),
        ]
        expected = [
            # (model, reset_at, used_percent)
            (f"{SAMPLE_MODEL} (exp 2026-12-09)", "2026-12-09T09:00:00+09:00", 0),
            ("anthropic · Promo 2026-11-10 $12.5 (exp 2026-12-20) #1", "2026-12-20T10:00:00+09:00", 20),
            ("anthropic · Promo 2026-11-10 $12.5 (exp 2026-12-20) #2", "2026-12-20T21:00:00+09:00", 0),
            ("anthropic · Promo 2026-11-11 $12.5", "2026-12-20T21:00:00+09:00", 0),
            ("anthropic · Promo 2026-11-10 $7.25", "2026-12-21T09:00:00+09:00", 0),
            (f"{SAMPLE_MODEL} (exp 2027-01-09)", "2027-01-09T09:00:00+09:00", 0),
            (f"{SAMPLE_MODEL} (no expiry)", None, 0),
        ]
        shuffled = tranches[:]
        random.Random(20261203).shuffle(shuffled)
        for label, order in (("as given", tranches), ("reversed", tranches[::-1]), ("shuffled", shuffled)):
            with self.subTest(label):
                self.set_response(response(*order))
                recs, _ = self.run_records()
                self.assertEqual([(r["model"], r["reset_at"], r["used_percent"]) for r in recs], expected)
                # 지급 34475, 잔액 34225 → 사용 250 → 0.725…% 를 0.72 로 버려요.
                for rec in recs:
                    self.assertEqual((rec["total_used_percent"], rec["total_used_usd"], rec["total_granted_usd"]),
                                     (0.72, 2.5, 344.75))

    def test_identical_tranches_are_numbered_in_response_order(self):
        # 이름·지급 시각·금액·만료 시각이 모두 같으면 구별할 값이 없어서 응답 순서대로 #1, #2 예요(id 는 쓰지 않아요).
        unused, used = tranche(remaining_amount_minor_units=10000), tranche(remaining_amount_minor_units=2500)
        for order, percents in (((unused, used), [0, 75]), ((used, unused), [75, 0])):
            with self.subTest(percents=percents):
                self.set_response(response(*order))
                recs, _ = self.run_records()
                self.assertEqual([(r["model"], r["used_percent"]) for r in recs], [
                    (f"{SAMPLE_MODEL} (exp 2026-12-09) #1", percents[0]),
                    (f"{SAMPLE_MODEL} (exp 2026-12-09) #2", percents[1]),
                ])

    def test_name_is_normalized_or_defaulted(self):
        # 원 스크립트 --summary 처럼 공백(유니코드 공백 포함)을 하나로 줄이고, 이름이 없으면 "Promotional credit" 이에요.
        cases = [("  API   credit\t(Max) ", SAMPLE_MODEL), ("API　credit (Max)\n", SAMPLE_MODEL)]
        cases += [(name, "anthropic · Promotional credit 2026-11-06 $100")
                  for name in (None, MISSING, "", "   ", 123, ["API credit (Max)"])]
        for name, model in cases:
            with self.subTest(name=name):
                self.set_response(response(tranche(name=name)))
                rec, _ = self.run_ok()
                self.assertEqual(rec, {**SAMPLE_RECORD, "model": model})

    # (7) 지급 날짜는 granted_at 의 KST 날짜예요(reset_at 과 같은 기준). UTC 15:00 부터는 KST 로 다음 날이에요.
    def test_granted_at_is_kst_date(self):
        cases = {
            "2026-11-06T08:02:31.461000Z": "2026-11-06",  # 실제 응답, KST 17:02
            "2026-11-06T14:59:59Z": "2026-11-06",  # UTC 저녁 전, KST 23:59:59 라 같은 날이에요.
            "2026-11-06T14:59:59.999Z": "2026-11-06",  # 소수 초는 버려요.
            "2026-11-06T15:00:00Z": "2026-11-07",  # KST 자정을 넘어 다음 날이에요.
            "2026-11-06T22:30:00.123456Z": "2026-11-07",
            "2026-11-06T23:30:00-05:00": "2026-11-07",  # = 2026-11-07T04:30Z
            "2026-11-07T08:59:59+09:00": "2026-11-07",
            "2026-11-06": "2026-11-06",  # 날짜만 있으면 UTC 자정(KST 09:00)이에요.
            "2026-11-06T15:00:00": "2026-11-07",  # 오프셋이 없으면 UTC 예요.
        }
        for granted_at, date in cases.items():
            for time_zone in (None, "UTC0", "EST5"):
                with self.subTest(granted_at=granted_at, TZ=time_zone):
                    self.set_response(response(tranche(granted_at=granted_at)))
                    recs, _ = self.run_records(extra_env={"TZ": time_zone} if time_zone else None)
                    self.assertEqual(recs, [{**SAMPLE_RECORD, "model": f"anthropic · API credit (Max) {date} $100",
                                             "granted_at": date}])

    def test_unreadable_granted_at_on_active_tranche_is_failure(self):
        # granted_at 은 라벨에 들어가서, 남은 크레딧에 없거나 읽을 수 없으면 실패예요(만료된 크레딧은 보지 않아요).
        for granted_at in (MISSING, None, "", "   ", "yesterday", "2026-02-30T00:00:00Z", "2026-11-06T24:00:00Z",
                           "2026-11-06T08:02:31+24:00", "11/06/2026", 20261106, True, ["2026-11-06"],
                           {"at": "2026-11-06"}):
            with self.subTest(granted_at=granted_at):
                self.set_response(response(tranche(), tranche(granted_at=granted_at)))
                proc = self.run_collect(keys=BOTH_KEYS)
                self.assert_fail(proc, "unreadable granted_at")

    # (8) 키가 하나라도 없으면 원 스크립트를 부르지 않고 건너뛰어요.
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

    # (9) 키를 어디서 읽든(환경변수, .env, 둘을 섞어서) 원 스크립트를 불러요.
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

    # (10) 원 스크립트가 없거나 실행할 수 없으면 건너뛰어요.
    def test_missing_or_non_executable_script_skips(self):
        self.script.chmod(0o644)
        proc = self.run_collect(keys=BOTH_KEYS)
        self.assert_skip(proc, "not found or not executable")
        self.script.unlink()
        proc = self.run_collect(keys=BOTH_KEYS)
        self.assert_skip(proc, "not found or not executable")
        self.assertFalse(self.called())

    # (11) 키가 있는데 조회가 실패하면 실패예요. 원 스크립트의 stderr 를 그대로 둬요.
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

    # (12) 응답이 예상과 다르면 실패예요. 정상 크레딧이 함께 있어도 한 줄도 내지 않아요.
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
            "valid entry then null": (json.dumps(response(tranche(), None)), "not an object"),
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
        # 통화가 없으면 USD 로 봐요. 레코드에는 USD 필드만 있어서 다른 통화는 실패예요(대소문자만 달라도 돼요).
        for currency in ("USD", "usd", "Usd", None, MISSING):
            with self.subTest(accepted=repr(currency)):
                self.set_response(response(tranche(currency=currency)))
                rec, _ = self.run_ok()
                self.assertEqual(rec, SAMPLE_RECORD)
        for currency in ("EUR", "", " USD", "USD\n", "US D", 840, ["USD"]):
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
                self.assertEqual(rec, {**SAMPLE_RECORD, "reset_at": reset_at, "expires": reset_at[:10]})
        # 만료 시각이 없으면(null·빈 문자열·키 없음) 만료되지 않는 크레딧이고 reset_at 도 없어요.
        for expires in (None, "", MISSING):
            with self.subTest(expires=repr(expires)):
                self.set_response(response(tranche(expires_at=expires)))
                rec, _ = self.run_ok()
                self.assertEqual(rec, {**SAMPLE_RECORD, "reset_at": None, "expires": None})

    def test_used_percent_is_floored_and_usd_has_no_float_noise(self):
        cases = [
            # (지급, 잔액, used_percent, used_usd, granted_usd, 라벨 금액, raw 줄에 있어야 할 텍스트)
            (30000, 1, 99.99, 299.99, 300, "$300", '"used_percent":99.99,'),  # 잔액이 남으면 100 이 아니에요.
            (10000, 0, 100, 100, 100, "$100", '"used_percent":100,'),
            (10000, 10000, 0, 0, 100, "$100", '"used_percent":0,'),
            # 0.3 - 0.1 = 0.19999999999999998 처럼 되지 않게 최소 단위 정수로 계산해요.
            (30, 10, 66.66, 0.2, 0.3, "$0.3", '"used_usd":0.2,"granted_usd":0.3,'),
        ]
        for granted, remaining, pct, used, total, money, text in cases:
            with self.subTest(granted=granted, remaining=remaining):
                self.set_response(response(tranche(granted_amount_minor_units=granted,
                                                   remaining_amount_minor_units=remaining)))
                rec, line = self.run_ok()
                self.assertEqual((rec["used_percent"], rec["used_usd"], rec["granted_usd"]), (pct, used, total))
                # 크레딧이 한 건이면 합계도 같은 값이에요.
                self.assertEqual((rec["total_used_percent"], rec["total_used_usd"], rec["total_granted_usd"]),
                                 (pct, used, total))
                self.assertEqual(rec["model"], f"anthropic · API credit (Max) 2026-11-06 {money}")
                self.assertIn(text, line)

    # (13) log_raw.py 는 실행하지 않고, 그 파일이 읽는 필드와 형식, 크레딧마다 시리즈가 갈리는지만 확인해요.
    def test_records_are_acceptable_to_log_raw(self):
        self.set_response(response(
            tranche(),
            tranche(expires_at="2027-01-09T00:00:00Z"),  # 같은 기본 라벨이라 (exp …) 로 갈려요.
            tranche(name="Promo B", granted_amount_minor_units=5000, expires_at=None,
                    granted_at="2026-11-20T01:00:00Z", remaining_amount_minor_units=5000),
        ))
        recs, _ = self.run_records()
        self.assertEqual(len(recs), 3)
        for rec in recs:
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
                if rec[key] is not None:
                    moment = datetime.fromisoformat(rec[key].replace("Z", "+00:00"))
                    self.assertEqual(moment.utcoffset(), timedelta(hours=9))
                    self.assertEqual(log_raw_kst(rec[key]), rec[key])
        # 대시보드 시리즈(service|metric|note)와 ingest 중복 제거 키(ts+service+metric+note)가 크레딧마다 달라요.
        # 한 번 실행한 줄은 collected_at(ts)이 같아서, note(= model)가 달라야 두 키가 모두 갈려요.
        # 서비스는 OpenAI 크레딧과 같은 open-bot 이고, 출처는 note 앞의 "anthropic · " 로 갈려요.
        note_map = log_raw_note_map()
        series = [dashboard_series(rec, note_map) for rec in recs]
        self.assertEqual(series, [
            "open-bot|credit_used_pct|anthropic · API credit (Max) 2026-11-06 $100 (exp 2026-12-09)",
            "open-bot|credit_used_pct|anthropic · API credit (Max) 2026-11-06 $100 (exp 2027-01-09)",
            "open-bot|credit_used_pct|anthropic · Promo B 2026-11-20 $50",
        ])
        self.assertEqual(len({rec["collected_at"] for rec in recs}), 1)
        self.assertEqual(len({(rec["collected_at"], s) for rec, s in zip(recs, series)}), len(recs))
        # 합계 한 줄의 model 도 NOTE_MAP 으로 바뀌지 않아요.
        self.assertNotIn(FALLBACK_MODEL, note_map)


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
# 사용량 수집(claude-usage.sh, raw 파일 _claude.jsonl, service "claude")은 그대로예요.
# 크레딧은 _claude-credits.jsonl 에 따로 남고 그 줄의 service 만 open-bot 이에요.
CLAUDE_USAGE_FUNC = r'''claude(){ { $S/claude-usage.sh 2>/dev/null || { (cd /tmp && timeout 90 claude -p hi >/dev/null 2>&1); $S/claude-usage.sh; }; } | jq -c --arg now "$now" ".limits[] | {collected_at:\$now,service:\"claude\",model:(.scope.model.display_name // .scope.model.id // (if .kind==\"weekly_scoped\" then \"scoped\" else \"all models\" end)),period_start:null,period_end:.resets_at,$N,used_percent:(.percent|floor),limit_type:.kind,reset_at:.resets_at,source:\"claude-usage.sh\"}"; }'''
CLAUDE_USAGE_RUN = "run claude claude; crc=$?; [ $crc -ne 0 ] && rc=$crc"

# openai 작업도 함께 돌릴 때 쓰는 가짜 openai-billing-credit-grants.sh 와 키예요(--summary 로 불러야 응답해요).
FAKE_OPENAI_SCRIPT = r"""#!/usr/bin/env bash
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
[ "${1:-}" = "--summary" ] || exit 1
cat "$here/fake.openai-summary.json"
"""
FAKE_OPENAI_KEY = "sess-FAKEtestKEY0123456789abcdefXYZ"
OPENAI_VARS = ("OPENAI_SESSION_KEY", "OPENAI_ORG_ID")


class CollectAllClaudeCreditsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.raw = Path(tmp.name) / "raw"
        self.raw.mkdir()
        self.agent = Path(tmp.name) / "agent-scripts"
        self.agent.mkdir()

    def call_run(self, func_def, func_name, job="claude-credits"):
        script = "\n".join([
            f"R='{self.raw}'", f"S='{self.agent}'", f"HERE='{REPO / 'bin'}'",
            "ts=2026-12-03_1605", "now=" + NOW,
            "N='input_tokens:null,output_tokens:null,total_tokens:null,cost_usd:null'",
            "rc=0",
            _run_function_source(),
            func_def,
            f"run {job} {func_name}; crc=$?",
            'echo "RET=$crc"',
        ])
        env = {k: v for k, v in os.environ.items() if k not in KEY_VARS + OPENAI_VARS}
        proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
        for secret in (FAKE_KEY, FAKE_ORG, FAKE_ID_PREFIX, FAKE_OPENAI_KEY):
            self.assertNotIn(secret, proc.stdout + proc.stderr)
        return proc

    def install_fake_upstream(self, body):
        """가짜 agent-scripts(원 스크립트, 응답, 키가 든 .env)를 만들고 .env 경로를 돌려줘요."""
        script = self.agent / "claude-organizations-prepaid-credits.sh"
        script.write_text(FAKE_SCRIPT)
        script.chmod(0o755)
        (self.agent / "fake.response.json").write_text(json.dumps(body))
        env_file = self.agent / ".env"
        env_file.write_text(ENV_FILE_OK)
        env_file.chmod(0o600)
        return env_file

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
        # 레코드의 service 는 open-bot 이어도 raw 파일명은 작업 이름 claude-credits 그대로예요.
        proc = self.call_run("svc(){ echo '{\"service\":\"open-bot\"}'; }", "svc")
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
        env_file = self.install_fake_upstream(SAMPLE)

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

    def test_multi_tranche_output_is_one_file(self):
        # 크레딧마다 한 줄이라 여러 줄을 내도 run() 은 그대로 서비스당 파일 하나로 OK 처리해요.
        func = _function_line("claude_credits")
        self.install_fake_upstream(response(
            tranche(),
            tranche(name="Promo B", granted_amount_minor_units=5000, remaining_amount_minor_units=5000,
                    expires_at="2026-12-05T20:00:00Z", granted_at="2026-11-20T01:00:00Z"),
        ))
        proc = self.call_run(func, "claude_credits")
        out = self.raw / "2026-12-03_1605_claude-credits.jsonl"
        self.assertIn(f"OK {out}", proc.stdout)
        self.assertNotIn("FAIL", proc.stdout)
        self.assertIn("RET=0", proc.stdout)
        self.assertEqual(self.files(), [out.name])
        lines = out.read_text().splitlines()
        self.assertEqual([(json.loads(line)["service"], json.loads(line)["model"]) for line in lines],
                         [("open-bot", "anthropic · Promo B 2026-11-20 $50"), ("open-bot", SAMPLE_MODEL)])
        self.assertEqual(out.read_text(), "".join(line + "\n" for line in lines))

    def test_all_expired_writes_total_line_not_skip(self):
        func = _function_line("claude_credits")
        self.install_fake_upstream(response(tranche(expires_at="2026-12-01T00:00:00Z")))
        proc = self.call_run(func, "claude_credits")
        out = self.raw / "2026-12-03_1605_claude-credits.jsonl"
        self.assertIn(f"OK {out}", proc.stdout)
        self.assertNotIn("SKIP", proc.stdout)
        self.assertEqual([json.loads(line) for line in out.read_text().splitlines()], [total_record(SAMPLE_TOTALS)])

    def test_open_bot_series_stay_apart_across_providers(self):
        # collect-all.sh 한 번의 실행에서 openai 와 claude-credits 는 같은 now(ts)로 service open-bot,
        # metric credit_used_pct 줄을 내요. 그래서 대시보드 시리즈(service|metric|note)와 ingest 중복 제거 키
        # (ts+service+metric+note)를 가르는 건 note 앞의 출처 제공자예요. 접두사 뒤 라벨이 같아도
        # (아래는 둘 다 "Credit grant 2026-11-15 $100") 겹치지 않고, 크레딧마다 사용률과 리셋이 따로예요.
        # raw 파일명과 OK 로그의 이름은 작업 이름(openai, claude-credits) 그대로예요.
        env_file = self.install_fake_upstream(response(tranche(name="Credit grant", granted_at="2026-11-15T00:00:00Z")))
        with env_file.open("a") as f:
            f.write(f"OPENAI_SESSION_KEY={FAKE_OPENAI_KEY}\n")
        upstream = self.agent / "openai-billing-credit-grants.sh"
        upstream.write_text(FAKE_OPENAI_SCRIPT)
        upstream.chmod(0o755)
        (self.agent / "fake.openai-summary.json").write_text(json.dumps({
            "total": {"used_usd": 11.7, "granted_usd": 100.0, "used_percent": 11.7},
            "grants": [{"received": "2026-11-15", "state": "Available", "expires": "2027-03-01",
                        "expires_at": "2027-03-01T15:30:00+09:00",
                        "used_usd": 11.7, "granted_usd": 100.0, "used_percent": 11.7}]}))

        outs = []
        for job, func in (("openai", "openai"), ("claude-credits", "claude_credits")):
            proc = self.call_run(_function_line(func), func, job=job)
            out = self.raw / f"2026-12-03_1605_{job}.jsonl"
            self.assertIn(f"OK {out}", proc.stdout)
            self.assertIn("RET=0", proc.stdout)
            outs.append(out)
        self.assertEqual(self.files(), ["2026-12-03_1605_claude-credits.jsonl", "2026-12-03_1605_openai.jsonl"])

        recs = [json.loads(line) for out in outs for line in out.read_text().splitlines()]
        note_map = log_raw_note_map()
        series = [dashboard_series(rec, note_map) for rec in recs]
        self.assertEqual(series, [
            "open-bot|credit_used_pct|openai · Credit grant 2026-11-15 $100",
            "open-bot|credit_used_pct|anthropic · Credit grant 2026-11-15 $100",
        ])
        self.assertEqual({rec["collected_at"] for rec in recs}, {NOW})
        self.assertEqual(len({(rec["collected_at"], s) for rec, s in zip(recs, series)}), len(recs))
        self.assertEqual([(rec["used_percent"], rec["reset_at"]) for rec in recs],
                         [(11.7, "2027-03-01T15:30:00+09:00"), (39.95, SAMPLE_RESET)])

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
