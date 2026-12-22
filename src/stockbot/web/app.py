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

    def live_info(session, profiles: list[Profile]) -> dict | None:
        """Live account status for the header chip and themes, or None when there's no live account."""
        from stockbot import live

        lp = next((p for p in profiles if p.live), None)
        if lp is None:
            return None
        st = live.state(session)
        src = next((p for p in profiles if p.id == st.follows), None)
        return {"status": st.status, "reason": st.reason, "follows": src.name if src else "nothing yet",
                "follows_id": st.follows, "locked": not settings.live_trading, "changed_at": st.changed_at,
                "baseline": st.baseline_equity}

    def base_ctx(session, tab: str, title: str, refresh: int | None, current: Profile | None = None,
                 theme: str | None = None) -> dict:
        profiles, brokers = current_setup()
        info = live_info(session, profiles)
        if theme is None and current is not None:
            theme = ("live" if info and info["status"] == "running" else "paused") if current.live else "paper"
        return {"tab": tab, "title": title, "refresh": refresh, "now": utcnow(),
                "errors_24h": errors_last_24h(session), "profiles": profiles, "current": current,
                "brokers": brokers, "settings": settings, "live_info": info, "theme": theme or "neutral"}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request, p: str | None = None, msg: str = "", err: str = "", view: str = ""):
        profiles, brokers = current_setup()
        if not p:  # open on the real-money account when there is one
            p = next((x.id for x in profiles if x.live), None)
        prof = get_profile(profiles, p)
        show_settings = view == "settings"
        with session_scope(settings.database_url) as session:
            d = build_dashboard(session, brokers.get(prof.id), profile_id=prof.id)
            # no auto-refresh while settings are open, so edits aren't lost
            ctx = base_ctx(session, "dashboard", prof.name, None if show_settings else 60, prof)
            ctx.update(profile_settings(session, prof, profiles, brokers), show_settings=show_settings)
            ctx.update(d=d, equity_path=equity_svg_path(d.equity), msg=msg, err=err,
                       run_blocker=pass_blocker(prof, brokers, d),
                       model=f"{settings.scorer_provider} / {scorer_model(settings)}",
                       next_pass=next_slot(utcnow(), prof.trade_times))
            return templates.TemplateResponse(request, "dashboard.html", ctx)

    def pass_blocker(prof: Profile, brokers: dict, d=None) -> str | None:
        """Why "Run a pass now" can't be used for this profile right now, or None."""
        if not settings.agent_enabled:
            return "Agents are turned off (AGENT_ENABLED=false)."
        if prof.live and not prof.enabled:
            return "The live account is paused. Resume it first."
        if not prof.enabled:
            return "This profile is off."
        if prof.id not in brokers:
            return "This profile has no Alpaca keys."
        if d is not None and d.clock is not None and not d.clock.is_open:
            return "The market is closed, so a pass would only skip."
        return None

    def _dash(pid: str, msg: str = "", err: str = "", settings_view: bool = False):
        from urllib.parse import quote

        q = f"&msg={quote(msg)}" if msg else (f"&err={quote(err)}" if err else "")
        v = "&view=settings" if settings_view else ""
        return RedirectResponse(f"/?p={quote(pid)}{v}{q}", status_code=303)

    @app.post("/pass/run")
    async def run_pass_now(request: Request):
        from stockbot.agent import request_pass

        f = await _form(request)
        as_json = request.headers.get("x-requested-with") == "fetch"  # the dashboard's progress popup
        profiles, brokers = current_setup()
        prof = next((x for x in profiles if x.id == f.get("p", "")), None)
        if prof is None:
            return JSONResponse({"error": "Unknown profile."}) if as_json else RedirectResponse("/", status_code=303)
        why = pass_blocker(prof, brokers)
        if why:
            return JSONResponse({"error": why}) if as_json else _dash(prof.id, err=why)
        with session_scope(settings.database_url) as session:
            run, why = request_pass(session, prof.id, prof.model if prof.strategy == "claude" else None)
            run_id = run.id if run is not None else None
        if run_id is None:
            return JSONResponse({"error": why}) if as_json else _dash(prof.id, err=why)
        if as_json:
            return JSONResponse({"id": run_id})
        return _dash(prof.id, msg="Pass requested. Within a minute it plans its trades, and nothing is placed until "
                                  "you approve them here.")

    @app.get("/pass/status/{run_id}")
    def pass_status(run_id: int):
        """Progress and outcome of one trading pass, for the dashboard's popup."""
        from datetime import timedelta

        from sqlalchemy import select

        from stockbot.db.models import AgentRun, Decision

        with session_scope(settings.database_url) as session:
            run = session.get(AgentRun, run_id)
            if run is None or run.kind != "trade":
                return JSONResponse({"error": "No such pass."}, status_code=404)
            from stockbot.agent.runner import AWAITING, PLAN_TTL, plan_expired

            if run.status == AWAITING and plan_expired(run):
                run.status, run.summary = "skipped", "Plan expired: not approved within 10 minutes, so nothing was placed."
                session.commit()
            actions, plan, expires = [], None, None
            if run.status == AWAITING:
                plan = (run.detail or {}).get("preview", [])
                made = (run.detail or {}).get("planned_at")
                expires = _local(datetime.fromisoformat(made) + PLAN_TTL, "%-I:%M %p") if made else None
            elif run.status not in ("queued", "running", "approved"):
                start = ensure_utc(run.started_at)
                for d in session.scalars(select(Decision).where(
                        Decision.profile == run.profile, Decision.created_at >= start,
                        Decision.created_at <= start + timedelta(minutes=15)).order_by(Decision.id)):
                    amount = (_money(d.notional) if d.notional else (f"{d.qty:g} shares" if d.qty else ""))
                    actions.append({"symbol": d.symbol, "side": d.side, "amount": amount,
                                    "status": {"submitted": "placed", "rejected": "blocked"}.get(d.status, d.status),
                                    "reason": d.reason})
            return JSONResponse({"status": run.status, "summary": run.summary or "", "cost": run.cost_usd or 0.0,
                                 "actions": actions, "plan": plan, "expires": expires})

    @app.post("/pass/approve/{run_id}")
    def pass_approve(run_id: int):
        from stockbot.agent import approve_plan
        from stockbot.db.models import AgentRun

        profiles, brokers = current_setup()
        with session_scope(settings.database_url) as session:
            run = session.get(AgentRun, run_id)
            if run is None or run.kind != "trade":
                return JSONResponse({"error": "No such pass."}, status_code=404)
            prof = next((x for x in profiles if x.id == run.profile), None)
            why = "This profile is gone." if prof is None else pass_blocker(prof, brokers)
            if why:
                return JSONResponse({"error": why})
            why = approve_plan(session, run)
        return JSONResponse({"error": why} if why else {"ok": True})

    @app.post("/pass/cancel/{run_id}")
    def pass_cancel(run_id: int):
        from stockbot.agent import cancel_plan
        from stockbot.db.models import AgentRun

        with session_scope(settings.database_url) as session:
            run = session.get(AgentRun, run_id)
            if run is not None and run.kind == "trade":
                cancel_plan(session, run)
        return JSONResponse({"ok": True})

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
        defaults = [p for p in defaults if not p.live]  # the live account has its own panel
        return defaults, ov.apply(defaults, session)

    def profile_settings(session, prof: Profile, profiles: list[Profile], brokers: dict) -> dict:
        """What the dashboard's Settings section needs for one profile."""
        from stockbot.agent import overrides as ov

        defaults, effective = defaults_and_effective(session)
        card = None
        for dflt, e in zip(defaults, effective):
            if dflt.id == prof.id:
                fields = [{"f": f, "value": f.get(e), "default": f.get(dflt), "changed": not ov._same(f.get(e), f.get(dflt))}
                          for f in ov.FIELDS if f.applies(dflt)]
                card = {"profile": e, "groups": ov.grouped(fields), "n_changed": sum(x["changed"] for x in fields)}
        livep = live_panel(session, prof, brokers.get("live"), effective) if prof.live else None
        changes = [ch for ch in ov.recent_changes(session, 200) if ch.profile == prof.id][:40]
        return {"c": card, "live": livep, "changes": changes, "fields": ov.BY_KEY}

    @app.get("/settings")
    def settings_page(p: str = "", msg: str = "", err: str = ""):
        """Settings now live on each profile's dashboard; old links land there."""
        profiles, _ = current_setup()
        pid = p if any(x.id == p for x in profiles) else ""
        return _dash(pid, msg, err, settings_view=True)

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
                return _dash("", err="Unknown profile", settings_view=True)
            try:
                changes = ov.save(session, prof, f)
            except ValueError as e:
                return _dash(pid, err=f"{prof.name}: {e}", settings_view=True)
        if not changes:
            msg = f"{prof.name}: nothing changed."
        else:
            msg = f"{prof.name}: saved " + ", ".join(
                f"{ov.BY_KEY[k].label.lower()} {ov.BY_KEY[k].display(o)} → {ov.BY_KEY[k].display(n)}" for k, o, n in changes
            ) + ". Takes effect at the next pass."
        return _dash(pid, msg, settings_view=True)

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
                return _dash("", err="Unknown profile", settings_view=True)
            n = ov.reset(session, prof)
        msg = f"{prof.name}: {n} setting{'s' if n != 1 else ''} reset to profiles.toml." if n else f"{prof.name} already matches profiles.toml."
        return _dash(pid, msg, settings_view=True)

    # ------------------------------------------------------------ live money

    def live_panel(session, lp: Profile, broker, effective: list[Profile]) -> dict:
        from stockbot import live

        st = live.state(session)
        out = {"state": st, "profile": lp, "followable": live.followable(effective), "account": None, "error": None,
               "checks": [], "locked": not settings.live_trading, "password": bool(settings.web_password),
               "caps": {"order": settings.live_max_order_usd, "day": settings.live_max_daily_buy_usd,
                        "loss_usd": settings.live_max_loss_usd, "loss_pct": settings.live_max_loss_pct}}
        if broker is None:
            out["error"] = "No Alpaca keys: add LIVE_ALPACA_API_KEY and LIVE_ALPACA_SECRET_KEY to .env."
            return out
        try:
            out["account"] = broker.account()
            out["holdings"] = broker.holdings()
        except Exception as e:
            out["error"] = f"Couldn't read the live account: {e}"
            return out
        checks = out["checks"]
        checks.append(("Real-money account", not broker.paper,
                       "Connected to Alpaca's live endpoint." if not broker.paper else "These keys are for a paper account."))
        checks.append(("Account active", out["account"].status.upper() == "ACTIVE", f"Alpaca status: {out['account'].status}."))
        try:
            cfg = broker.account_config()
            checks.append(("Shorting off", not cfg.get("shorting_enabled"),
                           "Off." if not cfg.get("shorting_enabled") else "On: turn it off under Configuration in Alpaca."))
            mult = cfg.get("max_margin_multiplier") or "default"
            checks.append(("Margin multiplier 1", str(mult) in ("1", "1.0"),
                           f"Set to {mult}." + ("" if str(mult) in ("1", "1.0") else " Set Max Margin Multiplier to 1 in Alpaca.")))
        except Exception as e:
            checks.append(("Account settings", False, f"Couldn't read them: {e}"))
        checks.append(("Dashboard password", bool(settings.web_password),
                       "Set." if settings.web_password else "Set WEB_PASSWORD in .env: this page controls real money."))
        checks.append(("Live trading unlocked", settings.live_trading,
                       "LIVE_TRADING=true." if settings.live_trading else "Locked: no orders until LIVE_TRADING=true in .env."))
        return out

    def _live_broker():
        profiles, brokers = current_setup()
        return next((p for p in profiles if p.live), None), brokers.get("live")

    def _back(msg: str = "", err: str = "", to: str = ""):
        """Back to the live dashboard, with its Settings section open if that's where the form was."""
        return _dash("live", msg, err, settings_view=(to == "settings"))

    @app.post("/live/pause")
    async def live_pause(request: Request):
        from stockbot import live

        f = await _form(request)
        lp, broker = _live_broker()
        with session_scope(settings.database_url) as session:
            live.pause(session, "Paused by you.", broker)
        return _back("Paused. Nothing runs on the live account until you resume it, and open orders were cancelled.",
                     to=f.get("back", ""))

    @app.post("/live/resume")
    async def live_resume(request: Request):
        from stockbot import live

        f = await _form(request)
        if f.get("confirm", "").strip() != "LIVE":
            return _back(to=f.get("back", ""), err="Type LIVE to resume.")
        if not settings.web_password:
            return _back(to=f.get("back", ""), err="Set WEB_PASSWORD in .env first: this page controls real money.")
        lp, broker = _live_broker()
        if lp is None or broker is None:
            return _back(to=f.get("back", ""), err="No live account keys in .env.")
        if broker.paper:
            return _back(to=f.get("back", ""), err="These keys are for a paper account, not your live one.")
        try:
            acct = broker.account()
        except Exception as e:
            return _back(to=f.get("back", ""), err=f"Couldn't read the live account: {e}")
        with session_scope(settings.database_url) as session:
            try:
                live.resume(session, acct.equity)
            except ValueError as e:
                return _back(to=f.get("back", ""), err=str(e))
        lock = "" if settings.live_trading else " It's still locked in .env, so it won't place orders until LIVE_TRADING=true."
        return _back(to=f.get("back", ""), msg=f"Running. The loss limit counts from ${acct.equity:,.2f}.{lock}")

    @app.post("/live/follow")
    async def live_follow(request: Request):
        from stockbot import live

        f = await _form(request)
        pid = f.get("profile", "")
        profiles, _ = current_setup()
        if pid not in {p.id for p in live.followable(profiles)}:
            return _back(to=f.get("back", ""), err="Pick a paper profile to follow.")
        lp, broker = _live_broker()
        sold = []
        with session_scope(settings.database_url) as session:
            if f.get("sell_all") and f.get("confirm_sell", "").strip() == "SELL":
                if not settings.live_trading or broker is None or broker.paper:
                    return _back(to=f.get("back", ""), err="Can't sell: live trading is locked in .env or the keys aren't for a live account.")
                sold = live.sell_everything(session, broker, "sold everything when switching strategies (you asked)")
            elif f.get("sell_all"):
                return _back(to=f.get("back", ""), err="Type SELL to confirm selling everything, or untick the box.")
            live.follow(session, pid)
        name = next((p.name for p in profiles if p.id == pid), pid)
        extra = f" Sold {len(sold)} holding{'s' if len(sold) != 1 else ''}: {', '.join(sold)}." if sold else " Current holdings were kept."
        return _back(to=f.get("back", ""), msg=f"Now following {name}.{extra}")

    @app.post("/live/sell-all")
    async def live_sell_all(request: Request):
        from stockbot import live

        f = await _form(request)
        if f.get("confirm", "").strip() != "SELL":
            return _back(to=f.get("back", ""), err="Type SELL to confirm.")
        lp, broker = _live_broker()
        if not settings.live_trading or broker is None or broker.paper:
            return _back(to=f.get("back", ""), err="Can't sell: live trading is locked in .env or the keys aren't for a live account.")
        with session_scope(settings.database_url) as session:
            live.pause(session, "Paused after selling everything.", broker)
            sold = live.sell_everything(session, broker, "sold everything (you asked)")
        return _back(to=f.get("back", ""), msg=f"Paused, and sell orders placed for {len(sold)} holding{'s' if len(sold) != 1 else ''}"
                     + (f": {', '.join(sold)}." if sold else ".") + " If the market is closed they fill at the next open.")

    @app.get("/healthz")
    def healthz():
        return JSONResponse({"ok": True})

    return app
