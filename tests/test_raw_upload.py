"""bin/raw_upload.py 의 raw 업로드와 bin/log_raw.py 의 호출 순서를 검사해요.

실제 네트워크는 절대 쓰지 않아요. raw_upload._NO_REDIRECT_OPENER 를 가짜로 바꾸고, 혹시 빠져나가는
연결이 있으면 테스트가 실패하도록 socket 연결·이름 조회·urlopen 도 막아요.
키 값은 테스트마다 무작위로 만들어요(이 파일에 적힌 키는 없어요).
log_raw.py 는 실제 /workspace/token-usage 를 건드리지 않게 BASE·DONE 을 임시 디렉터리로 바꾼 namespace 에서만 돌려요.
"""

import contextlib
import http.client
import io
import json
import os
import secrets
import stat
import subprocess
import sys
import tempfile
import traceback
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
BIN = REPO / "bin"
LOG_RAW = BIN / "log_raw.py"
RAW_UPLOAD = BIN / "raw_upload.py"
# log_raw.py 와 같은 방식(bin/ 을 sys.path 에 넣고 import)이라 raw_upload 모듈 객체가 하나예요.
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))
import raw_upload  # noqa: E402

KST = timezone(timedelta(hours=9))
DEV_INGEST = "https://usage-dashboard-dev.velar-agent.duckdns.org/api/ingest"
PROD_INGEST = "https://usage-dashboard.velar-agent.duckdns.org/api/ingest"
DEV_UPLOAD = "https://usage-dashboard-dev.velar-agent.duckdns.org/api/raw/upload"
PROD_UPLOAD = "https://usage-dashboard.velar-agent.duckdns.org/api/raw/upload"
RAW_NAME = "2026-12-03_1510_openai.jsonl"
MTIME = datetime(2026, 12, 3, 15, 10, 2, tzinfo=KST)
MTIME_ISO = "2026-12-03T15:10:02+09:00"
ROW = {"collected_at": "2026-12-03T15:10:01+09:00", "service": "codex", "model": "ChatGPT prolite",
       "used_percent": 36, "limit_type": "weekly", "reset_at": "2026-12-08T00:00:00Z",
       "source": "codex-account-rateLimits-read.py"}
OK_BODY = b'{"ok":true,"name":"2026-12-03_1510_openai.jsonl","size":300,"replaced":false}'


def load_log_raw_namespace(env=None):
    """log_raw.py 를 메인 루프 없이 불러와요(tests/test_log_raw_https.py 와 같은 방식)."""
    prefix = LOG_RAW.read_text(encoding="utf-8").split("done = set(", 1)[0]
    ns = {"__name__": "log_raw_under_test", "__file__": str(LOG_RAW)}
    with mock.patch.dict(os.environ, env or {}, clear=True):
        exec(compile(prefix, str(LOG_RAW), "exec"), ns)
    return ns


def http_error(url, code, reason, body=b""):
    return urllib.error.HTTPError(url, code, reason, {}, io.BytesIO(body))


def error_factory(code, reason, body=b""):
    """요청마다 새 HTTPError 를 만들어요(같은 오류를 여러 번 올릴 때 본문을 다시 읽을 수 있게)."""
    return lambda req: http_error(req.full_url, code, reason, body)


def exception_text(exc):
    """예외를 cron 로그에 찍히는 모양 그대로(연결된 예외 포함) 문자열로 만들어요."""
    text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return text + repr(exc.__context__) + repr(exc.__cause__)


class FakeResponse:
    def __init__(self, body):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """URL 마다 정해 둔 결과를 차례로 돌려줘요(마지막 결과는 계속 반복해요).

    결과가 bytes 면 200 응답 본문, 예외면 그 예외를 올리고, 함수면 요청을 넘겨 부른 결과를 써요.
    """

    def __init__(self, script):
        self.script = {url: list(outcomes) for url, outcomes in script.items()}
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        outcomes = self.script.get(request.full_url)
        if not outcomes:
            raise AssertionError(f"unexpected request to {request.full_url}")
        outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if callable(outcome):
            outcome = outcome(request)
        if isinstance(outcome, BaseException):
            raise outcome
        return FakeResponse(outcome)


class RawUploadTestCase(unittest.TestCase):
    """네트워크 차단, 재시도 sleep 기록, 임시 키 파일, INGEST_* 환경 정리를 해 둬요."""

    def setUp(self):
        super().setUp()
        self.network_attempts = []

        def refuse(*args, **kwargs):
            self.network_attempts.append(args)
            raise ConnectionRefusedError("real network access is blocked in tests")

        for target in ("socket.socket.connect", "socket.create_connection", "socket.getaddrinfo",
                       "urllib.request.urlopen"):
            self._start(mock.patch(target, side_effect=refuse))
        self.addCleanup(lambda: self.assertEqual(self.network_attempts, [], "a test tried to use the real network"))
        self.sleeps = []
        self._start(mock.patch.object(raw_upload.time, "sleep", side_effect=self.sleeps.append))

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.dev_key = secrets.token_urlsafe(24)
        self.prod_key = secrets.token_urlsafe(24)
        self.dev_key_file = self.tmp / "dev-ingest.txt"
        self.prod_key_file = self.tmp / "prod-ingest.txt"
        self.dev_key_file.write_text(self.dev_key + "\n")
        self.prod_key_file.write_text(self.prod_key + "\n")
        env = {k: v for k, v in os.environ.items() if not k.startswith("INGEST_")}
        env.update(INGEST_KEY_FILE=str(self.dev_key_file), INGEST_PROD_KEY_FILE=str(self.prod_key_file))
        self._start(mock.patch.dict(os.environ, env, clear=True))

    def _start(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def install_opener(self, script):
        opener = FakeOpener(script)
        self._start(mock.patch.object(raw_upload, "_NO_REDIRECT_OPENER", opener))
        return opener

    def write_raw(self, name=RAW_NAME, content=None, directory=None, mtime=MTIME):
        path = (directory or self.tmp) / name
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(json.dumps(ROW) + "\n" if content is None else content, encoding="utf-8")
        os.utime(path, (mtime.timestamp(), mtime.timestamp()))
        return path

    def run_upload(self, path, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        result = exc = None
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = raw_upload.upload_raw(path, **kwargs)
            except Exception as e:  # noqa: BLE001 - 테스트가 예외 종류를 따로 검사해요
                exc = e
        return result, exc, out.getvalue(), err.getvalue()

    def assert_no_keys(self, *texts):
        for text in texts:
            for key in (self.dev_key, self.prod_key):
                self.assertNotIn(key, text)
                self.assertNotIn(key[:8], text)  # 잘린 일부도 남지 않아요


class TargetTests(RawUploadTestCase):
    def test_targets_follow_the_ingest_settings(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            targets = raw_upload.ingest_targets()
        self.assertEqual(targets, [
            ("dev", DEV_INGEST, Path("/workspace/token-usage/google-ingest-key.txt")),
            ("prod", PROD_INGEST, Path("/workspace/token-usage/google-ingest-key-prod.txt")),
        ])
        self.assertEqual([raw_upload.raw_upload_url(u) for _, u, _ in targets], [DEV_UPLOAD, PROD_UPLOAD])

        custom = {"INGEST_URL": "https://dev.example.test/dash/api/ingest",
                  "INGEST_KEY_FILE": str(self.tmp / "a.txt"),
                  "INGEST_PROD_URL": "https://prod.example.test/api/ingest/",
                  "INGEST_PROD_KEY_FILE": str(self.tmp / "b.txt")}
        with mock.patch.dict(os.environ, custom, clear=True):
            targets = raw_upload.ingest_targets()
        self.assertEqual(targets, [("dev", custom["INGEST_URL"], self.tmp / "a.txt"),
                                   ("prod", custom["INGEST_PROD_URL"], self.tmp / "b.txt")])
        self.assertEqual([raw_upload.raw_upload_url(u) for _, u, _ in targets],
                         ["https://dev.example.test/dash/api/raw/upload", "https://prod.example.test/api/raw/upload"])
        # log_raw.py 의 기록 전송과 같은 서버·같은 키 파일이에요.
        for env, expected in (({}, None), (custom, targets)):
            ns = load_log_raw_namespace(env)
            with mock.patch.dict(os.environ, env, clear=True):
                expected = expected or raw_upload.ingest_targets()
            self.assertEqual([(ns["INGEST_URL"], ns["INGEST_KEY_FILE"]),
                              (ns["INGEST_PROD_URL"], ns["INGEST_PROD_KEY_FILE"])],
                             [(u, k) for _, u, k in expected])

    def test_upload_url_needs_an_api_ingest_path(self):
        with self.assertRaises(ValueError):
            raw_upload.raw_upload_url("https://usage-dashboard.velar-agent.duckdns.org/api/other")

    def test_log_raw_reuses_the_shared_https_helpers(self):
        ns = load_log_raw_namespace()
        self.assertIs(ns["check_ingest_url"], raw_upload.check_ingest_url)
        self.assertIs(ns["_NoRedirect"], raw_upload._NoRedirect)
        self.assertIs(ns["_NO_REDIRECT_OPENER"], raw_upload._NO_REDIRECT_OPENER)
        self.assertIs(ns["upload_raw"], raw_upload.upload_raw)


class UploadRawTests(RawUploadTestCase):
    def test_request_url_headers_and_body(self):
        path = self.write_raw()
        opener = self.install_opener({DEV_UPLOAD: [OK_BODY], PROD_UPLOAD: [OK_BODY]})
        result, exc, out, err = self.run_upload(path)
        self.assertIsNone(exc)
        self.assertEqual(result, {"dev": "uploaded", "prod": "uploaded"})
        self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD, PROD_UPLOAD])
        for request, key in zip(opener.requests, (self.dev_key, self.prod_key)):
            self.assertEqual(request.get_method(), "POST")
            self.assertEqual(request.get_header("Content-type"), "application/json")
            self.assertEqual(request.get_header("User-agent"), "token-usage-logging-bot/1.0")
            self.assertEqual(request.unredirected_hdrs.get("Authorization"), "Bearer " + key)
            self.assertNotIn("Authorization", request.headers)  # 리다이렉트로 따라가는 헤더에는 없어요
            self.assertEqual(json.loads(request.data), {
                "name": RAW_NAME,
                "content": json.dumps(ROW) + "\n",
                "created_at": MTIME_ISO,
            })
        self.assertIn(f"raw upload to {DEV_UPLOAD}: " + OK_BODY.decode(), out)
        self.assertIn(f"raw upload to {PROD_UPLOAD}: " + OK_BODY.decode(), out)
        self.assertEqual(err, "")
        self.assertEqual(self.sleeps, [])

    def test_content_is_the_exact_file_text(self):
        text = '{"service":"muse","model":"한글 모델"}\r\n# note\n'
        path = self.write_raw(content=text.encode("utf-8"))
        opener = self.install_opener({DEV_UPLOAD: [OK_BODY], PROD_UPLOAD: [OK_BODY]})
        result, exc, _, _ = self.run_upload(path)
        self.assertIsNone(exc)
        self.assertEqual([json.loads(r.data)["content"] for r in opener.requests], [text, text])

    def test_quiet_prints_nothing_on_success(self):
        path = self.write_raw()
        self.install_opener({DEV_UPLOAD: [OK_BODY], PROD_UPLOAD: [OK_BODY]})
        result, exc, out, err = self.run_upload(path, quiet=True)
        self.assertIsNone(exc)
        self.assertEqual(result, {"dev": "uploaded", "prod": "uploaded"})
        self.assertEqual((out, err), ("", ""))

    def test_dev_failure_still_tries_prod(self):
        path = self.write_raw()
        opener = self.install_opener({
            DEV_UPLOAD: [lambda req: urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))],
            PROD_UPLOAD: [OK_BODY],
        })
        result, exc, out, err = self.run_upload(path)
        self.assertIsInstance(exc, raw_upload.UploadError)
        self.assertEqual(exc.failed, ["dev"])
        self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD] * 3 + [PROD_UPLOAD])
        self.assertIn(f"raw upload of {RAW_NAME} to {DEV_UPLOAD} failed", err)
        self.assertIn(f"raw upload to {PROD_UPLOAD}:", out)

    def test_dev_key_file_problem_still_tries_prod(self):
        path = self.write_raw()
        opener = self.install_opener({PROD_UPLOAD: [OK_BODY]})
        for name, content in (("missing", None), ("empty", "\n")):
            with self.subTest(name), mock.patch.dict(os.environ, {"INGEST_KEY_FILE": str(self.tmp / name)}):
                if content is not None:
                    (self.tmp / name).write_text(content)
                opener.requests.clear()
                result, exc, out, err = self.run_upload(path)
                self.assertIsInstance(exc, raw_upload.UploadError)
                self.assertEqual(exc.failed, ["dev"])
                self.assertEqual([r.full_url for r in opener.requests], [PROD_UPLOAD])

    def test_prod_failure_is_reported_after_dev_success(self):
        path = self.write_raw()
        opener = self.install_opener({DEV_UPLOAD: [OK_BODY],
                                      PROD_UPLOAD: [error_factory(503, "Service Unavailable")]})
        result, exc, out, err = self.run_upload(path)
        self.assertIsInstance(exc, raw_upload.UploadError)
        self.assertEqual(exc.failed, ["prod"])
        self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD] + [PROD_UPLOAD] * 3)

    def test_https_is_checked_before_reading_the_key(self):
        path = self.write_raw()
        opener = self.install_opener({PROD_UPLOAD: [OK_BODY]})
        env = {"INGEST_URL": "http://usage-dashboard-dev.velar-agent.duckdns.org/api/ingest",
               "INGEST_KEY_FILE": str(self.tmp / "does-not-exist")}
        with mock.patch.dict(os.environ, env):
            result, exc, out, err = self.run_upload(path)
        self.assertIsInstance(exc, raw_upload.UploadError)
        self.assertEqual(exc.failed, ["dev"])
        self.assertIn("must use https", err)
        self.assertNotIn("No such file", err)
        self.assertEqual([r.full_url for r in opener.requests], [PROD_UPLOAD])

    def test_4xx_is_a_permanent_warning_without_exception(self):
        path = self.write_raw()
        for code, reason, body in ((413, "Payload Too Large", b'{"error":"content too large"}'),
                                   (400, "Bad Request", b'{"error":"invalid name"}'),
                                   (404, "Not Found", b""), (422, "Unprocessable Entity", b"")):
            with self.subTest(code=code):
                self.sleeps.clear()
                opener = self.install_opener({DEV_UPLOAD: [error_factory(code, reason, body)],
                                              PROD_UPLOAD: [error_factory(code, reason, body)]})
                result, exc, out, err = self.run_upload(path)
                self.assertIsNone(exc)
                self.assertEqual(result, {"dev": "skipped", "prod": "skipped"})
                self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD, PROD_UPLOAD])  # 재시도 없음
                self.assertEqual(self.sleeps, [])
                self.assertEqual(err.count("WARN raw upload of " + RAW_NAME), 2)
                self.assertIn(f"HTTP {code}", err)
                if body:
                    self.assertIn(json.loads(body)["error"], err)

    def test_5xx_retries_then_raises(self):
        path = self.write_raw()
        for code in (500, 502, 503):
            with self.subTest(code=code):
                self.sleeps.clear()
                opener = self.install_opener({DEV_UPLOAD: [error_factory(code, "server error")],
                                              PROD_UPLOAD: [error_factory(code, "server error")]})
                result, exc, out, err = self.run_upload(path)
                self.assertIsInstance(exc, raw_upload.UploadError)
                self.assertEqual(exc.failed, ["dev", "prod"])
                self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD] * 3 + [PROD_UPLOAD] * 3)
                self.assertEqual(self.sleeps, [raw_upload.RETRY_DELAY] * 4)
                self.assertEqual(raw_upload.RETRY_DELAY, 3)
                self.assertIn(f"HTTP {code}", err)
                self.assertNotIn("WARN", err)

    def test_network_errors_retry_then_raise(self):
        path = self.write_raw()
        errors = (lambda req: urllib.error.URLError(OSError(-2, "Name or service not known")),
                  lambda req: TimeoutError("timed out"),
                  lambda req: ConnectionResetError(104, "Connection reset by peer"),
                  lambda req: http.client.RemoteDisconnected("Remote end closed connection"))
        for make in errors:
            with self.subTest(error=type(make(None)).__name__):
                self.sleeps.clear()
                opener = self.install_opener({DEV_UPLOAD: [make], PROD_UPLOAD: [make]})
                result, exc, out, err = self.run_upload(path)
                self.assertIsInstance(exc, raw_upload.UploadError)
                self.assertEqual(len(opener.requests), 6)
                self.assertEqual(self.sleeps, [3] * 4)

    def test_5xx_then_success_recovers(self):
        path = self.write_raw()
        opener = self.install_opener({DEV_UPLOAD: [error_factory(502, "Bad Gateway"), OK_BODY],
                                      PROD_UPLOAD: [OK_BODY]})
        result, exc, out, err = self.run_upload(path)
        self.assertIsNone(exc)
        self.assertEqual(result, {"dev": "uploaded", "prod": "uploaded"})
        self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD, DEV_UPLOAD, PROD_UPLOAD])
        self.assertEqual(self.sleeps, [3])

    def test_408_and_429_retry_then_upload(self):
        path = self.write_raw()
        self.assertEqual(raw_upload.RETRYABLE_4XX, (408, 429))
        for code, reason in ((408, "Request Timeout"), (429, "Too Many Requests")):
            with self.subTest(code=code):
                self.sleeps.clear()
                opener = self.install_opener({DEV_UPLOAD: [error_factory(code, reason), OK_BODY],
                                              PROD_UPLOAD: [error_factory(code, reason), OK_BODY]})
                result, exc, out, err = self.run_upload(path)
                self.assertIsNone(exc)
                self.assertEqual(result, {"dev": "uploaded", "prod": "uploaded"})
                self.assertEqual([r.full_url for r in opener.requests],
                                 [DEV_UPLOAD, DEV_UPLOAD, PROD_UPLOAD, PROD_UPLOAD])
                self.assertEqual(self.sleeps, [raw_upload.RETRY_DELAY] * 2)
                self.assertEqual(err, "")  # 건너뜀 경고(WARN)도 실패 줄도 없어요
                self.assertIn(f"raw upload to {DEV_UPLOAD}:", out)
                self.assertIn(f"raw upload to {PROD_UPLOAD}:", out)

    def test_408_and_429_that_keep_failing_raise_after_all_attempts(self):
        path = self.write_raw()
        attempts = raw_upload.ATTEMPTS
        for code, reason in ((408, "Request Timeout"), (429, "Too Many Requests")):
            with self.subTest(code=code):
                self.sleeps.clear()
                opener = self.install_opener({DEV_UPLOAD: [error_factory(code, reason)],
                                              PROD_UPLOAD: [error_factory(code, reason)]})
                result, exc, out, err = self.run_upload(path)
                self.assertIsNone(result)
                self.assertIsInstance(exc, raw_upload.UploadError)
                self.assertEqual(exc.failed, ["dev", "prod"])
                self.assertEqual([r.full_url for r in opener.requests],
                                 [DEV_UPLOAD] * attempts + [PROD_UPLOAD] * attempts)
                self.assertEqual(self.sleeps, [raw_upload.RETRY_DELAY] * ((attempts - 1) * 2))
                self.assertIn(f"after {attempts} attempts: HTTP {code}", err)
                self.assertNotIn("WARN", err)

    def test_401_and_403_raise_without_retry(self):
        path = self.write_raw()
        for code in (401, 403):
            with self.subTest(code=code):
                self.sleeps.clear()
                opener = self.install_opener({DEV_UPLOAD: [error_factory(code, "Unauthorized", b'{"error":"bad key"}')],
                                              PROD_UPLOAD: [OK_BODY]})
                result, exc, out, err = self.run_upload(path)
                self.assertIsInstance(exc, raw_upload.UploadError)
                self.assertEqual(exc.failed, ["dev"])
                self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD, PROD_UPLOAD])
                self.assertEqual(self.sleeps, [])
                self.assertIn(f"HTTP {code}", err)
                self.assertIn(str(self.dev_key_file), err)  # 어느 키 파일을 볼지 알려 줘요(값은 아니에요)
                self.assertNotIn("WARN", err)
                self.assert_no_keys(out, err, exception_text(exc))

    def test_refused_redirect_raises_instead_of_skipping(self):
        path = self.write_raw()
        opener = self.install_opener({
            DEV_UPLOAD: [error_factory(302, "refusing to follow redirect to http://elsewhere.test/api/raw/upload")],
            PROD_UPLOAD: [OK_BODY],
        })
        result, exc, out, err = self.run_upload(path)
        self.assertIsInstance(exc, raw_upload.UploadError)
        self.assertEqual(exc.failed, ["dev"])
        self.assertEqual(len(opener.requests), 2)
        self.assertIn("HTTP 302", err)
        self.assertNotIn("WARN", err)

    def test_key_never_appears_in_output_or_exceptions(self):
        path = self.write_raw()

        def echo_error(code, pad=0):
            def make(req):
                auth = req.unredirected_hdrs["Authorization"]
                return http_error(req.full_url, code, "bad " + auth, ("x" * pad + " echo " + auth).encode())
            return make

        def echo_network(req):
            return urllib.error.URLError(OSError("refused " + req.unredirected_hdrs["Authorization"]))

        def echo_ok(req):
            return ('{"ok":true,"echo":"%s"}' % req.unredirected_hdrs["Authorization"]).encode()

        cases = {
            "5xx": {DEV_UPLOAD: [echo_error(500)], PROD_UPLOAD: [echo_error(503, pad=240)]},
            "408/429": {DEV_UPLOAD: [echo_error(408)], PROD_UPLOAD: [echo_error(429, pad=240)]},
            "4xx": {DEV_UPLOAD: [echo_error(400)], PROD_UPLOAD: [echo_error(413, pad=230)]},
            "401": {DEV_UPLOAD: [echo_error(401)], PROD_UPLOAD: [echo_error(403)]},
            "network": {DEV_UPLOAD: [echo_network], PROD_UPLOAD: [echo_network]},
            "success": {DEV_UPLOAD: [echo_ok], PROD_UPLOAD: [echo_ok]},
        }
        for name, script in cases.items():
            with self.subTest(name):
                self.install_opener(script)
                result, exc, out, err = self.run_upload(path)
                texts = [out, err] + ([exception_text(exc)] if exc else [])
                self.assert_no_keys(*texts)
                self.assertIn("[redacted]", out + err)
                if exc is not None:
                    self.assertIsNone(exc.__context__)
                    self.assertIsNone(exc.__cause__)

    def test_content_over_the_limit_is_skipped_before_upload(self):
        limit = raw_upload.MAX_CONTENT_UTF16
        self.assertEqual(limit, 200 * 1024)
        opener = self.install_opener({DEV_UPLOAD: [OK_BODY], PROD_UPLOAD: [OK_BODY]})
        # 서버는 UTF-16 길이로 재요. BMP 밖 글자(U+10348)는 2로 세서, 글자 수는 한도의 절반 남짓이어도 넘어요.
        for name, content in (("2026-12-03_1510_big.jsonl", "a" * (limit + 1)),
                              ("2026-12-03_1510_wide.jsonl", "\U00010348" * (limit // 2 + 1))):
            with self.subTest(name):
                result, exc, out, err = self.run_upload(self.write_raw(name, content))
                self.assertIsNone(exc)
                self.assertEqual(result, {"dev": "skipped", "prod": "skipped"})
                self.assertEqual(opener.requests, [])
                self.assertIn(f"WARN raw upload of {name} skipped", err)
                self.assertIn(str(limit), err)
        result, exc, out, err = self.run_upload(self.write_raw("2026-12-03_1510_exact.jsonl", "a" * limit))
        self.assertIsNone(exc)
        self.assertEqual(result, {"dev": "uploaded", "prod": "uploaded"})
        self.assertEqual(len(opener.requests), 2)

    def test_non_utf8_file_is_a_permanent_skip(self):
        path = self.write_raw(content=b'{"service":"codex"}\n\xff\xfe\n')
        opener = self.install_opener({DEV_UPLOAD: [OK_BODY], PROD_UPLOAD: [OK_BODY]})
        result, exc, out, err = self.run_upload(path)
        self.assertIsNone(exc)
        self.assertEqual(result, {"dev": "skipped", "prod": "skipped"})
        self.assertEqual(opener.requests, [])
        self.assertIn("not valid UTF-8", err)


class BackfillTests(RawUploadTestCase):
    def make_raw_dir(self, names):
        directory = self.tmp / "raw"
        directory.mkdir(exist_ok=True)
        for name in names:
            self.write_raw(name, directory=directory)
        return directory

    def run_backfill(self, **kwargs):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = raw_upload.backfill(**kwargs)
        return rc, out.getvalue(), err.getvalue()

    def fake_upload(self, calls, outcomes=None):
        def upload(path, **kwargs):
            name = Path(path).name
            calls.append((name, kwargs))
            outcome = (outcomes or {}).get(name, {"dev": "uploaded", "prod": "uploaded"})
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return upload

    def test_since_is_inclusive_and_files_go_in_name_order(self):
        names = ["2026-12-02_0005_muse.jsonl", "2026-11-30_2355_codex.jsonl", "notes.jsonl",
                 "2026-12-01_0005_antigravity.jsonl", "2026-12-01_0000_claude.jsonl"]
        directory = self.make_raw_dir(names)
        (directory / "2026-12-02_0010_codex.jsonl.tmp").write_text("{}\n")
        (directory / "2026-12-02_0010_codex.jsonl.err").write_text("")
        calls = []
        with mock.patch.object(raw_upload, "upload_raw", side_effect=self.fake_upload(calls)):
            rc, out, err = self.run_backfill(since="2026-12-01", sleep=0, raw_dir=directory)
            self.assertEqual(rc, 0)
            self.assertEqual([name for name, _ in calls], ["2026-12-01_0000_claude.jsonl",
                                                          "2026-12-01_0005_antigravity.jsonl",
                                                          "2026-12-02_0005_muse.jsonl"])
            self.assertTrue(all(kwargs == {"quiet": True} for _, kwargs in calls))
            calls.clear()
            rc, out, err = self.run_backfill(sleep=0, raw_dir=directory)  # since 가 없으면 전부예요
        self.assertEqual([name for name, _ in calls], sorted(names))
        self.assertIn("uploaded 5, skipped 0, failed 0", out.splitlines()[-1])

    def test_progress_line_every_500_files_and_summary(self):
        directory = self.tmp / "raw"
        directory.mkdir()
        for i in range(1001):
            (directory / f"2026-12-01_{i:04d}_svc.jsonl").write_text("{}\n")
        calls = []
        with mock.patch.object(raw_upload, "upload_raw", side_effect=self.fake_upload(calls)):
            rc, out, err = self.run_backfill(sleep=0, raw_dir=directory)
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1001)
        lines = out.splitlines()
        self.assertEqual(len(lines), 4, out)  # 시작 1줄 + 진행 2줄 + 요약 1줄
        self.assertTrue(lines[0].startswith("backfill: 1001 raw file(s) in "))
        self.assertTrue(lines[1].startswith("backfill: 500/1001 "))
        self.assertTrue(lines[2].startswith("backfill: 1000/1001 "))
        self.assertEqual(lines[3], "backfill done: 1001 file(s), uploaded 1001, skipped 0, failed 0")
        self.assertEqual(err, "")

    def test_sleeps_between_files(self):
        directory = self.make_raw_dir(["2026-12-01_0000_a.jsonl", "2026-12-01_0005_b.jsonl",
                                       "2026-12-01_0010_c.jsonl"])
        with mock.patch.object(raw_upload, "upload_raw", side_effect=self.fake_upload([])):
            self.run_backfill(sleep=0.05, raw_dir=directory)
        self.assertEqual(self.sleeps, [0.05, 0.05])

    def test_failures_are_counted_and_backfill_continues(self):
        names = ["2026-12-01_0000_a.jsonl", "2026-12-01_0005_b.jsonl", "2026-12-01_0010_c.jsonl",
                 "2026-12-01_0015_d.jsonl", "2026-12-01_0020_e.jsonl"]
        directory = self.make_raw_dir(names)
        calls = []
        outcomes = {names[1]: raw_upload.UploadError(names[1], ["dev"]),
                    names[2]: {"dev": "skipped", "prod": "uploaded"},
                    names[3]: FileNotFoundError(2, "No such file or directory")}
        with mock.patch.object(raw_upload, "upload_raw", side_effect=self.fake_upload(calls, outcomes)):
            rc, out, err = self.run_backfill(sleep=0, raw_dir=directory)
        self.assertEqual(rc, 1)
        self.assertEqual([name for name, _ in calls], names)
        self.assertTrue(out.splitlines()[-1].startswith(
            "backfill done: 5 file(s), uploaded 2, skipped 1, failed 2"))
        self.assertIn(f"FAIL Raw upload of {names[1]} failed for 1 target(s): dev", err)
        self.assertIn(f"FAIL {names[3]}: FileNotFoundError", err)

    def test_end_to_end_is_quiet_and_never_prints_keys(self):
        names = ["2026-12-01_0000_claude.jsonl", "2026-12-01_0005_codex.jsonl"]
        directory = self.make_raw_dir(names)

        def echo_ok(req):
            return ('{"ok":true,"echo":"%s"}' % req.unredirected_hdrs["Authorization"]).encode()

        opener = self.install_opener({DEV_UPLOAD: [echo_ok], PROD_UPLOAD: [echo_ok]})
        rc, out, err = self.run_backfill(sleep=0, raw_dir=directory)
        self.assertEqual(rc, 0)
        self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD, PROD_UPLOAD] * 2)
        self.assertEqual([json.loads(r.data)["name"] for r in opener.requests],
                         [names[0], names[0], names[1], names[1]])
        self.assertNotIn("raw upload to", out)  # 파일마다 성공 줄을 찍지 않아요
        self.assertEqual(err, "")
        self.assert_no_keys(out, err)

        # 401 은 파일마다 실패로 세고 다음 파일로 넘어가요. 키는 어디에도 안 나와요.
        def echo_401(req):
            auth = req.unredirected_hdrs["Authorization"]
            return http_error(req.full_url, 401, "bad " + auth, auth.encode())

        opener = self.install_opener({DEV_UPLOAD: [echo_401], PROD_UPLOAD: [echo_ok]})
        rc, out, err = self.run_backfill(sleep=0, raw_dir=directory)
        self.assertEqual(rc, 1)
        self.assertEqual(len(opener.requests), 4)
        self.assertTrue(out.splitlines()[-1].startswith("backfill done: 2 file(s), uploaded 0, skipped 0, failed 2"))
        self.assert_no_keys(out, err)

    def test_cli_arguments(self):
        with mock.patch.object(raw_upload, "backfill", return_value=0) as backfill:
            self.assertEqual(raw_upload.main(["--backfill", "--since", "2026-12-01", "--sleep", "0"]), 0)
            backfill.assert_called_once_with(since="2026-12-01", sleep=0.0)
        with mock.patch.object(raw_upload, "backfill", return_value=1) as backfill:
            self.assertEqual(raw_upload.main(["--backfill", "--since", "2026-1-5"]), 1)
            backfill.assert_called_once_with(since="2026-01-05", sleep=0.05)
        for argv in (["--backfill", "--since", "12/01/2026"], ["--backfill", "--since", "2026-13-01"],
                     ["--backfill", "--sleep", "-1"], ["--backfill", "--sleep", "nan"], [],
                     ["--one", "x.jsonl"]):
            with self.subTest(argv=argv), mock.patch.object(raw_upload, "backfill") as backfill:
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as ctx:
                    raw_upload.main(argv)
                self.assertEqual(ctx.exception.code, 2)
                backfill.assert_not_called()

    def test_default_raw_dir(self):
        self.assertEqual(raw_upload.RAW_DIR, Path("/workspace/token-usage/raw"))
        directory = self.make_raw_dir(["2026-12-01_0000_a.jsonl"])
        calls = []
        with mock.patch.object(raw_upload, "RAW_DIR", directory), \
                mock.patch.object(raw_upload, "upload_raw", side_effect=self.fake_upload(calls)):
            rc, out, err = self.run_backfill(sleep=0)
        self.assertEqual([name for name, _ in calls], ["2026-12-01_0000_a.jsonl"])

    def test_script_runs_standalone(self):
        self.assertEqual(stat.S_IMODE(RAW_UPLOAD.stat().st_mode), 0o755)
        proc = subprocess.run([sys.executable, "-I", str(RAW_UPLOAD), "--help"], cwd=self.tmp,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--backfill", proc.stdout)
        self.assertIn("--since", proc.stdout)


class LogRawUploadTests(RawUploadTestCase):
    """log_raw.py 가 기록 POST 전에 raw 파일을 올리고, 업로드가 실패하면 .logged 를 남기지 않는지 봐요."""

    def setUp(self):
        super().setUp()
        self.base = self.tmp / "token-usage"
        (self.base / "raw").mkdir(parents=True)
        self.ns = load_log_raw_namespace()
        self.calls = []
        self.ns.update(BASE=self.base, DONE=self.base / ".logged", POST=True,
                       upload_raw=self.recording_upload(), post=self.recording_post)

    def recording_upload(self, fail=()):
        def upload(path, **kwargs):
            name = Path(path).name
            self.calls.append(("upload", name))
            if name in fail:
                raise raw_upload.UploadError(name, ["dev"])
            return {"dev": "uploaded", "prod": "uploaded"}
        return upload

    def recording_post(self, recs):
        self.calls.append(("post", [(r["raw_file"], r["metric"]) for r in recs]))

    def write_raw_file(self, name, rows):
        path = self.base / "raw" / name
        path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return path

    def logged(self):
        done = self.base / ".logged"
        return done.read_text().split() if done.exists() else []

    def process(self, f):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.ns["process_file"](f)
        return out.getvalue(), err.getvalue()

    def run_main_loop(self):
        """log_raw.py 의 메인 루프(파일 끝부분)를 이 namespace 에서 그대로 돌려요."""
        suffix = LOG_RAW.read_text(encoding="utf-8").split("done = set(", 1)[1]
        with mock.patch.object(sys, "argv", ["log_raw.py"]), contextlib.redirect_stdout(io.StringIO()):
            exec(compile("done = set(" + suffix, str(LOG_RAW), "exec"), self.ns)

    def test_upload_runs_before_post_and_file_is_logged(self):
        f = self.write_raw_file(RAW_NAME, [ROW])
        out, err = self.process(f)
        self.assertEqual(self.calls, [("upload", RAW_NAME), ("post", [(RAW_NAME, "weekly_used_pct")])])
        self.assertEqual(self.logged(), [str(f)])
        processed = (self.base / "processed" / "2026-12-03.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["raw_file"] for line in processed], [RAW_NAME])
        self.assertIn(f"{RAW_NAME}: 1 records", out)

    def test_upload_failure_skips_post_and_leaves_file_unlogged(self):
        self.ns["upload_raw"] = self.recording_upload(fail={RAW_NAME})
        f = self.write_raw_file(RAW_NAME, [ROW])
        with self.assertRaises(raw_upload.UploadError):
            self.process(f)
        self.assertEqual(self.calls, [("upload", RAW_NAME)])
        self.assertEqual(self.logged(), [])
        self.assertFalse((self.base / "processed").exists())

    def test_real_upload_5xx_blocks_post_and_logging(self):
        self.ns["upload_raw"] = raw_upload.upload_raw
        opener = self.install_opener({DEV_UPLOAD: [error_factory(503, "Service Unavailable")],
                                      PROD_UPLOAD: [OK_BODY]})
        f = self.write_raw_file(RAW_NAME, [ROW])
        with self.assertRaises(raw_upload.UploadError):
            self.process(f)
        self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD] * 3 + [PROD_UPLOAD])
        self.assertEqual(self.calls, [])  # post 를 부르지 않았어요
        self.assertEqual(self.logged(), [])

    def test_real_upload_408_or_429_blocks_post_and_logging_like_5xx(self):
        self.ns["upload_raw"] = raw_upload.upload_raw
        f = self.write_raw_file(RAW_NAME, [ROW])
        for code in (408, 429):
            with self.subTest(code=code):
                opener = self.install_opener({DEV_UPLOAD: [OK_BODY],
                                              PROD_UPLOAD: [error_factory(code, "try again later")]})
                with self.assertRaises(raw_upload.UploadError):
                    self.process(f)
                self.assertEqual([r.full_url for r in opener.requests],
                                 [DEV_UPLOAD] + [PROD_UPLOAD] * raw_upload.ATTEMPTS)
                self.assertEqual(self.calls, [])  # post 를 부르지 않았어요
                self.assertEqual(self.logged(), [])
                self.assertFalse((self.base / "processed").exists())

    def test_real_upload_4xx_warns_and_still_posts_and_logs(self):
        self.ns["upload_raw"] = raw_upload.upload_raw
        opener = self.install_opener({
            DEV_UPLOAD: [error_factory(413, "Payload Too Large", b'{"error":"content too large"}')],
            PROD_UPLOAD: [error_factory(400, "Bad Request", b'{"error":"invalid name"}')],
        })
        f = self.write_raw_file(RAW_NAME, [ROW])
        out, err = self.process(f)
        self.assertEqual([r.full_url for r in opener.requests], [DEV_UPLOAD, PROD_UPLOAD])
        self.assertEqual(self.calls, [("post", [(RAW_NAME, "weekly_used_pct")])])
        self.assertEqual(self.logged(), [str(f)])
        self.assertIn("WARN raw upload of " + RAW_NAME, err)

    def test_no_upload_when_post_is_off_or_file_has_no_records(self):
        self.ns["POST"] = False
        f = self.write_raw_file(RAW_NAME, [ROW])
        self.process(f)
        self.assertEqual(self.calls, [])
        self.ns["POST"] = True
        g = self.base / "raw" / "2026-12-03_1515_codex.jsonl"
        g.write_text("# no records\n\n", encoding="utf-8")
        self.process(g)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.logged(), [str(f), str(g)])

    def test_main_loop_stops_at_a_failed_upload_and_resumes_next_run(self):
        names = ["2026-12-03_1500_claude.jsonl", "2026-12-03_1505_codex.jsonl", "2026-12-03_1510_openai.jsonl"]
        files = [self.write_raw_file(name, [dict(ROW, collected_at=f"2026-12-03T15:{i * 5:02d}:01+09:00")])
                 for i, name in enumerate(names)]
        self.ns["upload_raw"] = self.recording_upload(fail={names[1]})
        with self.assertRaises(raw_upload.UploadError):
            self.run_main_loop()
        self.assertEqual(self.logged(), [str(files[0])])
        self.assertEqual(self.calls, [("upload", names[0]), ("post", [(names[0], "weekly_used_pct")]),
                                      ("upload", names[1])])
        self.calls.clear()
        self.ns["upload_raw"] = self.recording_upload()
        self.run_main_loop()
        self.assertEqual(self.logged(), [str(f) for f in files])
        self.assertEqual(self.calls, [("upload", names[1]), ("post", [(names[1], "weekly_used_pct")]),
                                      ("upload", names[2]), ("post", [(names[2], "weekly_used_pct")])])

    def test_log_raw_finds_raw_upload_through_a_symlink_in_isolated_mode(self):
        link_dir = self.tmp / "link"
        link_dir.mkdir()
        link = link_dir / "log_raw.py"
        link.symlink_to(LOG_RAW)
        # 메인 루프는 돌리지 않고(`done = set(` 앞부분만) import 가 되는지만 봐요. cwd 에는 raw_upload.py 가 없어요.
        code = "\n".join([
            "import sys",
            "p = sys.argv[1]",
            "src = open(p, encoding='utf-8').read().split('done = set(', 1)[0]",
            "ns = {'__name__': 'log_raw_symlink_check', '__file__': p}",
            "exec(compile(src, p, 'exec'), ns)",
            "print(ns['upload_raw'].__module__, sys.modules['raw_upload'].__file__)",
        ])
        proc = subprocess.run([sys.executable, "-I", "-c", code, str(link)], cwd=link_dir,
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        module, module_file = proc.stdout.split()
        self.assertEqual(module, "raw_upload")
        self.assertEqual(Path(module_file).resolve(), RAW_UPLOAD.resolve())


if __name__ == "__main__":
    unittest.main()
