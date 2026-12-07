"""Scrub the DEBUG login HAR so it holds no credentials (SHK-12).

Playwright records everything: the login form post (username and
password), cookies, the Auth0 code in the redirect, and JSON bodies that
can carry tokens. The HAR is only for debugging the login page's
behaviour, so all of that is stripped once the browser closes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

logger = logging.getLogger(__name__)

REDACTED = "REDACTED"
_SECRET_HEADERS = frozenset({
    "authorization", "cookie", "set-cookie", "proxy-authorization",
    "x-api-key", "x-auth-token",
})
_URL_HEADERS = frozenset({"location", "referer", "origin"})
_SECRET_PARAMS = frozenset({
    "code", "state", "code_verifier", "code_challenge", "password",
    "username", "email", "access_token", "id_token", "refresh_token",
    "token", "client_secret", "nonce", "session_token", "ticket",
    "login_hint",
})


def _scrub_url(url: Any) -> Any:
    if not isinstance(url, str) or not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return REDACTED

    def clean(qs: str) -> str:
        pairs = parse_qsl(qs, keep_blank_values=True)
        if not pairs:
            return qs
        return urlencode([
            (k, REDACTED if k.lower() in _SECRET_PARAMS else v) for k, v in pairs
        ])

    return urlunsplit((
        parts.scheme, parts.netloc, parts.path, clean(parts.query), clean(parts.fragment),
    ))


def _scrub_headers(headers: Any) -> list:
    out = []
    for h in headers if isinstance(headers, list) else []:
        if not isinstance(h, dict):
            continue
        name = str(h.get("name", "")).lower()
        if name in _SECRET_HEADERS:
            continue
        if name in _URL_HEADERS:
            h = {**h, "value": _scrub_url(h.get("value"))}
        out.append(h)
    return out


def _scrub_params(params: Any) -> list:
    out = []
    for p in params if isinstance(params, list) else []:
        if isinstance(p, dict):
            if str(p.get("name", "")).lower() in _SECRET_PARAMS:
                p = {**p, "value": REDACTED}
            out.append(p)
    return out


def scrub_har_data(har: dict) -> dict:
    """Return the HAR with credentials, cookies, codes and tokens removed."""
    entries = har.get("log", {}).get("entries", [])
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        req = entry.get("request")
        if isinstance(req, dict):
            req.pop("postData", None)
            req["cookies"] = []
            req["headers"] = _scrub_headers(req.get("headers"))
            req["url"] = _scrub_url(req.get("url"))
            req["queryString"] = _scrub_params(req.get("queryString"))
        resp = entry.get("response")
        if isinstance(resp, dict):
            resp["cookies"] = []
            resp["headers"] = _scrub_headers(resp.get("headers"))
            resp["redirectURL"] = _scrub_url(resp.get("redirectURL"))
            content = resp.get("content")
            if isinstance(content, dict) and "html" not in str(content.get("mimeType", "")):
                # JSON and the like can carry tokens; HTML is what's
                # useful for debugging the login page.
                content.pop("text", None)
    return har


def scrub_har_file(path: str | Path) -> None:
    """Scrub a HAR in place (0600). If it can't be scrubbed, delete it."""
    path = Path(path)
    if not path.exists():
        return
    try:
        har = json.loads(path.read_text(encoding="utf-8"))
        data = json.dumps(scrub_har_data(har), indent=1)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".har-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        logger.debug("Scrubbed login HAR at %s (never share it unreviewed)", path)
    except Exception:
        logger.warning("Couldn't scrub the login HAR; deleting it", exc_info=True)
        with contextlib.suppress(OSError):
            path.unlink()
