#!/usr/bin/env bash
# Claude Platform 프로모션 크레딧 사용률을 만료되지 않은 크레딧(promo tranche)마다 raw 레코드 JSON 한 줄씩 stdout에 내요
# (collect-all.sh 의 claude-credits 작업, raw 파일 _claude-credits.jsonl). 레코드의 service 는 "open-bot" 이에요
# (구독 사용량 _claude.jsonl 의 service "claude" 와 달라요). 대시보드에는 OpenAI 크레딧(openai-credits-collect.sh)과 함께
# 서비스 open-bot 아래에서, 크레딧마다 자기 사용률과 리셋(그 크레딧의 만료 시각)을 가진 credit_used_pct 시리즈로 따로 보여요.
# 시리즈를 가르는 note 는 줄의 model 이고, 출처 제공자를 앞에 붙인 "anthropic · <라벨>" 이에요.
# agent-scripts 의 claude-organizations-prepaid-credits.sh 를 인자 없이 실행해 API 원본 JSON 을 받고 jq 로 계산해요.
# --summary 는 사람이 읽는 텍스트(현지 시각, 금액 문자열)라 쓰지 않아요.
# 청구 페이지의 Promotional credits 표처럼 promo_tranches 만 보고, 만료된 크레딧은 줄을 내지 않아요(합계에만 넣어요).
#
# 종료코드:
#   0  레코드를 냈어요. 만료되지 않은 크레딧마다 한 줄(만료가 이른 순)이고, 크레딧이 모두 만료됐으면 합계 한 줄이에요.
#   78 설정이 안 돼서 건너뛰어요(EX_CONFIG). stdout은 비우고 stderr에 이유 한 줄을 남겨요.
#      스크립트가 없거나 실행할 수 없을 때, 세션 키나 조직 ID 가 없을 때,
#      지급된 프로모션 크레딧이 없을 때(promo_tranches 가 null·빈 목록)예요. 모두 만료됐을 때는 건너뛰지 않아요.
#   1  키가 있는데 조회가 실패했거나(HTTP 403/404/429, 시간 초과 등) 응답이 예상과 달라요
#      (JSON 이 아님, promo_tranches 없음, 만료 시각을 읽을 수 없음, 만료되지 않은 크레딧의 금액·지급 시각이 이상하거나
#      USD 가 아님). 원 스크립트의 stderr는 그대로 둬요. 실패하면 stdout은 비워요(일부 줄만 내지 않아요).
#
# 키 값은 어디에도 출력하지 않아요. .env 는 키가 있는지만 grep -q 로 확인하고 값은 읽지 않아요.
# 원 스크립트의 오류 메시지는 키를 담지 않도록 만들어져 있어서 그대로 통과시켜요.

set -u

dir=${AGENT_SCRIPTS_DIR:-/workspace/agent-scripts}
script=$dir/claude-organizations-prepaid-credits.sh
env_file=$dir/.env
now=${NOW:-$(date -Iseconds)}

skip(){
  printf '%s; skipping Claude credits\n' "$*" >&2
  exit 78
}

fail(){
  printf 'Error: %s\n' "$*" >&2
  exit 1
}

for cmd in jq timeout; do
  command -v "$cmd" >/dev/null 2>&1 || fail "$cmd is required."
done

# 만료 여부는 epoch 초로 비교해요. NOW 를 읽을 수 없으면 판단할 수 없으니 실패예요.
now_epoch=$(date -d "$now" +%s 2>/dev/null) || fail "NOW is not a valid timestamp: $now"

# (a) agent-scripts 가 아직 갱신되지 않은 VM 에서는 스크립트가 없을 수 있어요.
[ -f "$script" ] && [ -x "$script" ] || skip "$script not found or not executable"

# (b) 세션 키와 조직 ID 가 둘 다 있는지 확인해요. 원 스크립트처럼 변수마다 내보낸 환경변수가 .env 보다 우선해요.
#     환경에 정의돼 있으면(빈 값이어도) .env 는 보지 않으니, 빈 값(공백뿐인 값 포함)이면 건너뛰어요.
#     .env 는 비어 있지 않은 대입이 있는지만 봐요(따옴표로 감싼 값도 인정해요).
for var in CLAUDE_PLATFORM_SESSION_KEY CLAUDE_PLATFORM_ORG_ID; do
  if [ -n "${!var+x}" ]; then
    case ${!var} in
      *[![:space:]]*) ;;
      *) skip "$var is set but empty in env" ;;
    esac
  elif [ -f "$env_file" ] && [ ! -r "$env_file" ]; then
    # 읽을 수 없는 .env 는 건너뛰지 않고 원 스크립트에 맡겨요("Could not read" 실패로 드러나요).
    :
  elif ! { [ -f "$env_file" ] &&
           grep -qE "^[[:space:]]*(export[[:space:]]+)?$var[[:space:]]*=[[:space:]]*([^[:space:]#\"']|\"[^\"[:space:]]|'[^'[:space:]])" "$env_file"; }; then
    skip "$var not set in env or $env_file"
  fi
done

# 인자 없이 실행하면 API 응답 JSON 을 그대로 내요. 원 스크립트는 stdin 을 읽지 않지만 멈출 일이 없게 </dev/null 로 실행해요.
body=$(timeout 60 "$script" </dev/null)
src=$?
if [ $src -eq 124 ]; then
  fail "claude-organizations-prepaid-credits.sh timed out after 60s."
elif [ $src -ne 0 ]; then
  exit 1
fi

# 응답을 한 번에 검사하고 계산해서 첫 줄에 ok/skip/fail, 그다음 줄부터 레코드(크레딧마다 한 줄)나 이유를 내요.
# jq 의 try 는 이미 낸 값을 거두지 못해서, 모든 줄을 다 만든 뒤에야 ok 를 내요(실패했을 때 일부 줄만 나가지 않아요).
# 크레딧마다: 객체가 아니면 실패, 만료 시각을 읽을 수 없으면(만료됐는지 알 수 없으니) 실패예요.
#   이미 만료된 크레딧은 줄을 내지 않아요(청구 페이지도 숨겨요). 금액이 맞고 USD 면 합계에만 넣고, 아니면 합계에서도 빼요.
#   지난 크레딧 때문에 수집이 실패하지 않도록 만료된 크레딧은 그 밖의 필드를 검사하지 않아요.
#   남은 크레딧은 금액(지급액 > 0, 0 <= 잔액 <= 지급액), 통화(대소문자 상관없이 정확히 USD, 없으면 USD 로 봐요),
#   지급 시각(granted_at, 라벨에 들어가요)을 확인해요. 하나라도 이상하면 실패예요.
# 시각: 오프셋이 없으면(날짜만 있어도) 원 스크립트처럼 UTC 로 읽어요. 만료는 NOW 보다 엄밀히 늦어야 남은 크레딧이에요.
#   jq 는 2월 30일을 3월 2일로 넘겨 버려서, 문자열로 되돌려 같은지 보고 범위를 확인해요. 소수 초는 비교에만 쓰고 출력할 때는 버려요.
# 금액: 최소 단위(1/100) 정수로 더하고 뺀 다음 USD 로 바꿔요(39.949999 같은 부동소수 오차를 피해요).
#   used_percent 는 소수 둘째 자리 아래를 버려서, 잔액이 남아 있으면 100 이 되지 않아요(원 스크립트 --summary 와 같아요).
# 줄마다 used_percent·used_usd·granted_usd 는 그 크레딧의 값이고, reset_at 은 그 크레딧의 만료 시각을 KST(+09:00)로 적은
#   값이에요(만료가 없으면 null). 크레딧 만료는 사용량이 0으로 돌아가는 초기화가 아니라 남은 잔액이 사라지는 시각이에요.
#   granted_at·expires 는 지급·만료 시각의 KST 날짜(YYYY-MM-DD)예요. reset_at 과 같은 KST 라서 날짜가 어긋나지 않아요.
# 줄 순서는 만료가 이른 순(만료 없는 크레딧은 맨 뒤), 같으면 지급 날짜, 이름 순이에요.
#   jq 의 sort_by 는 안정 정렬이라 그래도 같은 크레딧은 응답 순서를 따라요.
# model 은 대시보드 시리즈를 가르는 note 라 크레딧마다 달라야 하고 실행마다 같아야 해요.
#   그래서 바뀌는 사용액은 넣지 않고, 화면에 보이는 값이라 크레딧 id(UUID)도 넣지 않아요.
#   기본은 "<이름> <지급 날짜> $<지급액>"이에요. 원 스크립트 --summary 처럼 이름은 공백을 하나로 줄이고,
#   문자열이 아니거나 비면 "Promotional credit" 이에요. 지급액이 정수면 소수점 없이 써요(100.0 → $100).
#   같은 라벨이 겹치면 겹치는 줄에 " (exp <만료 날짜>)"(만료가 없으면 " (no expiry)")를 붙이고,
#   그래도 겹치면 줄 순서대로 " #1", " #2" … 를 붙여요.
#   마지막에 모든 줄(합계 줄 포함)의 model 앞에 출처 제공자 "anthropic · " 를 붙여요
#   (예: "anthropic · API credit (Max) 2026-11-06 $100"). 서비스 open-bot 에는 OpenAI 크레딧("openai · …")도 있고
#   collect-all.sh 한 번의 실행에서 ts 도 같아서, 대시보드 시리즈와 ingest 중복 제거 키(ts+service+metric+note)에서
#   둘을 가르는 건 이 접두사예요. 접두사는 모든 줄에 같아서 겹침 판정은 접두사를 붙이기 전이든 후든 결과가 같아요.
# 합계(만료된 크레딧까지 포함)는 대시보드에 따로 보이지 않게 각 줄의 total_* 필드로만 raw 에 남겨요.
#   크레딧이 있는데 모두 만료됐으면 Claude 크레딧이 수집 없음으로 보이지 않도록 합계 한 줄
#   (model "anthropic · Platform promotional credits", reset_at null)을 내요.
#   합계에 넣을 크레딧이 하나도 없으면(모두 만료됐고 금액이 이상함) 합계 값은 null 이에요.
# shellcheck disable=SC2016
program='
def stop($tag; $msg): error({tag: $tag, msg: $msg});
def blank: . == null or . == "";
def orelse($d): if blank then $d else . end;
def epoch:
  (if type == "string" then
     capture("^(?<d>[0-9]{4}-[0-9]{2}-[0-9]{2})(?:[Tt ](?<hm>[0-9]{2}:[0-9]{2})(?::(?<s>[0-9]{2})(?<f>[.][0-9]+)?)?(?<z>[Zz]|[+-][0-9]{2}:?[0-9]{2})?)?$")
   else empty end) // null
  | if . == null then null else
      "\(.d)T\(.hm | orelse("00:00")):\(.s | orelse("00"))Z" as $iso
      | (try ($iso | fromdateiso8601) catch null) as $t
      | (.z | orelse("Z")
         | if test("^[Zz]$") then 0
           else capture("^(?<sign>[+-])(?<h>[0-9]{2}):?(?<m>[0-9]{2})$")
             | (.h | tonumber) as $h | (.m | tonumber) as $m
             | if $h > 23 or $m > 59 then null
               else (if .sign == "-" then -1 else 1 end) * ($h * 3600 + $m * 60) end
           end) as $off
      | if $t == null or ($t | todate) != $iso or $off == null then null
        else $t - $off + (.f | if blank then 0 else "0" + . | tonumber end) end
    end;
def kst: floor + 32400 | strftime("%Y-%m-%dT%H:%M:%S+09:00");
def amounts_ok: (.granted | type) == "number" and (.remaining | type) == "number"
  and .granted > 0 and .remaining >= 0 and .remaining <= .granted;
def usd_ok: .currency == null or ((.currency | type) == "string" and (.currency | test("^usd\\z"; "i")));
def usage: {used_percent: ((.granted - .remaining) * 10000 / .granted | floor / 100),
            used_usd: ((.granted - .remaining | round) / 100), granted_usd: ((.granted | round) / 100)};
def money: if . == floor then floor | tostring else tostring end;
def label_name: (if type == "string" then gsub("\\s+"; " ") | ltrimstr(" ") | rtrimstr(" ") else null end)
  | orelse("Promotional credit");
def shared($rows): .model as $m | [$rows[] | select(.model == $m)] | length > 1;
try (
  if length != 1 or (.[0] | type) != "object" or (.[0] | has("promo_tranches") | not)
     or (.[0].promo_tranches | type | . != "array" and . != "null")
  then stop("fail"; "claude-organizations-prepaid-credits.sh returned an unexpected response (expected a JSON object with a promo_tranches list).")
  else . end
  | (.[0].promo_tranches // []) as $tranches
  | if $tranches == [] then stop("skip"; "No Claude Platform promotional credits issued (promo_tranches is null or empty)") else . end
  | [ $tranches[]
      | if type != "object" then stop("fail"; "claude-organizations-prepaid-credits.sh returned a promo_tranches entry that is not an object.") else . end
      | (.expires_at | if blank then null
          else epoch // stop("fail"; "claude-organizations-prepaid-credits.sh returned an unreadable expires_at \(tojson | .[0:80]).") end) as $e
      | {granted: .granted_amount_minor_units, remaining: .remaining_amount_minor_units, currency} as $amount
      | if $e != null and $e <= $now_epoch then
          if ($amount | amounts_ok and usd_ok) then $amount + {active: false} else empty end
        elif ($amount | amounts_ok | not) then
          stop("fail"; "claude-organizations-prepaid-credits.sh returned an invalid credit amount (granted_amount_minor_units \($amount.granted | tojson | .[0:40]), remaining_amount_minor_units \($amount.remaining | tojson | .[0:40])).")
        elif ($amount | usd_ok | not) then
          stop("fail"; "claude-organizations-prepaid-credits.sh returned a credit in \(.currency | tojson | .[0:40]); only USD is supported.")
        else
          (.granted_at | epoch // stop("fail"; "claude-organizations-prepaid-credits.sh returned an unreadable granted_at \(tojson | .[0:80]).")) as $g
          | $amount + {active: true, name: (.name | label_name), granted_at: ($g | kst | .[0:10]),
                       reset_at: (if $e == null then null else $e | kst end)}
        end ] as $all
  | (if $all == [] then {used_percent: null, used_usd: null, granted_usd: null}
     else {granted: ($all | map(.granted) | add), remaining: ($all | map(.remaining) | add)} | usage end) as $total
  | [ $all[] | select(.active) | . + usage
      | {model: "\(.name) \(.granted_at) $\(.granted_usd | money)", name,
         used_percent, reset_at, used_usd, granted_usd, granted_at,
         expires: (if .reset_at == null then null else .reset_at[0:10] end)} ]
  | sort_by([.reset_at == null, .reset_at, .granted_at, .name])
  | . as $rows
  | map(if shared($rows)
        then .model += (if .expires == null then " (no expiry)" else " (exp \(.expires))" end)
        else . end)
  | . as $rows
  | [range(length) as $i | $rows[$i]
     | if shared($rows)
       then .model += " #\([$rows[:$i][] | select(.model == $rows[$i].model)] | length + 1)"
       else . end]
  | if length == 0
    then [{model: "Platform promotional credits", used_percent: $total.used_percent, reset_at: null,
           used_usd: $total.used_usd, granted_usd: $total.granted_usd, granted_at: null, expires: null}]
    else . end
  | map({collected_at: $now, service: "open-bot", model: "anthropic · \(.model)",
         period_start: null, period_end: null,
         input_tokens: null, output_tokens: null, total_tokens: null, cost_usd: null,
         used_percent, limit_type: "credit", reset_at,
         source: "claude-organizations-prepaid-credits.sh",
         used_usd, granted_usd, granted_at, expires,
         total_used_percent: $total.used_percent, total_used_usd: $total.used_usd,
         total_granted_usd: $total.granted_usd} | tojson)
  | join("\n") as $records
  | "ok", $records
) catch (
  if type == "object" and (.tag == "skip" or .tag == "fail") then .tag, .msg
  else "fail", "Could not build the Claude credits records (\(tostring | .[0:200]))." end
)
'

result=$(printf '%s\n' "$body" | jq -rs --arg now "$now" --argjson now_epoch "$now_epoch" "$program" 2>/dev/null) ||
  fail "claude-organizations-prepaid-credits.sh returned output that is not valid JSON."
tag=${result%%$'\n'*}
msg=${result#*$'\n'}
case $tag in
  ok) printf '%s\n' "$msg" ;;
  skip) skip "$msg" ;;
  *) fail "${msg:-Could not build the Claude credits records.}" ;;
esac
