"""단계 결과의 발견 값 원장

하위 에이전트가 단계 결과에 적은 파일명·이메일·IP 등 식별 가능한 값을 모아,
보고서 본문에서 빠진 값을 부록 표로 붙인다. 보고서 작성 단계에서 확인한 값이
사라지는 손실을 LLM 지시가 아니라 코드로 막기 위한 장치
"""

from __future__ import annotations

import os
import re
from typing import Any

EVIDENCE_APPENDIX = os.environ.get("EVIDENCE_APPENDIX", "1") != "0"
"""발견 값 부록 사용 여부

EVIDENCE_APPENDIX=0이면 끔
"""

LEDGER_MAX_ITEMS = 80
"""부록에 싣는 최대 값 수"""

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("파일", re.compile(r"(?<![\w@.-])[\w@$~+-][\w@ $~+.-]{0,60}?\.(?:ini|log|exe|txt|dat|dbx|pst|eml|html?|zip|rar|cfg|lnk|pf|evt|reg|bat|db|xml)\b", re.I)),
    ("이메일", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
    ("IP", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
    ("MAC", re.compile(r"\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b|\b[0-9A-Fa-f]{12}\b")),
    ("뉴스그룹·도메인", re.compile(r"\b(?:alt|comp|rec|sci|soc|news|misc|talk)\.[\w.-]*\w\b|\b[\w-]+(?:\.[\w-]+)*\.(?:com|net|org|edu|gov|info|biz)\b", re.I)),
)
_PROGRAM_FOLDER = re.compile(r"program files[\\/]+([^\\/\n\"`|*?<>:]{2,40}?)[\\/]", re.I)
_SKIP_VALUES = {"microsoft.com", "windows.com", "example.com", "ntdetect.com", "command.com"}


def collect_values(task_results: list[dict[str, Any]]) -> list[tuple[str, str, int]]:
    """단계 결과에서 식별 가능한 값 수집 (등장 순서, 대소문자 무시 중복 제거)

    일부 도구 호출이 실패해 오류 상태로 기록된 단계에도 확인한 값이 있으므로 상태와 무관하게 수집

    Args:
        task_results: 단계 결과 목록

    Returns:
        (종류, 값, 단계 번호) 목록
    """
    seen: dict[str, tuple[str, str, int]] = {}
    for idx, result in enumerate(task_results, start=1):
        text = str(result.get("output") or "")
        found = [("프로그램 폴더", m.strip()) for m in _PROGRAM_FOLDER.findall(text)]
        for kind, pattern in _PATTERNS:
            found += [(kind, m.strip(" .,;)")) for m in pattern.findall(text)]
        for kind, value in found:
            key = value.lower()
            if len(value) < 4 or key in seen or key in _SKIP_VALUES:
                continue
            seen[key] = (kind, value, idx)
    return list(seen.values())


def append_missing_values(report: str, task_results: list[dict[str, Any]]) -> str:
    """보고서 본문에 없는 발견 값을 부록 표로 붙인 보고서

    Args:
        report: Report 에이전트가 쓴 보고서
        task_results: 단계 결과 목록

    Returns:
        부록을 붙인 보고서 (빠진 값이 없거나 기능이 꺼져 있으면 원문)
    """
    if not EVIDENCE_APPENDIX or not report:
        return report
    lowered = report.lower()
    missing = [v for v in collect_values(task_results) if v[1].lower() not in lowered]
    if not missing:
        return report
    rows = "\n".join(f"| {kind} | {value} | 단계 {idx} |" for kind, value, idx in missing[:LEDGER_MAX_ITEMS])
    return (
        f"{report.rstrip()}\n\n## 부록. 단계 결과에서 확인한 값 (본문 미기재)\n\n"
        f"| 종류 | 값 | 확인한 단계 |\n|---|---|---|\n{rows}\n"
    )
