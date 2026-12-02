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
