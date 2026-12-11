from __future__ import annotations

import base64
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from stockbot.agent.market import MarketData
from stockbot.agent.profiles import Profile, get_profile
from stockbot.agent.runner import next_slot
from stockbot.broker import Broker
from stockbot.config import Settings, get_settings
from stockbot.db import session_scope
from stockbot.scoring.factory import scorer_model
from stockbot.timeutil import NY, ensure_utc, utcnow
from stockbot.web.data import build_compare, build_dashboard, equity_svg_path, errors_last_24h, load_logs, multi_line_svg

TEMPLATES = Path(__file__).parent / "templates"
LINE_COLORS = ["#2f5bd3", "#d9822b", "#0f8a5f", "#8e44ad"]
SPY_COLOR = "#8b94a5"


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


def create_app(
    settings: Settings | None = None,
    brokers: dict[str, Broker] | None = None,
    profiles: list[Profile] | None = None,
    market: MarketData | None = None,
) -> FastAPI:
    settings = settings or get_settings()
    from stockbot.agent.service import all_profiles, market_data, profile_broker

    profiles = profiles if profiles is not None else all_profiles(settings)
    if brokers is None:
        brokers = {p.id: b for p in profiles if (b := profile_broker(p)) is not None}
    if market is None:
        market = market_data(settings)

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

    def base_ctx(session, tab: str, title: str, refresh: int | None, current: Profile | None = None) -> dict:
        return {"tab": tab, "title": title, "refresh": refresh, "now": utcnow(),
                "errors_24h": errors_last_24h(session), "profiles": profiles, "current": current,
                "brokers": brokers, "settings": settings}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, p: str | None = None):
        prof = get_profile(profiles, p)
        with session_scope(settings.database_url) as session:
            d = build_dashboard(session, brokers.get(prof.id), profile_id=prof.id)
            ctx = base_ctx(session, "dashboard", prof.name, 60, prof)
            ctx.update(d=d, equity_path=equity_svg_path(d.equity),
                       model=f"{settings.scorer_provider} / {scorer_model(settings)}",
                       next_pass=next_slot(utcnow(), prof.trade_times))
            return templates.TemplateResponse(request, "dashboard.html", ctx)

    @app.get("/compare", response_class=HTMLResponse)
    def compare(request: Request, period: str = "1M"):
        period = period if period in ("1W", "1M", "3M", "1A", "all") else "1M"
        spy_bars = None
        if market is not None:
            try:
                spy_bars = market.daily([settings.benchmark_symbol], days=400).get(settings.benchmark_symbol)
            except Exception:
                spy_bars = None
        shown = [p for p in profiles if p.enabled or p.id in brokers]
        with session_scope(settings.database_url) as session:
            rows, spy_series = build_compare(session, shown, brokers, spy_bars, period=period)
            series = {r.profile.name: r.series for r in rows if r.series}
            if spy_series:
                series[f"{settings.benchmark_symbol} (buy and hold)"] = spy_series
            chart = multi_line_svg(series)
            colors = {name: LINE_COLORS[i % len(LINE_COLORS)] for i, name in enumerate(n for n in series if n.find("buy and hold") < 0)}
            if spy_series:
                colors[f"{settings.benchmark_symbol} (buy and hold)"] = SPY_COLOR
            spy_total = spy_series[-1][1] if spy_series else None
            ctx = base_ctx(session, "compare", "Compare", 300)
            ctx.update(rows=rows, chart=chart, colors=colors, spy_total=spy_total, period=period)
            return templates.TemplateResponse(request, "compare.html", ctx)

    @app.get("/logs", response_class=HTMLResponse)
    def logs(request: Request, level: str = "info", service: str = "", q: str = "", limit: int = 200):
        with session_scope(settings.database_url) as session:
            page = load_logs(session, level, service, q.strip(), limit)
            refresh = 30 if not (q or service or level != "info") else None
            ctx = base_ctx(session, "logs", "Logs", refresh)
            ctx.update(p=page, retention=settings.log_retention_days)
            return templates.TemplateResponse(request, "logs.html", ctx)

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True})

    return app
