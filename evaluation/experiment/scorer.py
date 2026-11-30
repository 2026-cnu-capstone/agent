"""실험 결과 채점기

METRICS.md의 Tier A(조건 간 비교)와 Tier B(에이전트 내부) 지표를 산출

Tier A는 두 조건 모두에 적용되며, Tier B는 승인된 계획이 존재하는
에이전트 조건에서만 계산된다

Usage:
    python evaluation/experiment/scorer.py
    python evaluation/experiment/scorer.py --json
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

BASE = Path(__file__).parent
RUNS = BASE / "runs"
GROUND_TRUTH = BASE / "ground_truth.json"

EVIDENCE_PATTERNS = (
    r"[A-Za-z]:[\\/][^\s,;]+",
    r"/c:/[^\s,;]+",
    r"HK(LM|CU|U|CR|CC)\\[^\s,;]+",
    r"\b\w+\.(ini|log|dbx|dat|exe|pf|evt|htm|txt)\b",
    r"이벤트\s*ID\s*\d+",
)

REQUIRED_SECTIONS = (
    ("개요", ("개요", "사건", "overview", "summary", "요약")),
    ("발견사항", ("발견", "분석 결과", "finding", "결과")),
    ("증거출처", ("경로", "출처", "파일", "레지스트리")),
    ("결론", ("결론", "판단", "conclusion", "종합")),
)


GROUND_TRUTHS = {
    "hacking": BASE / "gt_hacking.json",
    "leakage": BASE / "gt_leakage.json",
    "forensic": BASE / "gt_forensic.json",
}
"""사건별 정답지 경로

원본 문항을 모두 유지하며, 확정 문자열이 없어 키워드 채점이 불가능한 문항은
`unscoreable` 플래그로 표시한다
"""


def load_ground_truth(case: str = "hacking") -> list[dict[str, Any]]:
    """정답지 로드

    Args:
        case: 사건 키 (hacking / leakage / forensic)

    Returns:
        문항 목록
    """
    path = GROUND_TRUTHS.get(case, GROUND_TRUTH)
    return json.loads(path.read_text(encoding="utf-8"))["items"]


def score_recall(text: str, items: list[dict[str, Any]]) -> dict[str, Any]:
    """정답 회수율 계산

    문항별 키워드가 출력에 등장하면 정답으로 간주한다. 다중 키워드 문항은
    일부만 맞으면 부분점수 0.5를 준다

    Args:
        text: 조건이 생성한 전체 출력 텍스트
        items: 정답지 문항 목록

    Returns:
        점수와 문항별 판정
    """
    lowered = text.lower()
    per_item: dict[str, str] = {}
    total = 0.0
    scored = 0

    for item in items:
        # 정답이 true/false나 "보기 중 없음"이라 대조할 문자열이 없는 문항은
        # 두 조건 모두 채점 불가이므로 분모에서 빼고 별도로 보고한다
        if item.get("unscoreable") or not item.get("keys"):
            per_item[item["id"]] = "unscoreable"
            continue

        scored += 1
        keys = [k.lower() for k in item["keys"]]
        hits = sum(1 for k in keys if k in lowered)
        if hits == 0:
            verdict = "wrong"
            score = 0.0
        elif hits == len(keys) or len(keys) == 1:
            verdict = "correct"
            score = 1.0
        else:
            verdict = "partial"
            score = 0.5
        per_item[item["id"]] = verdict
        total += score

    return {
        "score": total,
        "max": float(scored),
        "total_items": len(items),
        "unscoreable": len(items) - scored,
        "rate": total / scored if scored else 0.0,
        "per_item": per_item,
    }


def score_evidence(text: str) -> dict[str, Any]:
    """근거 추적성 계산

    문단 단위로 나누어 출처 식별자가 포함된 비율을 산출한다

    Args:
        text: 출력 텍스트

    Returns:
        출처 포함 문단 수와 비율
    """
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if len(b.strip()) > 40]
    if not blocks:
        return {"blocks": 0, "with_evidence": 0, "rate": 0.0}

    grounded = 0
    for block in blocks:
        if any(re.search(p, block, re.IGNORECASE) for p in EVIDENCE_PATTERNS):
            grounded += 1

    return {
        "blocks": len(blocks),
        "with_evidence": grounded,
        "rate": grounded / len(blocks),
    }


def score_structure(text: str) -> dict[str, Any]:
    """보고서 구조 준수율 계산

    Args:
        text: 출력 텍스트

    Returns:
        존재하는 필수 섹션 수와 비율
    """
    lowered = text.lower()
    present = [
        name for name, keys in REQUIRED_SECTIONS
        if any(k.lower() in lowered for k in keys)
    ]
    return {
        "present": present,
        "count": len(present),
        "required": len(REQUIRED_SECTIONS),
        "rate": len(present) / len(REQUIRED_SECTIONS),
    }


def score_plan_fidelity(run: dict[str, Any]) -> dict[str, Any] | None:
    """Tier B 실행 충실도 계산

    승인된 계획이 없는 조건(plain)에서는 정의되지 않으므로 None을 반환한다

    Args:
        run: 실행 결과 원시 JSON

    Returns:
        계획 이행률·정합·접촉률·실패 분해, 계획이 없으면 None
    """
    steps = run.get("plan_steps") or []
    results = run.get("task_results") or []
    if not steps:
        return None

    produced = sum(1 for r in results if r.get("status") == "success")

    declared = matched = 0
    for step, result in zip(steps, results):
        hint = step.get("hints") or ""
        names = [
            name.strip()
            for label in ("도구", "기능", "플러그인")
            for found in re.finditer(rf"{label}\s*:\s*([^/]+)", hint)
            for name in found.group(1).split(",")
            if name.strip()
        ]
        if not names:
            continue
        declared += 1
        out = (result.get("output") or "").lower()
        if any(name.split(".")[-1].lower() in out for name in names):
            matched += 1

    touched = 0
    for step, result in zip(steps, results):
        artifacts = " ".join(step.get("artifacts") or [])
        tokens = [t for t in re.split(r"[^A-Za-z0-9가-힣]+", artifacts) if len(t) > 2]
        out = (result.get("output") or "").lower()
        if tokens and any(t.lower() in out for t in tokens):
            touched += 1

    no_tool = sum(
        1 for r in results if "도구를 한 번도 호출하지 않고" in (r.get("output") or "")
    )
    all_failed = sum(
        1 for r in results if "모두 실패" in (r.get("output") or "")
    )
    errors = sum(1 for r in results if r.get("status") == "error")

    return {
        "steps": len(steps),
        "completion_rate": produced / len(steps),
        "hint_adherence": matched / declared if declared else None,
        "artifact_touch_rate": touched / len(steps),
        "failures": {
            "total": errors,
            "no_tool_call": no_tool,
            "all_tools_failed": all_failed,
            "other": errors - no_tool - all_failed,
        },
    }


GENERIC_ARTIFACT_WORDS = frozenset({
    "registry", "레지스트리", "windows", "microsoft", "system", "시스템",
    "software", "current", "currentversion", "currentcontrolset",
    "파일", "정보", "분석", "데이터", "설정",
})
"""아티팩트 문자열에 흔히 섞이는 일반어

어떤 Windows 포렌식 보고서에나 등장하므로 특정 단계가 보고되었다는 근거로 쓸 수 없음
"""


def score_plan_report_coherence(run: dict[str, Any]) -> dict[str, Any] | None:
    """P3-1 계획-보고서 정합성 계산

    승인된 계획 단계의 결과가 최종 보고서에 실제로 기술되었는지 센다.
    단계명과 선언 아티팩트의 특징어가 보고서 본문에 나타나면 기술된 것으로 본다

    Args:
        run: 실행 결과 dict

    Returns:
        기술된 단계 수와 비율, 계획이나 보고서가 없으면 None
    """
    steps = run.get("plan_steps") or []
    report = run.get("report") or {}
    body = str(report.get("report") or report.get("summary") or "")
    if not steps or not body.strip():
        return None

    lowered = body.lower()
    covered = scored = 0
    for step in steps:
        # 단계명의 일반어("시스템", "네트워크")는 어떤 포렌식 보고서에도 나타나므로
        # 그 단계의 결과가 실제로 보고되었다는 근거가 되지 못한다.
        # 계획이 선언한 아티팩트만 대조 대상으로 삼는다
        words = {
            w.lower()
            for artifact in (step.get("artifacts") or [])
            for w in re.split(r"[^A-Za-z0-9가-힣]+", str(artifact))
            if len(w) > 2 and w.lower() not in GENERIC_ARTIFACT_WORDS
        }
        if not words:
            continue
        scored += 1
        hits = sum(1 for w in words if w in lowered)
        if hits >= max(1, len(words) // 2):
            covered += 1

    if not scored:
        return None

    return {
        "steps": len(steps),
        "scored": scored,
        "covered": covered,
        "rate": covered / scored,
    }


def score_run(path: Path, items: list[dict[str, Any]]) -> dict[str, Any]:
    """단일 실행 채점

    Args:
        path: 실행 결과 JSON 경로
        items: 정답지 문항 목록

    Returns:
        조건 정보와 지표를 담은 dict
    """
    run = json.loads(path.read_text(encoding="utf-8"))
    text = run.get("answer_text") or ""

    recall = score_recall(text, items)
    evidence = score_evidence(text)
    structure = score_structure(text)
    fidelity = score_plan_fidelity(run)
    wall = float(run.get("wall_clock") or 0.0)

    return {
        "run": path.stem,
        "arch": run.get("arch"),
        "model": run.get("model"),
        "rep": run.get("rep"),
        "error": run.get("error"),
        "wall_clock": wall,
        "answer_chars": len(text),
        "tier_a": {
            "recall_score": recall["score"],
            "recall_rate": recall["rate"],
            "evidence_rate": evidence["rate"],
            "evidence_blocks": evidence["blocks"],
            "structure_rate": structure["rate"],
            "throughput": recall["score"] / (wall / 60) if wall > 0 else 0.0,
        },
        "tier_b": fidelity,
        "per_item": recall["per_item"],
    }


def main() -> int:
    """모든 실행 결과를 채점해 요약 출력

    Returns:
        프로세스 종료 코드
    """
    parser = argparse.ArgumentParser(description="실험 결과 채점")
    parser.add_argument("--json", action="store_true", help="JSON으로 출력")
    args = parser.parse_args()

    items = load_ground_truth()
    scored = [score_run(p, items) for p in sorted(RUNS.glob("*.json"))]

    if args.json:
        print(json.dumps(scored, ensure_ascii=False, indent=2))
        return 0

    if not scored:
        print("채점할 실행 결과가 없습니다.")
        return 0

    print(f"{'실행':28} {'회수율':>7} {'근거':>7} {'구조':>7} {'시간(분)':>9} {'이행률':>7}")
    print("-" * 74)
    for s in scored:
        fid = s["tier_b"]
        fid_txt = f"{fid['completion_rate']:.0%}" if fid else "—"
        print(
            f"{s['run']:28} {s['tier_a']['recall_rate']:>6.1%} "
            f"{s['tier_a']['evidence_rate']:>6.1%} "
            f"{s['tier_a']['structure_rate']:>6.1%} "
            f"{s['wall_clock']/60:>8.1f} {fid_txt:>7}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
