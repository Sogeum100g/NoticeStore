# 제품 테스트와 앱-서버 E2E

PR마다 `.github/workflows/product-tests.yml`이 두 작업을 실행한다. 저장소 시크릿은 쓰지 않는다.

| 작업 | 내용 |
| --- | --- |
| 백엔드 테스트 | `backend/tests` 전체. 서버 API 경로와 [API 명세](../API_SPEC.md) 표 대조(`test_api_spec_routes.py`) 포함 |
| 앱-서버 E2E | 앱의 실제 API 코드가 실제 FastAPI·워커·PostgreSQL을 HTTPS로 호출 |

## 왜 필요한가

앱 위젯 테스트는 서버를 쓰지 않고, 백엔드 테스트는 앱 코드를 쓰지 않는다. 그래서 요청 필드 이름, 응답 키, 상태 코드, 경로 같은 앱-서버 계약은 지금까지 실제 기기에서만 확인할 수 있었다. 이 E2E는 그 계약을 PR마다 확인한다. 예를 들어 서버가 `/v1/notices` 응답의 `title`을 다른 이름으로 바꾸면 E2E가 실패한다.

## 실행

`backend/`에서 실행한다. Python 의존성(`requirements.txt`)과 Flutter가 필요하다.

```bash
cd backend

# PATH(또는 기본 설치 경로)의 initdb로 임시 PostgreSQL 클러스터를 만들어 실행
python -m e2e.run_app_server_e2e

# 이미 떠 있는 PostgreSQL에 일회용 DB를 만들어 실행 (CI 방식)
python -m e2e.run_app_server_e2e --admin-database-url postgresql://postgres:<pw>@127.0.0.1:5432/postgres

# 서버만 띄워 두고 IDE에서 Flutter 테스트를 직접 실행·디버깅
python -m e2e.run_app_server_e2e --serve
```

`clients/.env`가 없으면 `flutter test`가 asset을 찾지 못하므로 빈 파일이라도 만들어 둔다. E2E에 필요한 값은 테스트가 직접 주입한다.

실행기는 저장소 루트 `.env`를 읽지 않는다(`PYTHON_DOTENV_DISABLED=1`). 키·토큰·비밀번호 이름의 환경 변수도 서버 프로세스로 넘기지 않으므로 운영 DB, AI 키, Firebase 자격증명, Discord 웹훅이 E2E에 쓰이지 않는다. 일회용 DB는 성공·실패와 관계없이 삭제한다.

## 구성

```text
backend/e2e/
├── run_app_server_e2e.py   # 실행기: DB 준비 → 키·인증서 → API·워커 → flutter test → DB 확인 → 정리
├── boot.py                 # 외부 경계만 바꾼 뒤 실제 API(uvicorn TLS) 또는 worker.main() 실행
├── boundaries.py           # 바꾸는 외부 경계 정의
└── fixtures/notice_board.html
clients/e2e/server_journey_test.dart   # 앱 API 코드로 실행하는 여정
```

## 실제와 합성의 경계

| 구분 | 실제로 실행 | 합성으로 대체 |
| --- | --- | --- |
| 앱 | `AuthService`, `NoticeProvider`, `FavoriteService`, `SettingsProvider`의 요청·응답 처리 | Google 로그인 플러그인 채널, 보안 저장소·SharedPreferences(메모리) |
| 통신 | HTTPS(실행마다 만든 인증서만 신뢰) | - |
| 인증 | google-auth의 ID 토큰 서명·audience·issuer 검증, 서버 JWT | Google 공개키 URL → 실행마다 만든 키를 제공하는 로컬 주소 |
| API | FastAPI 라우터, URL 보안 검사(형식·포트·공인 IP) | 예약 도메인 `notice-board.e2e.test` 하나의 DNS 결과 |
| 워커 | 수집 대기열 점유·해제, 결정론적 추출, 원자적 저장, 등록 스냅샷 | 원본 후보 탐색(Playwright 관찰 + LLM 선택) → 픽스처 게시판 선택 결과와 응답 스냅샷 |
| DB | PostgreSQL + `database/init.sql` | - |

픽스처 호스트로 실제 HTTP 요청이 나가면 즉시 실패하도록 막아 두었다. 여정이 끝난 뒤 실행기가 DB를 직접 조회해 탈퇴 사용자 데이터 정리, 다른 사용자 보존, 성공한 `crawl_runs` 기록, LLM 미사용을 확인한다.

## 여정

1. Google 로그인으로 가입하고 프로필 조회
2. 닉네임과 전체 알림 설정 변경 → 프로필에 반영
3. 사이트 등록 → 워커 수집 완료까지 상태 폴링 → 픽스처 공지 5건이 피드에 표시
4. 구독 읽음 처리 → 새 소식 표시 해제
5. 구독별 알림 켜기 → 다시 불러와도 유지
6. 공지 숨기기 → 다시 불러와도 제외
7. 즐겨찾기 폴더 생성·하위 폴더·이름 변경·순서 변경, 공지 보관·해제, 한글·공백 키워드 추가·삭제, 폴더 삭제
8. 두 번째 사용자는 첫 사용자의 구독 상태(404)·피드·폴더를 볼 수 없음
9. 구독 해지 → 피드에서 제거
10. 회원 탈퇴 → 같은 JWT로 프로필 조회 불가

## 아직 확인하지 않는 것

- 화면(UI) 동작과 실제 기기. 기기 정보가 필요한 FCM 기기 등록·해제(`/v1/user/fcm-token`)와 푸시 수신
- 실제 외부 사이트 수집, Playwright 관찰, LLM 후보 선택·규칙 생성 (각각 `backend/tests`의 단위·회귀 테스트와 `scripts/validate_production_sites.py`가 담당)
- 신규 공지 수집 후 알림 outbox 발송
- 문의 등록·조회(`/v1/inquiries`): 앱 코드가 화면 위젯 안에 있어 API 코드만 따로 부를 수 없음
- 관리자 API
