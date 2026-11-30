#!/bin/bash
# 범용 에이전트(plain)와 제안 시스템(agent)을 Claude 구독 계정으로 헤드리스(claude -p) 실행
#   ./run.sh [--arch both|plain|agent] [--dataset hacking|leakage|forensic] [--model sonnet55|haiku55|opus55] [--reps N] [--fg]
#   ./run.sh status     실행 여부, 최근 진행, 결과 표
#   ./run.sh stop       진행 중인 실행 1건을 마친 뒤 멈춤
# 기본: --arch both --dataset hacking --model sonnet55 --reps 3, 백그라운드 실행(터미널을 닫아도 계속)
# 이미 결과가 있는 회차는 건너뛰므로, 멈췄거나 구독 한도로 끊긴 뒤 같은 명령을 다시 주면 이어서 돈다
# 알림(선택): 환경 변수 TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID 가 있으면 텔레그램으로도 보낸다
KIT=$(cd "$(dirname "$0")" && pwd)
A=$(dirname "$KIT"); E=$A/evaluation/experiment; PY=$A/.venv/bin/python
LOG=$E/logs; STOP=$KIT/STOP; PIDFILE=$KIT/.run.pid
mkdir -p "$LOG"

running() { [ -f "$PIDFILE" ] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }
case "${1:-}" in
  status)
    running && echo "실행 중 (pid $(cat "$PIDFILE"))" || echo "멈춤"
    [ -e "$STOP" ] && echo "멈춤 요청 대기 중"
    tail -6 "$LOG/run.log" 2>/dev/null; echo; "$PY" "$KIT/summary.py" --all; exit 0 ;;
  stop)
    running || { echo "실행 중 아님"; exit 0; }
    touch "$STOP"; echo "멈춤 요청함: 진행 중인 실행 1건을 마친 뒤 멈춤"; exit 0 ;;
esac

ARCH=both; DS=hacking; MODEL=sonnet55; REPS=3; FG=0
while [ $# -gt 0 ]; do
  case "$1" in
    --arch) ARCH=$2; shift 2 ;; --dataset) DS=$2; shift 2 ;; --model) MODEL=$2; shift 2 ;;
    --reps) REPS=$2; shift 2 ;; --fg) FG=1; shift ;; --worker) FG=2; shift ;;
    *) echo "모르는 인자: $1"; sed -n 2,8p "$0"; exit 1 ;;
  esac
done
case "$ARCH" in both|plain|agent) ;; *) echo "--arch 는 both|plain|agent"; exit 1 ;; esac
case "$DS" in hacking|leakage|forensic) ;; *) echo "--dataset 은 hacking|leakage|forensic"; exit 1 ;; esac
case "$MODEL" in sonnet55|haiku55|opus55) ;; *) echo "--model 은 sonnet55|haiku55|opus55"; exit 1 ;; esac
[ -x "$PY" ] && [ -f "$A/config/mcp_servers.json" ] || { echo "먼저 ./setup.sh 실행"; exit 1; }

if [ $FG = 0 ]; then
  running && { echo "이미 실행 중 (./run.sh status)"; exit 0; }
  rm -f "$STOP"
  nohup "$0" --arch "$ARCH" --dataset "$DS" --model "$MODEL" --reps "$REPS" --worker >> "$LOG/run.log" 2>&1 &
  echo $! > "$PIDFILE"
  echo "백그라운드로 시작함 (pid $!). 진행: ./run.sh status · 로그: $LOG/run.log"
  exit 0
fi
[ $FG = 2 ] || echo $$ > "$PIDFILE"

# 구독 로그인만 쓰도록 API 키·다른 서버 지정을 지운다 (있으면 구독보다 우선 적용됨)
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL ANTHROPIC_MODEL
unset ANTHROPIC_DEFAULT_HAIKU_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_SMALL_FAST_MODEL
export DISABLE_AUTOUPDATER=1 ENABLE_TOOL_SEARCH=false PLAIN_MAX_TURNS=200
export LIGHT_MODEL_ID=claude-haiku-5-5
command -v caffeinate >/dev/null && { caffeinate -i -w $$ & }

notify() {
  local msg; msg=$(printf '%b' "$1")
  echo "$(date '+%m-%d %H:%M') $msg"
  [ -n "${TELEGRAM_BOT_TOKEN:-}" ] && curl -s -m 15 "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/sendMessage" \
    --data-urlencode "chat_id=$TELEGRAM_CHAT_ID" --data-urlencode "text=[실험] $msg" > /dev/null
}
name_of() {  # arch rep
  local ds=""; [ $DS != hacking ] && ds="_$DS"
  if [ $1 = plain ]; then echo "plain_${MODEL}${ds}_kform_iso_r$2"; else echo "agent_${MODEL}${ds}_nosummary_fix4_r$2"; fi
}
killtree() { local c; for c in $(pgrep -P $1); do killtree $c; done; kill $1 2>/dev/null; }
sweep() {  # 실행 중 증거 폴더에 생긴 파일을 결과 옆으로 옮긴다 (다음 실행이 읽지 못하게)
  local left; left=$(find "$E/local_dataset" -mindepth 2 -maxdepth 2 ! -name '*.E0[0-9]' ! -name '.DS_Store')
  [ -z "$left" ] && return
  while IFS= read -r f; do
    local rel=${f#$E/local_dataset/}; mkdir -p "$E/runs/$1_leftovers/$(dirname "$rel")"; mv "$f" "$E/runs/$1_leftovers/$rel"
  done <<< "$left"
}

ARCHS="plain agent"; [ $ARCH != both ] && ARCHS=$ARCH
TOTAL=$(( REPS * $(echo $ARCHS | wc -w) )); n=0
notify "실행 시작: $DS · $MODEL · $ARCHS · ${REPS}회"
for rep in $(seq 1 "$REPS"); do
  for arch in $ARCHS; do
    n=$((n+1)); name=$(name_of $arch $rep)
    [ -e "$E/runs/$name.json" ] && continue
    [ -e "$STOP" ] && { rm -f "$STOP"; notify "멈춤 요청으로 종료 ($n/$TOTAL 앞에서)"; rm -f "$PIDFILE"; exit 0; }
    rm -f "$E/blocked/$name.json"
    notify "$n/$TOTAL 시작: 회차 $rep · $arch"
    T0=$(date +%s)
    if [ $arch = plain ]; then
      (cd "$A" && PLAIN_ISOLATED_CWD=1 "$PY" "$E/runner.py" --arch plain --model $MODEL --dataset $DS --variant kform --rep $rep --timeout 7200 > "$LOG/$name.log" 2>&1)
    else
      (cd "$A" && REPORT_SUMMARY=0 PLUGIN_RECOVERY=1 BINARY_OUTPUT_GUARD=1 QUERY_GUARD=1 DISCOVERY_FOLLOWUP=1 EVIDENCE_APPENDIX=1 DISCOVERY_PREFETCH=1 DISCOVERY_READ=1 \
        "$PY" "$E/runner.py" --arch agent --model $MODEL --dataset $DS --variant nosummary_fix4 --rep $rep --timeout 21600 > "$LOG/$name.log" 2>&1) &
      pid=$!; left=21600
      while kill -0 $pid 2>/dev/null && [ $left -gt 0 ]; do sleep 30; left=$((left-30)); done
      kill -0 $pid 2>/dev/null && { killtree $pid; echo "6시간 제한 도달로 중단" >> "$LOG/$name.log"; }
      wait $pid 2>/dev/null
    fi
    sweep $name
    f=$(ls -t "$E/runs/$name.json" "$E/blocked/$name.json" 2>/dev/null | head -1)
    if [ -z "$f" ]; then
      notify "$n/$TOTAL 결과 파일 없음: $name (로그 $LOG/$name.log 확인). 전체 정지"; rm -f "$PIDFILE"; exit 3
    fi
    summary=$("$PY" "$KIT/summary.py" "$f" 2>&1); rc=$?
    notify "$n/$TOTAL 완료: 회차 $rep · $arch ($(( ($(date +%s) - T0) / 60 ))분)\n$summary"
    if [ $rc = 6 ]; then
      notify "구독 사용 한도 도달로 정지. 한도가 풀린 뒤 같은 명령을 다시 실행하면 이 회차부터 이어서 돈다"; rm -f "$PIDFILE"; exit 6
    fi
  done
done
notify "전체 완료 (${TOTAL}건)\n$("$PY" "$KIT/summary.py" --all)"
rm -f "$PIDFILE"
