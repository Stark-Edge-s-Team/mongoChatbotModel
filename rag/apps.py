"""Warms up the vector index + embedding model in the background when runserver starts."""
import logging
import os
import sys
import threading
from datetime import datetime, timezone as datetime_timezone

from django.apps import AppConfig
from django.conf import settings

logger = logging.getLogger(__name__)


def _warm_up():
    from .services import rag_service

    try:
        rag_service.warm_up()
        logger.info("Warm-up finished.")
    except Exception as exc:
        logger.warning(
            "event=warmup_skipped component=startup timestamp=%s request_id=unknown "
            "error_code=warmup_failed exception_type=%s",
            datetime.now(datetime_timezone.utc).isoformat(),
            type(exc).__name__,
        )


class RagConfig(AppConfig):
    name = "rag"

    def ready(self):
        if not settings.WARMUP_ON_START:
            return
        # Skip warm-up for CLI commands where server is not starting
        skip_commands = {"migrate", "makemigrations", "collectstatic", "test", "shell", "ingest", "inspectdb"}
        if any(cmd in sys.argv for cmd in skip_commands):
            return
        if "runserver" in sys.argv and "--noreload" not in sys.argv and os.environ.get("RUN_MAIN") != "true":
            return
        threading.Thread(target=_warm_up, daemon=True).start()