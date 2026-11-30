# 포렌식 에이전트 비교 실험 실행 키트

범용 에이전트(plain)와 제안 시스템(agent, 계층형 멀티 에이전트)을 같은 사건·같은 MCP 도구로 실행해 정답률을 비교한다.
모델 호출은 모두 본인 컴퓨터의 Claude Code CLI를 헤드리스(`claude -p`)로 부르며, **본인 Claude 구독 로그인**을 쓴다. API 키는 필요 없고, 있어도 쓰지 않는다.

받기: `git clone -b develop https://github.com/2026-cnu-capstone/agent.git`

## 준비물

- macOS 또는 Linux, 디스크 여유 15GB
- [uv](https://docs.astral.sh/uv/) (Python 3.11은 uv가 받아 온다)
- Claude Code CLI. 터미널에서 `claude`를 한 번 실행해 `/login`으로 구독 계정에 로그인
- C 컴파일러(macOS는 `xcode-select --install`). pst-mcp의 libpff 빌드에 필요

## 1. 데이터셋 넣기

NIST CFReDS(https://cfreds.nist.gov) 공개 이미지를 내려받아 아래 위치에 그대로 둔다. 폴더·파일 이름이 정확히 같아야 한다.

```
evaluation/experiment/local_dataset/
  CFReDS_Hacking_case/4Dell_Latitude_CPi.E01, .E02          (Hacking Case, 약 1GB)
  CFReDS_Data_Leakage_case/cfreds_2015_data_leakage_pc.E01~E04  (Data Leakage Case의 PC 이미지, 약 7.3GB)
  CFReDS_Forensic_image_test/2020JimmyWilson.E01            (약 300MB)
```

필요한 사건만 넣어도 된다. 폴더에는 이미지 파일만 둔다(다른 파일은 범용 조건이 읽을 수 있다). 정확한 파일 목록과 SHA-256은 `datasets.sha256`에 있다.

## 2. 설치와 점검

```
runkit/setup.sh            # MCP 서버 받기, 의존성 설치, MCP 경로 설정, 로그인·MCP 연결 점검
runkit/setup.sh --verify   # 데이터셋 해시까지 대조
```

MCP 서버(dissect-mcp, pst-mcp)는 별도 저장소에서 `runkit/mcp-servers/` 아래로 받아 온다. 마지막 줄에 "준비 완료"가 나오면 된다. `[필요]` 줄이 있으면 그 안내대로 고친 뒤 다시 실행한다.

## 3. 실행

```
runkit/run.sh --dataset forensic --model sonnet55 --reps 1   # 가장 작은 사건으로 한 번 돌려 보기
runkit/run.sh --dataset hacking --model sonnet55 --reps 3    # 범용·제안 각 3회
runkit/run.sh status                                          # 진행 상황과 결과 표
runkit/run.sh stop                                            # 진행 중인 1건을 마치고 멈춤
```

- 기본은 백그라운드 실행이라 터미널을 닫아도 계속 돈다. 화면에서 보려면 `--fg`.
- `--arch plain` 또는 `--arch agent`로 한쪽만 돌릴 수 있다. `--model`은 `sonnet55`, `haiku55`, `opus55`.
- 회차마다 범용 → 제안 순서로 하나씩 실행한다. 이미 결과가 있는 회차는 건너뛴다.
- **구독 사용 한도**에 닿으면 그 회차를 무효로 두고 정지한다. 한도가 풀린 뒤 같은 명령을 다시 주면 이어서 돈다. 제안 시스템은 모델 호출이 많아 한 회차에 사용량을 크게 쓴다.
- 텔레그램 알림을 받으려면 실행 전에 `export TELEGRAM_BOT_TOKEN=... TELEGRAM_CHAT_ID=...`.

## 내 디스크 이미지 분석하기

공개 실습 이미지가 아닌 임의의 이미지는 `analyze.sh`로 분석한다. 제안 시스템을 한 번 실행해 보고서를 저장하며, 전략·계획 승인은 자동으로 진행한다.

```
runkit/analyze.sh --image /경로/이미지.E01 --prompt "사건 설명과 확인할 항목"
runkit/analyze.sh --image /경로/이미지.E01 --prompt-file 의뢰문.txt --model haiku55 --max-steps 3 --name test
runkit/analyze.sh status [이름]
```

결과는 `analysis_out/<이름>/`에 저장된다: `report.md`(보고서), `plan.md`(전략·계획), `steps.md`(단계별 결과), `evidence.dfxml`, `result.json`, `run.log`, `extracted/`(분석 중 이미지에서 꺼낸 파일).

- 지원 형식은 Dissect가 여는 형식(E01, raw, VMDK, VHD, VHDX, QCOW2)이며, Windows 이미지로 개발·시험했다.
- 도구가 이미지에서 읽은 내용이 Claude로 전송된다. 개인정보나 기밀이 든 이미지는 외부 전송이 허용되는지 먼저 확인한다.

## 결과

- 실행 결과: `evaluation/experiment/runs/*.json` (보고서 전문은 `answer_text`)
- 무효 실행: `evaluation/experiment/blocked/` (구독 한도, 빈 계획, 500자 미만 보고서)
- 실행 로그: `evaluation/experiment/logs/`
- 표로 보기: `.venv/bin/python runkit/summary.py --all`

정답률은 사건별 공식 정답(`gt_*.json`)과 보고서의 키워드 일치로 채점한다(부분 일치 0.5).

## 조건

| 항목 | 범용(plain) | 제안(agent) |
|---|---|---|
| 실행 방식 | Claude Code 단일 세션, MCP 도구 직접 사용 | 관리·하위·보고서 에이전트, 모델은 텍스트만 생성하고 도구 실행은 엔진이 수행 |
| 제한 | 200턴, 2시간 | 6시간 |
| 보고서 양식 | 5항목 양식(kform) 지시 | 같은 양식 |
| 경량 모델 | 없음 | claude-haiku-5-5 (출력 요약용) |

원 실험의 코드 판은 `runkit/VERSION.txt`에 있다(기준 커밋과 최종 시스템 변경분의 해시).

## 알아 둘 점

- 범용 조건은 본인 Claude Code의 전역 설정(`~/.claude/CLAUDE.md`, 훅, 스킬)의 영향을 받는다. 다른 MCP 서버는 차단되지만 전역 지침은 그대로 읽히므로, 비교가 중요하면 실행 동안 전역 CLAUDE.md를 비워 둔다.
- Claude Code CLI 버전이 다르면 범용 조건의 동작이 달라질 수 있다. 결과를 합칠 때는 `claude --version`을 함께 적어 둔다.
- 결과를 원 실험과 합쳐 쓰려면 `runs/` 폴더와 `runkit/VERSION.txt`를 함께 보낸다.
