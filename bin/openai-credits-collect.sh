#!/usr/bin/env bash
# OpenAI Platform 크레딧 사용률을 raw 레코드 JSON 한 줄로 stdout에 내요(collect-all.sh 의 openai 서비스).
# agent-scripts 의 openai-billing-credit-grants.sh 를 --summary 로 실행해요(기본 출력은 원본 JSON이라 꼭 명시해요).
#
# 종료코드:
#   0  레코드 한 줄을 냈어요.
#   78 설정이 안 돼서 건너뛰어요(EX_CONFIG). stdout은 비우고 stderr에 이유 한 줄을 남겨요.
#      스크립트가 없거나 실행할 수 없을 때, 세션 키가 없을 때, 지급된 크레딧이 없을 때(total null)예요.
#   1  키가 있는데 조회가 실패했어요(401/403/네트워크/JSON 오류 등). 원 스크립트의 stderr를 그대로 둬요.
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
printf '%s\n' "$summary" | jq -e "$expiry_defs"'
  available_expiries
  | all(type == "string" and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\\+09:00$"))
' >/dev/null 2>&1 ||
  fail "openai-billing-credit-grants.sh --summary has an invalid expiry on an Available grant (expected expires_at YYYY-MM-DDTHH:MM:SS+09:00 or expires YYYY-MM-DD)."

# reset_at 은 Available 건 중 가장 이른 만료 시각이에요. 크레딧 만료는 사용량이 0으로 돌아가는 초기화가 아니라
# 남은 크레딧이 사라지는 시각이에요. 모두 같은 형식이라 문자열 비교로 가장 이른 시각을 골라요. 없으면 null 이에요.
# used_percent 는 --summary 가 준 값(소수 둘째 자리)을 반올림하지 않고 그대로 숫자로 둬요.
# next_expires 는 Available 건 중 만료일이 있는 것의 가장 이른 날짜예요(YYYY-MM-DD 라 문자열 비교로 충분해요).
printf '%s\n' "$summary" | jq -c --arg now "$now" "$expiry_defs"'
  .total as $t
  | {collected_at: $now, service: "openai", model: "Platform credit grants",
     period_start: null, period_end: null,
     input_tokens: null, output_tokens: null, total_tokens: null, cost_usd: null,
     used_percent: $t.used_percent, limit_type: "credit", reset_at: (available_expiries | min),
     source: "openai-billing-credit-grants.sh",
     used_usd: $t.used_usd, granted_usd: $t.granted_usd,
     next_expires: ([.grants[]? | select(.state == "Available" and .expires != null) | .expires] | min)}
' || fail "Could not build the OpenAI credits record."
