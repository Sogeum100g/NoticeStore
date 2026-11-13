import asyncio
import sys
import os
import uvicorn
from fastapi import FastAPI, APIRouter, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.cors import CORSMiddleware
from dotenv import load_dotenv
from contextlib import asynccontextmanager

from routers import (
    auth_router,
    user_router,
    folder_router,
    notice_router,
    subscription_router,
    inquiry_router,
    crawl_admin_router,
)

load_dotenv()

# 스케줄러 실행 코드를 제거하고 빈 lifespan 유지 (또는 lifespan 설정 자체를 제거해도 무방합니다)
@asynccontextmanager
async def lifespan(app: FastAPI):
    yield

def _api_docs_enabled() -> bool:
    """API 문서(/docs, /redoc, /openapi.json) 노출 여부.

    운영 서버에서 전체 API 목록과 요청 스키마가 공개되지 않도록 기본값은 비활성화이며,
    로컬 개발 환경에서만 ENABLE_API_DOCS=true 로 명시해 켭니다.
    """
    return os.getenv("ENABLE_API_DOCS", "").strip().lower() in {"1", "true", "yes", "on"}


_docs_enabled = _api_docs_enabled()

app = FastAPI(
    title="공지저장소(NoticeStore) API",
    description="공지저장소의 통합 백엔드 시스템입니다.",
    version="1.0.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)

if not _docs_enabled:
    # 문서를 닫아도 422 응답에 필수 필드 목록과 입력값이 그대로 담기면
    # 경로만 알아도 요청 형식을 역추적할 수 있으므로, 운영에서는 고정 코드만 돌려줍니다.
    # 클라이언트(notice_provider.dart)는 422를 이미 INVALID_REQUEST로 처리합니다.
    @app.exception_handler(RequestValidationError)
    async def _hide_validation_details(request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=422, content={"detail": "INVALID_REQUEST"})


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"]
)

v1_router = APIRouter(prefix="/v1")
v1_router.include_router(auth_router.router)
v1_router.include_router(user_router.router)
v1_router.include_router(folder_router.router)
v1_router.include_router(notice_router.router)
v1_router.include_router(subscription_router.router)
v1_router.include_router(inquiry_router.router)
v1_router.include_router(crawl_admin_router.router)

app.include_router(v1_router)

@app.get("/")
async def root():
    # 헬스체크용 최소 응답입니다. 서비스 이름·버전 등 식별 정보를 담지 않습니다.
    return {"status": "ok"}

if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
