#!/usr/bin/env python3
"""raw 파일을 dev·prod 대시보드의 POST /api/raw/upload 로 올려요.

- log_raw.py 가 새 raw 파일마다 기록을 POST 하기 전에 upload_raw(path) 를 불러요.
  그래야 대시보드 최근 기록 표의 "원본" 링크(/api/raw/file?name=<raw_file>)가 바로 열려요.
- `python3 bin/raw_upload.py --backfill [--since YYYY-MM-DD] [--sleep 0.05]` 는
  /workspace/token-usage/raw/*.jsonl 을 이름순으로 올려요. 같은 이름은 서버가 덮어써서 다시 돌려도 안전해요.

https 전용 검사(check_ingest_url)와 리다이렉트 차단 opener 는 log_raw.py 도 여기서 가져다 써요.
log_raw.py 는 모듈 최상위에서 메인 루프를 돌려서 import 할 수 없으니, 공통 부분은 이 파일에 둬요.
키 값은 어떤 출력·예외 메시지에도 남기지 않아요.
"""
import argparse
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

KST = timezone(timedelta(hours=9))
BASE = Path("/workspace/token-usage")
RAW_DIR = BASE / "raw"
# 기록 ingest 와 같은 서버·같은 키를 써요. log_raw.py 도 이 기본값을 가져다 써요.
DEV_INGEST_URL = "https://usage-dashboard-dev.velar-agent.duckdns.org/api/ingest"
PROD_INGEST_URL = "https://usage-dashboard.velar-agent.duckdns.org/api/ingest"
DEV_KEY_FILE = BASE / "google-ingest-key.txt"
PROD_KEY_FILE = BASE / "google-ingest-key-prod.txt"
USER_AGENT = "token-usage-logging-bot/1.0"
MAX_CONTENT_UTF16 = 200 * 1024  # 서버 한도: content 는 UTF-16 기준 200*1024자 이하예요.
ATTEMPTS = 3  # log_raw.py 의 _post_to 와 같아요: 3번 시도, 사이에 3초 쉬어요.
RETRY_DELAY = 3
# 408(요청 시간 초과)·429(요청이 너무 많음)는 4xx 지만 잠시 뒤 다시 보내면 될 수 있어서 5xx 처럼 다시 시도해요.
RETRYABLE_4XX = (408, 429)
TIMEOUT = 30
PROGRESS_EVERY = 500
_DATE_PREFIX = re.compile(r"\d{4}-\d{2}-\d{2}")


def check_ingest_url(url):
    """Ingest는 https만 허용해요. https가 아니면 키를 읽기 전에 거부해요."""
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise ValueError(f"Ingest URL must use https (plain http is refused): {url}")
    host = unquote(parts.hostname or "").lower().rstrip(".")
    if host.split(".")[-2:] == ["workers", "dev"]:
        raise ValueError(f"Ingest URL must point to the Google dashboard: {url}")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """리다이렉트를 따라가지 않아요. Authorization 헤더가 리다이렉트 목적지로 새지 않게 해요."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"refusing to follow redirect to {newurl}", headers, fp)


# TLS 인증서 검증은 기본 opener 그대로 해요(끄지 않아요). 리다이렉트만 차단해요.
_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect())


class UploadError(RuntimeError):
    """raw 파일을 한 곳 이상에 올리지 못했어요. .logged 에 남기지 않고 다음 회차에 다시 올려야 해요."""

    def __init__(self, name, failed):
        self.name = name
        self.failed = list(failed)
        super().__init__(f"Raw upload of {name} failed for {len(self.failed)} target(s): {', '.join(self.failed)}")


def ingest_targets():
    """[(이름, ingest URL, 키 파일)]. log_raw.py 와 같은 환경 변수를 부를 때마다 읽어요."""
    return [
        ("dev", os.environ.get("INGEST_URL", DEV_INGEST_URL),
         Path(os.environ.get("INGEST_KEY_FILE", DEV_KEY_FILE))),
        ("prod", os.environ.get("INGEST_PROD_URL", PROD_INGEST_URL),
         Path(os.environ.get("INGEST_PROD_KEY_FILE", PROD_KEY_FILE))),
    ]


def raw_upload_url(ingest_url):
    """ingest URL 과 같은 서버의 /api/raw/upload 주소예요. 키가 같으니 서버도 같아야 해요."""
    parts = urlsplit(ingest_url)
    path = parts.path.rstrip("/")
    if not path.endswith("/api/ingest"):
        raise ValueError(f"Ingest URL must end with /api/ingest: {ingest_url}")
    return urlunsplit((parts.scheme, parts.netloc, path[:-len("/api/ingest")] + "/api/raw/upload", "", ""))


def _redact(text, key):
    return text.replace(key, "[redacted]") if key else text


def _read_key_quietly(key_file):
    try:
        return Path(key_file).read_text().strip()
    except Exception:
        return ""


def _http_error_detail(err, key):
    """서버가 오류와 함께 보낸 이유(본문 앞부분)를 한 줄로 만들어요. 키를 먼저 지우고 나서 잘라요."""
    try:
        body = err.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    try:
        err.close()
    except Exception:
        pass
    return _redact(" ".join(f"{err.reason} {body}".split()), key)[:300]


def raw_payload(path):
    """업로드 본문 {name, content, created_at}. 올릴 수 없는 파일이면 경고를 남기고 None 을 돌려줘요.

    내용이 UTF-16 기준 200*1024자를 넘거나 UTF-8 이 아니면 다시 보내도 결과가 같아서(영구 오류) 건너뛰어요.
    """
    path = Path(path)
    try:
        content = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError as e:
        print(f"WARN raw upload of {path.name} skipped: not valid UTF-8 ({e.reason} at byte {e.start})",
              file=sys.stderr)
        return None
    size = len(content.encode("utf-16-le")) // 2
    if size > MAX_CONTENT_UTF16:
        print(f"WARN raw upload of {path.name} skipped: content is {size} UTF-16 chars "
              f"(server limit {MAX_CONTENT_UTF16})", file=sys.stderr)
        return None
    created_at = datetime.fromtimestamp(path.stat().st_mtime, KST).replace(microsecond=0).isoformat()
    return {"name": path.name, "content": content, "created_at": created_at}


def _upload_to(url, key_file, payload, quiet=False):
    """서버 한 곳에 raw 파일 하나를 올려요. 올렸으면 True, 영구 오류(4xx)라 건너뛰었으면 False 예요.

    네트워크 오류·5xx·408·429 는 ATTEMPTS 번까지(사이에 RETRY_DELAY 초) 시도하고, 그래도 실패하면
    예외를 올려요. 401/403(키 문제)과 3xx(리다이렉트 거부)는 다시 시도하지 않고 바로 예외예요.
    그 밖의 4xx(400, 413 등)는 다시 보내도 결과가 같아서 경고만 남기고 False 예요.
    """
    check_ingest_url(url)
    key = Path(key_file).read_text().strip()
    if not key:
        raise ValueError(f"Ingest key file is empty: {key_file}")
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
                                 method="POST")
    req.add_unredirected_header("Authorization", f"Bearer {key}")
    last = ""
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(RETRY_DELAY)
        code = None
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=TIMEOUT) as resp:
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            code, detail = e.code, _http_error_detail(e, key)
        except (OSError, http.client.HTTPException) as e:
            detail = _redact(f"{type(e).__name__}: {e}", key)
        else:
            if not quiet:
                print(f"raw upload to {url}:", _redact(body, key))
            return True
        # 여기는 except 블록 밖이라, 새로 올리는 예외에 원래 예외(키가 섞였을 수 있는)가 따라붙지 않아요.
        if code in (401, 403):
            raise RuntimeError(f"HTTP {code} from {url} (check the ingest key file {key_file}): {detail}")
        if code is not None and code < 400:  # 3xx: 리다이렉트를 따라가지 않았어요
            raise RuntimeError(f"HTTP {code} from {url}: {detail}")
        if code is not None and code < 500 and code not in RETRYABLE_4XX:
            print(f"WARN raw upload of {payload['name']} to {url} refused with HTTP {code}, not retrying: {detail}",
                  file=sys.stderr)
            return False
        # 네트워크 오류·5xx·408·429 는 다시 시도해요.
        last = f"HTTP {code}: {detail}" if code is not None else detail
    raise RuntimeError(f"gave up on {url} after {ATTEMPTS} attempts: {last}")


def upload_raw(path, targets=None, quiet=False):
    """raw 파일 하나를 dev·prod 의 /api/raw/upload 로 올려요. {대상 이름: "uploaded" | "skipped"} 를 돌려줘요.

    이름은 파일명, content 는 파일 텍스트(UTF-8), created_at 은 파일 수정 시각(KST)이에요.
    대상마다 따로 시도해서 한쪽 실패가 다른 쪽 시도를 막지 않아요. 둘 다 시도한 뒤 하나라도 실패했으면
    UploadError 를 올려요(log_raw.py 는 그 파일을 .logged 에 남기지 않고 다음 회차에 다시 해요).
    네트워크 오류·5xx·408·429 는 재시도해도 안 되면, 401/403·3xx 는 바로 그 대상의 실패예요.
    영구 오류(401/403/408/429 가 아닌 4xx, 내용이 너무 큼)는 경고만 남기고 "skipped" 예요.
    quiet=True 면 성공 줄을 찍지 않아요(백필용). 경고와 실패는 그대로 stderr 에 남겨요.
    """
    path = Path(path)
    targets = ingest_targets() if targets is None else list(targets)
    payload = raw_payload(path)
    if payload is None:
        return {name: "skipped" for name, _, _ in targets}
    results, failed = {}, []
    for name, ingest_url, key_file in targets:
        url = ingest_url
        try:
            url = raw_upload_url(ingest_url)
            results[name] = "uploaded" if _upload_to(url, key_file, payload, quiet=quiet) else "skipped"
        except Exception as e:
            msg = _redact(str(e), _read_key_quietly(key_file))
            print(f"raw upload of {path.name} to {url} failed: {msg}", file=sys.stderr)
            failed.append(name)
    if failed:
        raise UploadError(path.name, failed)
    return results


def backfill_files(raw_dir, since=None):
    """raw_dir/*.jsonl 을 이름순으로 돌려줘요. since(YYYY-MM-DD)가 있으면 이름 앞 날짜가 그날 이후(그날 포함)인 것만요."""
    files = sorted((p for p in Path(raw_dir).glob("*.jsonl") if p.is_file()), key=lambda p: p.name)
    if since:
        files = [p for p in files if _DATE_PREFIX.match(p.name) and p.name[:10] >= since]
    return files


def backfill(since=None, sleep=0.05, raw_dir=None):
    """예전 raw 파일을 dev·prod 에 올려요. 실패한 파일이 있으면 1, 없으면 0 을 돌려줘요.

    파일마다 성공 줄은 찍지 않고 PROGRESS_EVERY 개마다 진행 상황 한 줄, 끝에 요약 한 줄을 찍어요.
    실패한 파일은 세고 다음 파일로 넘어가요. 같은 이름은 서버가 덮어써서 다시 돌려도 안전해요.
    """
    raw_dir = RAW_DIR if raw_dir is None else Path(raw_dir)
    files = backfill_files(raw_dir, since)
    total = len(files)
    print(f"backfill: {total} raw file(s) in {raw_dir}" + (f" since {since}" if since else ""), flush=True)
    uploaded = skipped = failed = 0
    for i, f in enumerate(files, 1):
        try:
            results = upload_raw(f, quiet=True)
        except UploadError as e:
            failed += 1
            print(f"FAIL {e}", file=sys.stderr, flush=True)
        except Exception as e:
            failed += 1
            print(f"FAIL {f.name}: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        else:
            if all(v == "uploaded" for v in results.values()):
                uploaded += 1
            else:
                skipped += 1
        if i % PROGRESS_EVERY == 0:
            print(f"backfill: {i}/{total} (uploaded {uploaded}, skipped {skipped}, failed {failed})", flush=True)
        if sleep and i < total:
            time.sleep(sleep)
    summary = f"backfill done: {total} file(s), uploaded {uploaded}, skipped {skipped}, failed {failed}"
    if failed:
        summary += " (run again to retry; same name overwrites)"
    print(summary, flush=True)
    return 1 if failed else 0


def _since_arg(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {text!r}") from None


def _sleep_arg(text):
    try:
        value = float(text)
    except ValueError:
        value = -1.0
    if not (math.isfinite(value) and value >= 0):
        raise argparse.ArgumentTypeError(f"expected a non-negative number of seconds, got {text!r}")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Upload raw files to the dev and prod dashboards (POST /api/raw/upload).")
    parser.add_argument("--backfill", action="store_true",
                        help=f"upload {RAW_DIR}/*.jsonl in name order; safe to re-run (same name overwrites)")
    parser.add_argument("--since", type=_since_arg, metavar="YYYY-MM-DD",
                        help="only files whose name starts with this date or later (default: all files)")
    parser.add_argument("--sleep", type=_sleep_arg, default=0.05, metavar="SECONDS",
                        help="pause between files so the e2-micro VM is not hammered (default: 0.05)")
    args = parser.parse_args(argv)
    if not args.backfill:
        parser.error("nothing to do; pass --backfill")
    return backfill(since=args.since, sleep=args.sleep)


if __name__ == "__main__":
    sys.exit(main())
