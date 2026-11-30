"""Dissect Sub-Agent 전용 노드

output summarizer를 연동하여 대용량 도구 출력을 자동 요약
"""

from __future__ import annotations

import json
import os
import re
from typing import Any

import structlog

from constants import DEFAULT_MAX_ROWS, MAX_ROWS_PER_PLUGIN
from llm_provider.base import BaseLLMProvider, ToolResult
from mcp_client.client import MCPClientManager
from output.summarizer import summarize_output
from state.sub_agent import SubAgentState

logger = structlog.get_logger()

HEAVY_PLUGINS = {
    "os.windows.regf.regf",
    "os.windows.log.evtx.evtx",
}

METADATA_TOOLS = {
    "dissect__list_plugins",
    "dissect__list_targets",
    "dissect__open_target",
    "dissect__close_target",
}


def _enforce_limit(tool_name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    """query_plugin 호출 시 대용량 플러그인에 limit 기본값 강제 주입

    Args:
        tool_name: MCP 도구 키
        arguments: 도구 호출 인자
    """
    args = dict(arguments) if arguments else {}
    plugin_name = args.get("plugin_name", "")

    if "query_plugin" in tool_name:
        if plugin_name in HEAVY_PLUGINS and not args.get("limit"):
            args["limit"] = DEFAULT_MAX_ROWS
            logger.info("limit_enforced", tool=tool_name, plugin=plugin_name, limit=DEFAULT_MAX_ROWS)
        elif not args.get("limit"):
            args["limit"] = DEFAULT_MAX_ROWS
            logger.info("limit_enforced", tool=tool_name, limit=DEFAULT_MAX_ROWS)

    return args


QUERY_GUARD = os.environ.get("QUERY_GUARD", "1") != "0"
"""같은 조회의 반복 차단 사용 여부

QUERY_GUARD=0이면 끔
"""

QUERY_LIMIT_CAP = 500
"""query_plugin·search_filesystem 결과 개수 상한

결과 개수만 늘려 같은 조회를 다시 부르면(500 → 3000건) 출력 조각 요약이
수백 번 반복되어 단계가 몇 시간씩 멈춤
"""

READ_MAX_BYTES = 65536
"""read_file 읽기 상한

단어 목록·하이브처럼 큰 파일을 통째로 읽으면 조각 요약이 수백 번 반복됨.
설정·로그 파일은 대부분 이보다 작음(AGENT.INI 12.8KB)
"""

_GUARDED_TOOLS = ("query_plugin", "search_filesystem")
_COUNT = re.compile(r'"count"\s*:\s*(\d+)')
_previous_calls: dict[str, tuple[int, int]] = {}
"""limit을 뺀 호출 키별 (요청 limit, 받은 건수). 한 실행(프로세스) 동안 단계 간 공유"""


def _call_key(tool_name: str, args: dict[str, Any]) -> str:
    """limit을 뺀 호출 식별 키

    Args:
        tool_name: MCP 도구 키
        args: 도구 호출 인자

    Returns:
        도구 이름과 정렬한 인자의 문자열
    """
    rest = {k: v for k, v in args.items() if k != "limit"}
    return tool_name + json.dumps(rest, sort_keys=True, ensure_ascii=False)


def _guard_repeat(tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """결과 개수 상한 적용과 불필요한 재조회 판정

    앞선 같은 조회가 요청 limit보다 적게 받았으면 이미 전체를 받은 것이므로
    limit을 늘려 다시 불러도 결과가 같음. 상한에 이미 닿은 조회를 다시 부르는
    경우도 같은 결과라 실행하지 않음

    Args:
        tool_name: MCP 도구 키
        args: limit 기본값이 적용된 인자

    Returns:
        (상한을 적용한 인자, 실행하지 않을 때 돌려줄 안내문. 실행하면 빈 문자열)
    """
    if QUERY_GUARD and "read_file" in tool_name:
        args = dict(args)
        if int(args.get("max_bytes") or READ_MAX_BYTES + 1) > READ_MAX_BYTES:
            args["max_bytes"] = READ_MAX_BYTES
        return args, ""
    if not QUERY_GUARD or not any(t in tool_name for t in _GUARDED_TOOLS):
        return args, ""
    args = dict(args)
    limit = int(args.get("limit") or DEFAULT_MAX_ROWS)
    if limit > QUERY_LIMIT_CAP:
        args["limit"] = limit = QUERY_LIMIT_CAP
    previous = _previous_calls.get(_call_key(tool_name, args))
    if not previous:
        return args, ""
    prev_limit, prev_count = previous
    if prev_count < prev_limit and limit >= prev_limit:
        return args, (
            f"[안내] 같은 조회를 limit={prev_limit}로 이미 실행해 전체 {prev_count}건을 받았습니다. "
            "limit을 늘려도 결과가 같아 다시 실행하지 않았습니다. 앞선 결과를 사용하세요."
        )
    if prev_limit >= QUERY_LIMIT_CAP and limit <= prev_limit:
        return args, (
            f"[안내] 같은 조회를 상한 {QUERY_LIMIT_CAP}건으로 이미 실행했습니다. "
            "더 받으려면 경로·패턴·조건을 좁혀 다른 조회로 나누세요."
        )
    return args, ""


def _remember_call(tool_name: str, args: dict[str, Any], content: str) -> None:
    """조회의 요청 limit과 받은 건수 기록

    Args:
        tool_name: MCP 도구 키
        args: 실행한 인자
        content: 도구 원본 출력
    """
    if not QUERY_GUARD or not any(t in tool_name for t in _GUARDED_TOOLS):
        return
    match = _COUNT.search(content[:2000])
    if match:
        limit = int(args.get("limit") or DEFAULT_MAX_ROWS)
        _previous_calls[_call_key(tool_name, args)] = (limit, int(match.group(1)))


async def dissect_tool_node(
    state: SubAgentState,
    *,
    llm: BaseLLMProvider,
    mcp: MCPClientManager,
    summary_llm: BaseLLMProvider | None = None,
) -> dict[str, Any]:
    """Dissect 전용 도구 실행 노드

    기본 sub_agent_tool_node와 동일하되, 도구 결과에
    output summarizer를 자동 적용하고 대용량 플러그인에
    max_rows 기본값을 강제 주입

    Args:
        state: Sub-Agent 상태
        llm: LLM 프로바이더 (결과 포맷팅용)
        mcp: Dissect MCP 클라이언트
        summary_llm: 요약 전용 경량 LLM (None이면 llm 사용)
    """
    results: list[ToolResult] = []
    summarized_chunks: list[str] = []

    for tc in state["pending_tool_calls"]:
        safe_args, skip_note = _guard_repeat(
            tc["name"], _enforce_limit(tc["name"], tc.get("arguments"))
        )
        if skip_note:
            logger.info("repeat_query_skipped", tool=tc["name"])
            results.append(
                ToolResult(tool_call_id=tc["id"], content=skip_note, is_error=False)
            )
            continue
        try:
            call_result = await mcp.call_tool(tc["name"], safe_args)
            raw_content = mcp.get_tool_result_text(call_result)
            is_error = bool(call_result.isError)
            if not is_error:
                _remember_call(tc["name"], safe_args, raw_content)
        except Exception as exc:
            logger.error("dissect_tool_failed", tool=tc["name"], error=str(exc))
            raw_content = f"Error: {exc}"
            is_error = True

        if not is_error:
            purpose = state["task"].get("step", {}).get("purpose", "")
            content = await summarize_output(
                output=raw_content,
                tool_name=tc["name"],
                purpose=purpose,
                llm=summary_llm or llm,
            )
            if tc["name"] not in METADATA_TOOLS:
                summarized_chunks.append(content)
        else:
            content = raw_content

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

    return {
        "messages": tool_messages,
        "pending_tool_calls": [],
        "iteration_count": state["iteration_count"] + 1,
        "output_chunks": state["output_chunks"] + summarized_chunks,
    }
