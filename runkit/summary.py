"""실행 결과 요약

사용:
    summary.py <결과 JSON>     한 실행의 정답률·보고서 길이·이상 징후 한 줄
    summary.py --all           runs/ 와 blocked/ 전체를 조건별 표로

종료 코드(한 실행 요약): 0 정상, 5 이상 징후 있음, 6 구독 사용 한도 도달
"""

from __future__ import annotations

import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

EXP = Path(__file__).resolve().parents[1] / "evaluation" / "experiment"
sys.path.insert(0, str(EXP))

import scorer  # noqa: E402


def rate_of(run: dict) -> float:
    """사건 정답지 기준 정답률

    Args:
        run: 결과 JSON

    Returns:
        정답률 (보고서가 없으면 0)
    """
    answer = (run.get("answer_text") or "").strip()
    if not answer:
        return 0.0
    items = scorer.load_ground_truth(run.get("dataset") or "hacking")
    return float(scorer.score_recall(answer, items)["rate"])


def one(path: Path) -> int:
    """한 실행 요약 출력

    Args:
        path: 결과 JSON 경로

    Returns:
        종료 코드
    """
    run = json.loads(path.read_text(encoding="utf-8"))
    answer = (run.get("answer_text") or "").strip()
    error = str(run.get("error") or "")
    line = f"정답률 {rate_of(run):.2f} · 보고서 {len(answer):,}자 · {float(run.get('wall_clock') or 0) / 60:.0f}분"
    turns = (run.get("cli") or {}).get("num_turns")
    if turns:
        line += f" · {turns}턴"
    print(line)
    found = []
    if run.get("limit_reached"):
        found.append("한도·상한 도달")
    if error:
        found.append(f"오류: {error[:120]}")
    if len(answer) < 500:
        found.append(f"보고서 {len(answer)}자(500자 미만)")
    if run.get("empty_plan"):
        found.append("빈 계획")
    if found:
        print("확인 필요: " + ", ".join(found))
    if run.get("limit_reached") and not error.startswith("timeout"):
        return 6
    return 5 if found else 0


def table() -> int:
    """전체 결과를 조건별로 집계한 표 출력

    Returns:
        종료 코드
    """
    groups: dict[tuple[str, str, str], list[tuple[int, float, bool]]] = defaultdict(list)
    for folder, valid in ((EXP / "runs", True), (EXP / "blocked", False)):
        for path in sorted(folder.glob("*.json")):
            run = json.loads(path.read_text(encoding="utf-8"))
            key = (run.get("dataset") or "hacking", run.get("model") or "?", run.get("arch") or "?")
            groups[key].append((int(run.get("rep") or 0), rate_of(run), valid))
    if not groups:
        print("결과 없음")
        return 0
    print(f"{'사건':10} {'모델':10} {'조건':6} {'완료':>4} {'무효':>4} {'평균':>6} {'회차별 정답률'}")
    for (dataset, model, arch), rows in sorted(groups.items()):
        done = sorted((r, v) for r, v, ok in rows if ok)
        bad = sum(1 for _, _, ok in rows if not ok)
        mean = statistics.mean(v for _, v in done) if done else 0.0
        cells = " ".join(f"r{r}:{v:.2f}" for r, v in done)
        print(f"{dataset:10} {model:10} {arch:6} {len(done):>4} {bad:>4} {mean:>6.3f} {cells}")
    print("무효 = blocked/ 로 간 실행(구독 한도, 빈 계획, 보고서 형식 무효). 같은 회차를 다시 돌리면 runs/ 로 채워진다")
    return 0


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        raise SystemExit(1)
    raise SystemExit(table() if sys.argv[1] == "--all" else one(Path(sys.argv[1])))
