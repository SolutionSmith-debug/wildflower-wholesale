"""Builds the web app and starts the timer that runs autopilot."""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import clock, config, db
from app.actors import NotAllowed, NotFound, Problem
from app.integrations.mail import FolderMail, GraphMail, Mail
from app.money import BadAmount
from app.services import autopilot, papers
from app.services.connection import Connection
from app.services.people import TooMany
from app.web import (
    assistant,
    core,
    entry,
    office_money,
    office_orders,
    office_settings,
    office_stores,
    store,
)

HERE = Path(__file__).parent
log = logging.getLogger("portal")

POLICY = (
    "default-src 'none'; img-src 'self' data:; style-src 'self'; script-src 'self';"
    " font-src 'self'; connect-src 'self'; manifest-src 'self'; form-action 'self'{more};"
    " base-uri 'none'; frame-ancestors 'none'"
)
MAX_BODY = 16 * 1024 * 1024


def _mail(settings: config.Config) -> Mail:
    if settings.mail_mode == "graph":
        return GraphMail(
            settings.graph_tenant, settings.graph_client_id, settings.graph_client_secret
        )
    return FolderMail(settings.data_dir / "sent-mail")


def _timer(portal: core.Portal, stop: threading.Event) -> None:
    """Every minute: queued work and daily emails. Every ten: look for payments."""
    turn = 0
    while not stop.is_set():
        conn = db.connect(portal.config.db_path)
        try:
            tools = portal.tools(conn)
            if turn % 10 == 0:
                autopilot.check_payments(conn, tools)
            autopilot.daily(conn, tools)
            autopilot.work(conn, tools)
        except Exception:
            log.exception("The timer hit a problem and will try again in a minute")
        finally:
            conn.close()
        turn += 1
        stop.wait(60)


def _lifespan(portal: core.Portal) -> Callable[[FastAPI], object]:
    @asynccontextmanager
    async def run(app: FastAPI) -> AsyncIterator[None]:
        stop = threading.Event()
        thread = threading.Thread(target=_timer, args=(portal, stop), daemon=True)
        if portal.config.worker:
            thread.start()
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(app.state.assistant.session_manager.run())
            yield
        stop.set()

    return run


def create(settings: config.Config | None = None) -> FastAPI:
    settings = settings or config.load()
    config.check(settings)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    clock.configure(settings.timezone)
    conn = db.connect(settings.db_path)
    db.migrate(conn)
    conn.close()
    templates = Jinja2Templates(HERE / "templates")
    core.add_filters(templates)
    portal = core.Portal(settings, Connection(settings), _mail(settings), templates)
    app = FastAPI(
        title="Wholesale portal", docs_url=None, redoc_url=None, openapi_url=None,
        lifespan=_lifespan(portal),  # type: ignore[arg-type]
    )  # fmt: skip
    app.state.portal = portal
    logo = settings.data_dir / "logo.png"
    papers.use_logo(logo)
    app.state.logo = logo if logo.is_file() else None
    _add_routes(app, portal)
    _add_errors(app)
    app.middleware("http")(_guard)
    return app


def _add_routes(app: FastAPI, portal: core.Portal) -> None:
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    for part in (entry, office_settings, office_money, office_stores, office_orders, store):
        app.include_router(part.router)
    app.include_router(assistant.router)
    if portal.config.demo:
        app.include_router(entry.practice)
    app.state.assistant = assistant.build(portal)
    app.state.token_paths = assistant.attach(app, portal, app.state.assistant)


async def _guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Refuse forms sent from other sites, and put safety headers on every page."""
    settings = core.portal(request).config
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return PlainTextResponse("That’s too big.", 413)
        origin = request.headers.get("origin")
        site = request.headers.get("sec-fetch-site", "same-origin")
        # Notices and assistants prove who they are another way: a signature, or their own token.
        exempt = {"/hooks/quickbooks", *request.app.state.token_paths}
        if request.url.path not in exempt and (
            (origin and origin != settings.origin) or site not in {"same-origin", "none"}
        ):
            return PlainTextResponse("This form came from another site.", 403)
    reply = await call_next(request)
    more = getattr(request.state, "form_target", "")
    reply.headers.setdefault("Content-Security-Policy", POLICY.format(more=more))
    reply.headers["X-Content-Type-Options"] = "nosniff"
    reply.headers["Referrer-Policy"] = "same-origin"
    reply.headers["X-Robots-Tag"] = "noindex, nofollow"
    if not request.url.path.startswith(("/static/", "/brand/")):
        reply.headers["Cache-Control"] = "no-store"
    if settings.secure_cookies:
        reply.headers["Strict-Transport-Security"] = "max-age=31536000"
    return reply


def _wants_json(request: Request) -> bool:
    return "application/json" in request.headers.get("content-type", "")


def _back(request: Request, words: str) -> Response:
    """Return to the page the form was on, with the reason at the top."""
    if _wants_json(request):
        return JSONResponse({"problem": words}, 422)
    if request.method == "GET":
        return _error(request, 400, "That didn’t work", words)
    parts = urlsplit(request.headers.get("referer", ""))
    settings = core.portal(request).config
    same = f"{parts.scheme}://{parts.netloc}" == settings.origin
    home = "/store" if request.url.path.startswith("/store") else "/office"
    return core.go(parts.path if same and parts.path else home, words)


def _error(request: Request, status: int, title: str, words: str) -> Response:
    request.state.conn = db.connect(core.portal(request).config.db_path)
    try:
        return core.page(request, "error.html", status, title=title, words=words)
    finally:
        request.state.conn.close()


def _add_errors(app: FastAPI) -> None:
    @app.exception_handler(core.SignInNeeded)
    def sign_in(request: Request, error: core.SignInNeeded) -> Response:
        if error.kind == "office":
            return core.go("/practice" if core.portal(request).config.demo else "/office/sign-in")
        return core.go(f"/store/sign-in?next={quote(error.next_path)}")

    @app.exception_handler(Problem)
    def problem(request: Request, error: Problem) -> Response:
        return _back(request, str(error))

    @app.exception_handler(BadAmount)
    def amount(request: Request, error: BadAmount) -> Response:
        return _back(request, str(error))

    @app.exception_handler(core.BadForm)
    def old_form(request: Request, error: core.BadForm) -> Response:
        return _error(request, 403, "This page is out of date", "Go back, reload it and try again.")

    @app.exception_handler(TooMany)
    def slow_down(request: Request, error: TooMany) -> Response:
        return _error(request, 429, "One moment", "That’s a lot of tries. Wait a few minutes.")

    @app.exception_handler(NotAllowed)
    def refused(request: Request, error: NotAllowed) -> Response:
        return _error(request, 403, "That’s not on your account", "Ask the owner if you need it.")

    @app.exception_handler(NotFound)
    @app.exception_handler(404)
    def missing(request: Request, error: Exception) -> Response:
        return _error(
            request, 404, "Nothing here", "This page doesn’t exist or isn’t yours to see."
        )
