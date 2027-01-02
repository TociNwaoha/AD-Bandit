"""The hosted web page: sign-in, the dashboard, and the public pages that ad networks ask for.

Unlike local.py this is safe on a public https address. It only starts with production settings.
"""

import secrets
from html import escape
from pathlib import Path
from string import Template
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.trustedhost import TrustedHostMiddleware

from adbandit.api.deps import Db, check_origin, session_cookie
from adbandit.config import get_settings
from adbandit.data_deletion import delete_meta_user, read_signed_request
from adbandit.models import DeletionRequest
from adbandit.passwords import (
    MAX_LENGTH,
    MIN_LENGTH,
    SESSION_DAYS,
    TooManyAttempts,
    check_password,
    end_session,
    link_user,
    session_user,
    start_session,
    use_link,
)

HERE = Path(__file__).parent
MAX_FORM = 20_000
LAYOUT = Template("""<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>$title</title>
<style>
  :root { color-scheme: light dark; --line: color-mix(in srgb, currentColor 18%, transparent);
          --bad: #c0362c; }
  @media (prefers-color-scheme: dark) { :root { --bad: #ff8a80; } }
  body { font: 16px/1.6 system-ui, sans-serif; max-width: 65ch; margin: 0 auto;
         padding: 32px 20px; }
  h1 { font-size: 26px; line-height: 1.25; } h2 { font-size: 18px; margin-top: 32px; }
  .bad { color: var(--bad); }
  form { display: grid; gap: 6px; max-width: 320px; }
  label { margin-top: 10px; }
  input, button { font: inherit; padding: 8px 12px; }
  button { margin-top: 16px; }
  footer { margin-top: 48px; padding-top: 12px; border-top: 1px solid var(--line); }
  footer a { margin-right: 16px; }
</style>
<main>
$body
</main>
<footer><a href="/">Ad Bandit</a><a href="/privacy">Privacy policy</a>
<a href="/data-deletion">Delete your data</a></footer>
</html>
""")


async def read_form(request: Request) -> dict[str, str]:
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > MAX_FORM:
            raise HTTPException(413, "this form is too large")
    return {k: v[0] for k, v in parse_qs(body.decode(errors="replace")).items()}


Form = Annotated[dict[str, str], Depends(read_form)]


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    name = title if title.startswith("Ad Bandit") else f"{title} · Ad Bandit"
    return HTMLResponse(LAYOUT.substitute(title=escape(name), body=body), status)


def _problem(text: str) -> str:
    return f'<p class="bad" role="alert">{escape(text)}</p>' if text else ""


def _sign_in_page(problem: str = "", email: str = "", status: int = 200) -> Response:
    return _page(
        "Sign in",
        f"""<h1>Sign in to Ad Bandit</h1>{_problem(problem)}
<form method="post" action="/sign-in">
  <label for="email">Email</label>
  <input id="email" name="email" type="email" autocomplete="username" required
    value="{escape(email)}">
  <label for="password">Password</label>
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button>Sign in</button>
</form>
<p>Accounts are by invitation for now. If you forgot your password, write to
{escape(get_settings().contact_email)}.</p>""",
        status,
    )


def _password_page(link: str, email: str, problem: str = "", status: int = 200) -> Response:
    return _page(
        "Choose a password",
        f"""<h1>Choose a password</h1>{_problem(problem)}
<form method="post" action="/set-password">
  <input type="hidden" name="link" value="{escape(link)}">
  <label for="email">Email</label>
  <input id="email" type="email" autocomplete="username" readonly value="{escape(email)}">
  <label for="password">Password, {MIN_LENGTH} characters or more</label>
  <input id="password" name="password" type="password" autocomplete="new-password" required
    minlength="{MIN_LENGTH}" maxlength="{MAX_LENGTH}">
  <button>Save and sign in</button>
</form>""",
        status,
    )


def _old_link() -> Response:
    return _page(
        "Link not valid",
        "<h1>This link no longer works</h1><p>It may be too old or already used. "
        f"Write to {escape(get_settings().contact_email)} for a new one.</p>",
        400,
    )


def _signed_in(token: str) -> Response:
    response = RedirectResponse("/", 303)
    response.set_cookie(
        session_cookie(),
        token,
        max_age=SESSION_DAYS * 24 * 3600,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return response


def make_app() -> FastAPI:
    from adbandit.api.app import app as api

    settings = get_settings()
    if settings.environment != "production":
        raise RuntimeError("the hosted page needs production settings; see deploy/go-public.sh")
    web = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    # The server itself uses the last two to check that the page is up.
    hosts = [urlsplit(settings.public_url).hostname or "", "localhost", "127.0.0.1"]
    web.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @web.middleware("http")
    async def protect(request: Request, call_next: RequestResponseEndpoint) -> Response:
        request.state.nonce = secrets.token_urlsafe(16)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            f"default-src 'none'; script-src 'nonce-{request.state.nonce}'; "
            "style-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; "
            "img-src data:; base-uri 'none'; frame-ancestors 'none'"
        )
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        # Not "no-referrer": browsers would then hide where our own forms come from.
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @web.get("/")
    @web.get("/connected")
    def home(request: Request, session: Db) -> Response:
        cookie = request.cookies.get(session_cookie())
        if not cookie or session_user(session, cookie) is None:
            return _page("Ad Bandit", (HERE / "pages" / "welcome.html").read_text())
        page = (HERE / "local.html").read_text()
        page = page.replace('data-sign-in="local"', 'data-sign-in="password"')
        return HTMLResponse(page.replace("<script>", f'<script nonce="{request.state.nonce}">'))

    @web.get("/sign-in")
    def sign_in_page() -> Response:
        return _sign_in_page()

    @web.post("/sign-in", dependencies=[Depends(check_origin)])
    def sign_in(form: Form, session: Db) -> Response:
        email = form.get("email", "")
        try:
            user = check_password(session, email, form.get("password", ""))
        except TooManyAttempts:
            return _sign_in_page("Too many attempts. Wait 15 minutes and try again.", email, 429)
        if user is None:
            return _sign_in_page("That email and password do not match.", email, 400)
        token = start_session(session, user.id)
        session.commit()
        return _signed_in(token)

    @web.post("/sign-out", dependencies=[Depends(check_origin)])
    def sign_out(request: Request, session: Db) -> Response:
        end_session(session, request.cookies.get(session_cookie(), ""))
        session.commit()
        response = RedirectResponse("/", 303)
        response.delete_cookie(session_cookie(), path="/", secure=True, httponly=True)
        return response

    @web.get("/set-password")
    def set_password_page(session: Db, link: str = "") -> Response:
        user = link_user(session, link)
        return _password_page(link, user.email) if user else _old_link()

    @web.post("/set-password", dependencies=[Depends(check_origin)])
    def set_password(form: Form, session: Db) -> Response:
        link = form.get("link", "")
        user = link_user(session, link)
        if user is None:
            return _old_link()
        try:
            user_id = use_link(session, link, form.get("password", ""))
        except ValueError as e:
            return _password_page(link, user.email, str(e), 400)
        if user_id is None:
            return _old_link()
        token = start_session(session, user_id)
        session.commit()
        return _signed_in(token)

    def about(name: str) -> str:
        return Template((HERE / "pages" / name).read_text()).substitute(
            operator=escape(settings.operator_name), contact=escape(settings.contact_email)
        )

    @web.get("/privacy")
    def privacy() -> Response:
        return _page("Privacy policy", about("privacy.html"))

    @web.get("/data-deletion")
    def deletion_page() -> Response:
        return _page("Delete your data", about("data-deletion.html"))

    @web.get("/data-deletion/{code}")
    def deletion_status(code: str, session: Db) -> Response:
        request = session.get(DeletionRequest, code)
        if request is None:
            return _page(
                "Request not found",
                "<h1>We cannot find this request</h1><p>Check the code and try again.</p>",
                404,
            )
        return _page(
            "Your data was deleted",
            "<h1>Your data was deleted</h1><p>Everything Ad Bandit read through your Meta sign-in "
            f"was deleted on {request.created_at:%d %B %Y}. Confirmation code: {escape(code)}</p>",
        )

    @web.post("/meta/data-deletion")
    def delete_for_meta(form: Form, session: Db) -> Response:
        """Meta calls this when someone removes the app and asks for their data to be deleted."""
        person = read_signed_request(form.get("signed_request", ""), settings.meta_app_secret)
        if person is None:
            raise HTTPException(400, "this request was not signed by Meta")
        code = delete_meta_user(session, person)
        session.commit()
        url = f"{settings.public_url.rstrip('/')}/data-deletion/{code}"
        return JSONResponse({"url": url, "confirmation_code": code})

    web.mount("/", api)
    return web
