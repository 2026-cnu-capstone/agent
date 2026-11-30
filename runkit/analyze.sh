#!/bin/bash
# 원하는 디스크 이미지를 제안 시스템으로 분석 (Claude 구독 헤드리스)
#   runkit/analyze.sh --image <이미지 경로> --prompt "<사건 설명과 확인할 항목>" [--name 이름] [--model sonnet55|haiku55|opus55] [--fg]
#   runkit/analyze.sh --image <이미지 경로> --prompt-file 의뢰문.txt
#   runkit/analyze.sh status [이름]     진행 확인
# 결과는 analysis_out/<이름>/ 에 저장: report.md(보고서), plan.md(전략·계획), steps.md(단계별 결과), evidence.dfxml, result.json, run.log, extracted/(분석 중 이미지에서 꺼낸 파일)
# 기본은 백그라운드 실행. 전략·계획 승인은 자동으로 진행한다
KIT=$(cd "$(dirname "$0")" && pwd)
A=$(dirname "$KIT"); PY=$A/.venv/bin/python; OUTROOT=$A/analysis_out

if [ "${1:-}" = "status" ]; then
  name=${2:-$(ls -t "$OUTROOT" 2>/dev/null | head -1)}
  [ -n "$name" ] && [ -d "$OUTROOT/$name" ] || { echo "분석 기록 없음"; exit 0; }
  pid=$(cat "$OUTROOT/$name/.pid" 2>/dev/null)
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then echo "$name: 실행 중 (pid $pid)"; else echo "$name: 끝남"; fi
  grep -E "^\[(시작|완료|확인 필요|중단|오류)\]|strategy_created|plan_created|sub_agent_dispatch|followup_step_added" "$OUTROOT/$name/run.log" 2>/dev/null | sed -E 's/ +/ /g' | tail -10
  echo "도구 호출 $(grep -c tool_call_completed "$OUTROOT/$name/run.log" 2>/dev/null)회"
  exit 0
fi

IMAGE=""; NAME=""; FG=0; PASS=()
while [ $# -gt 0 ]; do
  case "$1" in
    --image) IMAGE=$2; PASS+=("$1" "$2"); shift 2 ;;
    --name) NAME=$2; shift 2 ;;
    --fg) FG=1; shift ;;
    --prompt|--prompt-file|--model|--max-steps) PASS+=("$1" "$2"); shift 2 ;;
    *) echo "모르는 인자: $1"; sed -n 2,6p "$0"; exit 1 ;;
  esac
done
[ -n "$IMAGE" ] || { sed -n 2,6p "$0"; exit 1; }
[ -x "$PY" ] && [ -f "$A/config/mcp_servers.json" ] || { echo "먼저 runkit/setup.sh 실행"; exit 1; }
[ -n "$NAME" ] || NAME="$(basename "${IMAGE%.*}")_$(date +%m%d_%H%M)"
OUT=$OUTROOT/$NAME; mkdir -p "$OUT"

# 구독 로그인만 쓰도록 API 키·다른 서버 지정을 지운다
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN ANTHROPIC_BASE_URL ANTHROPIC_MODEL
unset ANTHROPIC_DEFAULT_HAIKU_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_SMALL_FAST_MODEL
export DISABLE_AUTOUPDATER=1 ENABLE_TOOL_SEARCH=false LIGHT_MODEL_ID=claude-haiku-5-5
export REPORT_SUMMARY=0 PLUGIN_RECOVERY=1 BINARY_OUTPUT_GUARD=1 QUERY_GUARD=1 DISCOVERY_FOLLOWUP=1 EVIDENCE_APPENDIX=1 DISCOVERY_PREFETCH=1 DISCOVERY_READ=1

# 분석 중 도구가 이미지에서 꺼내는 파일이 저장소에 흩어지지 않도록 결과 폴더 안에서 실행한다
mkdir -p "$OUT/extracted"; cd "$OUT/extracted" || exit 1
if [ $FG = 1 ]; then
  "$PY" "$KIT/analyze.py" "${PASS[@]}" --out "$OUT" 2>&1 | tee "$OUT/run.log"
  exit ${PIPESTATUS[0]}
fi
nohup "$PY" "$KIT/analyze.py" "${PASS[@]}" --out "$OUT" > "$OUT/run.log" 2>&1 &
echo $! > "$OUT/.pid"
echo "백그라운드로 시작함 (pid $!)"
echo "  진행 확인: runkit/analyze.sh status $NAME"
echo "  결과 폴더: $OUT"
