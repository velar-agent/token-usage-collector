"""bin/openai-credits-collect.sh 와 collect-all.sh 의 SKIP 처리를 검사해요.

실제 OpenAI API·실제 키는 쓰지 않아요. 임시 디렉터리에 가짜 openai-billing-credit-grants.sh 를 만들고
AGENT_SCRIPTS_DIR 로 가리켜요. collect-all.sh 는 통째로 실행하지 않고 run() 함수와 openai() 만 떼어 내 검사해요.
log_raw.py 는 실행하지 않아요(실제 대시보드로 보낼 수 있어요). 대시보드 시리즈 키는 같은 규칙으로 따로 만들어 확인해요.
"""

import ast
import json
import os
import shlex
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
LOG_RAW = REPO / "bin" / "log_raw.py"
NOW = "2026-12-03T16:05:01+09:00"
FAKE_KEY = "sess-FAKEtestKEY0123456789abcdefXYZ"
KST = timezone(timedelta(hours=9))
# 크레딧 기록의 service 는 open-bot 이에요(Claude 크레딧과 같은 서비스, 작업 이름·raw 파일명은 openai 그대로예요).
# note(= model) 앞에는 출처 제공자가 붙어요. 가운뎃점은 U+00B7 로 못 박아서 비슷하게 생긴 다른 점이면 실패해요.
NOTE_PREFIX = "openai \u00b7 "

# expires_at 은 agent-scripts --summary 처럼 expires 와 같은 날의 +09:00 시각이에요.
# 가장 이른 Available 만료는 2027-01-31T08:44:47+09:00 이에요(자정이 아니에요). Available 은 두 건이라 줄도 두 개예요.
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


# 수집기는 Available 건의 received·granted_usd·used_percent 형식도 검사해요. 테스트가 주지 않은 값은 이걸로 채워요.
GRANT_DEFAULTS = {"received": "2026-10-01", "used_usd": 0.0, "granted_usd": 50.0, "used_percent": 0.0}
MISSING = object()  # 테스트 케이스에서 키를 아예 빼라는 표시예요.


def summary_with(*grants):
    """SUMMARY_OK 의 total 에 주어진 grants 만 붙여요. 빠진 received·used_usd·granted_usd·used_percent 는 기본값으로 채워요."""
    return {"total": SUMMARY_OK["total"], "grants": [{**GRANT_DEFAULTS, **g} for g in grants]}


def expected_record(model, used_percent, reset_at, used_usd, granted_usd, received, expires):
    """SUMMARY_OK 합계(24.68% = $61.7 / $250)를 담은 기대 레코드를 키 순서대로 만들어요. model 은 접두사까지 넣은 값이에요."""
    return {"collected_at": NOW, "service": "open-bot", "model": model,
            "period_start": None, "period_end": None,
            "input_tokens": None, "output_tokens": None, "total_tokens": None, "cost_usd": None,
            "used_percent": used_percent, "limit_type": "credit", "reset_at": reset_at,
            "source": "openai-billing-credit-grants.sh",
            "used_usd": used_usd, "granted_usd": granted_usd, "received": received, "expires": expires,
            "total_used_percent": 24.68, "total_used_usd": 61.7, "total_granted_usd": 250.0}


# SUMMARY_OK 의 Available 두 건이 만료가 이른 순으로 내는 줄이에요.
SUMMARY_OK_RECORDS = [
    expected_record("openai · Credit grant 2026-10-01 $50", 0.0, "2027-01-31T08:44:47+09:00",
                    0.0, 50.0, "2026-10-01", "2027-01-31"),
    expected_record("openai · Credit grant 2026-11-15 $100", 11.7, "2027-03-01T15:30:00+09:00",
                    11.7, 100.0, "2026-11-15", "2027-03-01"),
]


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

    log_raw.py: service 는 그대로, note = NOTE_MAP.get(model, model), metric = f"{limit_type}_used_pct"
    (credit → credit_used_pct). ingest 중복 제거 키(ts+service+metric+note)도 한 번 실행한 줄끼리는 ts 가 같아서
    이 키로 갈려요.
    """
    lt = rec.get("limit_type") or "weekly"
    lt = {"weekly_all": "weekly", "5h": "session", "window": "session"}.get(lt, lt)
    note = note_map.get(rec.get("model"), rec.get("model"))
    return f"{rec['service']}|{lt}_used_pct|{note}"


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
    "used_usd", "granted_usd", "received", "expires",
    "total_used_percent", "total_used_usd", "total_granted_usd",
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

    def collect_records(self, summary, **extra_env):
        self.set_summary(summary)
        proc = self.run_collect(env_key=FAKE_KEY, **extra_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        recs = [json.loads(line) for line in proc.stdout.splitlines()]
        for rec in recs:
            self.assertEqual(list(rec), EXPECTED_KEYS)
            self.assert_open_bot_credit(rec)
        return recs

    def assert_open_bot_credit(self, rec):
        """성공한 줄(합계 줄 포함)은 모두 서비스 open-bot 의 크레딧 줄이고, note(= model)가 출처 제공자로 시작해요."""
        self.assertEqual(rec["service"], "open-bot")
        self.assertEqual(rec["limit_type"], "credit")
        self.assertTrue(rec["model"].startswith(NOTE_PREFIX), rec["model"])
        self.assertGreater(len(rec["model"]), len(NOTE_PREFIX), rec["model"])

    def called(self):
        return (self.dir / "calls.log").exists()

    def assert_skip(self, proc):
        self.assertEqual(proc.returncode, 78, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn("skipping OpenAI credits", proc.stderr)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)

    def assert_fail(self, proc, message):
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(proc.stdout, "")
        self.assertIn(message, proc.stderr)
        self.assertNotIn("skipping", proc.stderr)
        self.assertEqual(len(proc.stderr.strip().splitlines()), 1, proc.stderr)

    # (1) Available 건마다 한 줄이고 만료가 이른 순이에요. Pending/Inactive/Expired 건과 합계 줄은 없어요.
    def test_each_available_grant_becomes_one_record(self):
        proc = self.run_collect(env_key=FAKE_KEY)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 2, proc.stdout)
        recs = [json.loads(line) for line in lines]
        for rec in recs:
            self.assertEqual(list(rec), EXPECTED_KEYS)
            self.assert_open_bot_credit(rec)
        self.assertEqual(recs, SUMMARY_OK_RECORDS)
        # jq 는 가운뎃점을 JSON 이스케이프 없이 UTF-8 문자 그대로 써요(대시보드 "원본" 링크에도 그대로 보여요).
        # 아래 기대 문자열의 \u00b7 은 Python 이스케이프라 같은 문자예요.
        self.assertIn('"service":"open-bot","model":"openai \u00b7 Credit grant 2026-10-01 $50",', lines[0])
        self.assertIn('"used_percent":11.7,', lines[1])  # 반올림하지 않은 숫자 그대로
        self.assertIn('"total_used_percent":24.68,', lines[1])
        self.assertNotIn("Platform credit grants", proc.stdout)
        for rec in recs:
            # log_raw.py 의 kst() 를 거쳐도 그대로예요.
            self.assertEqual(log_raw_kst(rec["reset_at"]), rec["reset_at"])
        self.assertEqual((self.dir / "calls.args").read_text(), "--summary\n")
        self.assertEqual((self.dir / "calls.stdin").read_text().strip(), "notty")

    def test_grant_without_expiry_has_null_reset_at(self):
        summary = json.loads(json.dumps(SUMMARY_OK))
        for g in summary["grants"]:
            if g["state"] == "Available":
                g["expires"] = None
                g["expires_at"] = None
        recs = self.collect_records(summary)
        # 만료가 없는 건끼리는 받은 날짜 순이에요.
        self.assertEqual([(r["model"], r["reset_at"], r["expires"]) for r in recs], [
            ("openai · Credit grant 2026-10-01 $50", None, None),
            ("openai · Credit grant 2026-11-15 $100", None, None),
        ])

    # 라벨은 받은 날짜와 지급액(정수면 소수점 없이)이에요. 같은 날 받은 같은 금액이면 (exp 만료일)/(no expiry)를,
    #     그래도 겹치면 줄 순서(만료 이른 순, 만료 없는 건은 맨 뒤, 같으면 받은 날짜 순)대로 #1, #2 를 붙여요.
    #     출처 제공자 "openai · " 는 접미사까지 붙인 라벨 맨 앞에 붙어요. 입력 순서를 뒤집어도 줄 순서와 라벨은 같아요.
    def test_labels_are_distinct_per_grant(self):
        grants = [
            {"received": "2026-11-01", "granted_usd": 100.0, "expires": "2027-03-01",
             "expires_at": "2027-03-01T10:00:00+09:00"},
            {"received": "2026-11-02", "granted_usd": 12.5, "expires": "2027-04-01",
             "expires_at": "2027-04-01T18:00:00+09:00"},
            {"received": "2026-11-03", "granted_usd": 10, "expires": None, "expires_at": None},
            {"received": "2026-11-01", "granted_usd": 100, "expires": "2027-02-01",
             "expires_at": "2027-02-01T10:00:00+09:00"},
            {"received": "2026-11-04", "granted_usd": 20.0, "expires": None, "expires_at": None},
            {"received": "2026-11-02", "granted_usd": 12.5, "expires": "2027-04-01",
             "expires_at": "2027-04-01T06:00:00+09:00"},
            {"received": "2026-11-04", "granted_usd": 20.0, "expires": "2027-05-01",
             "expires_at": "2027-05-01T10:00:00+09:00"},
            {"received": "2026-11-05", "granted_usd": 7.25, "expires": "2027-06-01",
             "expires_at": "2027-06-01T10:00:00+09:00"},
        ]
        expected = [
            ("openai · Credit grant 2026-11-01 $100 (exp 2027-02-01)", "2027-02-01T10:00:00+09:00", "2027-02-01"),
            ("openai · Credit grant 2026-11-01 $100 (exp 2027-03-01)", "2027-03-01T10:00:00+09:00", "2027-03-01"),
            ("openai · Credit grant 2026-11-02 $12.5 (exp 2027-04-01) #1", "2027-04-01T06:00:00+09:00", "2027-04-01"),
            ("openai · Credit grant 2026-11-02 $12.5 (exp 2027-04-01) #2", "2027-04-01T18:00:00+09:00", "2027-04-01"),
            ("openai · Credit grant 2026-11-04 $20 (exp 2027-05-01)", "2027-05-01T10:00:00+09:00", "2027-05-01"),
            ("openai · Credit grant 2026-11-05 $7.25", "2027-06-01T10:00:00+09:00", "2027-06-01"),
            ("openai · Credit grant 2026-11-03 $10", None, None),
            ("openai · Credit grant 2026-11-04 $20 (no expiry)", None, None),
        ]
        for label, order in (("as given", grants), ("reversed", grants[::-1])):
            with self.subTest(label):
                recs = self.collect_records(summary_with(*({"state": "Available", **g} for g in order)))
                self.assertEqual([(r["model"], r["reset_at"], r["expires"]) for r in recs], expected)
                models = [r["model"] for r in recs]
                self.assertEqual(len(set(models)), len(models), models)

    # 겹친 라벨의 접미사는 reset_at 으로만 정해요. reset_at 이 있으면 expires 가 없거나 날짜가 달라도
    # (exp <reset_at 의 앞 10자>)예요. reset_at 이 null 인 건만 (no expiry)예요.
    def test_label_suffix_follows_reset_at(self):
        cases = {
            "expires date differs from reset_at": (
                [{"expires": None, "expires_at": None},
                 {"expires": "2027-01-31", "expires_at": "2026-12-13T08:44:47+09:00"}],
                [("openai · Credit grant 2026-11-06 $30 (exp 2026-12-13)", "2026-12-13T08:44:47+09:00", "2027-01-31"),
                 ("openai · Credit grant 2026-11-06 $30 (no expiry)", None, None)]),
            "ISO expires_at without expires": (
                [{"expires": None, "expires_at": None},
                 {"expires": None, "expires_at": "2027-07-01T09:00:00+09:00"}],
                [("openai · Credit grant 2026-11-06 $30 (exp 2027-07-01)", "2027-07-01T09:00:00+09:00", None),
                 ("openai · Credit grant 2026-11-06 $30 (no expiry)", None, None)]),
            # 1797119087 은 2026-12-12T23:44:47Z 라서, 날짜는 KST 로 맞춘 reset_at 의 2026-12-13 이에요.
            "unix expires_at without expires": (
                [{"expires": "2027-01-31", "expires_at": "2027-01-31T08:44:47+09:00"},
                 {"expires": None, "expires_at": 1797119087}],
                [("openai · Credit grant 2026-11-06 $30 (exp 2026-12-13)", "2026-12-13T08:44:47+09:00", None),
                 ("openai · Credit grant 2026-11-06 $30 (exp 2027-01-31)", "2027-01-31T08:44:47+09:00",
                  "2027-01-31")]),
        }
        for label, (grants, expected) in cases.items():
            with self.subTest(label):
                recs = self.collect_records(summary_with(*(
                    {"state": "Available", "received": "2026-11-06", "granted_usd": 30.0, **g} for g in grants)))
                self.assertEqual([(r["model"], r["reset_at"], r["expires"]) for r in recs], expected)

    # (a) expires_at 의 실제 시각을 그대로 써요. 자정으로 내리지 않아요.
    def test_reset_at_keeps_full_expiry_time(self):
        recs = self.collect_records(summary_with(
            {"state": "Available", "expires": "2026-12-13", "expires_at": "2026-12-13T08:44:47+09:00"}))
        self.assertEqual([(r["reset_at"], r["expires"]) for r in recs],
                         [("2026-12-13T08:44:47+09:00", "2026-12-13")])
        self.assertEqual(log_raw_kst(recs[0]["reset_at"]), recs[0]["reset_at"])

    # (b) expires_at 이 없는 구버전 --summary 는 건마다 expires 날짜의 00:00:00+09:00 으로 폴백해요.
    def test_reset_at_falls_back_to_midnight_without_expires_at(self):
        summary = json.loads(json.dumps(SUMMARY_OK))
        for g in summary["grants"]:
            del g["expires_at"]
        recs = self.collect_records(summary)
        self.assertEqual([(r["model"], r["reset_at"], r["expires"]) for r in recs], [
            ("openai · Credit grant 2026-10-01 $50", "2027-01-31T00:00:00+09:00", "2027-01-31"),
            ("openai · Credit grant 2026-11-15 $100", "2027-03-01T00:00:00+09:00", "2027-03-01"),
        ])
        for rec in recs:
            self.assertEqual(log_raw_kst(rec["reset_at"]), rec["reset_at"])

    # (c) Pending/Inactive/Expired 건은 만료가 더 일러도 줄이 없어요. Available 건만 만료 순으로 나와요.
    def test_reset_at_ignores_earlier_expiry_of_other_states(self):
        recs = self.collect_records(summary_with(
            {"state": "Pending", "expires": "2026-12-04", "expires_at": "2026-12-04T01:00:00+09:00"},
            {"state": "Available", "received": "2026-11-15", "expires": "2027-03-01",
             "expires_at": "2027-03-01T15:30:00+09:00"},
            {"state": "Inactive", "expires": "2026-12-05", "expires_at": "2026-12-05T02:00:00+09:00"},
            {"state": "Available", "received": "2026-11-16", "expires": "2027-02-01",
             "expires_at": "2027-02-01T12:34:56+09:00"},
            {"state": "Expired", "expires": "2026-11-30", "expires_at": "2026-11-30T03:00:00+09:00"},
        ))
        self.assertEqual([(r["model"], r["reset_at"], r["expires"]) for r in recs], [
            ("openai · Credit grant 2026-11-16 $50", "2027-02-01T12:34:56+09:00", "2027-02-01"),
            ("openai · Credit grant 2026-11-15 $50", "2027-03-01T15:30:00+09:00", "2027-03-01"),
        ])

    # (d) 유닉스 초(소수 포함)도 +09:00 ISO 로 바꾸고, ISO 문자열 건과 섞여 있어도 만료 순으로 줄을 내요.
    #     1797119087 은 2026-12-12T23:44:47Z 라서 UTC 로 포맷하면 하루 이른 23:44:47 이 나와요.
    #     box 는 Asia/Seoul 이라 시스템 시간대를 바꿔 가며 확인해요.
    def test_unix_expires_at_becomes_kst_iso(self):
        for expires_at in (1797119087, 1797119087.75):
            for time_zone in ("UTC0", "EST5", "KST-9"):
                with self.subTest(expires_at=expires_at, time_zone=time_zone):
                    recs = self.collect_records(summary_with(
                        {"state": "Available", "expires": "2027-01-31",
                         "expires_at": "2027-01-31T08:44:47+09:00"},
                        {"state": "Available", "expires": "2026-12-13", "expires_at": expires_at},
                    ), TZ=time_zone)
                    self.assertEqual([(r["reset_at"], r["expires"]) for r in recs], [
                        ("2026-12-13T08:44:47+09:00", "2026-12-13"),
                        ("2027-01-31T08:44:47+09:00", "2027-01-31"),
                    ])
                    for rec in recs:
                        self.assertEqual(log_raw_kst(rec["reset_at"]), rec["reset_at"])

    # Available 건이 하나도 없으면 대시보드에서 수집 없음으로 보이지 않게 합계 한 줄만 내요. 이 줄에도 접두사가 붙어요.
    def test_total_line_only_without_available_grants(self):
        others = [g for g in SUMMARY_OK["grants"] if g["state"] != "Available"]
        for label, grants in (("only other states", others), ("no grants", [])):
            with self.subTest(label):
                recs = self.collect_records({"total": SUMMARY_OK["total"], "grants": grants})
                self.assertEqual(recs, [expected_record("openai · Platform credit grants", 24.68, None,
                                                        61.7, 250.0, None, None)])

    # 대시보드 시리즈(service|metric|note)와 ingest 중복 제거 키(ts+service+metric+note)가 건마다 달라요.
    # 서비스 open-bot 에는 Claude 크레딧도 같은 ts 로 들어와서, 출처는 note 앞의 "openai · " 로 갈려요.
    def test_each_grant_is_its_own_open_bot_series(self):
        note_map = log_raw_note_map()
        recs = self.collect_records(summary_with(
            {"state": "Available", "received": "2026-11-15", "granted_usd": 100.0, "expires": "2027-03-01",
             "expires_at": "2027-03-01T15:30:00+09:00", "used_percent": 11.7},
            {"state": "Available", "received": "2026-11-15", "granted_usd": 100.0, "expires": None,
             "expires_at": None, "used_percent": 0.0},
            {"state": "Available", "received": "2026-10-01", "granted_usd": 50.0, "expires": "2027-01-31",
             "expires_at": "2027-01-31T08:44:47+09:00", "used_percent": 42.0},
        ))
        series = [dashboard_series(rec, note_map) for rec in recs]
        self.assertEqual(series, [
            "open-bot|credit_used_pct|openai · Credit grant 2026-10-01 $50",
            "open-bot|credit_used_pct|openai · Credit grant 2026-11-15 $100 (exp 2027-03-01)",
            "open-bot|credit_used_pct|openai · Credit grant 2026-11-15 $100 (no expiry)",
        ])
        # 시리즈마다 자기 사용률과 리셋을 가져요.
        self.assertEqual([(rec["used_percent"], rec["reset_at"]) for rec in recs], [
            (42.0, "2027-01-31T08:44:47+09:00"), (11.7, "2027-03-01T15:30:00+09:00"), (0.0, None)])
        self.assertEqual(len({rec["collected_at"] for rec in recs}), 1)
        self.assertEqual(len({(rec["collected_at"], s) for rec, s in zip(recs, series)}), len(recs))
        # 합계 한 줄도 open-bot 아래 openai 시리즈예요. NOTE_MAP 은 어느 줄의 note 도 바꾸지 않아요.
        total = self.collect_records({"total": SUMMARY_OK["total"], "grants": []})
        self.assertEqual([dashboard_series(rec, note_map) for rec in total],
                         ["open-bot|credit_used_pct|openai · Platform credit grants"])
        for rec in recs + total:
            self.assertNotIn(rec["model"], note_map)

    def test_malformed_available_grant_is_failure(self):
        # 대시보드 줄(사용률·라벨)을 만들 수 없으면 건너뛰지 않고 실패예요. 정상 건이 함께 있어도 한 줄도 내지 않아요.
        percent_msg = "non-numeric used_percent on an Available grant"
        received_msg = "invalid received date on an Available grant"
        granted_msg = "non-numeric granted_usd on an Available grant"
        cases = {
            "used_percent null": ({"used_percent": None}, percent_msg),
            "used_percent string": ({"used_percent": "0.0"}, percent_msg),
            "used_percent missing": ({"used_percent": MISSING}, percent_msg),
            "received slashes": ({"received": "2026/10/01"}, received_msg),
            "received with time": ({"received": "2026-10-01T00:00:00+09:00"}, received_msg),
            "received trailing newline": ({"received": "2026-10-01\n"}, received_msg),
            "received empty": ({"received": ""}, received_msg),
            "received null": ({"received": None}, received_msg),
            "received number": ({"received": 20261001}, received_msg),
            "received missing": ({"received": MISSING}, received_msg),
            "granted_usd null": ({"granted_usd": None}, granted_msg),
            "granted_usd string": ({"granted_usd": "50.0"}, granted_msg),
            "granted_usd missing": ({"granted_usd": MISSING}, granted_msg),
        }
        good, bad_base = SUMMARY_OK["grants"][1], SUMMARY_OK["grants"][2]
        for label, (changes, message) in cases.items():
            with self.subTest(label):
                bad = {k: v for k, v in {**bad_base, **changes}.items() if v is not MISSING}
                self.set_summary({"total": SUMMARY_OK["total"], "grants": [good, bad]})
                self.assert_fail(self.run_collect(env_key=FAKE_KEY), message)
        with self.subTest("other states are not checked"):
            junk = {"received": "someday", "granted_usd": "50", "used_percent": None}
            recs = self.collect_records({"total": SUMMARY_OK["total"], "grants": [
                g if g["state"] == "Available" else {**g, **junk} for g in SUMMARY_OK["grants"]]})
            self.assertEqual([r["model"] for r in recs],
                             ["openai · Credit grant 2026-10-01 $50", "openai · Credit grant 2026-11-15 $100"])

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
            # 정규식 끝이 $ 면 끝 줄바꿈 앞에서도 맞아서 통과했어요. \z 라서 실패예요(fromisoformat 도 거부해요).
            "trailing newline": {"expires": "2027-01-31", "expires_at": "2027-01-31T08:44:47+09:00\n"},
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
            recs = self.collect_records(summary_with(
                {"state": "Pending", "expires": "soon", "expires_at": "soon"},
                {"state": "Expired", "expires_at": True},
                {"state": "Available", "expires": "2027-01-31", "expires_at": "2027-01-31T08:44:47+09:00"},
            ))
            self.assertEqual([r["reset_at"] for r in recs], ["2027-01-31T08:44:47+09:00"])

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
        self.assertEqual([json.loads(line)["service"] for line in proc.stdout.splitlines()],
                         ["open-bot", "open-bot"])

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
                self.assertEqual(len(proc.stdout.splitlines()), 2)  # Available 두 건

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


def _function_line(name):
    """collect-all.sh 에서 한 줄짜리 함수 정의 name(){ … } 를 찾아요."""
    found = [line for line in COLLECT_ALL.read_text().splitlines() if line.startswith(name + "(){")]
    if len(found) != 1:
        raise AssertionError(f"expected one {name}() definition in collect-all.sh, found {len(found)}")
    return found[0]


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
        # 레코드의 service 는 open-bot 이어도 raw 파일명은 작업 이름 openai 그대로예요.
        proc = self.call_run("echo '{\"service\":\"open-bot\"}'")
        self.assertIn(f"OK {self.raw}/2026-12-03_1605_openai.jsonl", proc.stdout)
        self.assertIn("RET=0", proc.stdout)
        self.assertEqual(self.files(), ["2026-12-03_1605_openai.jsonl"])

    def test_multi_line_output_is_one_file(self):
        # openai 수집기는 Available 건마다 한 줄이라 여러 줄을 내요. run() 은 그대로 한 파일로 OK 처리해요.
        line1 = '{"service":"open-bot","model":"openai · Credit grant 2026-10-01 $50"}'
        line2 = '{"service":"open-bot","model":"openai · Credit grant 2026-11-15 $100"}'
        proc = self.call_run(f"echo {shlex.quote(line1)}; echo {shlex.quote(line2)}")
        out = self.raw / "2026-12-03_1605_openai.jsonl"
        self.assertIn(f"OK {out}", proc.stdout)
        self.assertNotIn("FAIL", proc.stdout)
        self.assertIn("RET=0 RC=0", proc.stdout)
        self.assertEqual(self.files(), ["2026-12-03_1605_openai.jsonl"])
        self.assertEqual(out.read_text(), line1 + "\n" + line2 + "\n")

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

    def call_openai_function(self, agent):
        """collect-all.sh 의 openai(){ … } 정의를 그대로 떼어 와 run openai openai 로 돌려요(S 는 가짜 agent-scripts)."""
        script = "\n".join([
            f"R={shlex.quote(str(self.raw))}", f"S={shlex.quote(str(agent))}",
            f"HERE={shlex.quote(str(REPO / 'bin'))}", "ts=2026-12-03_1605", "now=" + NOW,
            "N='input_tokens:null,output_tokens:null,total_tokens:null,cost_usd:null'",
            "rc=0",
            _run_function_source(),
            _function_line("openai"),
            "run openai openai; crc=$?",
            'echo "RET=$crc RC=$rc"',
        ])
        env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_SESSION_KEY", "OPENAI_ORG_ID")}
        proc = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=30)
        self.assertNotIn(FAKE_KEY, proc.stdout + proc.stderr)
        return proc

    def test_openai_function_end_to_end(self):
        # collect-all.sh 의 openai() 로 가짜 agent-scripts 의 수집기까지 돌려요. 작업 이름·raw 파일명·SKIP 로그는
        # openai(_openai.jsonl) 그대로이고, 파일 안 레코드만 service open-bot·note "openai · …" 예요.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        agent = Path(tmp.name)
        upstream = agent / "openai-billing-credit-grants.sh"
        upstream.write_text(FAKE_SCRIPT)
        upstream.chmod(0o755)
        (agent / "fake.summary.json").write_text(json.dumps(SUMMARY_OK))
        env_file = agent / ".env"
        env_file.write_text(f"OPENAI_SESSION_KEY={FAKE_KEY}\n")
        env_file.chmod(0o600)

        proc = self.call_openai_function(agent)
        out = self.raw / "2026-12-03_1605_openai.jsonl"
        self.assertIn(f"OK {out}", proc.stdout)
        self.assertIn("RET=0 RC=0", proc.stdout)
        self.assertEqual(self.files(), [out.name])
        self.assertEqual([json.loads(line) for line in out.read_text().splitlines()], SUMMARY_OK_RECORDS)

        out.unlink()
        env_file.unlink()
        proc = self.call_openai_function(agent)
        self.assertIn(f"SKIP openai: OPENAI_SESSION_KEY not set in env or {env_file}; skipping OpenAI credits",
                      proc.stdout)
        self.assertIn("RET=0 RC=0", proc.stdout)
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
