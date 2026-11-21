<p align="center">
  <img src="./clients/assets/images/pigeon_cutout.png" width="112" alt="공지저장소 로고">
</p>

<h1 align="center">공지저장소 (NoticeStore)</h1>

<p align="center"><strong>흩어진 공지를 한곳에 모으고, 새 소식을 놓치지 않게 하는 개인용 정보 구독 서비스</strong></p>

<p align="center">
  <a href="https://flutter.dev/"><img src="https://img.shields.io/badge/Flutter-02569B?logo=flutter&amp;logoColor=white" alt="Flutter"></a>
  <a href="https://fastapi.tiangolo.com/"><img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&amp;logoColor=white" alt="FastAPI"></a>
  <a href="https://www.postgresql.org/"><img src="https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&amp;logoColor=white" alt="PostgreSQL"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg" alt="Apache 2.0 License"></a>
</p>

<p align="center"><a href="https://play.google.com/store/apps/details?id=com.noticestore.app">Google Play에서 보기</a></p>

## 프로젝트 소개

대학 공지, 장학금, 채용 공고, 지원사업처럼 중요한 정보는 여러 웹사이트에 흩어져 있습니다. 대부분 사용자가 직접 사이트를 반복해서 방문해야 하는 Pull 방식이라, 확인이 늦으면 필요한 정보와 기회를 놓치기 쉽습니다.

공지저장소는 사용자가 등록한 공개 게시판을 서버에서 주기적으로 확인하고 새 게시글을 하나의 모바일 앱으로 전달합니다. 사이트마다 다른 HTML·JSON·동적 API 구조를 자동으로 분석하고, 검증된 추출 규칙을 재사용해 지속적인 수집 비용과 오류를 줄이는 것이 핵심입니다.

> 목표는 **사용자가 먼저 찾으러 가지 않아도 새로운 소식이 정리되어 도착하는 경험**을 만드는 것입니다.

## 프로그램 화면

<img width="323" height="635" alt="image" src="https://github.com/user-attachments/assets/7a55de31-a9d5-4a23-ad56-3ef0bfad6d37" />
<img width="323" height="635" alt="image" src="https://github.com/user-attachments/assets/21f97eed-046f-482c-ad22-c77a3ac1243e" />


## 주요 기능

- **사이트 등록 및 구독** — 공개 게시판 URL과 별명을 등록하면 서버가 수집 가능 여부와 데이터 구조를 백그라운드에서 분석합니다.
- **공지 통합 조회** — 여러 사이트에서 수집한 게시글을 최신순으로 모아 보고 원문으로 이동할 수 있습니다.
- **즐겨찾기와 폴더** — 중요한 공지를 계층형 폴더에 저장하고 폴더 순서를 관리할 수 있습니다.
- **키워드 기반 분류** — 폴더별 관심 키워드를 등록해 필요한 공지를 빠르게 모을 수 있습니다.
- **구독별 새 소식 표시** — 마지막으로 확인한 시점을 기준으로 새 게시글이 있는 구독을 구분합니다.
- **푸시 알림** — 전체 알림과 구독별 알림을 설정하고, 신규 공지가 수집되면 FCM으로 알림을 받습니다.
- **문의 및 운영 검토** — 앱에서 문의를 남기고, 운영자는 수집 실패 문맥과 실행 기록을 바탕으로 응답하거나 결과를 검토할 수 있습니다.

## 사용 흐름

| 단계 | 동작 |
| --- | --- |
| 1. 사이트 등록 | 관심 있는 공개 게시판의 URL과 별명을 입력합니다. |
| 2. 비동기 분석 | 서버가 접근 정책을 확인하고 실제 공지 원본과 추출 규칙을 탐색합니다. 앱은 처리 상태를 조회합니다. |
| 3. 통합 조회 | 검증을 통과한 게시글이 구독 피드에 저장되고 최신순으로 표시됩니다. |
| 4. 개인화 | 공지를 폴더에 보관하거나 키워드로 분류하고, 구독별 표시 범위와 알림을 설정합니다. |
| 5. 새 소식 수신 | 예약 수집에서 새 게시글을 감지하면 읽지 않음 상태와 푸시 알림에 반영합니다. |

## 핵심 설계

### 사이트마다 다른 수집 구조 처리

게시글이 최초 HTML에 포함된 사이트도 있고, 페이지가 열린 뒤 XHR/Fetch 요청으로 목록을 가져오는 사이트도 있습니다. 공지저장소는 Playwright로 문서와 네트워크 응답 후보를 관찰하고, HTTP 요청을 재현해 HTML·JSON·JSONP 등 실제 데이터 원본을 찾습니다.

원본 후보가 명확하면 점수와 규칙으로 선택하고, 판단이 모호할 때만 생성형 AI를 사용합니다. 선택한 요청 정보와 추출 규칙은 저장해 다음 수집에 재사용합니다.

### 제한된 AI 추출 에이전트

AI가 게시글을 직접 생성하거나 DB에 저장하지 않습니다. AI는 모호한 원본 후보 선택, 선언형 추출 규칙 제안, 신규 규칙의 결과 평가에만 참여합니다. 제안된 규칙은 서버의 스키마 검사, 결정론적 실행, 필수 필드·URL·중복·추출 범위 검사를 모두 통과해야 활성화됩니다.

```text
원본 후보 수집 → 원본 선택 → 규칙 생성 → 서버 실행·검증 → 결과 평가 → 승인·저장
                                           │
다음 수집 ─── 저장된 원본·승인 규칙 재사용 ─┘  (정상 반복 시 LLM 호출 없음)
```

규칙 재생성 시도 횟수와 허용 동작을 제한하고, 평가 API나 응답 계약이 실패하면 결과를 저장하지 않는 fail-closed 방식을 사용합니다.

### 비동기 수집과 신뢰할 수 있는 알림

시간이 오래 걸리는 사이트 분석과 크롤링은 API 요청에서 분리해 백그라운드 워커가 처리합니다. 별도 메시지 브로커 없이 PostgreSQL을 작업 대기열로 사용합니다. 사이트마다 다음 수집 시각(`next_crawl_at`)을 두고, 워커가 `FOR UPDATE SKIP LOCKED`로 점유(lease)한 뒤 수집하므로 같은 사이트가 동시에 두 번 수집되지 않습니다. 정규 수집은 매일 08~23시 매시 14분(하루 16회)이며, 사이트별 0~5분 지터로 요청을 분산합니다.

수집은 동시 2개, 건당 5분으로 제한합니다. 시간 초과나 예기치 못한 오류는 실행 기록에 실패로 남기고, 등록 중인 사이트는 실패 상태와 원인 코드를 앱에 보여 줍니다. 워커가 비정상 종료되면 점유가 만료되어 다음 정규 수집에서 다시 처리되고, 정상 종료 시에는 끝내지 못한 수집을 즉시 대기열로 되돌립니다.

새 공지와 알림 이벤트는 같은 DB 트랜잭션에서 outbox로 기록합니다. 워커가 outbox를 주기적으로 읽어 발송하고, 이벤트·기기 단위 고유 제약과 기기별 backoff 재시도로 중복 발송을 줄입니다. 사이트를 처음 등록할 때 가져온 과거 글은 알림 대상에서 제외합니다.

> 운영 규모(구독 사이트 약 90개, 하루 약 1,400회 수집)에서는 상태의 원본이 이미 PostgreSQL에 있으므로, Redis·Celery를 두면 같은 상태를 휘발성 큐에 한 번 더 복제하는 셈이었습니다. 브로커를 걷어 내 컨테이너 4개(Redis, Beat, 워커 2개)를 워커 1개로 줄였고, 대기열 상태를 SQL로 바로 조회할 수 있습니다.

### 외부 URL 안전성

사용자가 입력한 URL은 HTTP/HTTPS 형식, 포트, DNS 결과를 검증합니다. 사설 IP·루프백·링크 로컬 등 내부망 주소를 차단하고 리다이렉트 이후에도 다시 검사해 SSRF 위험을 줄입니다. 외부 응답은 전송 크기와 압축 해제 크기를 각각 제한하며 기본 상한은 5 MiB입니다.

## 시스템 아키텍처

```mermaid
flowchart LR
    APP[Flutter App] -->|HTTPS / JWT| NGINX[Nginx 독립 프록시]
    NGINX --> API[FastAPI]
    API -->|구독 저장 · 수집 요청| DB[(PostgreSQL)]

    DB <-->|due 사이트 점유 · 결과 저장| WORKER[워커]
    WORKER --> WEB[공개 웹사이트]
    WORKER -. 필요한 경우 .-> LLM[OpenAI / Gemini]
    DB -->|알림 outbox| WORKER
    WORKER --> FCM[Firebase Cloud Messaging]
    FCM --> APP
```

| 영역 | 기술 | 역할 |
| --- | --- | --- |
| 클라이언트 | Flutter, Provider, Dio | 인증, 구독, 피드, 즐겨찾기, 설정 화면 |
| API | FastAPI, Pydantic, Gunicorn | 인증과 REST API, 입력·응답 계약 관리 |
| 데이터 | PostgreSQL | 사용자, 구독, 공지, 추출 규칙, 실행·알림 이벤트 저장, 작업 대기열 |
| 비동기 작업 | Python 워커 (PostgreSQL 기반) | 사이트 분석, 예약 수집, 알림 전달과 복구 |
| 수집 | Playwright, HTTPX, Requests, BeautifulSoup | 동적 페이지 관찰, 요청 재현, HTML·JSON 추출 |
| AI | OpenAI 또는 Gemini | 모호한 후보 선택, 규칙 제안, 신규 결과 평가 |
| 인프라 | Docker Compose, Nginx(저장소 밖 독립 프록시), Firebase Admin SDK | 서비스 실행, TLS 종단, 모바일 푸시 |

## 저장소 구성

```text
NoticeStore/
├── clients/              # Flutter 클라이언트
├── backend/              # FastAPI API·워커 백엔드 (Docker 빌드 컨텍스트)
│   ├── dataController/   # 원본 탐색, 보안 정책, 추출 파이프라인
│   ├── routers/          # FastAPI v1 엔드포인트
│   ├── repositories/     # PostgreSQL 접근 계층
│   ├── services/         # 알림·스케줄 관련 서비스
│   ├── database/         # DB 초기 스키마 (init.sql)
│   ├── migrations/       # 운영 DB 변경 스크립트
│   ├── scripts/          # 운영·검증용 스크립트
│   ├── tests/            # 백엔드 단위·회귀 테스트
│   ├── e2e/              # 앱-서버 E2E 실행기와 합성 외부 경계
│   ├── worker.py         # 수집·알림 워커와 정규 수집 일정
│   ├── main.py           # FastAPI 애플리케이션 진입점
│   ├── requirements.txt
│   └── Dockerfile
├── ops/db/               # 운영 DB 백업과 격리 복원 검사
├── docker-compose.yml           # 공통 서비스 (api, worker, db)
├── docker-compose.override.yml  # 로컬 전용: api를 127.0.0.1:8000에 공개
├── docker-compose.server.yml    # 운영 서버 전용: api를 외부 네트워크 edge에 연결
└── .env                  # 환경 변수 (커밋하지 않음)
```

백엔드 명령은 `backend/`에서 실행합니다.

```bash
cd backend
python run.py                                           # 로컬 API 서버
python worker.py                                        # 로컬 수집·알림 워커
python -m unittest discover -s tests -t tests           # 백엔드 테스트 (API 명세 대조 포함)
python -m e2e.run_app_server_e2e                        # 앱 API 코드 → 실제 API·워커·PostgreSQL E2E
```

PR마다 GitHub Actions(`product-tests`)가 두 테스트를 실행합니다. 실행 방법과 검증 범위는 [backend/e2e/README.md](./backend/e2e/README.md), API 경로 기준 목록은 [backend/API_SPEC.md](./backend/API_SPEC.md)를 참고하세요.

### 컨테이너 실행

`.env`와 compose 파일은 저장소 루트에 둡니다. compose 파일은 실행 위치에 따라 나뉩니다.

| 파일 | 적용 위치 | 내용 |
| --- | --- | --- |
| `docker-compose.yml` | 공통 | api, worker, db. api는 외부 포트를 열지 않습니다. |
| `docker-compose.override.yml` | 로컬 | api를 `127.0.0.1:8000`에 엽니다. `docker compose`가 자동으로 함께 읽습니다. |
| `docker-compose.server.yml` | 운영 서버 | api를 외부 docker 네트워크 `edge`에 연결합니다. db와 통신하는 기본 네트워크는 그대로 씁니다. |

**로컬**에서는 루트에서 `docker compose up -d --build`를 실행하면 API를 `http://127.0.0.1:8000`에서 확인할 수 있습니다. `edge` 네트워크는 필요 없습니다.

**운영 서버**에서는 HTTPS 종단(nginx)과 인증서 갱신(certbot)을 이 저장소와 독립된 리버스 프록시가 맡습니다. 프록시 설정 파일은 이 저장소에 두지 않습니다. 프록시가 `edge` 네트워크를 만들고, 그 네트워크에서 컨테이너 이름 `noticestore-api`, 포트 `8000`으로 API에 연결합니다.

서버 `.env`에 아래 줄을 두면 모든 `docker compose` 명령에 서버 설정이 함께 적용되고, 로컬용 `docker-compose.override.yml`은 읽지 않습니다.

```env
COMPOSE_FILE=docker-compose.yml:docker-compose.server.yml
```

그다음 루트에서 `docker compose up -d --build`를 실행합니다. `edge` 네트워크가 없으면 compose가 실패하므로 프록시를 먼저 올려 둡니다. `docker compose down -v`는 DB 볼륨까지 지우므로 운영 서버에서 쓰지 않습니다.

운영 DB는 매일 OCI Object Storage로 백업하고, 매주 격리된 컨테이너에 복원해 점검합니다. 설정과 복구 절차는 [ops/db/README.md](./ops/db/README.md)를 참고하세요. 마이그레이션을 적용하기 전에는 `ops/db/backup.sh --label pre-<이름>`으로 수동 백업합니다.


## 수집 원칙

공지저장소는 로그인 없이 접근할 수 있는 공개 정보의 수집을 전제로 합니다. 각 사이트의 `robots.txt`, 이용 약관, 접근 정책을 존중해야 하며, 사이트 구조나 정책에 따라 등록 및 수집이 제한될 수 있습니다.

## 라이선스

이 프로젝트는 [Apache License 2.0](./LICENSE)에 따라 배포됩니다.
