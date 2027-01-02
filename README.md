# ZOJ Problems API

ZOJ Problems의 문제 공개 심사, 문제셋, 제출 이력, 커뮤니티를 제공하는 독립 FastAPI 서비스입니다. Problems SQLite 데이터베이스와 문제 패키지는 서비스 전용 볼륨에 저장합니다.

| 연동 서비스 | 역할 |
| --- | --- |
| Core Services | 공통 계정, 로그인 세션, Problems 전용 액세스 토큰과 채점 |
| Contest API | 기존 연동 모드의 패키지 검증과 채점 |
| Editor API | 검증을 마친 문제 패키지의 공개 요청과 심사 결과 조회 |
| Problems 웹 | 문제, 문제셋, 제출, 커뮤니티와 공개 심사 화면 |

## 운영 배포

운영 API와 웹은 [blue-green 배포 절차](deploy/bluegreen/README.md)를 사용합니다.
최초 설치 후에는 기존 Compose 교체 방식으로 public web을 다시 만들지 않습니다.
새 API를 준비하는 동안 채점 작업을 시작하지 않으며, 웹만 업데이트하면 기존 API와
진행 중인 채점은 유지합니다. 이전 버전과 정적 자산을 남겨 롤백과 열린 탭을 지원합니다.

## 실행

[.env.example](.env.example)을 `.env`로 복사하고 서비스 주소와 키를 입력합니다.

운영 VM에서는 `PROBLEMS_ENV=production`을 사용합니다. 운영 모드는 공통 SSO·Core Judge와
각각 다른 SSO·Judge·Editor·Core Admin 키, HTTPS 공개 주소가 없으면 시작하지 않습니다.
Contest의 계정 DB나 채점 큐로 우회하지 않습니다.

```sh
docker compose --env-file .env up -d --build
```

Compose의 `api`는 8073 포트를 사용합니다. 별도 프런트엔드 Compose 파일과 같은 프로젝트로
실행하면 웹 프록시는 `api:8073`으로 연결할 수 있습니다. Core Admin의 직접 API 호출은
`PROBLEMS_BIND_ADDRESS`를 VM의 사설망 IP로 지정하고 해당 IP의 8073 포트를 사용합니다.
SSO·Judge API는 Core VM의 사설망 `/api` 주소를 지정하고, Editor에는
`EDITOR_PROBLEMS_API_URL=http://<Problems 사설망 IP>:8073/api`와 같은 Editor 브리지 키를 등록합니다.
문제 지문과 분류 태그, 제출·그룹 DB, 지문 이미지 캐시와 작업 파일은 SSD의
`zoj-problems-data` 볼륨에 둡니다. 운영 환경의 원본 ZIP은 HDD의
`zoj-problems-archives` 볼륨을 `/data/packages`에 별도로 마운트합니다.
[전용 디스크 구성](deploy/archive-storage.md)에 따라 API와 작업 서버, 가져오기 도구에
두 볼륨을 모두 연결하고 백업에도 양쪽을 포함합니다. 아래 단일 볼륨 예시는 전용
디스크를 설정하지 않은 개발 환경에서만 사용합니다.
API의 상태 점검은 외부 서비스 장애로 재시작이 연쇄되지 않도록 이 서비스의 생존 여부만 확인합니다.

```sh
docker build -t zoj-problems-api .
docker run --rm --env-file .env -p 8073:8073 \
  --mount source=zoj-problems-data,target=/data zoj-problems-api
```

로컬에서 실행하려면 `.env`의 `PROBLEMS_DATA_DIR`을 쓰기 가능한 경로로 지정합니다.

```sh
python -m pip install -r requirements.txt
python -m uvicorn problems_service.main:app --env-file .env --host 0.0.0.0 --port 8073
```

`GET /api/health`에서 API 상태를 확인할 수 있습니다. 로컬 통합 환경에서는 동일한 VPN 호스트의 다른 포트를 쓰고 브라우저의 실제 Problems 웹 주소를 `PROBLEMS_SITE_ORIGIN`으로 등록합니다.

## 서비스 연결

- 독립 모드에서는 `PROBLEMS_CORE_JUDGE_API_URL`에 공용 Judge의 `/api` 주소, `PROBLEMS_CORE_JUDGE_TOKEN`에 Judge의 Problems 전용 키를 지정합니다. 패키지 검증과 신규 제출 실행이 Core Judge에서 처리됩니다. 공통 SSO도 함께 사용하면 새 공개 요청과 제출을 Contest 없이 처리할 수 있습니다.
- 이전 개발 환경의 기존 채점 모드에서는 `PROBLEMS_JUDGE_API`를 Contest 내부 API의 `/api` 주소로 지정하고 `PROBLEMS_JUDGE_TOKEN`을 Contest의 값과 맞춥니다. 운영 모드는 Core Judge를 필수로 사용합니다. 채점 모드를 전환하기 전에 작업 대기·처리 목록을 비웁니다. 기존 Contest에 이미 등록된 채점 작업은 원래 채점 API에서 마무리되므로, 마감할 때까지 해당 API를 사용할 수 있어야 합니다.
- `PROBLEMS_EDITOR_SECRET`에는 별도의 32자 이상 키를 설정합니다. Editor의 `EDITOR_PROBLEMS_BRIDGE_SECRET`을 같은 값으로, `EDITOR_PROBLEMS_API_URL`을 Problems의 `/api` 주소로 지정합니다.
- 공통 SSO 사용 시 `PROBLEMS_SSO_API_URL`과 Problems용 `PROBLEMS_SSO_CLIENT_SECRET`을 지정합니다. Problems 웹의 `/api/auth/general/problems-sso`, `/api/auth/general/problems-logout`, `/api/auth/general/problems-id`는 Problems 백엔드의 같은 경로에 연결합니다. 이 인증 프록시는 `Origin`과 `Cookie`를 전달합니다. 운영 HTTPS에서는 `PROBLEMS_SSO_COOKIE_DOMAIN=.zoj.kr`과 `PROBLEMS_SSO_COOKIE_SECURE=true`를 사용합니다.
- 이전 개발 환경의 기존 인증 모드에서는 `PROBLEMS_IDENTITY_API`를 Contest의 `/api` 주소로 두고 SSO 설정을 생략할 수 있습니다. 운영 모드는 공통 SSO를 필수로 사용합니다.
- 웹의 `/problems-api/*`를 Problems의 `/api/*`로 연결하고 `Authorization`을 전달합니다. 공용 로그인 쿠키는 인증 프록시에만 전달합니다. `PROBLEMS_PUBLIC_API`는 지문 이미지용 브라우저 접근 주소입니다. 별도 API 오리진을 쓰면 `PROBLEMS_CORS_ORIGINS`에 웹 오리진을 등록합니다.

## 공개와 채점

- 공개 문제 번호는 유지하고 변경본은 불변 `problem_revisions`에 보관합니다.
  지문·채점 패키지·지문 이미지 패키지의 해시를 별도로 저장하므로 채점 자료만
  바꿔도 과거 지문과 이미지가 유지됩니다. 공개 응답에는 `revision`, `revision_id`,
  `revision_created_at`이 포함됩니다.
- 제출 접수는 현재 문제 버전을 같은 쓰기 트랜잭션에서 읽고
  `submissions.problem_revision_id`로 고정합니다. 대기·채점 중 변경이 있어도
  원래 버전의 테스트·제한·점수와 분할 계획으로 끝까지 처리합니다.
  초기화 시 구형 행을 기존 버전으로 고정하며, 기존 작성기에서 NULL로 남긴
  제출도 관리자가 문제를 바꾸기 전에 고정합니다. 기존 문제셋·질문 연결은 유지합니다.
- 관리용 서비스 함수는 `revisions.update_statement`와
  `revisions.replace_validated_package`입니다. 호출자는 권한을 확인하고
  `expected_revision`, 관리자 ID와 변경 사유를 전달하며 최종 트랜잭션을 소유합니다.
  패키지 교체의 `validated`는 저장한 ZIP을 Core로 검증한 서버 결과여야 합니다.
  `preserve_statement=True`는 지문·번역·이미지를 유지하고 채점 자료를 교체합니다.
  이 함수들은 공개 수정 API나 자동 재채점 권한을 부여하지 않습니다.
- Editor와 동일하게 ZOJ 문제 패키지는 ZIP·전체 원본 자료 각각 2 GiB,
  개별 파일은 128 MiB까지 받습니다. 공개 전 Core의 패키지 검증을 거칩니다.
  일반 Polygon 가져오기의 16 GiB 원본 한도는 Editor 내부 가져오기 기능이며,
  Problems에 게시하는 ZOJ 패키지에는 적용하지 않습니다.
- 참가자 풀이 코드는 Editor의 임시 검증 코드와 같은 UTF-8 1 MiB 한도입니다.
  대형 파일 미리보기와 브라우저 직접 실행의 화면 보호 한도와 구분합니다.
- 큰 테스트 묶음은 Editor와 같은 고유 자료 SHA 기준 508 MiB씩 나눕니다.
  각 요청은 ZIP 512 MiB, 메타데이터 2 MiB 한도를 지킵니다. 원본 제출과
  `submission_batch_runs`의 순번·작업 ID·진행·결과는 같은 영속 DB에 남습니다.
  재시작이나 응답 유실 시 기존 작업을 조회하고, 없는 경우에만 같은 ID로
  재전송합니다. 단일 테스트와 공용 자료 자체가 508 MiB를 넘으면 나눌 수 없습니다.
- ICPC·IOI 모두 각 묶음의 전체 테스트를 실행하고, 모든 묶음이 끝난 뒤 원래
  테스트 순서로 판정을 합칩니다. IOI 부분 점수도 모든 테스트의 증거가 모인 후
  계산합니다. 컴파일 오류는 0점, 시스템 오류나 누락된 판정에는 점수를 주지 않습니다.
  기존에 시작한 단일 Core·Contest 요청은 원래 경로와 판정 방식으로 완료합니다.
- 공개 요청은 Editor가 서명한 `zoj-problem` v1 패키지와 소스 리비전에 연결합니다. 중복 요청은 같은 요청 상태를 돌려줍니다.
- 최초 공개 요청에서 대회 출처와 문제 제작 기여자를 함께 지정할 수 있습니다. 에디터가 ZOJ 대회 접근 권한을 확인한 후 대회 ID와 제목을 서명합니다. 외부 대회는 대회명과 선택한 원문 주소로 연결합니다. 직접 제작은 본인 기여자를 기본 등록하고, 대회 문제는 `credit_author=true`를 선택하면 등록합니다. 문제집 서버가 요청자의 SSO 계정을 확인합니다.
- 최초 신청에서 에디터는 `author_handles`와 `reviewer_handles`에 선택한 ZOJ 핸들을 역할별로 최대 50개씩 전송합니다. 에디터 API는 배열을 받고 문제집으로 보낼 때 쉼표로 연결해 서명합니다. 본인 제작 표시는 별도 `credit_author`로 처리합니다. 수정 요청에는 이 항목들을 보내지 않습니다.
- 에디터 공개 권한이 있는 사용자는 `GET /api/problems/{problem_id}/zoj-problems-contributors?prefix=al`, 관리자 콘텐츠 조회 권한이 있는 사용자는 `GET /api/admin/problems/published/contributors?prefix=al`에서 핸들 앞 두 글자 이상으로 ZOJ 회원을 찾을 수 있습니다. 결과는 최대 8개입니다. 검색 응답에는 계정 ID와 이메일이 포함되지 않습니다.
- 문제집은 신청 시 선택한 핸들을 SSO에서 일괄 확인합니다. 같은 사람이 문제 제작과 검수를 겸할 수 있습니다. 한 역할에 같은 계정을 두 번 등록하거나 확인할 수 없는 핸들을 보내면 신청을 거절합니다. 승인 후 출처·기여자 변경은 관리자 문제 관리에서 사유와 함께 저장합니다.
- 문제집 DB의 `problem_sources`에서 ZOJ 대회 ID 또는 외부 대회명과 URL을 기준으로 출처를 공유합니다. 카드와 지문은 이 출처를 따르며 문제별 카드 표시명, 원문, 라이선스와 번역을 지정할 수 있습니다. `problem_attributions`와 `problem_credits`에 해당 정보를 보관하고, 문서에서는 `attribution_id`로 참조합니다. 회원 기여자는 역할별로 같은 계정을 한 번만 등록합니다. 표시할 때 SSO에서 현재 핸들을 조회하며 장애 시 저장해 둔 핸들을 사용합니다.
- 에디터의 `GET /api/problems/{problem_id}/zoj-problems-sources?q=2027%20Cup`은 승인된 문제에 연결된 외부 출처를 최대 20개 반환합니다. ZOJ 대회는 에디터가 계정별로 확인한 대회 목록에서 선택합니다.
- 최초 공개 요청의 `source_path`에는 재사용할 외부 출처의 `source_id` 또는 새 대회의 개최 연도 `year`를 담을 수 있습니다. `entries`에 부문별 `stage`, `division`, `code`를 담고 ZOJ 대회는 `division_id`로 부문명을 검증합니다. 문제집이 기존 `source_editions`와 `source_sections`를 재사용하고 문제별 번호를 `source_entries`에 연결합니다. 승인된 문제만 출처별 모아보기와 검색에 노출됩니다.
- 관리자 출처 수정 API의 `attribution.catalog`을 생략하면 현재 분류를 유지합니다. 객체를 보내면 해당 문제의 연결만 변경하며 `null`이면 연결을 해제합니다. 외부 출처를 새로 등록하려면 `title`과 선택 사항인 `url`을 사용합니다. 부문만 수정해도 사유와 변경 전후를 리비전에 기록합니다.
- 수정본은 기준 리비전의 출처와 기여자를 유지합니다. 수정만으로 기여자가 교체되지 않습니다. 운영자가 출처나 기여자를 바꾸면 이전 리비전에 대한 수정 요청은 승인할 수 없습니다. 이전 리비전과 채점용 ZIP은 보존합니다.
- 공개 승인 후에는 문제집이 관리하는 최신 승인본을 기준으로 수정합니다. 문제집 또는 관리자 화면에서 ‘에디터에서 수정’을 누르면 해당 버전의 지문, 분류, 테스트와 원본 자료가 수정용 사본으로 열립니다.
- 수정 요청에는 에디터가 보관한 가져오기 유형(`base_kind=published` 또는 `managed`), 문제 번호, 승인 리비전이 서명에 포함됩니다. 이전 제작 프로젝트에서는 공개 문제 번호를 지정해 덮어쓸 수 없습니다. 승인본이 변경되면 최신 버전을 다시 열어야 합니다.
- 서비스 관리자의 심사 후 공개 문제 번호와 상세가 활성화됩니다. 비공개 테스트, 출제 코드, 비공개 첨부 자료는 공개 응답에서 제외합니다.
- 인증된 출제자는 `GET /api/me/publications`에서 자신이 Editor로 보낸 요청과 검토 의견을 확인합니다.
- 정답 비교기를 포함한 표준 입출력 문제를 지원합니다. 활성 테스트는 문제당 최대 1,000개이며 서브태스크 점수는 테스트 판정으로 계산합니다.
- Core에서 검증한 새 패키지는 언어별 기본 시간·메모리 제한과 자동 보정 적용 여부를 제공합니다. 기존 패키지는 저장된 명시 설정만 제공합니다.
- 제출과 결과는 Problems DB에 기록합니다. 채점기에 일시적으로 연결할 수 없으면 Problems 대기열에서 재시도합니다.
- 제출 번호 `submission_number`는 문제집 전체에서 1부터 접수 순서대로 부여합니다.
  전환 시 기존 제출은 접수 시각(`created_at`), 같은 시각이면 저장 순서(`rowid`)로 한 번만
  번호를 다시 매깁니다. 내부 ID, 채점 이력, 코드 공개 설정은 유지합니다.
  삭제된 번호는 재사용하지 않으며 재채점과 서비스 재시작에도 번호가 유지됩니다.
- `POST /api/problems/{id}/submissions`의 `code_public`은 명시적인 boolean이며 기본은
  비공개입니다. 이전 제출도 모두 비공개로 시작합니다. 코드 열람은 본인, 실제
  `problems.judge.view` 권한이 있는 운영자, 또는 해당 문제를 정답/만점으로 푼
  계정이 공개 제출을 읽을 때만 허용합니다. 만점은 각 제출의 고정 리비전 기준으로
  판단하며 시스템 오류·컴파일 오류나 진행 중 점수로 열람 권한을 얻지 않습니다.
  추가 boolean `code_public_only_when_accepted`도 기본 false입니다. true이면 해당
  제출 자체가 정답 또는 고정 리비전 만점일 때만 타인에게 공개하며, 독자의 정답
  요건도 유지합니다. 기존 공개 여부는 바꾸지 않고 공유 메타데이터에만 저장합니다.
  요청의 `(code_public, code_public_only_when_accepted)`는 비공개 `(false,false)`,
  공개 `(true,false)`, 정답 후 공개 `(false,true)`로 전송합니다. 조건부 공개는
  전송과 저장 모두 이전 `code_public` 플래그를 false로 남기므로, 이전 API로
  롤백해도 조건을 모르는 구버전이 해당 코드를 공개하지 않습니다. 새 응답의
  `code_public=true`는 두 종류의 공개 선택을 모두 나타냅니다.
- `PUT /api/submissions/{submission_id}/sharing`으로 제출자 본인이 제출 한 건의
  코드 공개 범위를 변경할 수 있습니다. 목록의 내부 `id`를 사용하며 위의 두 boolean을
  모두 보냅니다. 응답은 변경된 `code_public`과 `code_public_only_when_accepted`입니다.
  원본 코드, 판정, 제출 번호와 이후 제출의 기본 설정은 바뀌지 않습니다.
  다른 사람의 제출과 존재하지 않는 제출은 모두 404를 반환합니다.
- 운영자는 `GET /api/problems/{problem_id}/rejudge-preview`에서 `language=cpp17` 또는
  `language_family=cpp`로 일괄 재채점 범위를 지정합니다. 생략하면 모든 언어를 포함합니다.
  `available_languages`는 이 문제에 제출된 언어 목록이며, 대상 및 제외 건수는 선택 범위에 한정됩니다.
  `POST /api/problems/{problem_id}/rejudge`에 같은 언어 조건과 `expected_revision`,
  `expected_selection`, `reason`을 보냅니다. 대상이나 범위가 바뀌면 다시 확인해야 합니다.
- `GET /api/public/rejudges`는 공개 제출이 있는 재채점 요청을 최근순으로 반환합니다.
  `problem_id`, `limit`, `offset`으로 조회하며 각 요청의 사유, 대상 문제와 버전,
  공개 제출 수 및 변경·진행·실패·건너뜀 건수를 제공합니다. 요청 사유는 공개되므로
  개인정보나 비공개 테스트 정보를 적지 않습니다.
- `GET /api/public/rejudges/{request_id}`는 해당 회차의 제출 번호, 공개 핸들,
  언어, 이전 문제 버전, 전후 판정과 점수를 제출 번호 내림차순으로 반환합니다. `changed_only=true`로
  완료된 판정이나 점수가 바뀐 기록만 선택할 수 있습니다. `limit`과 `offset`을 지원합니다.
  공개 제출과 동일한 노출 기준을 적용하고 코드, 비공개 채점 자료와 실행자 정보는 제외합니다.
- 공개 문제의 전체 제출 메타데이터는 `GET /api/public/submissions`에서 조회합니다.
  `problem_id`, `submission_id`, `submission_number`, `handle`, `language`, `language_family`, `status` 필터와
  `limit`·`offset`을 지원합니다. `submission_id`는 기존 내부 UUID 또는 표시 번호를
  받으며, 표시 번호만으로도 공개 제출을 최대 한 건까지 조회할 수 있습니다.
  언어 묶음은 `c`, `cpp`, `python`, `java`, `kotlin`, `javascript`, `typescript`,
  `csharp`, `go`, `rust`이며 Python에는 CPython·PyPy와 이전 `python3` 기록이
  포함됩니다. 묶음과 개별 언어를 함께 지정하면 둘을 모두 만족해야 합니다.
  시스템 오류 기록은 계속 표시하지만 `status=system_error` 필터는 받지 않습니다.
- 문제 안의 제출 목록 `GET /api/problems/{id}/submissions`는 로그인이 필요합니다.
  `scope=mine|all`, 아이디·언어·결과·표시 번호와 페이지 필터를 지원합니다.
  목록은 소스·테스트 수량·채점 증거를 포함하지 않고 공개 여부와
  `is_own`, `can_view_source`, `source_access_reason`을 반환합니다.
  `GET /api/submissions/{id}`는 매 요청마다 열람 권한을 확인하며 권한 없으면 403,
  없는 제출이면 404를 반환합니다. 타인에게 원본 컴파일 로그나 과거 판정 이력은
  전달하지 않습니다. 로그인한 응답과 코드에는 `private, no-store`를 적용합니다.
  모든 제출 응답의 `source_length_bytes`는 원문 UTF-8 바이트 수이며, 목록에는
  원문 대신 길이만 제공합니다. 문제별·내 제출·코드 열람 응답에도 선택적인
  `estimated_start_seconds`, `estimate_reason`으로 채점 시작 대기 예측을 제공합니다.
- 문제 목록·상세·탐색·문제셋의 문제에는 선택적 사용자 인증으로
  `my_status`(미제출·진행 중·오답·정답), `has_solved`, `my_score`를 제공합니다.
  과거 최고 점수의 분모 `my_score_max`와 현재 문제의 총점 `max_score`를 구분하여
  리비전 변경으로 과거 점수를 재계산하지 않습니다. 익명 응답의 `my_status`는
  null이며 잘못된 사용자 토큰을 조용히 익명으로 전환하지 않습니다.
- 채점 시작 예상 시간은 Core의 현재 대기열 순서와 가용 슬롯, 최근 30분 동안 측정한 실행 시간으로 계산합니다. 연결 불가, 배정 일시 정지, 데이터 부족 상태에서는 예상 시간 없이 현재 상태를 표시합니다.

## 문제 탐색과 그룹

- `GET /api/problems`에서 제목·번호 검색과 최신·인기·오답 많은 순 정렬을 제공합니다. 시도·정답 인원은 계정별로 한 번만 세고, 제출 정답률은 채점 결과가 나온 제출을 기준으로 계산합니다. 대기·진행 중인 제출과 컴파일·시스템 오류는 집계에서 제외합니다.
- `attempted_asc`, `attempted_desc`는 전체 기간의 시도 인원 순서이고,
  `solve_rate_asc`, `solve_rate_desc`는 정답 인원/시도 인원 순서입니다.
  시도 인원이 0명이면 정답 비율이 없으므로 어느 방향에서도 마지막에 표시합니다.
- 커뮤니티 글의 `category=general|question`은 유지합니다. 질문에는 추가로
  `question_type=question|statement_error|judge_error|translation_error|other`를
  지정할 수 있으며 생략한 질문과 기존 질문은 `question` 유형으로 읽습니다.
  질문 유형은 목록 필터에도 사용할 수 있고 일반 글에서는 지정할 수 없습니다.
- 커뮤니티 관리자는 `PUT /api/community/posts/{post_id}/question-status`로 문제 질문의
  `question_status`를 `in_progress`(해결중), `resolved`(해결 완료), `null`(표시 없음)로 설정합니다.
  연결된 문제에 질문 작성자를 기여자로 표시하려면 `question_credit`에 `data`, `statement`,
  `translation`, `judge`, `improvement` 중 하나를 함께 보냅니다. 생략하면 기존 기여를 유지하고
  `null`이면 해제합니다. 공개 문제 상세의 `contributors`에는 공개된 질문의 기여만
  `kind`와 `handle` 조합별로 한 번씩 표시됩니다.
- `GET /api/problems/{id}/records`는 실행 시간·메모리·코드 길이별로 계정당 최고 제출을 조회합니다. 점수제 문제는 점수를 우선 비교합니다.
- `GET /api/discovery`는 지정 기간의 제출 수와 정답 외 제출 수로 문제를 찾습니다. 인기 문제셋은 즐겨찾기 수와 최근 수록 문제 제출을 반영합니다.
- 그룹 초대는 SSO 아이디나 이메일로 찾은 계정의 그룹 초대함에 등록합니다. 그룹별 문제셋·진행 현황·게시판은 그룹 공개 설정과 멤버 권한에 따라 제공됩니다.
- 그룹 관리자는 문제셋에 연결된 연습 일정을 여러 개 생성할 수 있습니다. 순위표에는 연습 시작과 가입 시각 중 늦은 시점부터 종료 전까지의 유효 제출을 집계합니다.

## 테스트

문제 관리의 private 경로는 `/api/internal/core-admin/problems`입니다. 별도의 Core
브리지 키와 실제 관리자 SSO 세션·동일한 actor 헤더를 모두 요구하며 매 요청마다
Core에서 권한을 다시 확인합니다. 지문 조회·수정, 채점 자료 조회·수정, 재채점 권한은
서로 조회 권한을 부여하지 않습니다. 수정 권한만 있으면 최소 대상 lookup과 본인이
만든 검증 요청의 상태만 보며 테스트 수량과 원문·파일은 조회할 수 없습니다.

패키지 변경은 JSON proposal 생성 → raw ZIP/파일 전송 → 비동기 Core 검증 → 변경
확인 → 예상 버전과 변경 사유로 적용하는 순서입니다. ZIP 2 GiB, 개별·출력 파일
128 MiB, proposal 파일 합계 2 GiB 한도를 지킵니다. 검증 작업과 파일 해시는 DB에
보관하고 작업자 재시작 시 복구합니다. 검증 성공 전에 공개본을 변경하지 않습니다.

관리자의 기본 패키지 다운로드는 현재 지문·이미지·테스트·제한을 반영한 Editor
가져오기용 ZIP입니다. Editor snapshot이 없는 기존 패키지도 새 snapshot을 만들고,
수정본은 `verified=false`로 표시합니다. `original=true`는 보관한 원본 ZIP입니다.
비공개 테스트는 SHA ID로만 조회하고 미리보기는 256 KiB로 제한합니다.

재채점은 현재 언어 카탈로그 ID와 전체 다이제스트가 같은 제출에만 적용합니다.
이전 환경의 제출은 원본 언어 ID·소스·판정·시각을 보존하며 새 런타임으로
재채점하지 않습니다. 조회 응답의 `legacy_language`, `rejudge_allowed`,
`rejudge_unavailable_reason`으로 이를 구분하고, 일괄 재채점 접수의
`skipped_legacy`·`legacy_skip_reason`으로 제외된 이전 기록을 확인합니다.
이 자격은 일반 권한·진행 상태 검사와 함께 적용합니다. 이전 소스를 새 허용
언어로 제출하면 원본 기록을 바꾸는 대신 별도의 새 제출이 생성됩니다.

수동 재채점은 `POST /{problem_id}/rejudge`에 현재 `expected_revision`과 사유를
보내고 `GET /{problem_id}/rejudge/{request_id}`로 상태를 확인합니다. 새 버전보다
오래된 제출만 대상으로 고정하며 진행 중인 구버전 실행은 먼저 완료합니다.
새 실행 ID와 요청한 관리자를 기록하고 기존 판정·점수·Core 작업 ID·분할 결과는
불변 `submission_attempts`/`submission_attempt_batches`에 보관합니다. 공개 제출
번호·제출자·코드·최초 제출 시각은 바꾸지 않고 기존 통계에 제출을 중복 추가하지
않습니다. 원래 제출자는 자신의 제출 상세에서 `previous_results`를 확인합니다.
일반 제출을 위한 대기 용량을 유지하도록 재채점은 동시에 최대 4개만 시작합니다.
재채점 조회 권한은 새로 부여하지 않으며 실행 권한만 있으면 본인이 만든 요청의
처리 상태만 볼 수 있습니다. 테스트 변경 시 재채점은 자동 실행하지 않습니다.

```sh
python -m pip install -r requirements.txt pytest
python -m pytest -q
```

Contest와 실제 채점·공개 연동을 검증하는 테스트는 Contest 백엔드 레포에 있습니다. 이 저장소의 테스트는 공통 SSO 연동, 커뮤니티 권한, 문제셋 공개 조건을 독립적으로 검증합니다.

### 개인 풀이 데이터

북마크와 커뮤니티 글·댓글은 `problems.sqlite3`에 저장한다. 커뮤니티 목록의
`scope=mine`, `scope=commented`는 인증된 계정의 글과 댓글을 단 글을 조회한다.

워커가 같은 영구 볼륨의 `practice.sqlite3`를 초기화한다. 백업과 복구에 두 DB를
모두 포함한다. WAL 사용 중에는 SQLite backup API를 사용한다. 초안 저장은
채점 큐와 별도의 쓰기 잠금을 쓰며, 제출이나 공개 코드 조회에 포함되지 않는다.
`/problems/{id}/draft`는 계정·문제별 최신 초안(UTF-8 1 MiB까지)을,
`/me/practice-settings`는 계정별 풀이 설정을 저장한다. GET 응답의 revision을
PUT 시 함께 보낸다. 다른 기기의 새 버전과 충돌하면 409를 반환한다.
