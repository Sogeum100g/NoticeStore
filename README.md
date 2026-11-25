

<h1 align="center">공지저장소 (NoticeStore)</h1>

<div align="center">

<img width="640" alt="공지저장소 앱 화면 1" src="./스크린샷/그래픽이미지.webp"  />

**흩어진 공지를 한곳에 모으고 새 소식을 놓치지 않게 하는 개인용 정보 구독 서비스**

<a href="https://flutter.dev/"><img src="https://img.shields.io/badge/Flutter-02569B?logo=flutter&amp;logoColor=white" alt="Flutter"></a>
<a href="https://fastapi.tiangolo.com/"><img src="https://img.shields.io/badge/FastAPI-009688?logo=fastapi&amp;logoColor=white" alt="FastAPI"></a>
<a href="https://www.postgresql.org/"><img src="https://img.shields.io/badge/PostgreSQL-4169E1?logo=postgresql&amp;logoColor=white" alt="PostgreSQL"></a>
<a href="./LICENSE"><img src="https://img.shields.io/badge/License-Apache%202.0-blue.svg" alt="Apache 2.0 License"></a>

<a href="https://play.google.com/store/apps/details?id=com.noticestore.app"><img src="./docs/assets/badge-google-play-ko.png" alt="Google Play에서 다운로드" height="64"></a>
<a href="https://play.google.com/store/apps/details?id=com.noticestore.app"><img width="75" alt="공지저장소 앱 화면 1" src="./clients/assets/images/pigeon_cutout.png"  />

</div>

> [!TIP]
> **공지저장소는 로그인 없이 볼 수 있는 공개형 게시판의 새 글을 모아 주는 서비스입니다.**
>
> - 게시글은 원문 링크와 함께 보여 주며, 내용을 고치거나 새로 만들지 않습니다.
> - 사이트를 등록할 때는 그 사이트의 robots.txt와 이용 약관을 확인해 주세요. 사이트 구조나 정책에 따라 등록과 수집이 제한될 수 있습니다.

<div align="center">

---

### 핵심 기능

|           핵심 기능            | 상세 내용                                                                                   |
| :----------------------------: | -------------------------------------------------------------------------------------- |
|   **흩어진 공지를 한곳에**     | 대학 공지, 장학금, 채용, 지원사업 게시판 등 다양한 사이트들을 주소를 입력해 구독하고 최신순 피드 하나로 모아 보기 |
| **새 소식**  | 새 글을 찾아 내용 카드에 마킹하고 푸시 알림으로 사용자에게 안내              |
|  **검증된 규칙**  | 사이트마다 추출 규칙을 만들어 서버 검증을 통과한 것만 쓰고 다음 수집부터 AI 없이 재사용  |


</div>


---

## 기능 흐름

<p align="center">
  <img src="./docs/assets/noticestore-service-flow.svg" alt="공지저장소 서비스 흐름: 앱에서 사이트를 등록하면 서버가 URL 안전성을 검사하고, 앱이 상태를 확인하는 동안 서버가 비동기로 원본을 찾고 규칙을 검증한다. 검증을 통과한 글만 저장되어 통합 피드에 최신순으로 보이고, 사용자는 폴더, 키워드, 알림을 설정한다. 서버는 하루 16회 예약 수집으로 새 글을 찾아 읽지 않음 표시와 푸시 알림으로 알린다." width="100%" />
</p>

> 사이트 분석은 등록 요청과 분리되어 백그라운드에서 진행됩니다.

---

## 주요 기능

### 1. 게시판 주소로 구독

<table width="100%">
  <tr>
    <td width="25%" align="center" valign="middle"><a href="./스크린샷/사이트등록.jpg"><img src="./스크린샷/사이트등록.jpg" alt="게시판 주소와 별명을 입력하는 사이트 등록 화면" width="170" /></a></td>
    <td width="75%" valign="middle">
      <blockquote><strong>주소와 별명으로 등록</strong><br />관심 있는 공개 게시판의 URL과 별명을 입력하면 서버가 수집 가능 여부와 데이터 구조를 분석합니다</blockquote>
    </td>
  </tr>
</table>

### 2. 여러 사이트의 공지를 피드 하나로

<table width="100%">
  <tr>
    <td width="25%" align="center" valign="middle"><a href="./스크린샷/구독탭.jpg"><img src="./스크린샷/구독탭.jpg" alt="여러 사이트의 공지를 모아 보는 구독 탭" width="170" /></a></td>
    <td width="75%" valign="middle">
      <blockquote><strong>최신순 통합 피드</strong><br />여러 사이트에서 수집한 게시글을 최신순으로 모아 보고 원문으로 바로 이동합니다<br><br></blockquote>
      <blockquote><strong>구독별 새 소식 표시</strong><br />마지막으로 확인한 시점을 기준으로 새 게시글이 있는 구독을 구분하고 구독마다 피드에 보일 범위를 정합니다</blockquote>
    </td>
  </tr>
</table>

### 3. 필요한 공지만 골라 보관

<table width="100%">
  <tr>
    <td width="25%" align="center" valign="middle"><a href="./스크린샷/즐겨찾기탭.jpg"><img src="./스크린샷/즐겨찾기탭.jpg" alt="공지와 폴더를 관리하는 즐겨찾기 탭" width="170" /></a></td>
    <td width="75%" valign="middle">
      <blockquote><strong>즐겨찾기와 계층형 폴더</strong><br />중요한 공지를 폴더에 저장하고 폴더 순서를 관리합니다<br><br></blockquote>
      <blockquote><strong>키워드 기반 분류</strong><br />폴더별 관심 키워드를 등록해 필요한 공지를 빠르게 모읍니다</blockquote>
    </td>
  </tr>
</table>

### 4. 새 소식 푸시 알림

<table width="100%">
  <tr>
    <td width="25%" align="center" valign="middle"><a href="./스크린샷/알림설정.jpg"><img src="./스크린샷/알림설정.jpg" alt="전체 알림과 구독별 알림 설정 화면" width="170" /></a></td>
    <td width="75%" valign="middle">
      <blockquote><strong>전체 알림과 구독별 알림</strong><br />알림을 전체 또는 구독 단위로 켜고 끄며 새 공지가 수집되면 FCM 푸시로 받습니다<br><br></blockquote>
      <blockquote><strong>과거 글로 알림이 쏟아지지 않게</strong><br />사이트를 처음 등록할 때 가져온 과거 글은 알림 대상에서 제외합니다</blockquote>
    </td>
  </tr>
</table>

### 5. 문의와 운영 검토

<table width="100%">
  <tr>
    <td width="25%" align="center" valign="middle"><a href="./스크린샷/문의.jpg"><img src="./스크린샷/문의.jpg" alt="앱에서 문의를 남기는 화면" width="170" /></a></td>
    <td width="75%" valign="middle">
      <blockquote><strong>앱에서 바로 문의</strong><br />등록이 안 되는 사이트나 불편한 점을 앱에서 남길 수 있습니다<br><br></blockquote>
      <blockquote><strong>실패 문맥을 보고 응답</strong><br />운영자는 문의에 연결된 수집 실패 문맥과 실행 기록을 보고 응답하거나 결과를 검토합니다</blockquote>
    </td>
  </tr>
</table>

---


## 수집 안정성 검증

처음 보는 사이트도 등록할 수 있는지 확인하려고 서비스가 겨냥하는 20개 분야에서 사이트 1,000개를 골랐습니다. 운영 등록 파이프라인을 그대로 실행하고 AI 호출 직전까지 단계별 실패 원인을 확인했습니다.

실패 원인 중에는 빠진 상세 URL 함수 때문에 수집이 중단되거나 썸네일 링크를 제목으로 잘못 고르는 문제가 있었습니다. 날짜가 없는 첫 게시글만 보고 규칙을 거절하는 경우도 있었습니다. 이런 결함을 고친 뒤 같은 1,000개 사이트로 다시 검증했습니다.

그 결과 AI 없이 등록에 성공한 사이트는 **528개에서 590개**로 늘었고 수집 예외는 **10건에서 0건**으로 줄었습니다.

---

## 시스템 구조

<p align="center">
  <img src="./docs/assets/noticestore-architecture.svg" alt="공지저장소 시스템 아키텍처" width="100%" />
</p>


> **로그인과 요청 전달 → API와 사이트 등록 → 데이터 저장과 작업 관리 → 공지 수집 → 알림 발송 → 운영과 백업**

---

## AI 추출 에이전트 설계

게시글이 최초 HTML에 들어 있는 사이트도 있고, 페이지가 열린 뒤 XHR이나 Fetch 요청으로 목록을 가져오는 사이트도 있습니다. 

Playwright로 문서와 네트워크 응답 후보를 관찰하고 HTTP 요청을 재현해 HTML, JSON, JSONP 같은 실제 데이터 원본을 찾습니다. 

그다음 **서버가 실행하는 결정론적 규칙**, **규칙 결과를 거르는 hard gate**, **필요할 때만 부르는 AI**를 이어 붙여 사이트마다 검증된 추출 규칙을 만듭니다.

<p align="center">
  <img src="./docs/assets/noticestore-extraction-agent.svg" alt="AI 추출 에이전트 흐름: 원본 탐색 계층에서 URL 안전성 검사, 후보 수집, 후보 점수화를 하고 후보가 모호할 때만 API Selector를 호출한다. 규칙 생성 계층에서 저장된 규칙을 재사용하거나 결정론적 추출 결과로 규칙을 만들고, 규칙이 없거나 거절되면 Rule Extractor가 규칙을 제안한다. 검증 계층에서 서버가 규칙을 실행하고 hard gate로 거른 뒤 신규 규칙은 Result Evaluator가 평가한다. 저장 계층에서 통과한 규칙과 공지를 함께 저장하고, 실패하면 아무것도 저장하지 않는다." width="100%" />
</p>


### 단계별 역할과 실패 처리

| 단계 | 하는 일 | 후속 처리 |
| --- | --- | --- |
| **URL 안전성 검사** | HTTP와 HTTPS 형식, 포트, DNS 결과를 검사하고 내부망 주소 차단 | 등록 단계에서 바로 거절 |
| **후보 수집과 점수화** | 문서와 XHR, Fetch 응답을 관찰하고 요청을 재현해 반복되는 공지 레코드가 있는 원본을 고름 | 후보가 없거나 재현에 실패하면 AI를 부르지 않고 원인 코드와 함께 종료 |
| **API Selector** (AI) | 상위 후보 사이의 판단이 모호할 때만 원본 선택 | 고른 원본도 이후 hard gate와 평가를 똑같이 거침 |
| **Rule-based 규칙** | 결정론적 추출 결과를 선언형 규칙으로 변환 | 변환하지 못하거나 hard gate가 거절하면 Rule Extractor로 |
| **hard gate** | 서버가 규칙을 실행하고 필수 필드, URL, 날짜, 중복, 제목 길이를 검사 | 거절 사유 코드를 남기고 다음 시도 또는 종료 |
| **Result Evaluator** (AI) | 신규 규칙의 결과가 실제 공지 목록인지 평가 | 실패하면 Rule Extractor로 규칙을 한 번 다시 만듦 |
| **Rule Extractor** (AI) | 원본 증거를 보존한 구조 샘플(Source View)을 보고 새 선언형 규칙 제안 | 재실행, hard gate, 재평가 중 하나라도 실패하면 저장 없이 종료 |
| **저장** | 승인된 규칙과 공지를 한 트랜잭션에서 등록 | 다음 수집부터 이 규칙을 재사용 |


---

## 라이선스

이 프로젝트는 [Apache License 2.0](./LICENSE)에 따라 배포됩니다.
