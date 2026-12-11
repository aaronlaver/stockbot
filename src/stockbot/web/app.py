from __future__ import annotations

import base64
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from stockbot.broker import AlpacaBroker, Broker
from stockbot.config import Settings, get_settings
from stockbot.db import session_scope
from stockbot.agent.runner import next_slot
from stockbot.scoring.factory import scorer_model
from stockbot.timeutil import NY, ensure_utc, utcnow
from stockbot.web.data import build_dashboard, equity_svg_path, errors_last_24h, load_logs

TEMPLATES = Path(__file__).parent / "templates"


def _money(v: float | None, signed: bool = False) -> str:
    if v is None:
        return "-"
    s = f"${abs(v):,.2f}"
    if signed:
        return ("+" if v >= 0 else "-") + s
    return ("-" if v < 0 else "") + s


def _pct(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:+.2f}%"


def _ago(dt: datetime | None, now: datetime | None = None) -> str:
    if dt is None:
        return "never"
    secs = int(((now or utcnow()) - ensure_utc(dt)).total_seconds())
    if secs < 60:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit} ago"
    return "just now"


def _local(dt: datetime | None, fmt: str = "%b %-d, %-I:%M %p") -> str:
    return "-" if dt is None else ensure_utc(dt).astimezone(NY).strftime(fmt)


def _tone(v: float | None) -> str:
    if v is None or v == 0:
        return "flat"
    return "up" if v > 0 else "down"


def create_app(settings: Settings | None = None, broker: Broker | None = None) -> FastAPI:
    settings = settings or get_settings()
    if broker is None and settings.alpaca_api_key and settings.alpaca_secret_key:
        broker = AlpacaBroker(settings.alpaca_api_key, settings.alpaca_secret_key, paper=settings.alpaca_paper)

    app = FastAPI(title="stockbot", docs_url=None, redoc_url=None)
    templates = Jinja2Templates(directory=str(TEMPLATES))
    templates.env.filters.update(money=_money, pct=_pct, ago=_ago, local=_local, tone=_tone)

    if settings.web_password:

        @app.middleware("http")
        async def basic_auth(request: Request, call_next):
            if request.url.path != "/healthz":
                header = request.headers.get("authorization", "")
                ok = False
                if header.startswith("Basic "):
                    try:
                        _, _, pw = base64.b64decode(header[6:]).decode().partition(":")
                        ok = secrets.compare_digest(pw, settings.web_password)
                    except Exception:
                        ok = False
                if not ok:
                    return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="stockbot"'})
            return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        with session_scope(settings.database_url) as session:
            d = build_dashboard(session, broker)
            return templates.TemplateResponse(
                request,
                "dashboard.html",
                {
                    "title": "Dashboard",
                    "tab": "dashboard",
                    "refresh": 60,
                    "d": d,
                    "equity_path": equity_svg_path(d.equity),
                    "model": f"{settings.scorer_provider} / {scorer_model(settings)}",
                    "now": utcnow(),
                    "errors_24h": errors_last_24h(session),
                    "settings": settings,
                    "next_pass": next_slot(utcnow(), settings),
                },
            )

    @app.get("/logs", response_class=HTMLResponse)
    def logs(request: Request, level: str = "info", service: str = "", q: str = "", limit: int = 200):
        with session_scope(settings.database_url) as session:
            page = load_logs(session, level, service, q.strip(), limit)
            return templates.TemplateResponse(
                request,
                "logs.html",
                {
                    "title": "Logs",
                    "tab": "logs",
                    # Don't auto-refresh while someone is filtering or reading a traceback
                    "refresh": 30 if not (q or service or level != "info") else None,
                    "p": page,
                    "now": utcnow(),
                    "errors_24h": page.errors_24h,
                    "retention": settings.log_retention_days,
                },
            )

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True})

    return app
