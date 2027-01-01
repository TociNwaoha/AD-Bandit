"""Calls to real networks. Errors raised here never contain addresses, tokens or secrets."""

import logging
from typing import Any

import httpx

from adbandit.networks.base import NetworkError, TemporaryNetworkError

# httpx logs full addresses, and some of Meta's carry the app secret.
logging.getLogger("httpx").setLevel(logging.WARNING)

client = httpx.Client(timeout=60)


def call(who: str, method: str, url: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
    """Make a request and return its status and JSON body, whatever the status is."""
    try:
        response = client.request(method, url, **kwargs)
    except httpx.HTTPError as e:
        # "from None" keeps the original error, and the address inside it, out of the logs.
        raise TemporaryNetworkError(f"{who} did not answer ({type(e).__name__})") from None
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        kind = TemporaryNetworkError if response.status_code >= 500 else NetworkError
        raise kind(f"{who} sent an answer that is not JSON (HTTP {response.status_code})")
    return response.status_code, body
