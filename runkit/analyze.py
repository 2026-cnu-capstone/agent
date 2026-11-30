"""임의의 디스크 이미지를 제안 시스템으로 분석해 보고서를 저장

실험 러너(evaluation/experiment/runner.py)의 제안 시스템 실행 경로를 그대로 쓴다.
전략·계획 승인은 자동으로 진행하며, 모델 호출은 Claude Code 헤드리스(`claude -p`)다

사용:
    analyze.py --image /path/to/disk.E01 --prompt "사건 설명과 확인할 항목" --out 결과폴더
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "evaluation" / "experiment"))

import structlog  # noqa: E402

import runner  # noqa: E402

SOURCE_RULE = "각 발견 사항에는 출처 파일 경로나 레지스트리 키를 반드시 명시하라."


def parse_args() -> argparse.Namespace:
    """커맨드라인 인자 해석 결과

    Returns:
        이미지 경로, 의뢰문, 모델, 출력 폴더를 담은 인자
    """
    parser = argparse.ArgumentParser(description="임의 디스크 이미지 분석")
    parser.add_argument("--image", required=True, help="디스크 이미지 경로 (E01, raw, VMDK 등)")
    parser.add_argument("--prompt", default="", help="사건 설명과 확인할 항목")
    parser.add_argument("--prompt-file", type=Path, help="의뢰문을 담은 텍스트 파일")
    parser.add_argument("--model", choices=["sonnet55", "haiku55", "opus55"], default="sonnet55")
    parser.add_argument("--out", type=Path, required=True, help="결과를 저장할 폴더")
    parser.add_argument("--max-steps", type=int, default=12, help="계획 단계 수 상한")
    return parser.parse_args()


def write_outputs(out: Path, payload: dict) -> None:
    """보고서, DFXML, 계획, 단계 결과, 전체 결과 저장

    Args:
        out: 출력 폴더
        payload: 실행 결과
    """
    out.mkdir(parents=True, exist_ok=True)
    report = payload.get("report") or {}
    (out / "report.md").write_text(str(payload.get("answer_text") or ""), encoding="utf-8")
    if report.get("dfxml"):
        (out / "evidence.dfxml").write_text(str(report["dfxml"]), encoding="utf-8")
    plan = ["# 분석 전략\n", str(payload.get("strategy") or ""), "\n\n# 실행 계획\n"]
    for step in payload.get("plan_steps") or []:
        plan.append(f"\n## {step.get('index')}. {step.get('name')}\n- 목적: {step.get('purpose')}\n- 도구 서버: {step.get('mcp_server')}\n")
    (out / "plan.md").write_text("".join(plan), encoding="utf-8")
    steps = []
    for result in payload.get("task_results") or []:
        steps.append(f"\n\n## {result.get('task_id')} [{result.get('status')}] {result.get('elapsed_sec')}초\n\n{result.get('output') or ''}")
    (out / "steps.md").write_text("# 단계별 결과" + "".join(steps), encoding="utf-8")
    (out / "result.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


async def main() -> int:
    """분석 1회 실행

    Returns:
        종료 코드 (0 정상, 2 보고서 없음·한도 도달, 1 입력 오류)
    """
    args = parse_args()
    image = Path(args.image).expanduser().resolve()
    if not image.exists():
        print(f"[오류] 이미지 파일 없음: {image}", flush=True)
        return 1
    prompt = args.prompt_file.read_text(encoding="utf-8").strip() if args.prompt_file else args.prompt.strip()
    if not prompt:
        print("[오류] --prompt 또는 --prompt-file 로 사건 설명을 주어야 함", flush=True)
        return 1
    if "출처" not in prompt:
        prompt = f"{prompt} {SOURCE_RULE}"

    runner.DATASETS["custom"] = {"image": str(image), "prompt": prompt}
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.INFO))
    runner.install_usage_ledger()
    print(f"[시작] {image.name} · {args.model}", flush=True)
    started = time.time()
    try:
        payload = await runner.run_agent_condition(
            runner.MODELS[args.model], 1, max_steps=args.max_steps, dataset="custom",
        )
        payload["error"] = None
    except Exception as exc:
        payload = {
            "answer_text": "", "error": f"{type(exc).__name__}: {exc}",
            "limit_reached": runner.is_limit_message(str(exc)),
        }
    payload.update({
        "model": args.model, "prompt": prompt, "image": str(image),
        "llm_usage": runner.summarize_ledger(), "wall_clock": time.time() - started,
    })
    write_outputs(args.out, payload)

    answer = str(payload.get("answer_text") or "")
    minutes = payload["wall_clock"] / 60
    if payload.get("limit_reached"):
        print(f"[중단] 구독 사용 한도 도달 ({minutes:.0f}분). 한도가 풀린 뒤 다시 실행", flush=True)
        return 2
    if payload.get("error") or len(answer.strip()) < 500 or payload.get("report_synthesized") is False:
        print(f"[확인 필요] 보고서가 없거나 짧음 ({len(answer)}자, {minutes:.0f}분). 오류: {payload.get('error')}", flush=True)
        print(f"  단계 결과는 {args.out}/steps.md 에 있음", flush=True)
        return 2
    print(f"[완료] 보고서 {len(answer):,}자 · {minutes:.0f}분 → {args.out}/report.md", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
