# 토큰 사용 기록 보내기 / Posting token usage records

Google VM 안에서 데이터 전송은 https 전용이에요. 개발(dev)은 `https://usage-dashboard-dev.velar-agent.duckdns.org`, 운영(prod)은 `https://usage-dashboard.velar-agent.duckdns.org`예요. 수집기(`bin/log_raw.py`)는 매 배치를 두 대시보드에 각각 보내요. 기록을 보내기 전에 그 raw 파일도 두 대시보드에 올려요(아래 "원본(raw) 파일 올리기"). 한쪽만 실패해도 다른 쪽은 끝까지 시도하고, 어느 쪽이든 실패하면 그 파일은 다음 실행에서 다시 보내요(서버 쪽 중복 제거로 안전해요). 아래 예시는 개발(dev) 기준이에요. plain http(`http://`)는 수집기가 거부해요. Cloudflare 대시보드는 운영을 종료했어요.
On the Google VM, data transfer is https only: dev `https://usage-dashboard-dev.velar-agent.duckdns.org` and prod `https://usage-dashboard.velar-agent.duckdns.org`. The collector (`bin/log_raw.py`) posts each batch to both, after uploading the raw file itself (see below). One target's failure still attempts the other, and any failure retries the file next run (re-sending is safe). Examples below target dev. Plain http is refused by the collector. The Cloudflare dashboard has been retired.

- `INGEST_URL` 기본값 / Default POST URL (dev) — `https://usage-dashboard-dev.velar-agent.duckdns.org/api/ingest`
- `INGEST_PROD_URL` 기본값 / Default POST URL (prod) — `https://usage-dashboard.velar-agent.duckdns.org/api/ingest`
- 인증 / Auth: 헤더 `Authorization: Bearer <INGEST_KEY>`
- `INGEST_KEY_FILE` 기본값 / Default key file (dev) — `/workspace/token-usage/google-ingest-key.txt` (권한 600, 채팅·로그에 키를 찍지 마세요 / never print or log the key)
- `INGEST_PROD_KEY_FILE` 기본값 / Default key file (prod) — `/workspace/token-usage/google-ingest-key-prod.txt` (권한 600)
- 본문 / Body: `Content-Type: application/json` — 기록 객체 하나, 객체 배열, 또는 `{"records":[...]}`. **한 번에 최대 40건 / max 40 records per request**, 본문 256KB 이하.

## 필드 / Fields (FORMAT.md 와 같아요 / same as FORMAT.md)

| 필드 | 필수 | 규칙 / Rule |
| --- | --- | --- |
| `service` | 예/yes | 문자열 1~64자 / string, 1–64 chars |
| `metric` | 예/yes | 문자열 1~64자 (`weekly_used_pct`, `session_used_pct`, …) |
| `value` | 예/yes | **숫자** / number (문자열 `"14"` 은 거부 / strings rejected) |
| `ts` | 아니오/no | ISO 8601. `+09:00` 권장. 없으면 서버 현재 시각(KST). 시간대가 없으면 KST 로 봐요 |
| `unit` | 아니오 | 문자열 ≤20자 |
| `reset_at` | 아니오 | ISO 8601 |
| `note` | 아니오 | 문자열 ≤200자 |
| `source` | 아니오 | 문자열 ≤100자 |
| 그 밖의 필드 | 아니오 | 그대로 보존돼요 (예: `raw_file`, `raw_source`). 밑줄(`_`)로 시작하는 이름은 안 돼요. 기록 하나 4KB 이하 |

중복 / Dedupe: `ts` + `service` + `metric` + `note` 가 같은 기록은 한 번만 저장돼요 (두 번째는 `duplicates` 로 세어지고 무시돼요). 같은 값을 다시 보내도 안전해요.
Records with the same `ts`+`service`+`metric`+`note` are stored once; re-sending is safe.

## 예 1: 한 건 / one record

```bash
curl -sS -X POST https://usage-dashboard-dev.velar-agent.duckdns.org/api/ingest \
  -H "Authorization: Bearer $(cat /workspace/token-usage/google-ingest-key.txt)" \
  -H "Content-Type: application/json" \
  -d '{"ts":"2026-11-15T15:20:00+09:00","service":"grok","metric":"weekly_used_pct","value":7,"unit":"%","reset_at":"2026-11-17T15:42:00+09:00","note":"X Premium+","source":"token-usage-logging-bot"}'
```

## 예 2: 여러 건 / several records

```bash
curl -sS -X POST https://usage-dashboard-dev.velar-agent.duckdns.org/api/ingest \
  -H "Authorization: Bearer $(cat /workspace/token-usage/google-ingest-key.txt)" \
  -H "Content-Type: application/json" \
  -d '[{"service":"claude","metric":"session_used_pct","value":0,"unit":"%","note":"all models"},
       {"service":"claude","metric":"weekly_used_pct","value":14,"unit":"%","note":"all models","reset_at":"2026-11-17T19:59:59+09:00"}]'
```

## 예 3: Python

```python
import json, urllib.request
from datetime import datetime, timedelta, timezone
KST = timezone(timedelta(hours=9))
key = open("/workspace/token-usage/google-ingest-key.txt").read().strip()
recs = [{"ts": datetime.now(KST).isoformat(timespec="seconds"), "service": "codex",
         "metric": "weekly_used_pct", "value": 36, "unit": "%", "note": "ChatGPT prolite",
         "source": "token-usage-logging-bot"}]
req = urllib.request.Request("https://usage-dashboard-dev.velar-agent.duckdns.org/api/ingest", data=json.dumps(recs).encode(),
      headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "User-Agent": "token-usage-logging-bot/1.0"}, method="POST")
print(urllib.request.urlopen(req, timeout=30).read().decode())
```

## 응답 / Responses

- `200` `{"ok":true,"received":N,"inserted":X,"duplicates":Y}`
- `400` 잘못된 JSON 또는 필드 — 한 건이라도 잘못되면 **아무것도 저장하지 않고** `{"error":"…","details":[{"index":0,"error":"…"}]}` 로 이유를 알려 줘요 / nothing is stored if any record is invalid
- `401` 키가 없거나 틀림 / missing or wrong key
- `405` POST 가 아님 · `413` 너무 큼 / too large

## 원본(raw) 파일 올리기 / Uploading raw files

수집기는 매 실행 새 raw 파일을 기록보다 먼저 dev·prod 의 `POST /api/raw/upload` 에 올려요(`bin/raw_upload.py`). 대시보드 최근 기록 표의 "원본" 링크가 기록의 `raw_file` 이름으로 `/api/raw/file?name=<raw_file>` 을 열기 때문에, raw 가 먼저 올라가 있어야 링크가 바로 동작해요. 인증은 기록 ingest 와 같은 키예요.
The collector uploads each new raw file to `POST /api/raw/upload` on dev and prod before posting its records (`bin/raw_upload.py`), so the dashboard's raw link (`/api/raw/file?name=<raw_file>`) works right away. Same key as ingest.

- 기본 주소 / Default URL — `INGEST_URL`·`INGEST_PROD_URL` 의 `/api/ingest` 를 `/api/raw/upload` 로 바꾼 주소예요. 키 파일도 `INGEST_KEY_FILE`·`INGEST_PROD_KEY_FILE` 그대로예요.
- 본문 / Body: `{"name":"<파일명>","content":"<파일 내용>","created_at":"<ISO 8601, 선택>"}`. 수집기는 `name` 에 파일명, `content` 에 파일 내용(UTF-8), `created_at` 에 파일 수정 시각(`+09:00`)을 넣어요.
- `name`: 영문·숫자·`.`·`_`·`-` 200자 이하, 첫 글자는 영문·숫자. `content`: UTF-16 기준 200×1024(204,800)자 이하.
- 같은 이름이면 덮어써요(멱등, `replaced:true`). 응답 / Response: `{"ok":true,"name":"…","size":…,"replaced":false}`.
- 서버는 `raw_files` 를 지우지 않아요. 목록 API 는 최신 8개만 보여 주지만, 이름으로 요청하면 개수 제한 없이 돌려줘요. 열람에는 비밀번호가 필요해요.
- 용량 / Volume: raw 파일은 0.4~1.4KB 쯤이고 하루 약 1,700개라 서버 SQLite 에 하루 약 1MB(한 달 약 30MB)씩 쌓여요.
- 수집기의 오류 처리 / Error handling:
  - 네트워크 오류·5xx·408·429 는 3번까지(사이에 3초) 시도하고, 그래도 안 되면 실패예요. 401·403(키 문제)과 리다이렉트(3xx)는 다시 시도하지 않고 바로 실패예요. 실패하면 그 파일은 기록도 보내지 않고 `.logged` 에 남기지 않아서 다음 실행에서 다시 해요. 한쪽 서버가 실패해도 다른 쪽에는 올려요.
  - 그 밖의 4xx(400·413 등: 이름 규칙 위반, 내용이 너무 큼)는 다시 보내도 같은 영구 오류라 `WARN raw upload …` 경고만 남기고, 기록은 그대로 보내요(그렇지 않으면 그 파일 때문에 뒤 파일들까지 영영 막혀요).
  - `content` 가 한도를 넘거나 UTF-8 이 아니면 올리기 전에 같은 경고를 남기고 건너뛰어요.
- 예전 파일 백필 / Backfill: `python3 bin/raw_upload.py --backfill [--since YYYY-MM-DD] [--sleep 0.05]` — `/workspace/token-usage/raw/*.jsonl` 을 이름순으로 올려요(`--since` 는 그날 포함, 없으면 전부). 500개마다 진행 상황, 끝에 실패 개수 요약을 찍어요. 다시 돌려도 안전해요(README 참고).

손으로 하나 올리기 / Manual upload of one file:

```bash
python3 - <<'PY' | curl -sS -X POST https://usage-dashboard-dev.velar-agent.duckdns.org/api/raw/upload \
  -H "Authorization: Bearer $(cat /workspace/token-usage/google-ingest-key.txt)" -H "Content-Type: application/json" --data-binary @-
import json; print(json.dumps({"name":"2026-11-15_1800_grok.jsonl","content":open("/workspace/token-usage/raw/2026-11-15_1800_grok.jsonl").read()}))
PY
```
