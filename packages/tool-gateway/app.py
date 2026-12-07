"""ASGI entry point: ``uvicorn app:app``."""

import logging
import os

from tool_gateway.app import create_app

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

app = create_app()
