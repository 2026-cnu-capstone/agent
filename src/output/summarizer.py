"""LLM 기반 도구 출력 요약

도구 실행 결과가 임계치를 초과할 경우 LLM으로 핵심 내용만 추출하여
다음 단계 프롬프트의 토큰 소비를 방지
"""

from __future__ import annotations

import os
import re

import structlog

from constants import CHUNK_SIZE, CHUNK_THRESHOLD, SUMMARIZE_THRESHOLD
from llm_provider.base import BaseLLMProvider
from llm_provider.claude_code import ClaudeCodeLimitError

logger = structlog.get_logger()

BINARY_OUTPUT_GUARD = os.environ.get("BINARY_OUTPUT_GUARD", "1") != "0"
"""바이너리로 보이는 도구 출력의 요약 생략 여부

BINARY_OUTPUT_GUARD=0이면 끔
"""

BINARY_RATIO = 0.2
"""제어문자 이스케이프·대체 문자가 출력에서 차지하는 비율의 바이너리 판정 하한"""

BINARY_KEEP = 6000
"""바이너리 출력에서 남길 문자열 추출 결과의 최대 길이"""

_PRINTABLE_RUN = re.compile(r"[^\x00-\x1f\ufffd\\]{8,}")

_BINARY_TOKEN = re.compile(
    r"\\u00[01][0-9a-fA-F]|\\x[0-9a-fA-F]{2}|\ufffd|[\x00-\x08\x0e-\x1f]"
)


def looks_binary(output: str, sample: int = 200_000) -> bool:
    """도구 출력이 바이너리 데이터를 문자열로 옮긴 것인지 여부

    레지스트리 하이브 등 바이너리 파일을 read_file로 읽으면 수 MB의 이스케이프
    문자열이 돌아와 조각 요약이 수백 번 반복되고 단계가 몇 시간씩 멈춤

    Args:
        output: 도구 출력
        sample: 판정에 쓸 앞부분 길이

    Returns:
        바이너리로 보이면 True
    """
    head = output[:sample]
    if not head:
        return False
    covered = sum(len(m.group(0)) for m in _BINARY_TOKEN.finditer(head))
    return covered / len(head) > BINARY_RATIO


def binary_strings(output: str, limit: int = BINARY_KEEP) -> str:
    """바이너리 출력에서 읽을 수 있는 문자열만 뽑은 결과 (strings 명령과 같은 방식)

    이스케이프 토큰을 구분자로 바꾼 뒤 8자 이상 이어지는 출력 가능 문자열을
    중복 없이 모음. 하이브 안의 값 문자열이나 도움말 파일의 본문은 남고
    바이너리 잡음은 빠짐

    Args:
        output: 도구 출력
        limit: 결과 최대 길이

    Returns:
        추출 문자열을 " | "로 이은 결과
    """
    cleaned = _BINARY_TOKEN.sub("\x00", output)
    runs = dict.fromkeys(r.strip() for r in _PRINTABLE_RUN.findall(cleaned))
    joined = " | ".join(r for r in runs if r)
    return joined[:limit]

_SUMMARIZE_PROMPT = """\
당신은 디지털 포렌식 분석 AI입니다.
아래 도구 실행 결과에서 포렌식 분석에 유의미한 핵심 정보만 추출하세요.

## 도구 정보
- 도구: {tool_name}
- 목적: {purpose}

## 원본 출력
{output}

## 추출 지침
- 의심스러운 파일 경로, 레지스트리 키, 이벤트 로그 항목을 우선 추출
- 타임스탬프가 포함된 항목은 반드시 보존
- 정상/무관한 항목은 생략
- 추출 결과만 간결하게 출력 (설명 불필요)
- 최대 2000자 이내로 작성"""


async def summarize_output(
    output: str,
    tool_name: str,
    purpose: str,
    llm: BaseLLMProvider,
    threshold: int = SUMMARIZE_THRESHOLD,
) -> str:
    """도구 출력이 임계치를 초과하면 LLM으로 요약, 미만이면 원본 반환

    Args:
        output: 도구 실행 원본 출력
        tool_name: 실행된 도구 이름
        purpose: 이 도구 호출의 목적
        llm: LLM 프로바이더
        threshold: 요약 적용 임계치 (문자 수)

    Returns:
        요약된 출력 또는 원본 (threshold 미만 시)
    """
    if len(output) <= threshold:
        return output

    if BINARY_OUTPUT_GUARD and looks_binary(output):
        logger.info(
            "binary_output_skipped", tool=tool_name, original_length=len(output)
        )
        return (
            "(바이너리 데이터로 보여 요약하지 않고 읽을 수 있는 문자열만 추출, "
            f"원본 총 {len(output):,}자. 레지스트리 하이브 등은 해석 도구로 조회해야 함)\n"
            + binary_strings(output)
        )

    logger.info(
        "summarizing_output",
        tool=tool_name,
        original_length=len(output),
        threshold=threshold,
    )

    try:
        if len(output) > CHUNK_THRESHOLD:
            summary = await _summarize_chunked(output, tool_name, purpose, llm)
        else:
            summary = await _summarize_once(output, tool_name, purpose, llm)
        logger.info(
            "output_summarized",
            tool=tool_name,
            summary_length=len(summary),
        )
        return summary
    except ClaudeCodeLimitError:
        logger.error("summarize_aborted_by_limit", tool=tool_name)
        raise
    except Exception as exc:
        logger.error("summarize_failed", tool=tool_name, error=str(exc))
        return output[:threshold] + f"\n...(요약 실패, 총 {len(output)}자)"


async def _summarize_once(
    output: str, tool_name: str, purpose: str, llm: BaseLLMProvider
) -> str:
    """단일 호출로 요약

    Args:
        output: 요약할 텍스트
        tool_name: 도구 이름
        purpose: 호출 목적
        llm: LLM 프로바이더

    Returns:
        요약 결과
    """
    response = await llm.chat(
        messages=[{"role": "user", "content": "도구 출력을 요약해주세요."}],
        tools=None,
        system=_SUMMARIZE_PROMPT.format(
            tool_name=tool_name,
            purpose=purpose,
            output=output,
        ),
    )
    if isinstance(response.content, str) and response.content.strip():
        return response.content
    raise ValueError("요약 응답이 비어 있음")


async def _summarize_chunked(
    output: str, tool_name: str, purpose: str, llm: BaseLLMProvider
) -> str:
    """조각으로 나눠 요약한 뒤 다시 합쳐 요약

    출력을 통째로 프롬프트에 넣으면 컨텍스트 한도를 넘어 요약 자체가 실패한다.
    출력이 클수록 요약이 필요한데 정작 그때 실패하므로 Map-Reduce로 처리

    Args:
        output: 요약할 텍스트
        tool_name: 도구 이름
        purpose: 호출 목적
        llm: LLM 프로바이더

    Returns:
        요약 결과
    """
    chunks = [
        output[i : i + CHUNK_SIZE] for i in range(0, len(output), CHUNK_SIZE)
    ]
    logger.info(
        "summarizing_chunked",
        tool=tool_name,
        original_length=len(output),
        chunks=len(chunks),
    )

    partials: list[str] = []
    for index, chunk in enumerate(chunks):
        try:
            partials.append(
                await _summarize_once(
                    chunk, tool_name, f"{purpose} (조각 {index + 1}/{len(chunks)})", llm
                )
            )
        except ClaudeCodeLimitError:
            raise
        except Exception as exc:
            logger.warning(
                "chunk_summarize_failed",
                tool=tool_name,
                chunk=index + 1,
                error=str(exc),
            )

    if not partials:
        raise ValueError("모든 조각 요약 실패")

    merged = "\n\n".join(partials)
    if len(merged) <= CHUNK_SIZE:
        return merged
    return await _summarize_once(merged, tool_name, f"{purpose} (조각 통합)", llm)
