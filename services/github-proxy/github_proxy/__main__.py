import logging

import uvicorn

from github_proxy.config import Settings
from github_proxy.main import create_app


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    # httpx logs every URL it requests; the proxy logs its own requests.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings()
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=settings.port,
        # The proxy logs each request itself, without query strings; uvicorn's
        # access log would include them.
        access_log=False,
    )


if __name__ == "__main__":
    main()
