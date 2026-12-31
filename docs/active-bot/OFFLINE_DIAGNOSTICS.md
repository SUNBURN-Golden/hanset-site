# 수집·공개 정보 운영 점검

모든 날짜는 KST 기준입니다. 다음 조회 명령은 로컬 자료만 사용합니다. 수집, 모델 호출, 스케줄 실행, 재시작, 배포는 하지 않습니다. 출력의 `state=ok`는 진단을 완료했다는 뜻입니다. 개별 상태와 경고를 함께 확인하세요.

## 모델 응답과 재시도

```bash
python3 -m hanset_active collect usage --day 2026-12-19 --json
python3 -m hanset_active collect retries --report --json
python3 -m hanset_active collect retries --report --review-ids --json
```

* **A01~A03** · `deepseek.py`, `ground.py`, `plan.py`, `web_extraction.py`에서 각 실패 호출에 주 사유 하나를 부여합니다. JSON 객체를 감싼 소문자 json 코드펜스 한 쌍만 제거합니다. 추가 설명, 중복 키, 불완전한 응답은 거절합니다. 문서와 인덱스가 일대일로 연결될 때만 잘못된 문서를 분리합니다. 한 문서 안에서는 일부 오류가 있으면 그 문서를 통째로 보류합니다. 대응 관계가 모호하면 기존의 한 단계 분할 규칙을 적용합니다. 인용 위치와 값 검증을 모두 통과해야 합니다.
* **A04** · 기본 DeepSeek 모드에서 같은 콘텐츠의 형식 오류는 2, 12, 48시간 뒤에 다시 시도하고 다음 실패부터 격리합니다. 근거 검증 실패는 12, 48시간 뒤에 재시도합니다. 두 오류가 번갈아 발생해도 연속 실패로 셉니다. 수집기가 기존 접근 규칙에 따라 새 해시를 얻거나 추출기 버전이 바뀌면 다시 평가합니다. 격리 중에도 내용 변경 확인을 위한 페이지 요청은 생길 수 있습니다.
* **A05~A06** · 제공자 상태는 기존 6시간 유효기간과 정상 수집 시 재평가 절차를 사용합니다. 기본 모드는 DeepSeek 단독입니다. 업장, 최종 URL, 권한이 바뀐 출처는 별도 검토 대상으로 분리합니다. 시간 경과나 내용 변경으로 출처 보류가 풀리지 않습니다. 원래의 정확한 연결이 다시 유효해지면 재평가합니다. 명시적으로 설정한 기존 복수 모델 모드의 수동 대상 동작은 유지했습니다.
* **A07** · `model_report.py`는 현재 대상과 상위 페이지 권한을 대조합니다. `dormant_review`에는 일회성 수동 입력도 포함될 수 있습니다. 삭제 권한을 의미하지 않습니다. `--review-ids`는 검토 대상별 해시를 추가합니다. 대상 해시는 inventory의 키와 같고 재시도 해시는 `plan.digest([identity(row), requested_url])`입니다. 원본 URL 및 업장 키는 출력하지 않습니다.
* **A08** · `usage`에서 날짜를 생략하면 전체 기간입니다. 상태 조회와 실제 추론을 분리하고, 분할 요청, 복구한 펜스, 보류한 문서, 토큰과 공급자가 보고한 비용을 집계합니다. `invalid_reasons`의 합은 `outcomes.model_invalid`와 같습니다. 기존 기록에서 알 수 없는 사유는 `unknown`입니다. 같은 기간의 신규 모델 추출 근거 대비 토큰은 운영 지표입니다. 개별 호출과 근거 간 비용 배분을 나타내지 않습니다. 누락 토큰이 있으면 완전한 비율은 null입니다.

`runtime.py`는 운영자가 변경을 적용한 뒤 수집기가 쓰기 모드로 열 때 새 열을 추가합니다. 조회 시에는 스키마를 변경하지 않습니다. 기존 일일 지표 및 비용 내보내기 형식을 유지합니다.

## 출처 검토와 공개 정보

**B01~B08**의 출처 초안과 승인 검증, 대기·충돌·동일값 집계는 [정책 점검 안내](POLICY_AUDIT.md)에 설명했습니다. 검토 초안만 별도 신규 파일을 만듭니다. 초안은 설치할 수 없으며 조회 명령이 근거나 승인을 생성하지 않습니다.

```bash
python3 -m hanset_active collect policy audit --dry-run
python3 -m hanset_active collect policy diagnose --dry-run
python3 -m hanset_active collect gaps --published --dist "$DIST" --json
python3 -m hanset_active collect inventory --json
python3 -m hanset_active collect inventory --previous "$PREVIOUS_JSON" --json
```

* **C01~C03, C06~C07** · `published_gaps.py`는 빌더의 공개 기준으로 가격과 일요일 표시를 다시 판정합니다. 원자료에 가격이 있어도 출처 연결과 공개 요건을 통과한 경우만 확인된 가격입니다. 요일을 추정하지 않습니다. 확인 후 76~90일은 재확인 임박, 90일 초과는 오래됨으로 분류합니다. `venues`에 우선순위, 차단 사유와 다음 검토 항목이 있습니다. `--dist`를 생략하면 HTML 대조만 생략합니다.
* `collector_official_urls`는 등록된 후보의 유무이고 `official_source_available`은 현재 소유권과 승인을 확인한 출처의 유무입니다. `collection_priority`는 매핑과 출처 검토를 통과한 업장 중 가격과 일요일 정보가 모두 미확인이면 0, 하나만 미확인이면 1입니다. 정기 일요일 휴무는 확인된 정보입니다. 우선 수집 대상이 아니면 null이며, 검토 순서인 `priority`와 별개입니다. 수집을 보류한 이유는 `blocking_reason`에서 확인하세요.
* **C04~C05** · `stored_coverage.py`는 공식 승인과 매핑이 일치하는 경우에만 저장된 하위 페이지 심사 후보와 최근 직접 근거를 셉니다. 하위 페이지에 상위 URL의 승인을 상속하지 않습니다. `held`는 검토 가능한 승인 대상이 없다는 의미입니다.
* **C08** · `target_inventory.py`는 전체 대상 목록을 해시로 비교합니다. 이전 결과를 비공개 JSON 파일로 보관한 경우에만 추가·제외·주소 변경을 진단합니다. 기록에 없는 제외 사유는 추정하지 않습니다.
* **D01~D02** · `gaps`의 `first_evidence_review`와 `unwatched_fields`는 최초 근거 검토와 기존 변경 감지의 사각지대를 구분합니다. 기초값 생성이나 정보 갱신은 없습니다.
* **D09** · `collect first-evidence [--json] [--out]`은 아직 공개되지 않은 필드의 최초 공식 관측을 읽기 전용 검토안으로 변환합니다. 사이트·수집 DB·Outbox·배포 실적에는 쓰지 않고, stdout은 `site_slug`/`stable_id`/`status`/`reason`만 노출하며 URL·값·업장 키·업장명은 `--out`의 비공개 산출물에만 남습니다. `auto_publish_to_site`는 항상 `false`이고 검토안은 배포 실적으로 집계하지 않습니다.

## 운영 상태와 발행

```bash
python3 -m hanset_active collect health --json
python3 -m hanset_active collect deployments --json
```

* **D03** · `tests/active_bot/test_collect_publish_release.py`는 임시 DB의 합성 근거, 내부 승격 및 별도 변경 감지 경로, 검토 요청, 임시 CSV와 콘텐츠, 릴리스 HTML을 검사합니다. 실제 배포 절차는 호출하지 않습니다.
* **D04, D08** · `ops_health.py`에서 발행 요청과 영수증을 대조합니다. 같은 시도를 한 번만 세며 서로 다른 시도에서 같은 변경을 발행한 경우를 표시합니다. 업로드 시작 기록과 완료 영수증은 릴리스 ID 및 매니페스트에 연결되어야 합니다. `uncertain` 상태에서는 운영자가 결과를 먼저 대조해야 합니다. 마지막 로컬 업로드와 자동 발행 기준의 파일 차이만으로 원격 배포 상태를 단정할 수 없습니다.
* **D05~D07** · `health`는 크론 항목, 스탬프, 체크포인트, Python·Node·모듈·브라우저 설치 여부, DB 스키마, 모델과 정책, 발행 상태를 한 번에 조회합니다. `unavailable`은 해당 항목을 읽을 수 없다는 의미입니다. 실행 시도와 성공을 구분합니다. 체크포인트는 요청·세대·기존 노출 여부를 읽어 검사하며 잠금 획득, 재개, 재발행은 하지 않습니다. `--root`로 별도 데이터 루트를 지정할 수 있습니다.
* DB 조회는 `diagnostic_db.py`에서 SQLite URI `mode=ro`와 `query_only`를 사용합니다. WAL이 없는 안정된 DB는 보조 파일 생성을 피하도록 읽고 변경 여부를 다시 검사합니다. 중간 상태나 제한 시간 초과는 진단 불가로 처리합니다.

## 사이트와 관리 자료

```bash
python3 site/build_site.py --release --out "$DIST"
python3 site/check_quality.py --dist "$DIST"
python3 site/check_mobile.py --dist "$DIST"
python3 -m hanset_active collect monthly --input "$APPROVED_CSV" --json
python3 -m hanset_active collect daemon-audit --queue "$QUEUE" --policy "$DAEMON_POLICY" --base "$BASE" --json
python3 -m hanset_active collect daemon-audit --queue "$QUEUE" --policy "$DAEMON_POLICY" --base "$BASE" \
    --baseline "$APPROVED_BASELINE" --stages "$STAGE_EVIDENCE" --retry-ticket --json
```

* **E01~E06** · 새 임시 출력 경로를 지정합니다. `check_quality.py`는 릴리스 오류와 원본 검토 사항을 분리합니다. 필수 입력 오류나 릴리스 오류는 종료 코드 1입니다. `check_mobile.py`는 로컬 파일만 연결해 360·390·1280 너비에서 홈과 Finder 일치, 필터와 뒤로 가기, 상세와 아카이브 잘림을 검사합니다. 실제 브라우저를 사용할 수 없으면 종료 코드 2입니다.
* **E07** · `review_reports.py`는 승인받은 비식별 CSV만 처리합니다. 열은 `date,channel,metric,value` 순서입니다. 허용 지표는 `CHANNELS`에 있습니다. 일별 합계와 월별 합계가 중복되면 거절합니다. 순사용자는 월별 합계만 받습니다.
* **E08** · `daemon-audit`는 보류 정책, 현재 단계와 기준 커밋, 누적 감리 기록, 이전 모델 설정과 충돌하는 작업 수를 대조합니다. 데몬이나 큐를 변경하지 않습니다. `--baseline`을 주면 운영자가 승인한 버전 지정 기준(v2)과 라이브 정책을 비교하고, `--stages`의 단계별 실행 증거(`stages.jsonl`)를 기준 모델·effort·결과·base/head·세션 분리·변경 집합에 맞춰 대조합니다. 증거가 없거나 모델·조건이 다르면 PASS가 아니라 `unknown`/불일치로 보고합니다. `--retry-ticket`을 켤 때만 과거 `1218a-01-` inbox 순위 진단을 포함합니다. 입력 스키마와 PASS 의미는 [데몬 감사 계약](DAEMON_AUDIT.md)을 참고하세요.

일반 테스트는 기본 전송 방식을 사용합니다. 로컬 TCP조차 허용되지 않는 격리 환경에서는 pytest에 `-p tests.unix_loopback`을 지정해 테스트용 서버와 클라이언트만 익명 파이프로 연결할 수 있습니다. 자식 프로세스의 강제 종료·재개 검사와 HTTP, SOCKS 검증은 유지됩니다. 별도 실브라우저 통합 검사는 실제 네트워크 네임스페이스와 Chromium이 필요합니다.
