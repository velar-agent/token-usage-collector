#!/usr/bin/env bash
# OpenAI Platform 크레딧 사용률을 Available(사용 가능) 지급 건마다 raw 레코드 JSON 한 줄씩 stdout에 내요
# (collect-all.sh 의 openai 작업, raw 파일 _openai.jsonl). 레코드의 service 는 "open-bot" 이에요. 대시보드에는
# Claude Platform 프로모션 크레딧(claude-credits-collect.sh)과 함께 서비스 open-bot 아래에서, 건마다 자기 사용률과
# 리셋(그 건의 만료 시각)을 가진 credit_used_pct 시리즈로 따로 보여요.
# 시리즈를 가르는 note 는 줄의 model 이고, 출처 제공자를 앞에 붙인 "openai · <라벨>" 이에요.
# agent-scripts 의 openai-billing-credit-grants.sh 를 --summary 로 실행해요(기본 출력은 원본 JSON이라 꼭 명시해요).
#
# 종료코드:
#   0  레코드를 냈어요. Available 건마다 한 줄(만료가 이른 순)이고, Available 건이 없으면 합계 한 줄이에요.
#   78 설정이 안 돼서 건너뛰어요(EX_CONFIG). stdout은 비우고 stderr에 이유 한 줄을 남겨요.
#      스크립트가 없거나 실행할 수 없을 때, 세션 키가 없을 때, 지급된 크레딧이 없을 때(total null)예요.
#   1  키가 있는데 조회가 실패했어요(401/403/네트워크/JSON 오류 등). 원 스크립트의 stderr를 그대로 둬요.
#      --summary 모양이 맞지 않을 때(total, Available 건의 만료·used_percent·received·granted_usd)도 실패예요.
#      이때는 stdout을 비우고 stderr에 이유 한 줄을 남겨요.
#
# 키 값은 어디에도 출력하지 않아요. .env 는 키가 있는지만 grep -q 로 확인하고 값은 읽지 않아요.
# 원 스크립트의 오류 메시지는 키를 담지 않도록 만들어져 있어서 그대로 통과시켜요.

set -u

dir=${AGENT_SCRIPTS_DIR:-/workspace/agent-scripts}
script=$dir/openai-billing-credit-grants.sh
env_file=$dir/.env
now=${NOW:-$(date -Iseconds)}

skip(){
  printf '%s; skipping OpenAI credits\n' "$*" >&2
  exit 78
}

fail(){
  printf 'Error: %s\n' "$*" >&2
  exit 1
}

for cmd in jq timeout; do
  command -v "$cmd" >/dev/null 2>&1 || fail "$cmd is required."
done

# (a) agent-scripts 가 아직 갱신되지 않은 VM 에서는 스크립트가 없을 수 있어요.
[ -f "$script" ] && [ -x "$script" ] || skip "$script not found or not executable"

# (b) 세션 키가 있는지 확인해요. 원 스크립트처럼 내보낸 환경변수가 .env 보다 우선해요.
#     환경에 정의돼 있으면(빈 값이어도) .env 는 보지 않으니, 빈 값이면 건너뛰어요.
#     .env 는 비어 있지 않은 대입이 있는지만 봐요(따옴표로 감싼 값도 인정해요).
if [ -n "${OPENAI_SESSION_KEY+x}" ]; then
  [ -n "$OPENAI_SESSION_KEY" ] || skip "OPENAI_SESSION_KEY is set but empty in env"
elif [ -f "$env_file" ] && [ ! -r "$env_file" ]; then
  # 읽을 수 없는 .env 는 건너뛰지 않고 원 스크립트에 맡겨요("Could not read" 실패로 드러나요).
  :
elif ! { [ -f "$env_file" ] &&
         grep -qE '^[[:space:]]*(export[[:space:]]+)?OPENAI_SESSION_KEY[[:space:]]*=[[:space:]]*([^[:space:]#"'"'"']|"[^"[:space:]]|'"'"'[^'"'"'[:space:]])' "$env_file"; }; then
  skip "OPENAI_SESSION_KEY not set in env or $env_file"
fi

# 원 스크립트는 stdin 이 터미널이면 키를 물어봐요. 멈추지 않게 </dev/null 로 실행해요.
summary=$(timeout 60 "$script" --summary </dev/null)
src=$?
if [ $src -eq 124 ]; then
  fail "openai-billing-credit-grants.sh timed out after 60s."
elif [ $src -ne 0 ]; then
  exit 1
fi

printf '%s\n' "$summary" | jq -e 'type == "object" and has("total")' >/dev/null 2>&1 ||
  fail "openai-billing-credit-grants.sh --summary returned unexpected output."

# (c) 지급된 크레딧이 없으면 사용률이 없어요.
printf '%s\n' "$summary" | jq -e '.total != null' >/dev/null 2>&1 ||
  skip "No OpenAI credit grants issued (total is null)"

# total 이 있는데 모양이 이상하면(객체가 아니거나 used_percent 가 숫자가 아니면) 건너뛰지 않고 실패로 둬요.
printf '%s\n' "$summary" | jq -e '.total | type == "object" and (.used_percent | type == "number")' >/dev/null 2>&1 ||
  fail "openai-billing-credit-grants.sh --summary total.used_percent is missing or not a number."

# Available 건의 만료 시각을 다른 서비스처럼 +09:00 ISO-8601(초 단위) 한 가지 형식으로 맞춰요.
#   expires_at 이 문자열이면 그대로 써요(agent-scripts 가 이 형식으로 내요).
#   expires_at 이 유닉스 초(숫자)면 KST 로 바꿔요. KST 는 서머타임이 없어서 9시간을 더해 UTC 로 포맷하고 +09:00 을 붙여요.
#   expires_at 이 없으면(구버전 --summary) expires 날짜의 00:00:00+09:00 을 써요. 둘 다 없으면 후보에서 빠져요.
expiry_defs='
  def kst: . + 9 * 3600 | floor | strftime("%Y-%m-%dT%H:%M:%S+09:00");
  def expiry:
    if .expires_at != null then (.expires_at | if type == "number" then kst else . end)
    elif .expires != null then .expires + "T00:00:00+09:00"
    else empty end;
  def available_expiries: [.grants[]? | select(.state == "Available") | expiry];
'

# (d) 맞춘 만료 시각이 이 형식이 아니면 건너뛰지 않고 실패로 둬요.
#     log_raw.py 의 kst()(datetime.fromisoformat)가 읽지 못하는 reset_at 을 raw 에 남기지 않으려고요.
#     $ 는 끝 줄바꿈 앞에서도 맞아서 \z 로 문자열 끝을 확인해요(fromisoformat 은 끝 줄바꿈을 거부해요).
printf '%s\n' "$summary" | jq -e "$expiry_defs"'
  available_expiries
  | all(type == "string" and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\\+09:00\\z"))
' >/dev/null 2>&1 ||
  fail "openai-billing-credit-grants.sh --summary has an invalid expiry on an Available grant (expected expires_at YYYY-MM-DDTHH:MM:SS+09:00 or expires YYYY-MM-DD)."

# (e) 건별 줄의 사용률과 라벨을 만들 수 없으면 건너뛰지 않고 실패로 둬요. 줄을 내는 Available 건만 검사해요.
#     received 도 라벨에 들어가서 (d)처럼 \z 로 문자열 끝을 확인해요.
check_available(){
  printf '%s\n' "$summary" | jq -e "[.grants[]? | select(.state == \"Available\") | $1] | all" >/dev/null 2>&1 ||
    fail "$2"
}
check_available '.used_percent | type == "number"' \
  "openai-billing-credit-grants.sh --summary has a non-numeric used_percent on an Available grant."
check_available '.received | type == "string" and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}\\z")' \
  "openai-billing-credit-grants.sh --summary has an invalid received date on an Available grant (expected YYYY-MM-DD)."
check_available '.granted_usd | type == "number"' \
  "openai-billing-credit-grants.sh --summary has a non-numeric granted_usd on an Available grant."

# Available 건마다 한 줄이에요. reset_at 은 그 건의 만료 시각(위 expiry 로 맞춘 값)이고 만료가 없으면 null 이에요.
# 크레딧 만료는 사용량이 0으로 돌아가는 초기화가 아니라 남은 크레딧이 사라지는 시각이에요.
# 줄 순서는 만료가 이른 순(모두 같은 형식이라 문자열 비교), 만료 없는 건은 맨 뒤, 같으면 received 순이에요.
# jq 의 sort_by 는 안정 정렬이라 그래도 같은 건은 --summary 순서를 따라요.
# model 은 대시보드 시리즈를 가르는 note 라 건마다 달라야 하고 실행마다 같아야 해요(그래서 사용액은 넣지 않아요).
#   기본은 "Credit grant <received> $<granted_usd>"이고 금액이 정수면 소수점 없이 써요(100.0 → $100).
#   같은 라벨이 겹치면 겹치는 건에 reset_at 이 있으면 " (exp <reset_at 의 앞 10자 YYYY-MM-DD>)"를,
#   reset_at 이 null 이면 " (no expiry)"를 붙이고, 그래도 겹치면 줄 순서대로 " #1", " #2" … 를 붙여요.
#   마지막에 모든 줄(합계 줄 포함)의 model 앞에 출처 제공자 "openai · " 를 붙여요(예: "openai · Credit grant 2026-11-15 $100").
#   서비스 open-bot 에는 Claude 크레딧("anthropic · …")도 있고 collect-all.sh 한 번의 실행에서 ts 도 같아서,
#   대시보드 시리즈와 ingest 중복 제거 키(ts+service+metric+note)에서 둘을 가르는 건 이 접두사예요.
#   접두사는 모든 줄에 같아서 겹침 판정은 접두사를 붙이기 전이든 후든 결과가 같아요.
# used_percent(--summary 가 소수 둘째 자리로 낸 값)·used_usd·granted_usd 는 반올림하지 않고 그대로 숫자로 둬요.
# 합계(total)는 대시보드에 따로 보이지 않게 각 줄의 total_* 필드로만 raw 에 남겨요. Available 건이 없을 때만
# OpenAI 크레딧이 수집 없음으로 보이지 않도록 합계 한 줄(model "openai · Platform credit grants", reset_at null)을 내요.
# 실패했을 때 일부 줄만 나가지 않도록 모든 줄을 다 만든 뒤에 출력해요.
records=$(printf '%s\n' "$summary" | jq -c --arg now "$now" "$expiry_defs"'
  def money: if . == floor then floor | tostring else tostring end;
  def shared($rows): .model as $m | [$rows[] | select(.model == $m)] | length > 1;
  .total as $t
  | [.grants[]? | select(.state == "Available")
     | {model: "Credit grant \(.received) $\(.granted_usd | money)",
        used_percent, reset_at: [expiry][0], used_usd, granted_usd, received, expires}]
  | sort_by([.reset_at == null, .reset_at, .received])
  | . as $rows
  | map(if shared($rows)
        then .model += (if .reset_at == null then " (no expiry)" else " (exp \(.reset_at[:10]))" end)
        else . end)
  | . as $rows
  | [range(length) as $i | $rows[$i]
     | if shared($rows)
       then .model += " #\([$rows[:$i][] | select(.model == $rows[$i].model)] | length + 1)"
       else . end]
  | if length == 0
    then [{model: "Platform credit grants", used_percent: $t.used_percent, reset_at: null,
           used_usd: $t.used_usd, granted_usd: $t.granted_usd, received: null, expires: null}]
    else . end
  | .[]
  | {collected_at: $now, service: "open-bot", model: "openai · \(.model)",
     period_start: null, period_end: null,
     input_tokens: null, output_tokens: null, total_tokens: null, cost_usd: null,
     used_percent, limit_type: "credit", reset_at,
     source: "openai-billing-credit-grants.sh",
     used_usd, granted_usd, received, expires,
     total_used_percent: $t.used_percent, total_used_usd: $t.used_usd, total_granted_usd: $t.granted_usd}
') || fail "Could not build the OpenAI credits record."
printf '%s\n' "$records"
