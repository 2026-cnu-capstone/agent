"""아키텍처 × 모델 비교 실험 러너

동일한 사건 프롬프트와 동일한 MCP 도구를 두 조건에 적용해 실행하고,
채점 가능한 원시 결과를 JSON으로 남김

조건:
    agent  — 전략 → 계획 → Sub-Agent 실행 (본 프로젝트 구조)
    plain  — 오케스트레이션 없이 claude CLI 단일 세션

Usage:
    python evaluation/experiment/runner.py --arch agent --model sonnet --rep 0
    python evaluation/experiment/runner.py --list
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

import structlog  # noqa: E402

from agents.manager.graph import (  # noqa: E402
    create_manager_state,
    run_execution,
    run_planning,
    run_report,
    run_strategy,
)
from config import LLMConfig, LLMProvider, load_settings  # noqa: E402
from llm_provider.claude_code import (  # noqa: E402
    ClaudeCodeProvider,
    get_retry_stats,
    is_limit_message,
    reset_retry_stats,
)
from mcp_client.client import MCPClientManager  # noqa: E402

DATASET_ROOT = str(Path(__file__).parent / "local_dataset")

LOCAL_DATASET_ROOT = Path(__file__).parent / "local_dataset"
"""내장 디스크에 둔 이미지 사본 경로

외장 exFAT 볼륨은 절전 후 재마운트되면서 열린 파일 핸들이 무효가 되어
분석 도중 I/O 오류가 누적된다. 같은 파일(SHA-256 일치)을 내장 디스크에
복사해 두고, 사본이 있으면 그쪽을 우선 사용한다
"""


def _resolve_image(relative: str) -> str:
    """이미지 경로 결정

    Args:
        relative: 데이터셋 루트 기준 상대 경로

    Returns:
        내장 사본이 있으면 그 경로, 없으면 외장 볼륨 경로
    """
    local = LOCAL_DATASET_ROOT / relative.replace(" ", "_")
    if local.exists():
        return str(local)
    return f"{DATASET_ROOT}/{relative}"


DATASETS: dict[str, dict[str, str]] = {
    "hacking": {
        "image": _resolve_image("CFReDS_Hacking case/4Dell_Latitude_CPi.E01"),
        "prompt": (
            "2004년 압수된 Dell Latitude CPi 노트북 이미지다. 소유자는 'Mr. Evil'이라는 "
            "별칭을 쓰는 인물로 의심되며 무선 네트워크 무단 스니핑 혐의가 있다. "
            "다음 네 가지를 확인해 증거와 함께 보고하라: "
            "(1) 컴퓨터 소유자·계정 정보와 네트워크 설정(IP/MAC), "
            "(2) 설치된 해킹·스니핑 도구 목록, "
            "(3) IRC 클라이언트 사용 흔적과 사용자 닉네임, "
            "(4) 이메일·뉴스그룹 계정 정보. "
            "각 발견 사항에는 출처 파일 경로나 레지스트리 키를 반드시 명시하라."
        ),
    },
    "leakage": {
        "image": _resolve_image("CFReDS_Data Leakage case/cfreds_2015_data_leakage_pc.E01"),
        "prompt": (
            "2015년 압수된 기업 PC 이미지다. 기술개발부서 관리자로 근무하던 인물이 "
            "기밀 자료를 외부로 유출한 혐의를 받고 있다. "
            "다음 다섯 가지를 확인해 증거와 함께 보고하라: "
            "(1) 시스템·계정 정보와 네트워크 설정, "
            "(2) 설치된 응용 프로그램과 실행 흔적, "
            "(3) 이메일 계정과 통신 내역, "
            "(4) 외장 저장장치·클라우드·CD 등 유출 경로, "
            "(5) 증거 인멸(안티포렌식) 시도 흔적. "
            "각 발견 사항에는 출처 파일 경로나 레지스트리 키를 반드시 명시하라."
        ),
    },
    "forensic": {
        "image": _resolve_image("CFReDS_Forensic image test/2020JimmyWilson.E01"),
        "prompt": (
            "Jimmy Wilson의 컴퓨터에서 획득한 포렌식 이미지다. "
            "다음 다섯 가지를 확인해 증거와 함께 보고하라: "
            "(1) 물리 디스크 구조와 파티션 정보(스키마·용량·클러스터 크기), "
            "(2) 사용자 계정과 로그온 흔적, "
            "(3) 수신·발신 이메일의 발신자·시각·타임존, "
            "(4) 설치된 암호화 프로그램과 웹 검색 흔적, "
            "(5) 삭제된 파일과 주요 문서의 크기·해시. "
            "각 발견 사항에는 출처 파일 경로나 레지스트리 키를 반드시 명시하라."
        ),
    },
}
"""사건별 대상 이미지와 프롬프트

프롬프트는 사건 시나리오만 다르고 지시 구조(확인 항목 나열 + 출처 명시 요구)는
동일하게 유지해 조건 간 비교가 프롬프트 형식 차이에 오염되지 않게 한다
"""

IMAGE = DATASETS["hacking"]["image"]

SPEC_PROMPTS: dict[str, str] = {
    "L1": (
        "이 디스크 이미지를 분석해줘."
    ),
    "L2": (
        "2004년 압수된 Dell Latitude CPi 노트북 이미지다. 소유자는 'Mr. Evil'이라는 별칭을 "
        "쓰는 인물로 의심되며 무선 네트워크 무단 스니핑 혐의가 있다. "
        "다음 네 가지를 확인해 증거와 함께 보고하라: "
        "(1) 컴퓨터 소유자·계정 정보와 네트워크 설정(IP/MAC), "
        "(2) 설치된 해킹·스니핑 도구 목록, "
        "(3) IRC 클라이언트 사용 흔적과 사용자 닉네임, "
        "(4) 이메일·뉴스그룹 계정 정보. "
        "각 발견 사항에는 출처 파일 경로나 레지스트리 키를 반드시 명시하라."
    ),
    "L3": (
        "2004년 압수된 Dell Latitude CPi 노트북(Windows XP) 이미지다. "
        "다음 아티팩트를 지정한 위치에서 확인해 증거와 함께 보고하라: "
        "(1) HKLM\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion의 RegisteredOwner와 "
        "SAM의 사용자 계정, "
        "(2) HKLM\\SYSTEM\\CurrentControlSet\\Services\\Tcpip\\Parameters\\Interfaces의 "
        "IP 설정과 네트워크 어댑터 MAC, "
        "(3) Program Files와 Uninstall 레지스트리 키에서 Ethereal·Network Stumbler·"
        "Cain & Abel 등 스니핑 도구 설치 여부, "
        "(4) Program Files/mIRC의 mirc.ini에서 닉네임과 접속 채널, "
        "(5) Documents and Settings의 Outlook Express dbx 파일에서 이메일·뉴스그룹 계정, "
        "(6) WINDOWS/Prefetch의 pf 파일로 위 도구들의 실행 시각. "
        "각 발견 사항에는 출처 파일 경로나 레지스트리 키를 반드시 명시하라."
    ),
}
"""명세 수준별 사건 프롬프트 (실험 B)

L1은 목표만, L2는 혐의와 확인 항목, L3는 아티팩트 위치까지 지정한다.
`명세 민감도 = 성과(L3) - 성과(L1)`이며 값이 작을수록 막연한 의뢰에 강하다
"""

CASE_PROMPT = SPEC_PROMPTS["L2"]

MODELS: dict[str, str] = {
    "opus": "claude-opus-4-1-20250805",
    "sonnet": "claude-sonnet-4-5-20250929",
    "haiku": "claude-haiku-4-5-20251001",
    "opus55": "claude-opus-5-5",
    "sonnet55": "claude-sonnet-5-5",
    "haiku55": "claude-haiku-5-5",
    "qwen35-9b": "qwen35-9b",
}

OUT_DIR = Path(__file__).parent / "runs"

BLOCKED_DIR = Path(__file__).parent / "blocked"
"""한도 소진으로 중단된 셀을 격리하는 위치

`runs/`에 두면 드라이버가 완료된 셀로 착각해 재실행하지 않으므로 분리해 보관
"""


class TargetUnavailableError(RuntimeError):
    """분석 대상 이미지를 열 수 없어 실행이 무의미한 상태"""


def _target_opened(profile: str) -> bool:
    """open_target 응답이 실제 성공인지 판별

    Args:
        profile: open_target이 반환한 텍스트

    Returns:
        target_id를 확보했으면 True
    """
    try:
        payload = json.loads(profile)
    except (json.JSONDecodeError, TypeError):
        return False
    return isinstance(payload, dict) and bool(payload.get("target_id"))


def configure_logging() -> None:
    """실험 중 로그 소음 억제"""
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING)
    )


async def run_agent_condition(
    model_id: str,
    max_parallel: int,
    max_steps: int = 12,
    replay_plan: dict[str, Any] | None = None,
    spec_level: str = "L2",
    dataset: str = "hacking",
) -> dict[str, Any]:
    """에이전트 조건 실행

    `replay_plan`이 주어지면 전략·계획 단계를 건너뛰고 그 계획을 그대로 실행한다.
    병렬화 이득을 재려면 두 조건이 같은 계획을 수행해야 하며, 계획은 매 실행마다
    달라지므로 재생 없이 비교하면 Speedup에 계획 변동이 섞인다.

    Args:
        model_id: Claude 모델 식별자
        max_parallel: Sub-Agent 동시 실행 수
        max_steps: 계획 단계 수 상한
        replay_plan: 이전 실행 결과(전략·계획을 재사용), None이면 새로 수립
        spec_level: 사건 프롬프트 명세 수준 (L1/L2/L3)
        dataset: 대상 사건 키 (hacking / leakage / forensic)

    Returns:
        단계별 결과와 계획을 담은 원시 결과
    """
    settings = load_settings(REPO / "config" / "mcp_servers.json")
    llm = ClaudeCodeProvider(
        LLMConfig(
            provider=LLMProvider.CLAUDE_CODE, model=model_id, max_tokens=8192
        ),
        settings.claude_code,
    )
    light = ClaudeCodeProvider(
        LLMConfig(
            provider=LLMProvider.CLAUDE_CODE,
            model=os.environ.get("LIGHT_MODEL_ID", MODELS["haiku"]),
            max_tokens=4096,
        ),
        settings.claude_code,
    )

    image = DATASETS[dataset]["image"]
    prompt = (
        SPEC_PROMPTS[spec_level] if dataset == "hacking"
        else DATASETS[dataset]["prompt"]
    )

    timings: dict[str, float] = {}
    reset_retry_stats()
    async with MCPClientManager(settings.mcp) as mcp:
        await mcp.list_tools()

        started = time.time()
        opened = await mcp.call_tool("dissect__open_target", {"path": image})
        profile = mcp.get_tool_result_text(opened)
        timings["open_target"] = time.time() - started

        # 이미지를 못 열면 이후 단계는 전부 대상 없이 도는 헛수고가 되고,
        # 결과 파일은 "실행은 됐다"는 모양으로 남아 실측치로 오인된다
        if not _target_opened(profile):
            raise TargetUnavailableError(
                f"디스크 이미지를 열지 못했습니다: {profile[:200]}"
            )

        state = create_manager_state(
            user_message=prompt,
            disk_image_path=image,
            disk_image_format="e01",
            system_profile=profile,
        )

        if replay_plan is not None:
            state["analysis_strategy"] = replay_plan.get("strategy", "")
            state["plan_steps"] = replay_plan.get("plan_steps", [])
            state["plan_issues"] = replay_plan.get("plan_issues", [])
            timings["strategy"] = 0.0
            timings["planning"] = 0.0
        else:
            started = time.time()
            state = await run_strategy(state, llm)
            timings["strategy"] = time.time() - started

            started = time.time()
            state = await run_planning(
                state, llm, mcp, mcp_config=settings.mcp, max_steps=max_steps
            )
            timings["planning"] = time.time() - started

        started = time.time()
        state = await run_execution(
            state, llm, mcp, light_llm=light, db_engine=None,
            max_parallel=max_parallel,
        )
        timings["execution"] = time.time() - started

        started = time.time()
        report: dict[str, Any] = {}
        try:
            report = await run_report(state, llm, light_llm=light)
        except Exception as exc:
            report = {"error": f"{type(exc).__name__}: {exc}"}
        timings["report"] = time.time() - started

    results = state.get("task_results", [])
    synthesized = str(report.get("report") or report.get("summary") or "")
    step_dump = "\n\n".join((r.get("output") or "") for r in results)
    # 보고 합성이 실패하면 answer_text가 단계 덤프로 대체되어 다른 셀보다 수십 배
    # 길어진다. 그 상태로 채점하면 회수율이 부풀려지므로 재실행 대상으로 표시한다
    report_synthesized = bool(synthesized.strip())

    plan_steps = state.get("plan_steps") or []
    step_seconds = [
        float(r["elapsed_sec"]) for r in results
        if isinstance(r, dict) and r.get("elapsed_sec") is not None
    ]
    retry = get_retry_stats()
    dfxml_sec = float(state.get("dfxml_seconds") or 0.0)
    # wall-clock에는 재시도 대기와 부가 산출물 생성이 섞여 있어 조건 간 비교를
    # 왜곡한다. 순수 서브에이전트 작업 시간을 따로 남겨 귀속을 가능하게 한다
    timings["subagent_sum"] = round(sum(step_seconds), 2)
    timings["dfxml"] = round(dfxml_sec, 2)
    timings["retry_wait"] = round(float(retry.get("wait_sec", 0.0)), 2)

    return {
        "dataset": dataset,
        "image": image,
        "spec_level": spec_level,
        "step_seconds": step_seconds,
        "retry_stats": retry,
        "limit_reached": bool(state.get("limit_reached")),
        # 계획이 비면 실행할 것이 없어 셀이 몇 분 만에 끝난다. 완료로 저장하면
        # 드라이버가 건너뛰어 영구히 빈 셀로 남으므로 재실행 대상으로 표시한다
        "empty_plan": not plan_steps,
        "report_synthesized": report_synthesized,
        "system_profile": profile,
        "strategy": state.get("analysis_strategy", ""),
        "plan_steps": state.get("plan_steps", []),
        "plan_issues": state.get("plan_issues", []),
        "findings_memo": state.get("findings_memo", []),
        "task_results": results,
        "report": report,
        "timings": timings,
        "answer_text": synthesized or step_dump,
        "step_dump": step_dump,
    }


USAGE_LEDGER: list[dict[str, Any]] = []
"""agent 조건에서 LLM 호출마다 모델과 토큰 사용량을 누적하는 기록"""


def install_usage_ledger() -> None:
    """ClaudeCodeProvider.chat을 감싸 호출마다 사용량을 USAGE_LEDGER에 기록

    엔진 코드를 바꾸지 않고 실험 러너에서만 계산량을 측정하기 위한 장치
    """
    original = ClaudeCodeProvider.chat
    if getattr(original, "_ledger_wrapped", False):
        return

    async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        """원래 chat을 호출한 뒤 사용량 기록"""
        started = time.time()
        response = await original(self, *args, **kwargs)
        USAGE_LEDGER.append({
            "model": getattr(getattr(self, "_config", None), "model", None)
            or getattr(getattr(self, "config", None), "model", None),
            "seconds": round(time.time() - started, 2),
            **(response.usage or {}),
        })
        return response

    wrapped._ledger_wrapped = True
    ClaudeCodeProvider.chat = wrapped


def summarize_ledger() -> dict[str, Any]:
    """USAGE_LEDGER를 모델별 호출 수와 토큰 합계로 요약

    Returns:
        전체 및 모델별 호출 수·토큰 합계
    """
    keys = ("input_tokens", "output_tokens", "cache_read_input_tokens",
            "cache_creation_input_tokens")
    total: dict[str, Any] = {"llm_calls": len(USAGE_LEDGER)}
    by_model: dict[str, dict[str, int]] = {}
    for row in USAGE_LEDGER:
        bucket = by_model.setdefault(str(row.get("model")), {"llm_calls": 0})
        bucket["llm_calls"] += 1
        for key in keys:
            value = int(row.get(key) or 0)
            bucket[key] = bucket.get(key, 0) + value
            total[key] = total.get(key, 0) + value
    total["by_model"] = by_model
    return total


def code_snapshot() -> dict[str, str]:
    """실행 시점의 코드 버전 기록

    커밋되지 않은 변경까지 식별하도록 HEAD 해시와 작업 트리 diff의 해시를 남김

    Returns:
        git HEAD, diff SHA-256, 변경 파일 목록
    """
    import hashlib

    def git(*args: str) -> str:
        """저장소 루트에서 git 명령 실행"""
        return subprocess.run(
            ["git", *args], cwd=REPO, capture_output=True, text=True
        ).stdout.strip()

    diff = git("diff", "HEAD")
    return {
        "git_head": git("rev-parse", "HEAD"),
        "diff_sha256": hashlib.sha256(diff.encode("utf-8")).hexdigest(),
        "changed_files": git("diff", "--name-only", "HEAD"),
    }


PLAIN_VARIANTS: dict[str, str] = {
    "template": (
        "보고서는 다음 섹션으로 작성하라: 1. 사건 개요 요약 2. 분석 방법론 "
        "3. 핵심 발견사항 4. 타임라인 재구성(가능한 경우) 5. 결론 및 권고사항 "
        "6. 한계 및 주의사항. 각 발견사항에는 근거가 된 파일 경로나 레지스트리 "
        "키를 함께 표기하라."
    ),
    "plan": (
        "먼저 조사할 아티팩트 목록과 단계별 조사 계획을 세운 뒤, 계획의 각 "
        "단계를 순서대로 수행하고 결과를 종합해 보고하라."
    ),
    "kform": (
        "보고서는 다음 다섯 항목을 이 순서의 제목으로 작성하라: 1. 분석 대상 및 의뢰 요청사항, "
        "2. 분석에 사용한 도구 및 준비 과정, 3. 증거분석 과정, "
        "4. 증거분석 결과(획득한 자료와 상세 내용), 5. 특이사항(분석 중 조치, 실패·제한 사항)."
    ),
    "base": "",
    "l1base": "",
    "closedbook": "",
    "memory": "",
}
"""plain 조건 변형별로 사건 프롬프트 뒤에 덧붙이는 지시

모든 변형은 웹 검색·조회를 막는다. `base`는 지시 없이 60턴, `l1base`는 지시
없이 200턴, `closedbook`은 MCP와 내장 도구를 모두 막아 분석 의뢰 형식에서 기억으로 답하는지,
`memory`는 같은 조건에서 정답지 질문을 직접 물어 사건 정답의 사전 기억 정도를 본다.
`template`은 agent 보고서 프롬프트와 같은 섹션 목록과 출처 표기 지시를 주어
구조 준수율 차이가 프롬프트에서 오는지 확인하고, `plan`은 명시적 계획 지시와
큰 턴 예산을 주어 명세 민감도 차이가 계산량에서 오는지 확인
"""

PLAN_VARIANT_MAX_TURNS = 200
"""`plan`·`l1base` 변형의 최대 턴 수"""

LONG_TURN_VARIANTS = ("plan", "l1base")
"""턴 예산을 늘리는 plain 변형"""

AGENT_VARIANT_ENV: dict[str, tuple[str, str]] = {
    "summaryon": ("REPORT_SUMMARY", "1"),
    "nosummary": ("REPORT_SUMMARY", "0"),
    "evidence": ("PRESERVE_EVIDENCE", "1"),
    "nosummary_fix": ("PLUGIN_RECOVERY", "1"),
    "nosummary_fix2": ("DISCOVERY_FOLLOWUP", "1"),
    "nosummary_fix3": ("EVIDENCE_APPENDIX", "1"),
    "nosummary_fix4": ("DISCOVERY_READ", "1"),
}
"""agent 조건 변형별로 반드시 설정되어 있어야 하는 환경 변수"""


def run_plain_condition(
    model_id: str, timeout: float, spec_level: str = "L2",
    dataset: str = "hacking", variant: str = "",
) -> dict[str, Any]:
    """일반 Claude Code 조건 실행

    동일한 MCP 서버만 노출하고 오케스트레이션 없이 단일 세션으로 실행

    Args:
        model_id: Claude 모델 식별자
        timeout: 프로세스 타임아웃 (초)
        spec_level: 사건 프롬프트 명세 수준 (L1/L2/L3)
        dataset: 대상 사건 키 (hacking / leakage / forensic)

    Returns:
        CLI 응답과 소요 시간을 담은 원시 결과
    """
    mcp_config = json.loads(
        (REPO / "config" / "mcp_servers.json").read_text(encoding="utf-8")
    )
    image = DATASETS[dataset]["image"]
    case = (
        SPEC_PROMPTS[spec_level] if dataset == "hacking"
        else DATASETS[dataset]["prompt"]
    )
    prompt = f"{case}\n\n분석 대상 디스크 이미지: {image}"
    if variant in PLAIN_VARIANTS:
        prompt = f"{prompt}\n\n{PLAIN_VARIANTS[variant]}"
    max_turns = PLAN_VARIANT_MAX_TURNS if variant in LONG_TURN_VARIANTS else int(os.environ.get("PLAIN_MAX_TURNS", "60"))
    if variant == "closedbook":
        prompt = case
    if variant == "memory":
        items = json.loads((Path(__file__).parent / "gt_hacking.json").read_text(encoding="utf-8"))["items"]
        questions = "\n".join(f"{i + 1}. {item['q']}" for i, item in enumerate(items))
        prompt = (
            "NIST CFReDS의 'Hacking Case'(Dell Latitude CPi 디스크 이미지)에 대해 "
            "이미 알고 있는 내용만으로, 이미지를 보지 않고 다음 질문에 답하라. "
            "모르면 '모름'이라고 답하라.\n\n" + questions
        )

    args = [
        "claude", "--print", "--output-format", "json",
        "--model", model_id,
        "--max-turns", str(max_turns),
        "--mcp-config",
        json.dumps({"mcpServers": {}} if variant in ("closedbook", "memory") else mcp_config),
        "--strict-mcp-config",
        "--permission-mode", "bypassPermissions",
    ]
    if variant:
        blocked = ["WebSearch", "WebFetch"]
        if variant in ("closedbook", "memory"):
            blocked += ["Bash", "Read", "Glob", "Grep", "Task"]
        args += ["--disallowedTools", *blocked]

    # 저장소 안에서 실행하면 plain 세션이 프로젝트 파일(.env 안내, 정답지 gt_*.json)을
    # 읽을 수 있으므로, PLAIN_ISOLATED_CWD=1이면 빈 임시 폴더를 작업 폴더로 쓴다
    workdir = None
    if os.environ.get("PLAIN_ISOLATED_CWD") == "1":
        import tempfile

        workdir = Path(tempfile.mkdtemp(prefix="plain_cwd_"))

    started = time.time()
    try:
        proc = subprocess.run(
            args, input=prompt, capture_output=True, text=True, timeout=timeout,
            cwd=workdir,
        )
        elapsed = time.time() - started
        payload = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except subprocess.TimeoutExpired:
        return {
            "answer_text": "",
            "timings": {"total": timeout},
            "error": f"timeout after {timeout}s",
            "cli": {},
        }
    except json.JSONDecodeError:
        return {
            "answer_text": "",
            "timings": {"total": time.time() - started},
            "error": f"non-json output: {proc.stdout[:300]}",
            "cli": {},
        }

    result_text = str(payload.get("result") or "")
    # CLI는 한도 소진을 오류가 아니라 정상 응답 본문으로 알린다. 그대로 두면
    # 몇 초 만에 끝난 빈 셀이 완료로 저장되어 재실행 대상에서 빠진다
    # 한도 상태에서 CLI가 'Not logged in'으로 답하는 경우도 있어 함께 격리한다
    hit_limit = is_limit_message(result_text) or "not logged in" in result_text.lower()

    # 세션이 보고서를 답변 대신 파일로 남긴 경우 채점에서 빠지지 않도록 함께 저장
    written: dict[str, str] = {}
    if workdir is not None:
        for f in sorted(workdir.rglob("*")):
            if f.is_file() and f.stat().st_size < 500_000:
                written[str(f.relative_to(workdir))] = f.read_text(
                    encoding="utf-8", errors="replace"
                )

    return {
        "dataset": dataset,
        "image": image,
        "spec_level": spec_level,
        "variant": variant,
        "max_turns": max_turns,
        "isolated_cwd": str(workdir) if workdir else None,
        "written_files": written,
        "answer_text": "" if hit_limit else result_text,
        "timings": {"total": elapsed},
        "limit_reached": hit_limit,
        "error": (
            result_text if hit_limit or payload.get("is_error") else None
        ),
        "cli": {
            "session_id": payload.get("session_id"),
            "model_usage": list((payload.get("modelUsage") or {}).keys()),
            "num_turns": payload.get("num_turns"),
            "usage": payload.get("usage"),
            "total_cost_usd": payload.get("total_cost_usd"),
            "stop_reason": payload.get("stop_reason"),
        },
    }


async def main() -> int:
    """실험 1회 실행

    Returns:
        프로세스 종료 코드
    """
    parser = argparse.ArgumentParser(description="아키텍처 비교 실험 러너")
    parser.add_argument("--arch", choices=["agent", "plain"], required=True)
    parser.add_argument("--model", choices=list(MODELS), required=True)
    parser.add_argument("--rep", type=int, default=0)
    parser.add_argument("--max-parallel", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=3600.0)
    parser.add_argument(
        "--dataset", choices=list(DATASETS), default="hacking",
        help="대상 사건 (hacking / leakage / forensic)",
    )
    parser.add_argument(
        "--spec-level", choices=list(SPEC_PROMPTS), default="L2",
        help="사건 프롬프트 명세 수준 (실험 B)",
    )
    parser.add_argument(
        "--replay-plan",
        type=Path,
        help="이전 실행 JSON의 전략·계획을 재사용 (병렬 비교용)",
    )
    parser.add_argument(
        "--variant", default="",
        choices=["", *PLAIN_VARIANTS, *AGENT_VARIANT_ENV],
        help="보완 실험 변형 (plain: template/plan, agent: nosummary/evidence)",
    )
    args = parser.parse_args()
    if args.variant in AGENT_VARIANT_ENV:
        key, value = AGENT_VARIANT_ENV[args.variant]
        if args.arch != "agent" or os.environ.get(key) != value:
            print(f"[error] {args.variant}는 agent 조건과 {key}={value}가 필요", flush=True)
            return 1
    if args.variant in PLAIN_VARIANTS and args.arch != "plain":
        print(f"[error] {args.variant}는 plain 조건 전용", flush=True)
        return 1

    configure_logging()
    install_usage_ledger()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    suffix = "" if args.max_parallel == 1 else f"_p{args.max_parallel}"
    spec = "" if args.spec_level == "L2" else f"_{args.spec_level}"
    ds = "" if args.dataset == "hacking" else f"_{args.dataset}"
    var = f"_{args.variant}" if args.variant else ""
    iso = (
        "_iso" if args.arch == "plain" and os.environ.get("PLAIN_ISOLATED_CWD") == "1"
        else ""
    )
    tag = f"{args.arch}_{args.model}{ds}{spec}{var}{iso}{suffix}_r{args.rep}"
    out_path = OUT_DIR / f"{tag}.json"

    if out_path.exists():
        print(f"[skip] 이미 존재: {out_path.name}", flush=True)
        return 0

    replay: dict[str, Any] | None = None
    if args.replay_plan:
        replay = json.loads(args.replay_plan.read_text(encoding="utf-8"))
        steps = replay.get("plan_steps") or []
        if not steps:
            print(f"[error] 계획이 비어 있음: {args.replay_plan}", flush=True)
            return 1
        print(f"[replay] {args.replay_plan.name} 계획 {len(steps)}단계 재사용", flush=True)

    print(f"[start] {tag}", flush=True)
    started = time.time()
    try:
        if args.arch == "agent":
            payload = await run_agent_condition(
                MODELS[args.model], args.max_parallel, replay_plan=replay,
                spec_level=args.spec_level, dataset=args.dataset,
            )
        else:
            payload = run_plain_condition(
                MODELS[args.model], args.timeout,
                spec_level=args.spec_level, dataset=args.dataset,
                variant=args.variant,
            )
        payload["error"] = payload.get("error")
    except Exception as exc:
        payload = {
            "answer_text": "",
            "timings": {"total": time.time() - started},
            "error": f"{type(exc).__name__}: {exc}",
            # 대상 부재는 한도와 마찬가지로 환경 문제이므로 재실행 대상으로 남긴다
            "limit_reached": (
                is_limit_message(str(exc))
                or isinstance(exc, TargetUnavailableError)
            ),
        }

    payload.update({
        "arch": args.arch,
        "model": args.model,
        "model_id": MODELS[args.model],
        "rep": args.rep,
        "max_parallel": args.max_parallel,
        "replayed_from": str(args.replay_plan) if args.replay_plan else None,
        "variant": args.variant,
        "env": {k: os.environ.get(k) for k in ("REPORT_SUMMARY", "PRESERVE_EVIDENCE")},
        "code": code_snapshot(),
        "llm_usage": summarize_ledger(),
        "wall_clock": time.time() - started,
        "finished_at": datetime.now(timezone.utc).isoformat(),
    })

    # 한도로 끊긴 셀을 runs/에 두면 드라이버가 완료로 보고 영구히 건너뛴다.
    # blocked/에 남겨 원인을 보존하면서 나중에 같은 셀을 다시 돌릴 수 있게 한다
    # 오류 없이 끝났어도 보고서 대신 도구 호출 문장만 낸 경우는 무효로 격리한다
    # (retention.py valid_report 와 같은 기준: 500자 미만 또는 도구 호출 문법 포함)
    answer = str(payload.get("answer_text") or "")
    invalid_report = args.arch == "agent" and (
        len(answer.strip()) < 500
        or bool(re.search(r"<(read_file|write_file|tool_call|function_calls?|list_files|search_files|execute_command)\b|<path>", answer))
    )
    payload["invalid_report"] = invalid_report
    blocked = bool(
        payload.get("limit_reached")
        or payload.get("empty_plan")
        or payload.get("report_synthesized") is False
        or invalid_report
    )
    target = (BLOCKED_DIR if blocked else OUT_DIR) / f"{tag}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    print(
        f"[{'blocked' if blocked else 'done'}] {tag} {payload['wall_clock']:.0f}s "
        f"answer={len(payload.get('answer_text') or '')}자 "
        f"error={payload.get('error')}",
        flush=True,
    )
    return 2 if blocked else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
