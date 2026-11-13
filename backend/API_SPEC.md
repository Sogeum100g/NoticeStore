# NoticeStore API 명세

서버가 여는 API 경로의 기준 목록입니다. `tests/test_api_spec_routes.py`가 아래 표와 FastAPI 라우터를 PR마다 대조하므로, 경로를 추가·삭제·변경하면 같은 PR에서 이 표도 고쳐야 합니다.

- 앱 API는 모두 `/v1` 접두사를 씁니다.
- 로그인과 상태 확인을 제외한 사용자 API는 `Authorization: Bearer <NoticeStore JWT>`가 필요합니다.
- 관리자 API는 JWT 사용자의 DB `role`이 `ADMIN`이어야 합니다.
- 로그인 요청의 `access_token`에는 Google access token이 아니라 **Google ID token**을 넣습니다. 서버는 `GOOGLE_WEB_CLIENT_ID`를 audience로 검증합니다.
- `POST /v1/add-site`의 `200 success`는 수집 완료가 아니라 구독 저장과 수집 대기열 등록 완료입니다. 앱은 `GET /v1/sites/{site_id}/status`를 폴링해 완료·실패를 확인합니다.

## 엔드포인트

| 기능 | Method | Path | 요청 body / query | 주요 응답 |
|---|---|---|---|---|
| 상태 확인 | GET | `/` | - | `{"status":"ok"}` (비인증) |
| Google 로그인 | POST | `/v1/auth/login` | `provider`, `access_token`, `device_id`, 선택 FCM/추천인 | JWT와 `user` |
| 프로필 | GET | `/v1/user/profile` | - | `user` |
| 닉네임 변경 | PATCH | `/v1/user/nickname` | `nickname` | 변경된 `nickname` |
| 전체 알림 설정 | PATCH | `/v1/user/notification` | 선택 `is_notification_enabled` | 설정 `data` |
| FCM 등록/갱신 | POST | `/v1/user/fcm-token` | `fcm_token`, `device_id`, `device_type` | 성공 상태 |
| FCM 해제 | DELETE | `/v1/user/fcm-token` | JSON `device_id` | 성공 상태 |
| 회원 탈퇴 | DELETE | `/v1/user/me` | - | 성공 상태 |
| 사이트 등록 | POST | `/v1/add-site` | `url`, `alias` | `site_id`, `message=PENDING` |
| 구독 목록 | GET | `/v1/subscriptions_sites` | - | 사이트 목록과 상태 |
| 등록 상태 | GET | `/v1/sites/{site_id}/status` | - | 사이트 상태 |
| 구독 해지 | DELETE | `/v1/subscriptions/{site_id}` | - | 성공 상태 |
| 구독별 알림 | PATCH | `/v1/subscriptions/{site_id}/notification` | `notification_enabled` | 변경 상태 |
| 새 소식 읽음 | PATCH | `/v1/sites/{site_id}/view` | - | 성공 상태 |
| 통합 공지 | GET | `/v1/notices` | - | 구독 중인 공지 |
| 공지 숨기기 | DELETE | `/v1/notices/{notice_id}` | - | 해당 사용자에게만 숨김 |
| 폴더 트리 | GET | `/v1/favorites/folders` | - | 2단계 폴더·공지·키워드 |
| 폴더 생성 | POST | `/v1/favorites/folders` | `folder_name`, 선택 `parent_folder_id` | `201`, `folder_id` |
| 폴더 이름 변경 | PATCH | `/v1/favorites/folders/{folder_id}` | `new_folder_name` | 성공 상태 |
| 폴더 삭제 | DELETE | `/v1/favorites/folders/{folder_id}` | - | 하위 폴더/매핑 cascade |
| 폴더 순서 | PUT | `/v1/favorites/folders/reorder` | `ordered_folder_ids` | 성공 상태 |
| 즐겨찾기 추가 | POST | `/v1/favorites/folders/{folder_id}/notices` | `notice_id` | 성공 상태 |
| 즐겨찾기 해제 | DELETE | `/v1/favorites/folders/{folder_id}/notices/{notice_id}` | - | 성공 상태 |
| 키워드 추가 | POST | `/v1/favorites/folders/{folder_id}/keywords` | `keyword` | `201` |
| 키워드 삭제 | DELETE | `/v1/favorites/folders/{folder_id}/keywords/{keyword}` | path는 URL encode | 성공 상태 |
| 문의 등록 | POST | `/v1/inquiries` | `category`, `title`, `content`, 선택 `site_id` | 연결 `crawl_run_id` |
| 내 문의 | GET | `/v1/inquiries/me` | - | 문의/답변 목록 |
| 문의 답변 | PATCH | `/v1/admin/inquiries/{inquiry_id}/reply` | `reply_content` | 관리자 전용 |
| 크롤 검토 큐 | GET | `/v1/admin/crawl-runs/review-queue` | `reviewed`, `status`, `limit` | 관리자 전용 |
| 크롤 판정 저장 | PATCH | `/v1/admin/crawl-runs/{crawl_run_id}/review` | `label`, 선택 `review_notes` | 관리자 전용 |
