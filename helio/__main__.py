"""python -m helio  -> web app + engine (uvicorn)."""

import logging
import os

import uvicorn

from .app import create_app
from .config import load


class Server(uvicorn.Server):
    """On SIGTERM the live streams end at once, so uvicorn does not wait for open browser
    tabs and the shutdown (fallback current, battery release) runs well inside Docker's
    grace period."""

    def __init__(self, config: uvicorn.Config, engine):
        super().__init__(config)
        self.engine = engine

    def handle_exit(self, sig, frame) -> None:
        self.engine.shutting_down = True
        super().handle_exit(sig, frame)


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # httpx logs every address at INFO; a Telegram token or Discord webhook is part of it
    logging.getLogger("httpx").setLevel(logging.WARNING)
    config = load()
    app = create_app(config)
    server = Server(
        uvicorn.Config(
            app,
            host=os.environ.get("HOST", "0.0.0.0"),
            port=int(os.environ.get("PORT", "8080")),
            proxy_headers=config.trust_proxy_headers,
            # only Traefik reaches the container (no host port); narrow it with the variable
            forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,127.0.0.1") if config.trust_proxy_headers else None,
            log_level=os.environ.get("LOG_LEVEL", "info").lower(),
            access_log=False,
            timeout_graceful_shutdown=5,
        ),
        app.state.engine,
    )
    server.run()


if __name__ == "__main__":
    main()
