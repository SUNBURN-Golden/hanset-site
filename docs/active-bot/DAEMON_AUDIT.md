# 데몬 감사(daemon-audit) 전달 계약

`daemon-audit`는 외부 데몬이 소유한 큐 스냅샷과 별도 입력(승인 기준·단계별 실행 증거)을 읽기 전용으로 대조합니다. 데몬을 재개하거나, 큐를 변경하거나, 자동 병합하지 않습니다. 이 문서는 데몬 측이 감사가 정확한 PASS를 낼 수 있도록 써야 하는 두 입력 파일의 스키마와 의미를 정합니다.

## 입력 구분

| 입력 | 필수 | 의미 |
|---|---|---|
| `--queue` | 예 | 큐 스냅샷 디렉터리(`status.json`, `inbox/`, `running/`, `done/`, `failed/`, `audits/`, `worktrees/`) |
| `--policy` | 예 | 운영 중인 `policy.json`. 운영자가 승인한 기준이 아니라 **실제 적용 중인 정책** |
| `--base` | 예 | 기준 체크아웃 커밋(7~40자리 hex) |
| `--baseline` | 아니요 | **운영자가 승인한 버전 지정 기준**(아래 v2 스키마). `--policy`와 다른 입력으로 취급하며, 실제 파일을 기준으로 복사해 drift를 숨기는 것을 금지하기 위해 `--policy`와 같은 경로면 거부합니다 |
| `--stages` | 아니요 | 단계별 실행 증거(`.jsonl`). 생략 시 기본값 `$QUEUE/stages.jsonl`. 명시하면 반드시 존재해야 하고, 기본값이 없으면 증거 없음(전 단계 `unknown`)으로 처리합니다 |
| `--retry-ticket` | 아니요 | 과거 태스크 파일명 `1218a-01-`에 의존하는 레거시 inbox 순위 진단만 별도로 켭니다(기본 꺼짐) |

`--baseline`이 없으면 현재와 동일하게 2026-12-20 고정 스냅샷(`EXPECTED`)과의 필드 단위 drift를 보고합니다. `--baseline`이 있으면 라이브 정책을 승인 기준과 비교하고, 스냅샷과의 차이는 `baseline_vs_snapshot`으로만 안내합니다.

## 승인 기준 스키마(v2)

파일 이름 예: `daemon-policy-baseline.v2.json`.

```json
{
  "baseline_version": 2,
  "reviewed_at": "2027-01-01",
  "hold": true,
  "stages": {
    "design":        {"model": "gpt-6.3-astra", "effort": "max"},
    "writing":       {"model": "gpt-6.3-astra", "effort": "max"},
    "design-review": {"model": "gpt-6.3-astra", "effort": "max"},
    "build-review":  {"model": "gpt-6.3-astra", "effort": "max"},
    "audit":         {"model": "gpt-6.3-astra", "effort": "max"}
  },
  "audit_every_merged_prs": 10
}
```

- `baseline_version`은 반드시 `2`. `stages`의 키는 다섯 정규 역할 별칭(`design`, `writing`, `design-review`, `build-review`, `audit`)입니다.
- `model`은 **실제 모델 ID**, `effort`는 **불투명한 문자열**(값을 그대로 비교, 열거형 검증 없음)입니다. 역할 별칭·모델 ID·effort·결과 상태를 섞지 않습니다.
- `hold`는 단계 설정과 **독립적으로** 비교됩니다.

## 단계별 실행 증거 스키마(`stages.jsonl`)

한 줄에 JSON 객체 하나씩, 완료된 단계 시도마다 한 레코드(append-only). 기본 경로 `$QUEUE/stages.jsonl`.

```json
{"task":"1229b-02","stage":"writing","session":"s-7f3a","model":"gpt-6.3-astra",
 "effort":"max","result":"pass","base":"<40hex>","head":"<40hex>",
 "change_set":"<digest>","finished_at":"2027-01-01T01:02:03+09:00",
 "retry_of":null,"failure_reason":null}
```

- `task`는 `status.active.id`와 일치해야 합니다.
- **재시도/반복 계약**: 종료된 작업의 재시도나 반복은 같은 `task` id를 재사용해야 이전 `(task, stage)` 기록이 감사에 남습니다. `retry_of`는 정보용일 뿐 재시도 판정 근거로 믿지 않습니다.
- `stage`는 위 다섯 정규 별칭 중 하나입니다.
- `result`는 제한된 어휘만 사용합니다: `pass`(진짜 완료만), `fail`, `timeout`, `skipped_required_test`, `commit_changed`, `provider_unavailable`, `model_mismatch`. `pass`가 아니면 PASS가 아닙니다.
- `failure_reason`은 같은 제한된 사유 코드 또는 `null`이며 자유 텍스트·원시 로그가 아닙니다. 재시도 조건 변경 비교에만 읽고 보고서에 되울리지 않습니다.
- `base`/`head`/`change_set`은 "동일 base/head 및 변경 집합"의 증거입니다. 판독기는 허용된 필드만 읽고 그 외 필드는 무시합니다(지시문·키·원시 로그 수집 금지).

## 세션 분리와 변경 집합

- 앵커는 `writing`입니다. 각 검토 단계(`design-review`, `build-review`, `audit`)는 `writing`과 **다른 `session`**이고 `finished_at`이 `writing.finished_at`보다 빠르지 않아야 합니다.
- 검토 단계의 `change_set`은 `writing.change_set`과 같아야 합니다.
- `design`은 단계 간 세션/변경 집합 요구가 없습니다.

## PASS 의미(검증 사다리)

활성 작업과 각 정규 단계에 대해 최신 레코드(같은 `(task, stage)` 중 `finished_at`이 가장 늦은 것)만 판정합니다.

```
레코드 없음/손상                                  -> unknown
record.model != 기준.model                        -> model_mismatch
record.effort != 기준.effort                      -> effort_mismatch
record.result != 'pass'                           -> failed:<result>
record.head != 작업트리 HEAD SHA                   -> head_mismatch   (현재 HEAD에서만 PASS)
record.base가 --base로 시작하지 않음               -> base_mismatch
검토 단계인데 세션 미분리 또는 writing보다 이른 종료 -> session_not_split
검토 단계인데 change_set 불일치                    -> change_set_mismatch
같은 (task, stage)에 이전 기록이 있고 조건 미변경   -> retry_unchanged
그 외                                              -> verified
```

`verified`만 PASS입니다. 모델이 다르거나 증거가 없으면 어떤 단계도 PASS가 아닙니다. `status.active`가 없거나 잘못되면 `stage_verification`은 빈 객체이고 `verified_stages`/`unverified_stages`는 0입니다.

손상된 줄(JSON 파싱 실패·비dict·`task`/`stage` 누락 등)은 조용히 건너뛰지 않습니다. 귀속 가능한 손상 줄은 해당 `(task, stage)`를, 귀속 불가능한 줄은 파일 내 그 시점 이전의 모든 단계를 `unknown`으로 만들어, 마지막 줄이 잘린 부분 기록(데몬 중간 종료)이 이전 pass를 '최신'으로 남기지 못하게 합니다.

## 재시도 규칙

같은 `(task, stage)`의 모든 기록을 `finished_at`(이후 파일 순서)로 정렬합니다. 최신 기록이 `pass`이고 **이전 기록이 하나라도 있으면**(이전 결과가 `pass`든 실패든 무관) 최신 기록은 `base`, `head`, `model`, `effort`, `failure_reason` 중 하나라도 직전 기록과 달라진 경우에만 `verified`입니다. 모두 같으면 `retry_unchanged`(PASS 아님)입니다.

이 규칙은 데몬이 `retry_of`를 채우는 데 의존하지 않습니다. 단, **반복이 새 `task` id를 부여받으면** 새 작업과 구분할 수 없어 감사가 잡지 못합니다. 반복에는 반드시 같은 `task` id를 재사용하세요.

## 읽기 전용·비밀값 규칙

- 감사는 `--queue`, `--policy`, `--baseline`, `--stages`를 바이트 단위로 변경하지 않습니다.
- 보고서에는 `model`/`effort` 문자열, 제한된 `result` 코드, 파생 불리언만 나옵니다. `session`, `base`, `head`, `change_set`, `failure_reason`, `retry_of`는 **절대 되울리지 않습니다**. 태스크 지시문, API 키, 큐 경로, 원시 로그도 출력하지 않습니다.
