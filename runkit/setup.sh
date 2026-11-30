#!/bin/bash
# 실행 환경 준비: 의존성 설치, MCP 서버 경로 설정, 데이터셋·Claude 로그인·MCP 연결 점검
#   ./setup.sh            설치 + 점검
#   ./setup.sh --verify   데이터셋 해시까지 대조(수 분 걸림)
set -uo pipefail
KIT=$(cd "$(dirname "$0")" && pwd)
A=$(dirname "$KIT"); E=$A/evaluation/experiment; MCP=$KIT/mcp-servers
ok=1
say() { printf '%s\n' "$*"; }
fail() { say "  [필요] $*"; ok=0; }

say "1) 필수 프로그램"
command -v git >/dev/null || fail "git 없음"
command -v uv >/dev/null || fail "uv 없음 → https://docs.astral.sh/uv/ 의 설치 명령 실행"
command -v claude >/dev/null || fail "Claude Code CLI 없음 → https://claude.com/claude-code 설치 후 'claude' 실행해 /login"
[ $ok = 1 ] || { say "위 항목을 설치한 뒤 다시 실행"; exit 1; }
say "  uv $(uv --version | awk '{print $2}') · claude $(claude --version 2>/dev/null)"

say "2) MCP 서버 받기"
MCP_REPO_BASE=${MCP_REPO_BASE:-https://github.com/2026-cnu-capstone}
mkdir -p "$MCP"
for s in dissect-mcp pst-mcp; do
  if [ -d "$MCP/$s/.git" ]; then git -C "$MCP/$s" pull -q --ff-only && say "  $s 최신" || say "  $s 갱신 실패(기존 사본 사용)"
  elif [ -d "$MCP/$s" ]; then say "  $s 기존 폴더 사용"
  else git clone -q "$MCP_REPO_BASE/$s.git" "$MCP/$s" && say "  $s 받음" || fail "$s 받기 실패 ($MCP_REPO_BASE/$s.git 접근 확인. 다른 주소면 MCP_REPO_BASE 환경 변수 지정)"
  fi
done

say "3) 의존성 설치 (처음에는 수 분)"
for d in "$A" "$MCP/dissect-mcp" "$MCP/pst-mcp"; do
  (cd "$d" && uv sync --python 3.11 -q) && say "  $(basename "$d") 설치됨" || fail "$(basename "$d") 의존성 설치 실패 (cd $d && uv sync 로 원인 확인. pst-mcp는 C 컴파일러 필요)"
done

say "4) MCP 서버 경로 설정"
cat > "$A/config/mcp_servers.json" <<EOF
{
  "mcpServers": {
    "dissect": {"command": "$MCP/dissect-mcp/.venv/bin/dissect-mcp", "args": [], "env": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}},
    "pst": {"command": "$MCP/pst-mcp/.venv/bin/pst-mcp", "args": [], "env": {"PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}}
  },
  "capabilityProbes": {"dissect": {"tool": "list_plugins", "args": {"callable_only": true}}}
}
EOF
for s in dissect-mcp pst-mcp; do [ -x "$MCP/$s/.venv/bin/$s" ] || fail "$s 실행 파일 없음"; done
say "  $A/config/mcp_servers.json 작성"

say "5) 데이터셋 (NIST CFReDS 공개 이미지, README의 내려받기 안내 참고)"
missing=0
while read -r hash rel; do
  [ -f "$E/local_dataset/$rel" ] || { say "  없음: local_dataset/$rel"; missing=$((missing+1)); }
done < "$KIT/datasets.sha256"
[ $missing = 0 ] && say "  이미지 파일 모두 있음" || say "  ${missing}개 없음 → 해당 사건은 실행 불가(있는 사건만 돌릴 수 있음)"
if [ "${1:-}" = "--verify" ]; then
  while read -r hash rel; do
    [ -f "$E/local_dataset/$rel" ] || continue
    [ "$(shasum -a 256 "$E/local_dataset/$rel" | cut -c1-64)" = "$hash" ] && say "  일치: $rel" || fail "해시 다름: $rel"
  done < "$KIT/datasets.sha256"
fi
extra=$(find "$E/local_dataset" -type f ! -name '*.E0[0-9]' ! -name '.DS_Store' ! -name '.gitkeep' 2>/dev/null | head -3)
[ -z "$extra" ] || say "  주의: 증거 폴더에 이미지 외 파일이 있음(범용 조건이 읽을 수 있으니 치울 것): $extra"

say "6) Claude 구독 로그인 (헤드리스 호출 1회, 구독 사용량 소량)"
reply=$(env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN -u ANTHROPIC_BASE_URL claude --print --output-format json --model claude-haiku-5-5 \
  --tools "" --mcp-config '{"mcpServers":{}}' --strict-mcp-config <<< "OK 한 단어만 답하라" 2>&1)
if printf '%s' "$reply" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if not d.get("is_error") and d.get("result") else 1)' 2>/dev/null; then
  say "  헤드리스 호출 성공"
else
  fail "헤드리스 호출 실패 → 터미널에서 'claude' 실행 후 /login 으로 구독 계정 로그인. 응답: $(printf '%s' "$reply" | head -c 200)"
fi

say "7) MCP 서버 연결"
(cd "$A" && .venv/bin/python - <<'PY'
import asyncio, sys
from pathlib import Path
sys.path.insert(0, "src")
from config import load_settings
from mcp_client.client import MCPClientManager

async def main():
    settings = load_settings(Path("config/mcp_servers.json"))
    async with MCPClientManager(settings.mcp) as mcp:
        tools = await mcp.list_tools()
        print(f"  도구 {len(tools)}개 확인")
asyncio.run(main())
PY
) 2>/dev/null || fail "MCP 서버 연결 실패 (cd $A && .venv/bin/python evaluation/experiment/runner.py --help 가 되는지, dissect-mcp가 실행되는지 확인)"

echo
[ $ok = 1 ] && say "준비 완료. 실행 예: runkit/run.sh --dataset forensic --model sonnet55 --reps 1" || { say "위 [필요] 항목을 해결한 뒤 다시 실행"; exit 1; }
