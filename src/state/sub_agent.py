"""Sub-Agent 공용 상태 스키마"""

from __future__ import annotations

import operator
from typing import Annotated, Any

from typing_extensions import TypedDict

from state.messages import TaskAssignment, TaskResult


class SubAgentState(TypedDict):
    """개별 Sub-Agent의 ReAct loop 내부 상태

    Manager가 TaskAssignment로부터 생성하여 subgraph에 전달하고,
    subgraph 완료 시 result 필드에서 TaskResult를 수집
    """

    messages: Annotated[list[dict[str, Any]], operator.add]
    """Sub-Agent 내부 대화 히스토리 (자동 누적)"""

    task: TaskAssignment
    """Manager로부터 할당받은 작업 정보"""

    tools: dict[str, Any]
    """이 Sub-Agent 전용 MCP 도구 명세 (해당 서버 도구만 포함)"""

    pending_tool_calls: list[dict[str, Any]]
    """실행 대기 중인 도구 호출 목록"""

    iteration_count: int
    """현재 ReAct 루프 반복 횟수"""

    tool_calls_made: int
    """지금까지 실행한 도구 호출 총 건수 (실패 포함)"""

    tool_errors: int
    """실패로 반환된 도구 호출 건수"""

    tool_trace: list[dict[str, Any]]
    """도구 호출 이력 (도구명·인자·성공여부·소요시간·출력 앞부분)

    계획 준수 여부 검증과 사후 추적에 필요하나 상태에만 있다가 사라지므로
    TaskResult로 옮겨 결과 파일에 보존
    """

    max_iterations: int
    """최대 허용 반복 횟수"""

    output_chunks: list[str]
    """대용량 출력 청크 누적 (summarizer/chunker 입력용)"""

    result: TaskResult | None
    """Sub-Agent 실행 완료 후 최종 결과"""

    dfxml_fragment: str
    """분석 완료 후 생성된 DFXML 프래그먼트"""
