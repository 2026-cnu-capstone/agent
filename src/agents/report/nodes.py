"""Report Agent 노드 — 요약, 보고서, DFXML 변환"""

from __future__ import annotations

from typing import Any

import os

import structlog

from llm_provider.base import BaseLLMProvider
from prompts.report import (
    build_dfxml_merge_prompt,
    build_dfxml_prompt,
    build_report_prompt,
    build_summary_prompt,
    collect_evidence,
)

logger = structlog.get_logger()

PRESERVE_EVIDENCE = os.getenv("PRESERVE_EVIDENCE", "0") == "1"

SKIP_REPORT_SUMMARY = os.getenv("REPORT_SUMMARY", "1") == "0"
"""참이면 요약 단계를 건너뛰어 보고서 생성이 원래 단계 결과를 직접 받음"""
"""요약 단계에서 탈락한 출처 식별자를 보고서에 직접 전달할지 여부

기본값은 꺼짐이다. 8월에 측정한 셀과 동일한 조건을 유지해야 하는 실행에서는
켜지 않으며, 개선 효과를 측정할 때만 켠다
"""


class ReportState:
    """Report Agent 내부 상태 키 상수"""

    SUMMARY = "summary"
    REPORT = "report"
    DFXML = "dfxml"


async def summary_node(
    state: dict[str, Any],
    *,
    llm: BaseLLMProvider,
) -> dict[str, Any]:
    """전체 TaskResult 기반 요약 생성

    Args:
        state: Report Agent 상태 (task_results, case_description 포함)
        llm: LLM 프로바이더
    """
    task_results = state.get("task_results", [])
    if SKIP_REPORT_SUMMARY:
        logger.info("summary_skipped")
        return {"summary": ""}

    response = await llm.chat(
        messages=[{"role": "user", "content": "분석 결과를 요약해주세요."}],
        tools=None,
        system=build_summary_prompt(task_results),
    )
    summary = response.content if isinstance(response.content, str) else ""
    logger.info("summary_generated", length=len(summary))

    return {"summary": summary}


async def report_node(
    state: dict[str, Any],
    *,
    llm: BaseLLMProvider,
) -> dict[str, Any]:
    """포렌식 분석 보고서 생성

    summary_node가 생성한 요약이 있으면 이를 활용하여
    task_results 전문 재전달로 인한 토큰 낭비를 방지

    Args:
        state: Report Agent 상태 (task_results, case_description, strategy, summary 포함)
        llm: LLM 프로바이더
    """
    case_description = state.get("case_description", "")
    strategy = state.get("strategy", "")
    summary = state.get("summary", "")

    original_results = state.get("task_results", [])
    if summary:
        task_results = [{"task_id": "summary", "agent_name": "summary", "status": "success", "output": summary}]
    else:
        task_results = original_results

    evidence: list[str] | None = None
    if PRESERVE_EVIDENCE:
        evidence = collect_evidence(original_results)
        logger.info("evidence_collected", count=len(evidence))

    response = await llm.chat(
        messages=[{"role": "user", "content": "분석 보고서를 작성해주세요."}],
        tools=None,
        system=build_report_prompt(case_description, strategy, task_results, evidence),
    )
    report = response.content if isinstance(response.content, str) else ""
    logger.info("report_generated", length=len(report))

    return {"report": report}


async def dfxml_node(
    state: dict[str, Any],
    *,
    llm: BaseLLMProvider,
) -> dict[str, Any]:
    """분석 결과를 DFXML 스키마로 변환

    run_execution에서 step별로 생성된 DFXML 프래그먼트를
    evidence_repository에서 수집하여 통합 DFXML로 병합.
    프래그먼트가 없으면 task_results 기반으로 폴백 생성.

    Args:
        state: Report Agent 상태 (task_results, evidence_repository 포함)
        llm: LLM 프로바이더
    """
    task_results = state.get("task_results", [])
    evidence_repo = state.get("evidence_repository", [])

    dfxml_fragments: dict[str, str] = {
        e["task_id"]: e["artifact"]
        for e in evidence_repo
        if e.get("artifact") and e.get("task_id")
    }

    logger.info("dfxml_fragments_collected", total=len(dfxml_fragments))

    fragment_list = list(dfxml_fragments.values())
    if len(fragment_list) > 1:
        response = await llm.chat(
            messages=[
                {
                    "role": "user",
                    "content": "DFXML 프래그먼트를 병합해주세요.",
                },
            ],
            tools=None,
            system=build_dfxml_merge_prompt(fragment_list),
        )
        merged_dfxml = (
            response.content if isinstance(response.content, str) else ""
        )
    elif len(fragment_list) == 1:
        merged_dfxml = fragment_list[0]
    else:
        response = await llm.chat(
            messages=[
                {
                    "role": "user",
                    "content": "분석 결과를 DFXML로 변환해주세요.",
                },
            ],
            tools=None,
            system=build_dfxml_prompt(task_results),
        )
        merged_dfxml = (
            response.content if isinstance(response.content, str) else ""
        )

    logger.info("dfxml_merged", length=len(merged_dfxml))

    return {
        "dfxml": merged_dfxml,
        "dfxml_fragments": dfxml_fragments,
    }
