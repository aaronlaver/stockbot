from __future__ import annotations

import base64
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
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
STATIC = Path(__file__).parent / "static"
PUBLIC_PATHS = ("/healthz", "/static/", "/favicon.ico")  # no password: health check and icons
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

    fixed_profiles, fixed_brokers = profiles, brokers  # tests pass these in; otherwise reread each request
    broker_cache: dict[tuple[str, str], Broker] = {}

    def current_setup() -> tuple[list[Profile], dict[str, Broker]]:
        if fixed_profiles is not None and fixed_brokers is not None:
            return fixed_profiles, fixed_brokers
        profs = fixed_profiles if fixed_profiles is not None else all_profiles(settings)
        if fixed_brokers is not None:
            return profs, fixed_brokers
        out = {}
        for p in profs:
            if not p.has_keys:
                continue
            key = (p.id, p.alpaca_key)
            if key not in broker_cache:
                b = profile_broker(p)
                if b is None:
                    continue
                broker_cache[key] = b
            out[p.id] = broker_cache[key]
        return profs, out

    if market is None:
        market = market_data(settings)

    app = FastAPI(title="stockbot", docs_url=None, redoc_url=None)
    from fastapi.staticfiles import StaticFiles

    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        from fastapi.responses import FileResponse

        return FileResponse(STATIC / "favicon-32.png", media_type="image/png")

    templates = Jinja2Templates(directory=str(TEMPLATES))
    import json as _json

    templates.env.filters.update(money=_money, pct=_pct, ago=_ago, local=_local, tone=_tone,
                                 fromjson=lambda v: _json.loads(v) if v else None)

    if settings.web_password:

        @app.middleware("http")
        async def basic_auth(request: Request, call_next):
            if not request.url.path.startswith(PUBLIC_PATHS):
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
        profiles, brokers = current_setup()
        return {"tab": tab, "title": title, "refresh": refresh, "now": utcnow(),
                "errors_24h": errors_last_24h(session), "profiles": profiles, "current": current,
                "brokers": brokers, "settings": settings}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, p: str | None = None):
        profiles, brokers = current_setup()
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
        profiles, brokers = current_setup()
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

    @app.get("/exclude", response_class=HTMLResponse)
    def exclude_page(request: Request, msg: str = "", err: str = ""):
        from stockbot import exclusions

        profiles, brokers = current_setup()
        with session_scope(settings.database_url) as session:
            ctx = base_ctx(session, "exclude", "Exclude list", None)
            held: dict[str, list[str]] = {}
            for p in profiles:
                b = brokers.get(p.id)
                if b is None:
                    continue
                try:
                    for h in b.holdings():
                        held.setdefault(h.symbol, []).append(p.name)
                except Exception:
                    pass
            ctx.update(rows=exclusions.listing(session), names=exclusions.name_listing(session),
                       msg=msg, err=err, held=held)
            return templates.TemplateResponse(request, "exclude.html", ctx)

    async def _form(request: Request) -> dict[str, str]:
        from urllib.parse import parse_qs

        body = (await request.body()).decode("utf-8", "replace")
        return {k: v[0] for k, v in parse_qs(body).items()}

    @app.get("/exclude/search")
    def exclude_search(q: str = ""):
        from stockbot import exclusions

        with session_scope(settings.database_url) as session:
            return JSONResponse(exclusions.search(session, q))

    @app.post("/exclude/add")
    async def exclude_add(request: Request):
        from urllib.parse import quote

        from stockbot import exclusions

        f = await _form(request)
        note = f.get("note", "")
        with session_scope(settings.database_url) as session:
            try:
                if f.get("mode") == "name":
                    pat, matches = exclusions.add_name(session, f.get("query", ""), note)
                    tickers = ", ".join(sym for sym, _ in matches) or "nothing yet"
                    msg = f'Every company named "{pat}" is excluded ({tickers}).'
                else:
                    sym = exclusions.add(session, f.get("symbol") or f.get("query", ""), note)
                    msg = f"{sym} added. No profile will buy it."
            except ValueError as e:
                return RedirectResponse(f"/exclude?err={quote(str(e))}", status_code=303)
        return RedirectResponse(f"/exclude?msg={quote(msg)}", status_code=303)

    @app.post("/exclude/remove-name")
    async def exclude_remove_name(request: Request):
        from urllib.parse import quote

        from stockbot import exclusions

        f = await _form(request)
        try:
            nid = int(f.get("id", ""))
        except ValueError:
            return RedirectResponse("/exclude", status_code=303)
        with session_scope(settings.database_url) as session:
            pat = exclusions.remove_name(session, nid)
        return RedirectResponse(f"/exclude?msg={quote(f'Company name "{pat}" removed.' if pat else 'Already removed.')}", status_code=303)

    @app.post("/exclude/remove")
    async def exclude_remove(request: Request):
        from urllib.parse import quote

        from stockbot import exclusions

        f = await _form(request)
        sym = f.get("symbol", "").strip().upper()
        with session_scope(settings.database_url) as session:
            exclusions.remove(session, sym)
        return RedirectResponse(f"/exclude?msg={quote(sym + ' removed.')}", status_code=303)

    def defaults_and_effective(session):
        from stockbot.agent import overrides as ov
        from stockbot.agent.service import file_profiles

        defaults = fixed_profiles if fixed_profiles is not None else file_profiles(settings)
        return defaults, ov.apply(defaults, session)

    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request, msg: str = "", err: str = "", p: str = ""):
        from stockbot.agent import overrides as ov

        with session_scope(settings.database_url) as session:
            defaults, effective = defaults_and_effective(session)
            cards = []
            for d, e in zip(defaults, effective):
                fields = [{"f": f, "value": f.get(e), "default": f.get(d), "changed": not ov._same(f.get(e), f.get(d))}
                          for f in ov.FIELDS if f.applies(d)]
                cards.append({"profile": e, "groups": ov.grouped(fields), "n_changed": sum(x["changed"] for x in fields)})
            ids = [c["profile"].id for c in cards]
            focus = p if p in ids else next((c["profile"].id for c in cards if c["profile"].enabled), ids[0] if ids else "")
            ctx = base_ctx(session, "settings", "Settings", None)
            ctx.update(cards=cards, changes=ov.recent_changes(session), fields=ov.BY_KEY, msg=msg, err=err, focus=focus,
                       names={d.id: d.name for d in defaults})
            return templates.TemplateResponse(request, "settings.html", ctx)

    @app.post("/settings/save")
    async def settings_save(request: Request):
        from urllib.parse import quote

        from stockbot.agent import overrides as ov

        f = await _form(request)
        pid = f.get("profile", "")
        with session_scope(settings.database_url) as session:
            defaults, _ = defaults_and_effective(session)
            prof = next((d for d in defaults if d.id == pid), None)
            if prof is None:
                return RedirectResponse(f"/settings?err={quote('Unknown profile')}", status_code=303)
            try:
                changes = ov.save(session, prof, f)
            except ValueError as e:
                return RedirectResponse(f"/settings?p={pid}&err={quote(f'{prof.name}: {e}')}", status_code=303)
        if not changes:
            msg = f"{prof.name}: nothing changed."
        else:
            msg = f"{prof.name}: saved " + ", ".join(
                f"{ov.BY_KEY[k].label.lower()} {ov.BY_KEY[k].display(o)} → {ov.BY_KEY[k].display(n)}" for k, o, n in changes
            ) + ". Takes effect at the next pass."
        return RedirectResponse(f"/settings?p={pid}&msg={quote(msg)}", status_code=303)

    @app.post("/settings/reset")
    async def settings_reset(request: Request):
        from urllib.parse import quote

        from stockbot.agent import overrides as ov

        f = await _form(request)
        pid = f.get("profile", "")
        with session_scope(settings.database_url) as session:
            defaults, _ = defaults_and_effective(session)
            prof = next((d for d in defaults if d.id == pid), None)
            if prof is None:
                return RedirectResponse(f"/settings?err={quote('Unknown profile')}", status_code=303)
            n = ov.reset(session, prof)
        msg = f"{prof.name}: {n} setting{'s' if n != 1 else ''} reset to profiles.toml." if n else f"{prof.name} already matches profiles.toml."
        return RedirectResponse(f"/settings?p={pid}&msg={quote(msg)}", status_code=303)

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True})

    return app
