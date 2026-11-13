"""E2E 서버 프로세스 진입점: 외부 경계만 바꾼 뒤 실제 API 또는 워커를 실행합니다.

backend/에서 실행합니다.
    python -m e2e.boot api --port 18443 --ssl-certfile cert.pem --ssl-keyfile key.pem
    python -m e2e.boot worker
"""

from __future__ import annotations

import argparse


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="role", required=True)
    api = sub.add_parser("api")
    api.add_argument("--host", default="127.0.0.1")
    api.add_argument("--port", type=int, required=True)
    api.add_argument("--ssl-certfile", required=True)
    api.add_argument("--ssl-keyfile", required=True)
    sub.add_parser("worker")
    args = parser.parse_args()

    from e2e import boundaries

    if args.role == "api":
        boundaries.install_api_boundaries()
        import uvicorn

        # 앱은 https://<IP_ADDRESS>/v1 로 고정 호출하므로 운영처럼 TLS로 받습니다.
        uvicorn.run(
            "main:app",
            host=args.host,
            port=args.port,
            ssl_certfile=args.ssl_certfile,
            ssl_keyfile=args.ssl_keyfile,
            log_level="info",
        )
    else:
        boundaries.install_worker_boundaries()
        import worker

        worker.main()


if __name__ == "__main__":
    main()
