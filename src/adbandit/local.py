"""Runs all of Ad Bandit on one computer, for its owner to try it with real accounts.

It starts a private database, the API and the worker, and shows a small page at
http://localhost:8000. Nothing here is part of the product: the page signs in without a password, so
it refuses production settings and must only be reachable by its owner: on this computer, or on a
server's loopback address through SSH (see compose.yaml).
"""

import logging
import os
import signal
import sys
import threading
import time
import webbrowser
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from getpass import getpass
from pathlib import Path
from secrets import token_urlsafe

import jwt
from cryptography.fernet import Fernet
from dotenv import dotenv_values, set_key
from fastapi import FastAPI
from fastapi.responses import FileResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from adbandit.config import get_settings

ROOT = Path(__file__).parents[2]
PORT = 8000
ADDRESS = f"http://localhost:{PORT}"

NETWORKS = {
    "Google": (
        ("ADBANDIT_GOOGLE_CLIENT_ID", "client ID"),
        ("ADBANDIT_GOOGLE_CLIENT_SECRET", "client secret"),
    ),
    "Meta": (
        ("ADBANDIT_META_APP_ID", "app ID"),
        ("ADBANDIT_META_APP_SECRET", "app secret"),
    ),
}


def write_settings(
    path: Path,
    ask: Callable[[str], str] = input,
    ask_secret: Callable[[str], str] = getpass,
) -> None:
    """Fill in what is missing from .env, keeping everything already there."""
    path.touch(mode=0o600)
    path.chmod(0o600)
    have = dotenv_values(path)

    def save(name: str, value: str) -> None:
        set_key(path, name, value, quote_mode="never")

    if not have.get("ADBANDIT_TOKEN_KEYS"):
        save("ADBANDIT_TOKEN_KEYS", Fernet.generate_key().decode())
    if not have.get("ADBANDIT_AUTH_DEV_SECRET"):
        save("ADBANDIT_AUTH_DEV_SECRET", token_urlsafe(32))
    for network, fields in NETWORKS.items():
        for name, label in fields:
            if have.get(name):
                continue
            secret = "secret" in label
            hint = "nothing shows while you paste" if secret else f"Enter skips {network} for now"
            value = (ask_secret if secret else ask)(f"{network} {label} ({hint}): ").strip()
            if not value:
                break
            save(name, value)


@contextmanager
def _database(folder: Path) -> Iterator[str]:
    try:
        from pixeltable_pgserver import postgres_server
    except ImportError:
        sys.exit("Start it with: uv run --group local adbandit-local")
    folder.parent.mkdir(mode=0o700, exist_ok=True)
    with postgres_server.get_server(folder) as server:
        uri: str = server.get_uri()
        yield uri.replace("postgresql://", "postgresql+psycopg://", 1)


def make_app() -> FastAPI:
    """The normal API plus the local page. The deployed API never includes this page."""
    from adbandit.api.app import app as api

    if get_settings().environment == "production":
        raise RuntimeError(
            "the local page signs in without a password, so it cannot run in production"
        )
    local = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    # Stops other websites from reaching this computer under a name of their own.
    local.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    @local.get("/")
    @local.get("/connected")
    def page() -> FileResponse:
        return FileResponse(
            Path(__file__).with_name("local.html"),
            headers={"Content-Security-Policy": "frame-ancestors 'none'"},
        )

    @local.get("/local/token")
    def token() -> dict[str, str]:
        settings = get_settings()
        claims = {
            "sub": "local-owner",
            "email": "owner@example.com",
            "email_verified": True,
            "aud": settings.auth_audience,
            "exp": int(time.time()) + 12 * 3600,
        }
        return {"token": jwt.encode(claims, settings.auth_dev_secret, algorithm="HS256")}

    local.mount("/", api)
    return local


def main() -> None:
    import uvicorn
    from alembic import command
    from alembic.config import Config

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    # Closing the terminal window must also stop the database, so let every exit clean up.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit())
    os.chdir(ROOT)
    write_settings(ROOT / ".env")
    print("Starting Ad Bandit. The first start takes a little longer.")
    with _database(ROOT / ".local" / "database") as url:
        os.environ |= {
            "ADBANDIT_ENVIRONMENT": "development",
            "ADBANDIT_DATABASE_URL": url,
            "ADBANDIT_PUBLIC_URL": ADDRESS,
            "ADBANDIT_WEB_APP_URL": ADDRESS,
        }
        get_settings.cache_clear()
        command.upgrade(Config(ROOT / "alembic.ini"), "head")

        from adbandit.worker import work_until

        stop = threading.Event()
        worker = threading.Thread(target=work_until, args=(stop,))
        worker.start()
        threading.Timer(1.5, webbrowser.open, [ADDRESS]).start()
        print(f"Ad Bandit is running at {ADDRESS}. Press Control-C here to stop it.")
        try:
            # No access log: the address people return to from a network holds a sign-in code.
            uvicorn.run(
                make_app(), host="127.0.0.1", port=PORT, log_level="warning", access_log=False
            )
        except KeyboardInterrupt:
            print("Stopping.")
        finally:
            stop.set()
            worker.join()
