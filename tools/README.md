# 승인된 대회 문제 이전

`import_contests.py`는 종료된 공개 대회 **2026 HEPC**와 **2026 ZOAC**만 가져오는 수동 운영 명령입니다.
공개 API나 웹 화면에 연결되지 않습니다. 입력은 운영자가 실제 대회 자료와 대조한 비공개 JSON과 원본 ZOJ ZIP입니다.

현재 API 컨테이너에 이 파일 하나만 복사해도 기존 서비스 모듈을 사용해 실행할 수 있습니다.
API 코드 변경·서비스 재시작은 필요하지 않습니다. 파일과 결과 JSON은 운영자만 읽을 수 있게 보관하세요.

```sh
PYTHONPATH=/srv python /tmp/import_contests.py --manifest /data/imports/contest-20261202/manifest.json > /tmp/import-plan.json
# 모든 검증 결과와 plan_sha256, 원본 문제/문제셋 순서를 확인합니다.
PYTHONPATH=/srv python /tmp/import_contests.py --manifest /data/imports/contest-20261202/manifest.json \
  --apply --expect-plan-sha256 <검토한-plan_sha256> > /tmp/import-result.json
```

매 실행은 Core SSO에서 지정한 운영자 UUID가 활성 서비스 마스터인지 조회하고,
각 ZIP을 임시 비공개 복사본으로 고정한 뒤 원본 SHA256과 실제 Core 패키지 검증을 모두 확인합니다.
`--apply`가 없으면 Problems DB·패키지 저장소·문제셋·감사 기록을 변경하지 않습니다.
실행 중 원본 ZIP을 수정하거나 원본 테스트를 줄여 검증을 통과시키지 마세요.

JSON 최상위 필드는 다음과 같습니다. 알 수 없는 필드는 거절합니다.

- `format`: `zoj-contest-import-v1`
- `operator_account_id`: Core에서 조회한 서비스 마스터 UUID
- `contests`: 정확히 HEPC `33c0009c-9219-4bb8-93ad-0b7dd092fe70`, ZOAC `755cab93-4cab-4926-9f71-09a237bde73f` 두 개

각 대회에는 `id`, 정확한 `title`, 시간대가 있는 과거 `ended_at`, `is_public: true`,
원본 `source_url`, `expected_problem_count`, `problems`를 지정합니다.
각 문제에는 UUID `id`, 원본 `code`, `title`, 연속된 `order`(1부터), 정수 `source_revision`,
절대 `package_path`, `package_sha256`, 원본 `source_url`, `expected_languages`,
`expected_score_mode`(`icpc`/`ioi`), `expected_testcases`를 지정합니다.
선택적인 `division_id`, `division_name`으로 분반을 보존합니다. 원본 링크의 쿼리는 지정한
분반과 일치하는 단일 `divisionId`만 허용합니다. 서로 다른 분반의 동일 문제 코드는 허용합니다.

대회별 선택 필드 `workbooks`에는 `{key, title, source_ids}`를 지정합니다.
`source_ids`는 포함할 대표 원본 문제 UUID를 문제셋 순서대로 나열한 목록입니다.
예를 들어 COSS 대표 문제를 MOSS 문제셋에서도 참조하면 같은 공개 문제 번호를 공유합니다.
대회 내 모든 원본 문제는 적어도 한 문제셋에 포함되어야 합니다. 생략하면 대회 전체 문제셋 하나를 만듭니다.
선택적인 `alias_of`는 원본 아카이브 내용까지 정확히 같은 경우에만 허용하며,
지문·제한이 다른 분반을 자동으로 합치는 용도로 사용하지 않습니다.

같은 출처는 한 공개 번호를 유지합니다. ZIP 타임스탬프·압축 방식 차이는 canonical manifest
내용 해시에서 제외하지만 지문·파일 내용·언어·점수·제한 변경은 충돌로 중단합니다.
명시적인 대표 선택으로 제외한 원본과 매핑은 별도의 원본 감사 JSON으로 보관하세요.

적용 직전 SQLite backup API로 WAL까지 포함한 비공개 `backups/*.sqlite3` 복사본을 만듭니다.
문제·정상 승인 기록·세트·배치 감사 기록은 하나의 SQL 트랜잭션으로 적용합니다.
기존 제출과 다른 문제는 수정하지 않습니다. 원본 ZIP은 비공개 패키지 저장소에 그대로 보관하고,
공개 지문의 기존 `ZOJ_META.note`에만 출처 링크를 추가합니다. 입력 설명·예제·기존 노트는 보존합니다.
실패 시 SQL 전체가 롤백되며, 미참조된 비공개 패키지 복사본만 남을 수 있습니다.
재실행은 원본과 기존 공개 내용이 같으면 백업·감사 행을 다시 만들지 않습니다.

## 기존 출처 이전

`tools.migrate_sources`는 문제집 DB의 현재 공개 문서와 기존 대회 이름 목록을 읽어 문제별로 출처와 기여자를 분리한다. 운영 중에는 문제집 배포 잠금을 먼저 확보한다. 각 실행은 접근이 제한된 새 디렉터리에 DB와 기존 출처 파일을 보관한다. 아래 경로 예시는 운영 환경의 비공개 백업 경로를 기준으로 한다.

```sh
python -m tools.migrate_sources --backup-dir "$BASE/rehearsal"
python -m tools.migrate_sources --backup-dir "$BASE/step1" --apply stage --expect "$PROJECTION"
python -m tools.migrate_sources --backup-dir "$BASE/step2" --apply compact --expect "$PROJECTION"
```

1. 먼저 복사본에서 이전과 재실행을 시험한다. 전체 개수와 언어별 출처, 라이선스, 기여자, 분류, 원문 보존 여부를 검토하고 마지막 재실행에서 변경 건수가 0인지 확인한다. 검토한 결과의 `projection` 값을 두 단계에서 모두 사용한다.
2. `stage`는 호환용 원문을 보존한 상태로 참조를 추가한다. 표준 스키마 변경 절차에 따라 실제로 추가된 테이블 4개와 외부 출처 색인 1개만 확인하여 배포 기록의 스키마 검증값을 갱신한다. 새 버전을 배포한 뒤 목록, 상세, 관리자 검토와 에디터 내보내기를 확인한다.
3. 현재 및 직전 배포 버전에서 모두 출처 참조를 읽을 수 있는지 확인한 뒤 `compact`를 실행한다. 원래 공개 문서와 참조를 통한 결과가 같은 경우에만 본문 속 중복 출처를 정리한다. 준비 중 원문·리비전이 바뀌면 중단하고 새 기준본으로 재검토한다.
4. 검증을 마친 기존 목록 파일은 비공개 백업 경로에 보관한다. 평상시 읽기 경로는 DB만 사용한다. 과거 리비전과 원본 ZIP은 변경하지 않는다. 문제가 발생하면 참조를 읽을 수 있는 직전 버전으로 전환하고 백업과 대조한다. 운영 중인 DB를 오래된 복사본으로 교체하면 이후 제출을 잃을 수 있다.

## 출처별 문제 분류

공개 카드와 지문은 기존 출처 및 기여자 원장을 계속 사용합니다. 관리용 문제 상세 응답의
`source_catalog.entries`에는 현재 승인본의 출처에 연결된 부문별 정보가 들어갑니다.
`source_catalog.evidence`에서 `archive`는 다른 문제집 수록, `reuse`는 다른 대회 사용,
`candidate`는 추가 확인이 필요한 단서입니다. 이 기록으로 원 출제 대회를 확정하지 않습니다.

- `source_series`와 `source_editions`에서 같은 대회의 연도와 연속된 두 해에 걸친 시즌을 묶습니다.
  연도가 없으면 빈 값으로 둡니다. 신규 출처를 등록할 때도 출처명에서 명확한 연도를 구분합니다.
- `source_sections`에는 시즌, 라운드, 부문, 대회 측 부문 ID, 유형과 근거 링크를 둡니다.
  `source_entries`에는 해당 부문의 문제 번호를 둡니다. ZOJ 대회 가져오기는 원본 부문을 모두 기록합니다.
- `source_ratings`의 수치는 수집 시점의 원 사이트 기준입니다. 단일 값이면 하한과 상한이 같습니다.
  ZOJ 및 solved.ac의 등급, 알고리즘 태그는 각 서비스의 기존 경로에서 조회합니다.
- `problem_source_catalog`는 현재 승인본과 같은 출처의 데이터만 결합합니다.
  전체 문제 수는 여러 부문에서 쓰인 한 문제를 한 번만 세도록 집계합니다.

```sql
SELECT series_id, series, year, end_year, COUNT(DISTINCT problem_id) AS problems
FROM problem_source_catalog
WHERE series_id IS NOT NULL
GROUP BY series_id, year, end_year ORDER BY series, year DESC;

SELECT DISTINCT problem_id, problem_title, problem_code
FROM problem_source_catalog
WHERE series_id = ? AND year = ? AND division = ?
ORDER BY problem_code, problem_id;
```

### 기존 자료 보강

운영자 전용 경로에서 실행합니다. 수집 자료와 공개 지문의 링크가 일치하는지 검증합니다.
같은 PDF를 여러 문제가 공유할 때는 에디터 원본 ID로 가져오기 기록을 대조합니다.
선택 입력인 ICPC 자료는 [대회 아카이브의 Kattis 연결 목록](https://icpc-contest-archive.github.io/contests/judge/kattis.html)입니다.
공식 [한국정보올림피아드 기출 자료](https://koi.or.kr/koi/), [CCC 자료](https://cemc.uwaterloo.ca/contests/past-contests),
[NCNA 자료](https://icpc-contest-archive.github.io/contests/contest/ncna-2025.html) 등으로 부문과 번호를 대조했습니다.

```sh
python -m tools.index_sources > publications.json
python -m tools.source_catalog_plan publications.json inventory.jsonl tasks.jsonl plu/source.json --icpc kattis.html > plan.json
python -m tools.index_sources --plan plan.json
# 계획과 시험 실행 결과를 검토한 뒤 동일한 파일과 출력된 해시를 사용합니다.
python -m tools.index_sources --plan plan.json --apply "$REVIEWED_SHA256" --backup "$NEW_PRIVATE_BACKUP_PATH"
```

시험 실행은 DB 사본에서 같은 계획을 두 번 적용해 중복 여부를 확인합니다.
적용 시 새 백업을 검증한 후 출처와 지문에 표시되는 출처 정보가 계획 당시와 일치할 때만
분류를 추가합니다. 기존 지문, 기여자, 판정과 문제 번호는 유지됩니다.
