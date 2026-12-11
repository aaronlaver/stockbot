"""Logging handler that copies log records into the logs table for the dashboard."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from sqlalchemy import delete, insert

from stockbot.db.models import LogEvent
from stockbot.timeutil import UTC, utcnow

# Loggers that are noisy or would recurse into this handler
_SKIP_PREFIXES = ("sqlalchemy", "uvicorn.access", "httpx", "httpcore", "urllib3", "websockets", "asyncio")
_local = threading.local()


class DatabaseLogHandler(logging.Handler):
    def __init__(self, database_url: str, service: str, level: int = logging.INFO) -> None:
        super().__init__(level)
        self.database_url = database_url
        self.service = service

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith(_SKIP_PREFIXES) or getattr(_local, "busy", False):
            return
        _local.busy = True
        try:
            from stockbot.db.session import get_engine

            detail = None
            if record.exc_info:
                detail = self.formatter.formatException(record.exc_info) if self.formatter else \
                    logging.Formatter().formatException(record.exc_info)
            with get_engine(self.database_url).begin() as conn:
                conn.execute(
                    insert(LogEvent).values(
                        ts=datetime.fromtimestamp(record.created, tz=UTC),
                        levelno=record.levelno,
                        level=record.levelname,
                        service=self.service,
                        logger=record.name[:128],
                        message=record.getMessage()[:5000],
                        detail=detail[:20000] if detail else None,
                    )
                )
        except Exception:
            pass  # the database may not exist yet (first migration) or be down; stdout still has it
        finally:
            _local.busy = False


def prune_logs(database_url: str, keep_days: int = 14) -> int:
    from stockbot.db.session import get_engine

    with get_engine(database_url).begin() as conn:
        result = conn.execute(delete(LogEvent).where(LogEvent.ts < utcnow() - timedelta(days=keep_days)))
        return result.rowcount or 0
