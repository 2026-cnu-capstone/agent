"""Manager Agent 노드 — 전략, 계획, 라우팅, 집계, HITL 게이트"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

import structlog

from agents.capability import collect_capabilities, validate_plan
from config import DiscoveryConfig, MCPConfig
from discovery.catalog import TOOL_INDEX
from discovery.proposal import build_proposals
from discovery.recommender import filter_by_strategy
from discovery.service import DiscoveryService
from discovery.types import InstallState, MCPRecommendation
from llm_provider.base import BaseLLMProvider
from mcp_client.client import MCPClientManager
from prompts.manager import build_planning_prompt, build_strategy_prompt
from rag.service import RAGService
from state.manager import ManagerState
from state.messages import TaskAssignment

logger = structlog.get_logger()


async def strategy_node(
    state: ManagerState,
    *,
    llm: BaseLLMProvider,
    system_profile: str = "",
    rag_service: RAGService | None = None,
) -> dict[str, Any]:
    """사용자 사건 입력을 바탕으로 분석 전략 수립

    Args:
        state: Manager 상태
        llm: LLM 프로바이더
        system_profile: 디스크 이미지 시스템 프로필 (OS 정보 등)
        rag_service: RAG 서비스 (None이면 RAG 비활성)
    """
    disk_image_format = state.get("disk_image_format", "")

    rag_context = ""
    if rag_service:
        user_message = state["messages"][0].get("content", "") if state["messages"] else ""
        if user_message:
            results = await rag_service.search_similar_cases(user_message)
            rag_context = RAGService.format_rag_context(results)
            if results:
                logger.info(
                    "rag_strategy_injected",
                    hits=len(results),
                    top_score=results[0].score,
                    context_length=len(rag_context),
                )

    response = await llm.chat(
        messages=state["messages"],
        tools=None,
        system=build_strategy_prompt(
            disk_image_format=disk_image_format,
            system_profile=system_profile,
            rag_context=rag_context,
        ),
    )
    strategy_text = response.content if isinstance(response.content, str) else ""
    logger.info("strategy_created", length=len(strategy_text), rag_hits=bool(rag_context))

    return {
        "messages": [{"role": "assistant", "content": response.content}],
        "analysis_strategy": strategy_text,
        "rag_context": rag_context,
        "phase": "planning",
    }


MODEL_TIER_STRONG: tuple[str, ...] = ("opus", "sonnet")
"""단계를 줄이고 자율성을 높이는 편이 나은 모델 등급 표식"""


def _model_tier(model: str) -> str:
    """모델명에서 등급 판별

    Args:
        model: LLM 모델 식별자

    Returns:
        strong 또는 빈 문자열
    """
    lowered = model.lower()
    return "strong" if any(m in lowered for m in MODEL_TIER_STRONG) else ""


def _probe_args_from_profile(system_profile: str) -> dict[str, Any]:
    """시스템 프로필에서 탐색 도구 호출에 필요한 식별자 추출

    dissect의 `list_plugins`처럼 열린 타겟 식별자를 요구하는 탐색 도구가 있어,
    프로필 JSON의 `*_id` 필드를 그대로 인자로 전달

    Args:
        system_profile: open_target 등이 반환한 프로필 텍스트

    Returns:
        탐색 도구 호출 인자 (추출 실패 시 빈 dict)
    """
    if not system_profile.strip():
        return {}
    try:
        data = json.loads(system_profile)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: value
        for key, value in data.items()
        if key.endswith("_id") and isinstance(value, str) and value
    }


def _format_capability_docs(capabilities: Any) -> str:
    """역량 집합을 계획 프롬프트용 텍스트로 변환

    Args:
        capabilities: collect_capabilities 결과

    Returns:
        도구 및 기능 목록 텍스트
    """
    lines: list[str] = []
    if capabilities.bare_tool_names:
        lines.append("도구: " + ", ".join(sorted(capabilities.bare_tool_names)))
    if capabilities.probed_names:
        names = sorted(capabilities.probed_names)[:120]
        lines.append("기능: " + ", ".join(names))
    return "\n".join(lines)


async def planning_node(
    state: ManagerState,
    *,
    llm: BaseLLMProvider,
    mcp: MCPClientManager,
    mcp_config: MCPConfig | None = None,
    max_steps: int = 12,
) -> dict[str, Any]:
    """수립된 전략을 바탕으로 세부 실행 계획 수립

    strategy_node에서 저장된 rag_context를 재사용하여
    중복 RAG 검색을 방지

    Args:
        state: Manager 상태
        llm: LLM 프로바이더
        mcp: MCP 클라이언트 매니저 (도구 목록 조회용)
    """
    server_names = mcp.connected_servers
    server_list = "\n".join(f"- {name}" for name in server_names) if server_names else ""

    capabilities = await collect_capabilities(
        mcp,
        (mcp_config.capability_probes if mcp_config else None),
        _probe_args_from_profile(state.get("system_profile") or ""),
    )
    capability_docs = _format_capability_docs(capabilities)

    rag_context = state.get("rag_context", "")

    incoming_messages = state.get("messages", [])
    has_feedback = (
        len(incoming_messages) == 1
        and "[수정 요청]" in incoming_messages[0].get("content", "")
    )

    if has_feedback:
        messages = list(incoming_messages)
    else:
        strategy_text = state.get("analysis_strategy", "")
        messages = [
            {"role": "user", "content": strategy_text},
            {"role": "user", "content": "위 전략을 바탕으로 세부 실행 계획을 수립해주세요."},
        ]

    response = await llm.chat(
        messages=messages,
        tools=None,
        system=build_planning_prompt(
            state.get("analysis_strategy", ""),
            server_list,
            rag_context=rag_context,
            system_profile=state.get("system_profile") or "",
            capability_docs=capability_docs,
            max_steps=max_steps,
            model_tier=_model_tier(getattr(llm, "_config", None) and getattr(llm._config, "model", "") or ""),
        ),
    )
    plan_text = response.content if isinstance(response.content, str) else ""
    plan_steps = _parse_plan_steps(plan_text)
    if len(plan_steps) > max_steps:
        logger.info(
            "plan_truncated", generated=len(plan_steps), kept=max_steps
        )
        plan_steps = plan_steps[:max_steps]

    issues = validate_plan(plan_steps, capabilities)
    logger.info(
        "plan_created",
        length=len(plan_text),
        steps=len(plan_steps),
        capability_issues=len(issues),
    )

    return {
        "messages": [{"role": "assistant", "content": response.content}],
        "analysis_plan": plan_text,
        "plan_steps": plan_steps,
        "plan_issues": [
            {
                "step_index": i.step_index,
                "kind": i.kind,
                "name": i.name,
                "detail": i.detail,
            }
            for i in issues
        ],
        "phase": "execution",
    }


async def discovery_node(
    state: ManagerState,
    *,
    mcp_config: MCPConfig | None = None,
    config_path: Path | None = None,
    discovery_config: DiscoveryConfig | None = None,
) -> dict[str, Any]:
    """전략 확정 후 로컬 포렌식 도구 및 MCP 설치 후보 탐지

    계획 수립 전에 실행해야 의미가 있음. `planning_node`가 연결된 MCP 서버
    목록을 프롬프트에 주입하므로, 이 단계에서 서버가 추가되면 계획의 범위가
    실제로 넓어짐

    탐지된 추천 중 전략과 무관한 항목은 제외하고, 아직 등록되지 않았지만
    설치 가능한 항목만 승인 후보로 올림

    Args:
        state: 전략이 확정된 Manager 상태
        mcp_config: 현재 등록된 MCP 설정
        config_path: mcp_servers.json 경로
        discovery_config: 탐색 루트/타임아웃 설정

    Returns:
        discovery_report와 pending_mcp_installs가 채워진 상태 업데이트
    """
    service = DiscoveryService(
        mcp_config=mcp_config,
        config_path=config_path,
        discovery_config=discovery_config,
    )
    report = await service.discover(verify=True)

    strategy_text = state.get("analysis_strategy", "")
    relevant = filter_by_strategy(report.recommendations, strategy_text)
    report.recommendations = relevant
    report.proposals = build_proposals(relevant)

    pending = [
        {
            "server_id": rec.candidate.server_id,
            "display_name": rec.candidate.display_name,
            "description": rec.candidate.description,
            "source": rec.candidate.source.value,
            "matched_tools": [
                TOOL_INDEX[tool_id].display_name
                for tool_id in rec.matched_tools
                if tool_id in TOOL_INDEX
            ],
            "install_state": rec.install_state.value,
            "install_hint": rec.candidate.install_hint,
            "reason": rec.reason,
            "message": _build_install_prompt(rec),
        }
        for rec in relevant
        if rec.install_state is not InstallState.CONFIGURED
    ]

    logger.info(
        "discovery_node_completed",
        detected=len(report.detected_tools),
        relevant=len(relevant),
        pending=len(pending),
    )

    return {
        "discovery_report": report.model_dump(mode="json"),
        "pending_mcp_installs": pending,
        "phase": "mcp_discovery",
    }


def _build_install_prompt(recommendation: MCPRecommendation) -> str:
    """사용자에게 보여줄 설치 확인 문구 생성

    Args:
        recommendation: 설치 후보 추천

    Returns:
        확인 알림에 사용할 한국어 문구
    """
    tool_names = [
        TOOL_INDEX[tool_id].display_name
        for tool_id in recommendation.matched_tools
        if tool_id in TOOL_INDEX
    ]
    subject = (
        ", ".join(tool_names)
        if tool_names
        else recommendation.candidate.display_name
    )

    if recommendation.install_state is InstallState.INSTALLED:
        return (
            f"{subject}의 MCP 서버가 이미 설치되어 있으나 등록되지 않았습니다. "
            "등록하겠습니까?"
        )
    return f"{subject}의 MCP를 설치 가능합니다. 설치하겠습니까?"


def routing_node(state: ManagerState) -> dict[str, Any]:
    """plan_steps를 기반으로 TaskAssignment 생성 및 큐에 적재

    각 step의 tool 필드에서 MCP 서버명(__ 앞부분)을 추출하여
    해당 Sub-Agent에 할당
    """
    plan_steps = state.get("plan_steps", [])
    current_idx = state.get("current_step_index", 0)
    task_results = state.get("task_results", [])
    disk_image_path = state.get("disk_image_path") or ""

    context = ""
    if task_results:
        context = "\n".join(
            f"[{r['agent_name']}] {r['output'][:300]}"
            for r in task_results[-2:]
        )

    task_queue: list[TaskAssignment] = []
    for step in plan_steps[current_idx:]:
        tool_key = step.get("tool", "none")
        agent_name = _extract_agent_name(tool_key)

        assignment: TaskAssignment = {
            "task_id": str(uuid.uuid4())[:8],
            "agent_name": agent_name,
            "step": step,
            "context": context,
            "disk_image_path": disk_image_path,
        }
        task_queue.append(assignment)

    logger.info("tasks_routed", count=len(task_queue))

    return {
        "task_queue": task_queue,
        "active_agents": list({a["agent_name"] for a in task_queue}),
    }


def aggregation_node(state: ManagerState) -> dict[str, Any]:
    """TaskResult 수집 완료 후 다음 단계 결정

    모든 작업이 완료되면 phase를 report로 전환
    """
    task_results = state.get("task_results", [])
    task_queue = state.get("task_queue", [])

    completed = len(task_results)
    total = len(task_queue)

    logger.info("aggregation", completed=completed, total=total)

    if completed >= total:
        return {
            "phase": "report",
            "active_agents": [],
            "current_step_index": total,
        }

    return {
        "current_step_index": completed,
    }


def hitl_strategy_gate(state: ManagerState) -> dict[str, Any]:
    """전략 수립 후 HITL 승인 대기 상태 설정"""
    return {
        "hitl_pending": True,
        "hitl_type": "strategy",
    }


def hitl_plan_gate(state: ManagerState) -> dict[str, Any]:
    """계획 수립 후 HITL 승인 대기 상태 설정"""
    return {
        "hitl_pending": True,
        "hitl_type": "plan",
    }


def hitl_mcp_install_gate(state: ManagerState) -> dict[str, Any]:
    """MCP 설치 제안 후 HITL 승인 대기 상태 설정

    설치 후보가 없으면 대기하지 않고 계획 단계로 통과시킴

    Args:
        state: 탐지 리포트가 채워진 Manager 상태

    Returns:
        승인 대기 여부가 반영된 상태 업데이트
    """
    pending = state.get("pending_mcp_installs") or []
    if not pending:
        return {"hitl_pending": False, "hitl_type": ""}
    return {
        "hitl_pending": True,
        "hitl_type": "mcp_install",
    }


def hitl_result_gate(state: ManagerState) -> dict[str, Any]:
    """분석 결과 확인 후 HITL 승인 대기 상태 설정"""
    return {
        "hitl_pending": True,
        "hitl_type": "result",
    }


_STRAY_BACKSLASH = re.compile(r'(?<!\\)((?:\\\\)*)\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})')


def _escape_stray_backslashes(raw_json: str) -> str:
    """JSON 이스케이프가 아닌 홑 백슬래시를 두 겹으로 바꾼 문자열

    소형 모델은 Windows 경로를 "Documents and Settings\\<user>"처럼
    홑 백슬래시로 써서 잘못된 이스케이프(\\<, \\C)가 되고, 계획 전체가
    파싱 실패로 0단계가 됨

    Args:
        raw_json: 계획 JSON 원문

    Returns:
        보정한 JSON 문자열
    """
    return _STRAY_BACKSLASH.sub(lambda m: m.group(1) + "\\\\", raw_json)


def _parse_plan_steps(plan_text: str) -> list[dict[str, Any]]:
    """계획 텍스트에서 JSON 단계 목록 파싱

    ```json ... ``` 코드 블록에서 steps 배열을 추출.
    중첩 중괄호를 처리하기 위해 마지막 } 기준으로 매칭.
    JSON 블록이 없으면 빈 목록 반환.
    """
    match = re.search(r"```(?:json)?\s*(\{[\s\S]*\})\s*```", plan_text)
    if not match:
        start_match = re.search(r'\{\s*"steps"\s*:', plan_text)
        json_start = start_match.start() if start_match else -1
        if json_start == -1:
            logger.warning("plan_steps_json_not_found")
            return []
        json_end = plan_text.rfind("}") + 1
        raw_json = plan_text[json_start:json_end]
    else:
        raw_json = match.group(1)

    # 계획의 purpose·hints에는 줄바꿈이 섞이는데 엄격 모드는 문자열 안의
    # 제어문자를 거부한다. 여기서 실패하면 계획이 0단계가 되어 실행이 통째로 비므로
    # 관대하게 읽는다
    try:
        data = json.loads(raw_json, strict=False)
        return data.get("steps", [])
    except json.JSONDecodeError:
        try:
            repaired = raw_json.rstrip()
            if not repaired.endswith("}"):
                repaired += "]}"
            elif repaired.endswith("},") or repaired.endswith("}"):
                if '"steps"' in repaired and not repaired.rstrip().endswith("]}"):
                    repaired = repaired.rstrip().rstrip(",") + "]}"
            data = json.loads(repaired, strict=False)
            return data.get("steps", [])
        except json.JSONDecodeError:
            pass
        try:
            data = json.loads(_escape_stray_backslashes(raw_json), strict=False)
            logger.info("plan_steps_backslash_repaired", raw_length=len(raw_json))
            return data.get("steps", [])
        except json.JSONDecodeError:
            logger.warning(
                "plan_steps_json_parse_failed",
                raw_length=len(raw_json),
                preview=raw_json[:300],
            )
            return []


def _extract_agent_name(step: dict[str, Any]) -> str:
    """계획 단계에서 담당 에이전트 이름 추출

    plan step의 mcp_server 필드를 우선 사용하고,
    하위 호환을 위해 tool 필드도 폴백으로 지원

    Args:
        step: 계획 단계 딕셔너리
    """
    server = step.get("mcp_server", "")
    if server and server.lower() != "none":
        return server

    tool_key = step.get("tool", "")
    if "__" in tool_key:
        return tool_key.split("__", 1)[0]
    if not tool_key or tool_key.lower() == "none":
        return "manual"
    return tool_key
