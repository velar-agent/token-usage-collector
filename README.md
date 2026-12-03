# token-usage-collector (5분 간격 수집)

codex, claude, antigravity, muse, grok-bot 의 구독 한도 사용량과 openai(OpenAI Platform 크레딧)·claude-credits(Claude Platform 프로모션 크레딧) 사용률을 모아서, 서비스마다 JSONL 파일 하나씩
`/workspace/token-usage/raw/<YYYY-MM-DD_HHMM>_<service>.jsonl` 에 써요.
크레딧 두 작업은 파일명과 로그(`OK`/`SKIP`/`FAIL`)에 작업 이름(`openai`, `claude-credits`)을 그대로 쓰지만, 기록의 `service` 는 둘 다 `open-bot` 이라 대시보드에서는 서비스 `open-bot` 아래 `credit_used_pct` 로 함께 보여요. 출처 제공자는 메모(`note`) 앞의 `openai · ` / `anthropic · ` 로 남아요.

- `bin/collect-all.sh` — 수집 본체. [velar-agent/agent-scripts](https://github.com/velar-agent/agent-scripts) 의 스크립트를 써요(`/workspace/agent-scripts` 에 있어야 해요).
  서비스마다 `OK <file>` 또는 `FAIL <service>: <error>` 를 출력해요(설정이 안 된 서비스는 `SKIP <service>: <이유>` 를 남기고 건너뛰어요, 실패로 세지 않아요). 하나라도 실패하면 `collect-all.sh`는 0이 아닌 코드로 끝나요.
  - claude: 실패하면 CLI 토큰을 갱신(`claude -p hi`)하고 한 번 더 시도해요.
  - muse: `bin/muse-collect.py`가 사용량을 모아요. 주간 한도가 99% 이상이어도 건너뛰지 않고, 먼저 `muse usage --json`으로 실제 값을 읽고(TUI warmup은 기본으로 하지 않아요), 실패하면 `muse-usage.sh --json`을 다시 시도해요. 성공하면 raw에 weekly·window 두 줄을 남기고(`source`는 `muse-usage-json` 또는 `muse-usage.sh`), cron 로그에는 allowance 원본 JSON 한 줄과 `OK muse window=…% reset=… KST(… 후) weekly=…% reset=… KST(… 후) source=…` 요약을 남겨요. 실제 조회가 실패하고 직전 주간 기록이 99% 이상이며 리셋 전일 때만 `muse-exhausted` 폴백(주간 100%)을 쓰고, 그 밖의 no-usage는 이유·힌트와 함께 `FAIL`이에요.
  - openai: `bin/openai-credits-collect.sh`가 agent-scripts 의 `openai-billing-credit-grants.sh --summary`(계산된 JSON)를 읽어 Available 지급 건마다 한 줄을 남겨요(Available 건이 없으면 합계 한 줄). 키는 `/workspace/agent-scripts/.env` 의 `OPENAI_SESSION_KEY`(필수)와 `OPENAI_ORG_ID`(선택)를 써요(내보낸 환경변수가 있으면 그게 우선이에요). `.env` 에 `OPENAI_SESSION_KEY` 대입은 한 줄만 둬요(여러 줄이면 마지막 줄이 쓰여서, 마지막이 빈 값이면 SKIP 이 아니라 FAIL 이 나요).
    키가 없거나, 스크립트가 아직 없거나, 지급된 크레딧이 없으면 raw 파일 없이 `SKIP openai: …` 로그만 남기고 건너뛰어요. 실패가 아니라서 종료코드에 영향이 없고 `FAIL|rc=[1-9]` grep 에도 안 걸려요. 키가 있는데 조회가 실패하면(만료·HTTP 401/403·네트워크 오류) `FAIL openai: Error: …` 예요. 만료되면 새 세션 키로 갱신해야 해요(아래 운영 규칙).
    기록은 Available(사용 가능) 크레딧 지급 건마다 한 줄이에요(`service=open-bot`, `limit_type=credit`). 대시보드에서는 서비스 `open-bot` 아래(Claude Platform 프로모션 크레딧과 같은 서비스)에 건마다 metric `credit_used_pct` 시리즈가 따로 보여요. 사용률은 그 건의 `used_percent`(`--summary` 값, 소수 둘째 자리 그대로)이고, 리셋(`reset_at`)은 그 건의 만료 시각(`--summary` 의 `grants[].expires_at`)을 다른 서비스처럼 `+09:00` ISO-8601(예: `2026-12-13T08:44:47+09:00`)로 넣은 값이에요. 크레딧 만료는 사용량이 0으로 돌아가는 초기화가 아니라 남은 크레딧이 사라지는 시각이에요. 시리즈는 줄의 `model`(대시보드의 `note`, 메모) 라벨로 나뉘어요. 라벨은 출처 제공자 `openai · ` 를 앞에 붙인 `openai · Credit grant <받은 날짜> $<금액>`(예: `openai · Credit grant 2026-11-15 $100`, 금액이 정수면 소수점 없이)이고, 실행마다 같도록 사용액은 넣지 않아요. 같은 날 받은 같은 금액의 Available 건이 둘 이상이면 그 건들에 ` (exp <만료 날짜>)`(`reset_at` 의 날짜 부분)를, 만료가 없으면(`reset_at` 이 `null`) ` (no expiry)` 를 붙이고, 그래도 겹치면 줄 순서대로 ` #1`, ` #2` … 를 붙여요(접두사는 맨 앞, 접미사는 맨 뒤예요. 예: `openai · Credit grant 2026-11-15 $100 (exp 2027-03-01)`). 줄 순서는 만료가 이른 순(만료 없는 건은 맨 뒤)이고, 같으면 받은 날짜 순이에요. raw 의 각 줄에는 그 건의 `used_usd`·`granted_usd`·`received`·`expires`(날짜)도 남아요. 합계(OpenAI 대시보드 Credit grants 상단 요약과 같은 기준: 지금까지 받은 크레딧 전체 대비 사용액, 만료·소진분 포함)는 건별 줄의 `total_used_percent`·`total_used_usd`·`total_granted_usd` 로만 raw 에 남고, 대시보드에 합계 줄은 없어요. Available 건이 하나도 없을 때만 대시보드에서 수집 없음으로 보이지 않도록 `openai · Platform credit grants` 합계 한 줄(`reset_at` 은 `null`)을 남겨요. 건이 다 쓰이거나 만료되면 그 건의 줄은 더 이상 수집되지 않아서, 그 시리즈는 대시보드의 '끊긴 시리즈' 처리로 현재 한도에서 빠져요. `expires_at` 이 없는 이전 `--summary` 면 `expires` 날짜의 `00:00:00+09:00` 을 쓰고, 만료가 없는 건은 `reset_at` 이 `null` 이에요. Available 건의 만료 형식이 맞지 않거나, `used_percent`·`granted_usd` 가 숫자가 아니거나, `received` 가 `YYYY-MM-DD` 가 아니면 raw 를 남기지 않고 `FAIL` 이에요.
    - 운영 규칙: 세션 키(`OPENAI_SESSION_KEY`)는 대시보드 세션 키라서 만료돼요. 만료되거나 HTTP 401이 나면(`FAIL openai` 로그) 담당 봇이 브라우저에서 직접 꺼내지 않고, 대표님께 새 키를 요청해 받아요. 받은 키는 box와 VM의 `/workspace/agent-scripts/.env`(권한 600)에 저장해요. `OPENAI_ORG_ID` 도 같은 `.env` 에 함께 둬요. 키 값은 문서, 로그, 채팅에 남기지 않아요.
  - claude-credits: `bin/claude-credits-collect.sh`가 agent-scripts 의 `claude-organizations-prepaid-credits.sh` 를 인자 없이 실행해 API 원본 JSON 을 받고, 그중 `promo_tranches`(Claude Platform 청구 페이지의 Promotional credits 표와 같은 기준)만 읽어 만료되지 않은 크레딧마다 한 줄을 남겨요(크레딧이 모두 만료됐으면 합계 한 줄). `--summary` 는 사람이 읽는 텍스트라 쓰지 않아요. 키는 `/workspace/agent-scripts/.env` 의 `CLAUDE_PLATFORM_SESSION_KEY` 와 `CLAUDE_PLATFORM_ORG_ID` 를 써요(둘 다 필수, 변수마다 내보낸 환경변수가 있으면 그게 우선이에요). `.env` 에 변수마다 대입은 한 줄만 둬요(여러 줄이면 마지막 줄이 쓰여서, 마지막이 빈 값이면 SKIP 이 아니라 FAIL 이 나요).
    두 키 중 하나라도 없거나, 스크립트가 아직 없거나, 지급된 프로모션 크레딧이 없으면(`promo_tranches` 가 `null`·빈 목록) raw 파일 없이 `SKIP claude-credits: …` 로그만 남기고 건너뛰어요(실패로 세지 않아요). 크레딧이 있는데 모두 만료됐을 때는 건너뛰지 않고 합계 한 줄을 남겨요(아래). 키가 있는데 조회가 실패하면(잘못된 세션 키는 HTTP 403 `permission_error` 이고 만료된 키도 같을 것으로 봐요, 잘못된 조직 ID 는 404, 그 밖에 429·시간 초과·응답 형식 오류·USD 가 아닌 크레딧) `FAIL claude-credits: Error: …` 예요.
    기록은 `<YYYY-MM-DD_HHMM>_claude-credits.jsonl`(사용량 파일 `_claude.jsonl` 과 따로)에 만료되지 않은 프로모션 크레딧마다 한 줄씩 `service=open-bot`, `limit_type=credit` 으로 남아요(구독 사용량 기록은 그대로 `service=claude` 예요). 대시보드에서는 서비스 `open-bot` 아래(OpenAI Platform 크레딧과 같은 서비스)에 크레딧마다 metric `credit_used_pct` 시리즈가 따로 보여요. 사용률(`used_percent`)은 그 크레딧의 지급액 대비 사용액이에요(소수 둘째 자리 아래는 버려서, 잔액이 남아 있으면 100% 가 되지 않아요). 리셋(`reset_at`)은 그 크레딧의 만료 시각(`expires_at`)을 다른 서비스처럼 `+09:00` ISO-8601(예: `2026-12-09T09:00:00+09:00`)로 넣은 값이고, 만료가 없는 크레딧은 `null` 이에요. 사용량이 0으로 돌아가는 초기화가 아니라 그 크레딧의 남은 잔액이 사라지는 시각이에요. 시리즈는 줄의 `model`(대시보드의 `note`, 메모) 라벨로 나뉘어요. 라벨은 출처 제공자 `anthropic · ` 를 앞에 붙인 `anthropic · <크레딧 이름> <지급 날짜> $<지급액>`(예: `anthropic · API credit (Max) 2026-11-06 $100`)이에요. 지급 날짜는 `granted_at` 의 KST 날짜이고, 이름이 없으면 `Promotional credit`, 금액이 정수면 소수점 없이 써요. 실행마다 같도록 사용액은 넣지 않고, 화면에 보이는 값이라 크레딧 id(UUID)도 넣지 않아요. 라벨이 같은 크레딧이 둘 이상이면 그 크레딧들에 ` (exp <만료 날짜>)`(만료가 없으면 ` (no expiry)`)를 붙이고, 그래도 겹치면 줄 순서대로 ` #1`, ` #2` … 를 붙여요(접두사는 맨 앞, 접미사는 맨 뒤예요. 예: `anthropic · API credit (Max) 2026-11-06 $100 (exp 2026-12-09)`). 줄 순서는 만료가 이른 순(만료 없는 크레딧은 맨 뒤)이고, 같으면 지급 날짜, 이름 순이에요. raw 의 각 줄에는 그 크레딧의 `used_usd`·`granted_usd`·`granted_at`(지급 날짜)·`expires`(만료 날짜)도 남아요(날짜는 KST `YYYY-MM-DD`). 합계(만료된 크레딧까지 포함한 지급액 대비 사용액)는 각 줄의 `total_used_percent`·`total_used_usd`·`total_granted_usd` 로만 raw 에 남고, 대시보드에 합계 줄은 없어요. 크레딧이 있는데 모두 만료됐을 때만 대시보드에서 수집 없음으로 보이지 않도록 `anthropic · Platform promotional credits` 합계 한 줄(`reset_at` 은 `null`)을 남겨요. 크레딧이 만료되면 그 크레딧의 줄은 더 이상 수집되지 않아서, 그 시리즈는 대시보드의 '끊긴 시리즈' 처리로 현재 한도에서 빠져요. 만료되지 않은 크레딧의 금액·통화·지급 시각(`granted_at`)이 이상하거나 만료 시각을 읽을 수 없으면 raw 를 남기지 않고 `FAIL` 이에요. 만료된 크레딧은 금액이 이상하거나 USD 가 아니어도 실패로 두지 않고 합계에서만 빼요.
    - 운영 규칙: 세션 키(`CLAUDE_PLATFORM_SESSION_KEY`)는 웹 콘솔 세션 쿠키라서 만료돼요(확인 당시 7일). 만료되거나 HTTP 403이 나면(`FAIL claude-credits` 로그) 담당 봇이 브라우저에서 직접 꺼내지 않고, 대표님께 새 키를 요청해 받아요. 받은 키는 box와 VM의 `/workspace/agent-scripts/.env`(권한 600)에 저장해요. 조직 ID 는 키를 바꿔도 그대로예요. 키 값은 문서, 로그, 채팅에 남기지 않아요.
- `bin/log_raw.py` — raw 파일을 대시보드 기록으로 바꿔 POST 해요(`docs/FORMAT.md`, `docs/INGEST.md` 참고).
  Google VM 안에서 매 배치를 개발(dev, `https://usage-dashboard-dev.velar-agent.duckdns.org`)과 운영(prod, `https://usage-dashboard.velar-agent.duckdns.org`) 두 대시보드에 보내요. 데이터 전송은 https 전용이라 plain http는 거부해요. 기본 키 파일은 각각 `/workspace/token-usage/google-ingest-key.txt`와 `/workspace/token-usage/google-ingest-key-prod.txt`예요(`INGEST_URL`/`INGEST_KEY_FILE`, `INGEST_PROD_URL`/`INGEST_PROD_KEY_FILE` 환경 변수로 바꿀 수 있어요). 한쪽만 실패해도 다른 쪽은 끝까지 시도하고, 어느 쪽이든 실패하면 그 파일은 다음 실행에서 다시 보내요(서버 쪽 중복 제거로 안전해요). Cloudflare 대시보드는 운영을 종료했어요.
  기록을 보내기 전에 그 raw 파일 자체도 `bin/raw_upload.py` 로 두 대시보드에 올려요(아래). raw 업로드가 실패하면 기록도 보내지 않고, 그 파일은 다음 실행에서 다시 해요.
  `/workspace/token-usage/log_raw.py` 는 이 파일을 가리키는 심볼릭 링크예요.
- `bin/raw_upload.py` — raw 파일을 dev·prod 대시보드의 `POST /api/raw/upload` 에 올려요. 대시보드 최근 기록 표의 "원본" 링크(`/api/raw/file?name=<raw_file>`)가 이렇게 올린 파일을 열어요.
  `log_raw.py` 가 매 실행 새 raw 파일마다(전송이 켜져 있고 기록이 있는 파일) 기록 POST 보다 먼저 불러요. 이름은 파일명, `content` 는 파일 내용(UTF-8), `created_at` 은 파일 수정 시각(KST)이에요. 주소는 `INGEST_URL`·`INGEST_PROD_URL` 의 `/api/ingest` 를 `/api/raw/upload` 로 바꾼 것이고, 키도 기록 전송과 같은 키 파일을 써요(https 전용, 리다이렉트 거부, 키 값은 로그에 남기지 않아요). 같은 이름이면 서버가 덮어써서 다시 올려도 안전해요.
  - 실패 처리: dev 와 prod 를 따로 시도해서 한쪽이 실패해도 다른 쪽은 올려요. 네트워크 오류·5xx 와 408(요청 시간 초과)·429(요청이 너무 많음)는 3번까지(사이에 3초) 시도하고, 그래도 안 되면 실패예요. 401·403(키 문제)과 리다이렉트(3xx)는 다시 시도하지 않고 바로 실패예요. 실패하면 그 파일은 기록도 보내지 않고 `.logged` 에도 남기지 않아서 다음 실행에서 처음부터 다시 해요. 그래서 서버 장애·요청 제한(429)이나 키 문제가 이어지는 동안에는 그 파일과 뒤 파일들의 기록 전송도 함께 멈춰요(cron 로그에 `rc=1` 로 보여요).
    그 밖의 4xx(400·413 등: 이름 규칙 위반, 내용이 너무 큼)는 다시 보내도 결과가 같은 영구 오류라, `WARN raw upload …` 경고만 남기고 넘어가요. 기록은 그대로 보내고 `.logged` 에도 남겨요(그 파일의 원본 링크만 안 열려요). 내용이 UTF-16 기준 200×1024(204,800)자를 넘거나 UTF-8 이 아니면 올리기 전에 같은 경고를 남기고 건너뛰어요. 경고는 `grep "WARN raw upload"` 로 찾을 수 있어요.
  - 용량: raw 파일은 0.4~1.4KB 쯤이고 하루 약 1,700개라 서버 SQLite 에 하루 약 1MB(한 달 약 30MB)씩 쌓여요. 서버는 `raw_files` 를 지우지 않아요(목록 API 만 최신 8개를 보여 주고, 이름으로 요청하면 개수 제한 없이 열려요).
  - 백필: 이 기능 전에 처리된 raw 파일은 VM 에서 `--backfill` 로 한 번 올려요. `/workspace/token-usage/raw/*.jsonl` 을 이름순으로 올리고, `--since YYYY-MM-DD` 를 주면 이름 앞 날짜가 그날 이후(그날 포함)인 파일만 올려요(없으면 전부). e2-micro 부담을 줄이려고 파일 사이에 `--sleep` 초(기본 0.05)를 쉬어요. 파일마다 줄을 찍지 않고 500개마다 진행 상황 한 줄, 끝에 `uploaded/skipped/failed` 요약 한 줄을 찍어요. 실패한 파일은 세고 넘어가며, 하나라도 있으면 종료코드가 1이에요. 같은 이름은 덮어써서 다시 돌려도 안전하고, cron 이 도는 중에 같이 돌려도 돼요.

    ```bash
    ssh gce-collector 'cd /workspace/token-usage-collector && nohup python3 bin/raw_upload.py --backfill < /dev/null > /workspace/token-usage-cron/logs/raw-backfill.log 2>&1 &'
    ssh gce-collector 'tail -n 3 /workspace/token-usage-cron/logs/raw-backfill.log'
    ```
- `docs/FORMAT.md` — 기록 형식. `docs/INGEST.md` — 대시보드 전송 API.

## 스케줄 (`cron/`)

- `cron/crontab` — `supercronic` 이 Asia/Seoul 기준으로 5분마다 `cron/run.sh` 를 실행해요.
- `cron/run.sh` — `collect-all.sh` 다음 `log_raw.py` 를 실행하고, `/workspace/token-usage-cron/logs/YYYY-MM-DD.log` 에 이어 써요(14일 지난 로그는 지워요).
  이전 실행이 아직 돌고 있으면 `SKIP` 을 남기고 건너뛰어요(`flock -n`). 실패하면 다음 5분 간격 실행을 기다려요.
- cron 로그는 하루 288회분이 남고, 매번 모든 서비스의 수집에 성공하면 raw 파일은 하루 2,016개(서비스 7개 × 288회)가 쌓여요. openai 키를 설정하지 않았으면 openai 는 건너뛰어서 서비스 6개, 1,728개예요. claude-credits 도 키가 없거나 지급된 프로모션 크레딧이 없으면(`promo_tranches` 가 비어 있으면) 건너뛰어서 그만큼(288개) 줄어요(둘 다 건너뛰면 서비스 5개, 1,440개예요).
- `cron/start-cron.sh` — 이 crontab 으로 `supercronic` 이 안 떠 있으면 띄워요. 운영은 아래 VM 의 시스템 cron 으로 옮겨서, box 에서는 더 이상 자동으로 띄우지 않아요(box 가 잠들면 실행이 빠졌어요). 두 곳에서 동시에 돌리지 마세요. 그래서 `FORCE_START=1` 없이 실행하면 경고를 출력하고 띄우지 않은 채 종료해요(exit 1).

## 배포 (Google Cloud VM)

2026-11-18 부터 수집은 GCE VM 에서 돌아요. box 의 supercronic 수집기는 꺼 두었어요.

- VM: `token-usage-collector` (`us-west1-b`, e2-micro, Ubuntu 24.04, swap 2GB, 시간대 Asia/Seoul)
- 접속: box 에서 `ssh gce-collector`. 주소·계정·키는 box 의 `~/.ssh/config` 에만 적어 둬요. VM 외부 IP 가 바뀌면 거기 `HostName` 만 고치면 돼요.
- 경로는 box 와 같아요: `/workspace/{token-usage-collector,agent-scripts,token-usage,token-usage-cron}`. `/home/box` 는 `/home/collector` 를 가리키는 심볼릭 링크라 하드코딩된 경로도 그대로 동작해요.
- CLI(claude, codex, agy, muse)는 `~/.local/bin` 에 box 와 같은 버전으로 복사했고, 로그인 정보(`~/.claude*`, `~/.codex`, `~/.gemini`, `~/.config/muse`)도 box 에서 복사했어요.
  grok-bot 은 `~/.config/Grok Bot/sand-secrets.json` 에 활성 계정 액세스 토큰만 넣어 두었어요(리프레시 토큰 없음). 만료되면 box 에서 다시 만들어 복사해야 해요.
  openai 는 `/workspace/agent-scripts/.env` 의 키를 써요(chmod 600).
- VM 의 시스템 cron 은 `*/5 * * * * collector /workspace/token-usage-collector/cron/run.sh` 로 5분마다 수집해요. 재부팅 후에도 동작하고, 로그는 `/workspace/token-usage-cron/logs/YYYY-MM-DD.log` 에 남아요.
- 스케줄을 설치하거나 갱신할 때는 VM 에서 저장소의 `cron/token-usage-collector.cron.d` 를 `/etc/cron.d/token-usage-collector` 로 복사해요.

  ```bash
  sudo install -m 644 /workspace/token-usage-collector/cron/token-usage-collector.cron.d /etc/cron.d/token-usage-collector
  ```

- 재배포(코드만): 먼저 GitHub 에 푸시하고, box 에서 `ssh gce-collector 'git -C /workspace/token-usage-collector pull --ff-only && git -C /workspace/agent-scripts pull --ff-only'`. VM 의 두 저장소는 git 체크아웃이라 커밋된 코드만 받아요. `token-usage/` 의 `.logged`·raw 는 VM 쪽이 최신이니 덮어쓰지 마세요.
- 실패 알림은 없어요. 수집이 도는지는 `ssh gce-collector 'grep -E "FAIL|rc=[1-9]" /workspace/token-usage-cron/logs/$(date +%F).log'` 로 확인해요(grok-bot 토큰 만료도 여기서 `FAIL grok-bot` 으로 보여요).
- 같은 로그인을 box 와 VM 이 함께 쓰면 OAuth 리프레시 토큰이 돌아가면서 서로를 무효화할 수 있어요. 수집은 VM 한 곳에서만 돌리세요.
