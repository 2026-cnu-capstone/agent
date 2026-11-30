"""Sub-Agent 기본 클래스 및 ReAct loop subgraph 팩토리"""

from __future__ import annotations

import difflib
import json
import os
import re
import time
from dataclasses import asdict
from functools import partial
from typing import Any

import structlog
from langgraph.graph import END, START, StateGraph

from constants import DEFAULT_MAX_ITERATIONS
from llm_provider.base import BaseLLMProvider, ToolResult
from llm_provider.tool_converter import mcp_tools_to_anthropic, mcp_tools_to_openai
from mcp_client.client import MCPClientManager
from state.messages import TaskResult as TaskResultType
from state.sub_agent import SubAgentState

logger = structlog.get_logger()

TOOL_TRACE_HEAD = 400
"""도구 호출 기록에 남길 출력 앞부분 길이

전체를 보관하면 결과 파일이 수백 MB가 되므로 식별에 필요한 만큼만 남김
"""


async def sub_agent_llm_node(
    state: SubAgentState,
    *,
    llm: BaseLLMProvider,
    mcp: MCPClientManager,
    system_prompt: str,
) -> dict[str, Any]:
    """Sub-Agent LLM 호출 노드

    할당된 task의 목적과 컨텍스트를 바탕으로 LLM이
    텍스트 응답 또는 도구 호출을 생성.
    도구 스키마는 첫 호출 시 캐싱하여 이후 iteration에서 재사용.

    Args:
        state: Sub-Agent 상태
        llm: LLM 프로바이더
        mcp: 이 Sub-Agent 전용 MCP 클라이언트
        system_prompt: 에이전트별 시스템 프롬프트
    """
    cached_tools = state.get("tools")
    if cached_tools:
        tools = cached_tools
    else:
        tools = await mcp.list_tools()

    if llm.is_anthropic:
        tool_params = mcp_tools_to_anthropic(tools)
    else:
        tool_params = mcp_tools_to_openai(tools)

    response = await llm.chat(
        messages=state["messages"],
        tools=tool_params if tool_params else None,
        system=system_prompt,
    )

    if llm.is_anthropic:
        content_blocks = []
        if response.content:
            content_blocks.append({"type": "text", "text": response.content})
        for tc in response.tool_calls:
            content_blocks.append({
                "type": "tool_use",
                "id": tc.id,
                "name": tc.name,
                "input": tc.arguments,
            })

        assistant_message: dict[str, Any] = {
            "role": "assistant",
            "content": content_blocks if content_blocks else response.content,
        }
    else:
        assistant_message = {
            "role": "assistant",
            "content": response.content,
        }
        if response.tool_calls:
            assistant_message["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments),
                    },
                }
                for tc in response.tool_calls
            ]

    state_update: dict[str, Any] = {
        "messages": [assistant_message],
        "pending_tool_calls": [asdict(tc) for tc in response.tool_calls] if response.tool_calls else [],
    }
    if not cached_tools:
        state_update["tools"] = tools

    return state_update


async def sub_agent_tool_node(
    state: SubAgentState,
    *,
    llm: BaseLLMProvider,
    mcp: MCPClientManager,
) -> dict[str, Any]:
    """Sub-Agent 도구 실행 노드

    pending_tool_calls의 각 호출을 MCP를 통해 실행하고
    결과를 메시지 히스토리에 추가

    Args:
        state: Sub-Agent 상태
        llm: LLM 프로바이더 (결과 포맷팅용)
        mcp: 이 Sub-Agent 전용 MCP 클라이언트
    """
    results: list[ToolResult] = []
    trace: list[dict[str, Any]] = []

    for tc in state["pending_tool_calls"]:
        started = time.monotonic()
        try:
            call_result = await mcp.call_tool(tc["name"], tc.get("arguments"))
            content = mcp.get_tool_result_text(call_result)
            is_error = bool(call_result.isError) or _is_error_payload(content)
            if is_error and PLUGIN_RECOVERY and _missing_plugin(content):
                content, is_error = await _recover_plugin_call(mcp, tc, content)
        except Exception as exc:
            logger.error("sub_agent_tool_failed", tool=tc["name"], error=str(exc))
            content = f"Error: {exc}"
            is_error = True

        # 어떤 도구를 어떤 인자로 불렀는지는 상태에만 있다가 사라진다.
        # 계획 준수 여부 검증과 사후 추적을 위해 결과에 실어 보존한다
        trace.append({
            "tool": tc["name"],
            "arguments": tc.get("arguments") or {},
            "is_error": is_error,
            "elapsed_sec": round(time.monotonic() - started, 2),
            "output_chars": len(content),
            "output_head": content[:TOOL_TRACE_HEAD],
        })

        results.append(
            ToolResult(
                tool_call_id=tc["id"],
                content=content,
                is_error=is_error,
            )
        )

    if llm.is_anthropic:
        tool_messages: list[dict[str, Any]] = [
            {
                "role": "user",
                "content": [llm.format_tool_result(r) for r in results],
            }
        ]
    else:
        tool_messages = [llm.format_tool_result(r) for r in results]

    output_chunks = [r.content for r in results if not r.is_error]

    return {
        "messages": tool_messages,
        "pending_tool_calls": [],
        "iteration_count": state["iteration_count"] + 1,
        "output_chunks": state["output_chunks"] + output_chunks,
        "tool_trace": list(state.get("tool_trace") or []) + trace,
        "tool_calls_made": int(state.get("tool_calls_made", 0)) + len(results),
        "tool_errors": int(state.get("tool_errors", 0))
        + sum(1 for r in results if r.is_error),
    }


def _message_text(content: Any) -> str:
    """어시스턴트 메시지 본문에서 텍스트만 추출

    Anthropic 포맷 프로바이더는 content를 블록 리스트로 저장하므로
    문자열만 읽으면 LLM의 최종 답변을 통째로 놓침

    Args:
        content: 메시지의 content 필드

    Returns:
        텍스트 블록을 이어붙인 문자열
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""

    parts = [
        str(block.get("text", ""))
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    return "\n".join(part for part in parts if part.strip())


PLUGIN_RECOVERY = os.environ.get("PLUGIN_RECOVERY", "1") != "0"
"""대상 이미지에서 실행할 수 없는 플러그인 호출의 복구 사용 여부

PLUGIN_RECOVERY=0이면 끔
"""

PLUGIN_SUBSTITUTE_RATIO = 0.93
"""자동 대체 실행 유사도 하한

evtx.evtx → evt.evt(0.96)처럼 같은 기능의 대상 OS용 플러그인은 대체하고,
etl.etl → evt.evt(0.91)처럼 이름만 비슷한 다른 기능은 대체하지 않는 경계
"""

PLUGIN_SUGGEST_RATIO = 0.6
"""대체하지 않을 때 후보로 제시할 유사도 하한"""

_MISSING_PLUGIN = re.compile(r"Function '([^']+)' not found")
_PLUGIN_NAME = re.compile(r'"name"\s*:\s*"([^"]+)"')
"""list_plugins 응답(플러그인마다 JSON 객체가 따로 옴)에서 이름 추출"""
_callable_plugins: dict[str, list[str]] = {}
"""target_id별 실행 가능 플러그인 목록 캐시

목록은 이미지에만 달려 있어 단계·클라이언트 간 공유
"""


def _missing_plugin(content: str) -> str:
    """없는 플러그인 오류에서 요청한 플러그인 이름

    Args:
        content: 도구 응답 텍스트

    Returns:
        플러그인 이름, 해당 오류가 아니면 빈 문자열
    """
    match = _MISSING_PLUGIN.search(content or "")
    return match.group(1) if match else ""


async def _callable_plugin_names(
    mcp: MCPClientManager, tool_name: str, target_id: str
) -> list[str]:
    """대상 이미지에서 실행 가능한 플러그인 이름 목록 (캐시)

    Args:
        mcp: MCP 클라이언트
        tool_name: 실패한 query_plugin 도구의 전체 이름
        target_id: 대상 ID

    Returns:
        플러그인 이름 목록, 조회 실패 시 빈 목록
        (실패도 캐시해 재조회로 시간을 쓰지 않음)
    """
    key = target_id
    if key not in _callable_plugins:
        list_tool = tool_name.replace("query_plugin", "list_plugins")
        try:
            result = await mcp.call_tool(
                list_tool, {"target_id": target_id, "callable_only": True}
            )
            text = mcp.get_tool_result_text(result)
            _callable_plugins[key] = list(dict.fromkeys(_PLUGIN_NAME.findall(text)))
        except Exception as exc:
            logger.warning("callable_plugins_failed", error=str(exc))
            _callable_plugins[key] = []
    return _callable_plugins[key]


def _plugin_candidates(
    requested: str, names: list[str]
) -> list[tuple[str, float]]:
    """요청 이름과 비슷한 실행 가능 플러그인 (유사도 내림차순)

    같은 모듈 경로(앞 세 마디)를 공유하는 플러그인과
    문자열 유사 플러그인을 합친 목록

    Args:
        requested: 요청한 플러그인 이름
        names: 실행 가능 플러그인 목록

    Returns:
        (이름, 유사도) 목록, 최대 8개
    """
    prefix = ".".join(requested.split(".")[:3]) + "."
    scored = {n: difflib.SequenceMatcher(None, requested, n).ratio() for n in names}
    picked = {n for n, r in scored.items() if r >= PLUGIN_SUGGEST_RATIO}
    picked |= {n for n in names if n.startswith(prefix)}
    ranked = sorted(((n, round(scored[n], 2)) for n in picked), key=lambda x: -x[1])
    return ranked[:8]


async def _recover_plugin_call(
    mcp: MCPClientManager, tc: dict[str, Any], content: str
) -> tuple[str, bool]:
    """실행할 수 없는 플러그인 호출의 복구 결과

    대상 OS에 없는 플러그인(XP 이미지에 evtx 등)을 부르면 오류만 돌아와
    소형 모델이 대안을 찾지 못하고 단계가 실패한다. 같은 기능의 대응 플러그인이
    분명하면 그것으로 실행하고, 아니면 실행 가능한 후보 목록을 오류에 붙여 돌려줌

    Args:
        mcp: MCP 클라이언트
        tc: 실패한 도구 호출
        content: 원래 오류 응답

    Returns:
        (응답 텍스트, 오류 여부)
    """
    args = dict(tc.get("arguments") or {})
    requested = _missing_plugin(content)
    target_id = str(args.get("target_id", ""))
    names = await _callable_plugin_names(mcp, tc["name"], target_id)
    if not names:
        return content, True
    candidates = _plugin_candidates(requested, names)
    if candidates and candidates[0][1] >= PLUGIN_SUBSTITUTE_RATIO:
        substitute = candidates[0][0]
        result = await mcp.call_tool(tc["name"], {**args, "plugin_name": substitute})
        text = mcp.get_tool_result_text(result)
        failed = bool(result.isError) or _is_error_payload(text)
        logger.info(
            "plugin_substituted",
            requested=requested,
            substitute=substitute,
            failed=failed,
        )
        note = (
            f"[안내] '{requested}'는 이 이미지에서 실행할 수 없어 "
            f"같은 기능의 '{substitute}'로 실행한 결과입니다.\n"
        )
        return note + text, failed
    names_only = [c for c, _ in candidates]
    logger.info("plugin_unavailable", requested=requested, candidates=names_only)
    hint = ", ".join(names_only) if names_only else "없음 (list_plugins로 확인)"
    note = (
        f"\n[안내] '{requested}'는 이 이미지에서 실행할 수 없습니다. "
        f"실행 가능한 비슷한 플러그인: {hint}"
    )
    return content + note, True


def _is_error_payload(content: str) -> bool:
    """도구 응답이 JSON 에러 객체인지 판별

    dissect MCP 등은 실패를 isError=false로 감싼 {"error": ...} JSON으로
    반환하므로, 이를 실패로 세지 않으면 대상에 닿지 못한 단계가 성공으로 기록됨

    Args:
        content: 도구 응답 텍스트

    Returns:
        최상위에 error 키를 가진 JSON 객체이면 True
    """
    try:
        data = json.loads(content)
    except (ValueError, TypeError):
        return False
    return isinstance(data, dict) and bool(data.get("error"))


def _is_error_chunk(chunk: str) -> bool:
    """도구 출력 청크가 에러 응답인지 판별

    MCP 도구가 isError=false로 반환하지만 실제로는 에러인 경우를 탐지
    """
    if "Error:" in chunk:
        return True

    try:
        import json as _json
        data = _json.loads(chunk)
        if isinstance(data, dict) and "error" in data:
            return True
    except (ValueError, TypeError):
        pass

    return False


async def sub_agent_finalize_node(
    state: SubAgentState,
) -> dict[str, Any]:
    """Sub-Agent 실행 완료 후 TaskResult 생성

    LLM의 최종 분석 메시지를 우선 사용하고,
    도구 출력은 보조 데이터로 활용
    """
    task = state["task"]
    chunks = state["output_chunks"]
    tool_trace = list(state.get("tool_trace") or [])

    last_content = ""
    for msg in reversed(state["messages"]):
        if msg.get("role") != "assistant":
            continue
        text = _message_text(msg.get("content"))
        if text.strip():
            last_content = text
            break

    non_blank = [c for c in chunks if c and c.strip()]
    valid_chunks = [c for c in non_blank if not _is_error_chunk(c)]
    error_chunks = [c for c in non_blank if _is_error_chunk(c)]
    tool_calls_made = int(state.get("tool_calls_made", 0))
    tool_errors = int(state.get("tool_errors", 0))

    if last_content:
        output = last_content
    elif valid_chunks:
        output = "\n---\n".join(valid_chunks)
    else:
        output = "\n---\n".join(non_blank) if non_blank else ""

    has_error = bool(error_chunks) and not valid_chunks and not last_content

    # 도구가 전부 실패했는데 LLM이 "수행 불가"를 산문으로 보고하면 산출물이
    # 존재하므로 성공으로 기록된다. 대상에 닿지도 못한 단계를 성공으로 세면
    # 완료율과 실패 분류가 실제와 반대로 나오므로 별도로 판정한다
    if (
        not has_error
        and tool_calls_made > 0
        and tool_errors >= tool_calls_made
        and not valid_chunks
    ):
        has_error = True
        logger.warning(
            "sub_agent_all_tools_failed",
            task_id=task["task_id"],
            tool_calls_made=tool_calls_made,
            tool_errors=tool_errors,
        )
        output = (
            f"단계가 대상에 접근하지 못했습니다. "
            f"(도구 호출 {tool_calls_made}건이 모두 실패, LLM 서술 보고만 존재)\n\n"
            f"{output}"
        )

    if not output.strip():
        has_error = True
        if tool_calls_made == 0:
            reason = "LLM이 도구를 한 번도 호출하지 않고 빈 응답을 반환"
        elif tool_errors >= tool_calls_made:
            reason = f"도구 호출 {tool_calls_made}건이 모두 실패"
        else:
            reason = (
                f"도구 호출 {tool_calls_made}건 중 {tool_errors}건 실패, "
                "LLM 최종 응답 없음"
            )
        output = f"단계가 산출물을 만들지 못했습니다. ({reason})"
        logger.warning(
            "sub_agent_empty_output",
            task_id=task["task_id"],
            agent=task["agent_name"],
            tool_calls_made=tool_calls_made,
            tool_errors=tool_errors,
            reason=reason,
        )

    result: TaskResultType = {
        "task_id": task["task_id"],
        "agent_name": task["agent_name"],
        "status": "error" if has_error else "success",
        "output": output,
        "raw_output_ref": "",
        "artifacts": [],
        "follow_up": None,
    }
    result["tool_trace"] = tool_trace

    return {"result": result}


def _should_continue(state: SubAgentState) -> str:
    """도구 호출이 있고 반복 제한 미도달이면 tools, 아니면 finalize"""
    if (
        state["pending_tool_calls"]
        and state["iteration_count"] < state["max_iterations"]
    ):
        return "tools"
    return "finalize"


def build_sub_agent_graph(
    llm: BaseLLMProvider,
    mcp: MCPClientManager,
    system_prompt: str,
) -> Any:
    """Sub-Agent ReAct loop subgraph 빌드

    그래프 토폴로지:
        START → llm → [_should_continue] → tools → llm → ... → finalize → END

    각 Sub-Agent는 이 팩토리로 고유한 system_prompt와 MCP 연결을 주입받아
    독립된 subgraph를 구성

    Args:
        llm: LLM 프로바이더
        mcp: 이 Sub-Agent 전용 MCP 클라이언트 매니저
        system_prompt: 에이전트별 시스템 프롬프트

    Returns:
        컴파일된 LangGraph subgraph
    """
    graph = StateGraph(SubAgentState)

    graph.add_node(
        "llm",
        partial(sub_agent_llm_node, llm=llm, mcp=mcp, system_prompt=system_prompt),
    )
    graph.add_node(
        "tools",
        partial(sub_agent_tool_node, llm=llm, mcp=mcp),
    )
    graph.add_node("finalize", sub_agent_finalize_node)

    graph.add_edge(START, "llm")
    graph.add_conditional_edges(
        "llm",
        _should_continue,
        {"tools": "tools", "finalize": "finalize"},
    )
    graph.add_edge("tools", "llm")
    graph.add_edge("finalize", END)

    return graph.compile()


def create_sub_agent_state(
    task: dict[str, Any],
    tools: dict[str, Any] | None = None,
    max_iterations: int = DEFAULT_MAX_ITERATIONS,
) -> SubAgentState:
    """TaskAssignment로부터 Sub-Agent 초기 상태 생성

    Manager의 routing_node가 호출하여 subgraph 입력 상태를 구성

    Args:
        task: TaskAssignment 딕셔너리
        tools: 이 Sub-Agent가 사용할 MCP 도구 명세
        max_iterations: 최대 ReAct 루프 반복 횟수
    """
    step = task.get("step", {})
    context = task.get("context", "")
    purpose = step.get("purpose", "")
    hints = step.get("hints", "")
    artifacts = step.get("artifacts", [])
    disk_image_path = task.get("disk_image_path", "")

    parts = [f"작업: {purpose}"]
    if artifacts:
        parts.append(f"분석 대상 아티팩트: {', '.join(artifacts)}")
    if hints:
        parts.append(f"힌트: {hints}")
    if disk_image_path:
        parts.append(f"디스크 이미지 경로: {disk_image_path}")
    if context:
        parts.append(f"이전 단계 결과:\n{context}")

    initial_message = "\n".join(parts)

    return SubAgentState(
        messages=[{"role": "user", "content": initial_message}],
        task=task,
        tools=tools or {},
        pending_tool_calls=[],
        iteration_count=0,
        tool_calls_made=0,
        tool_errors=0,
        max_iterations=max_iterations,
        output_chunks=[],
        tool_trace=[],
        result=None,
        dfxml_fragment="",
    )
