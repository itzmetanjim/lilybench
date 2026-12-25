"""Talking to Slack: credentials, the API client and its write guard.

Three kinds of token are used:

* ``session``: a browser session, xoxc token plus the ``d`` cookie (xoxd).
  Its messages look typed by a person.
* ``user``: an app's user token (xoxp). Slack stamps its messages with
  ``bot_id``, ``app_id`` and ``bot_profile``, so some agents ignore them.
* ``bot``: an app's bot token (xoxb), used for seed messages and replies.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import requests

from . import __version__

API_URL = "https://slack.com/api/"

READS = frozenset(
    "auth.test users.info conversations.info conversations.members conversations.replies conversations.history "
    "conversations.open pins.list chat.getPermalink files.info".split()
)
_TOKEN_RE = re.compile(r"xox[a-z](?:\.xox[a-z])?-[A-Za-z0-9%._+/=-]{6,}|xapp-[A-Za-z0-9-]{6,}|e2b_[A-Za-z0-9]{8,}")


class SlackError(Exception):
    def __init__(self, method: str, error: str, body: dict | None = None) -> None:
        super().__init__(f"{method}: {error}")
        self.method, self.error, self.body = method, error, body or {}


class NoAnswer(SlackError):
    """The request may or may not have run."""


class CredentialError(ValueError):
    pass


class GuardError(RuntimeError):
    """A write outside the channels this run may touch."""


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for s in sorted((s for s in secrets if len(s) > 7), key=len, reverse=True):
        text = text.replace(s, "[redacted]")
    return _TOKEN_RE.sub("[redacted]", text)


def _cookie_value(raw: str) -> str:
    """``xoxd-…``, ``d=xoxd-…`` or a whole Cookie header; encoded the way the browser stores it."""
    raw = raw.strip().strip('"')
    if not raw.startswith("xoxd-"):
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "d":
                raw = value.strip().strip('"')
                break
    raw = raw.split(";")[0]
    if not raw.startswith("xoxd-"):
        raise CredentialError("the d cookie must start with xoxd-")
    return quote(unquote(raw) if "%" in raw else raw, safe="")


@dataclass(frozen=True)
class Credential:
    kind: str  # session | user | bot
    token: str
    cookie: str = ""

    def __post_init__(self) -> None:
        prefix = {"session": "xoxc-", "user": "xoxp-", "bot": "xoxb-"}[self.kind]
        # Rotated tokens look like xoxe.xoxp-…
        if not self.token.removeprefix("xoxe.").startswith(prefix):
            raise CredentialError(f"the {self.kind} token must start with {prefix}")
        if self.kind == "session" and not self.cookie:
            raise CredentialError("an xoxc token only works with its d cookie (xoxd-…)")

    @classmethod
    def session(cls, token: str, cookie: str) -> Credential:
        return cls("session", token.strip(), _cookie_value(cookie))

    @property
    def secrets(self) -> list[str]:
        return [s for s in (self.token, self.cookie, unquote(self.cookie)) if s]

    def __repr__(self) -> str:
        return f"Credential({self.kind})"


def load_credentials(env: Mapping[str, str] | None = None) -> dict[str, Credential]:
    env = os.environ if env is None else env

    def get(*names: str) -> str:
        return next((env[n].strip() for n in names if env.get(n, "").strip()), "")

    found: dict[str, Credential] = {}
    xoxc, xoxd = get("SLACK_XOXC", "SLACK_USERBOT_TOKEN"), get("SLACK_XOXD", "SLACK_USERBOT_COOKIE")
    if bool(xoxc) != bool(xoxd):
        raise CredentialError("a browser session needs both SLACK_XOXC (xoxc-…) and SLACK_XOXD (xoxd-…)")
    if xoxc:
        found["session"] = Credential.session(xoxc, xoxd)
    if tok := get("SLACK_USER_TOKEN"):
        found["user"] = Credential("user", tok)
    if tok := get("SLACK_BOT_TOKEN"):
        found["bot"] = Credential("bot", tok)
    return found


class SlackClient:
    """A small Web API client that only writes to channels it was given."""

    def __init__(self, cred: Credential, base_url: str | None = None) -> None:
        self.cred = cred
        self.base_url = (base_url or os.environ.get("LILYBENCH_SLACK_API_URL") or API_URL).rstrip("/") + "/"
        u = urlsplit(self.base_url)
        self._own_host = (u.scheme, u.netloc)
        if not self._trusted(self.base_url):
            raise CredentialError("tokens are only sent to https://slack.com (or a local test server)")
        self.writable: set[str] = set()
        self.may_create_channels = False
        self.user_id = ""
        self.team: dict[str, str] = {}
        self._local = threading.local()
        self._not_before: dict[str, float] = {}  # by method, when Slack said to slow down

    @property
    def kind(self) -> str:
        return self.cred.kind

    def _trusted(self, url: str) -> bool:
        u = urlsplit(url)
        host = u.hostname or ""
        if host in ("127.0.0.1", "localhost"):
            return (u.scheme, u.netloc) == self._own_host
        return u.scheme == "https" and (host == "slack.com" or host.endswith(".slack.com")) and u.port in (None, 443)

    @property
    def _http(self) -> requests.Session:
        if not hasattr(self._local, "http"):
            s = requests.Session()
            s.headers["User-Agent"] = f"lilybench/{__version__}"
            s.cookies.set_policy(_NoCookies())
            if urlsplit(self.base_url).hostname in ("127.0.0.1", "localhost"):
                s.trust_env = False
            self._local.http = s
        return self._local.http

    def _headers(self) -> dict[str, str]:
        if self.kind == "session":
            return {"Cookie": f"d={self.cred.cookie}"}
        return {"Authorization": f"Bearer {self.cred.token}"}

    def _check_write(self, method: str, params: dict[str, Any]) -> None:
        if method in READS:
            return
        if method == "conversations.create" and self.may_create_channels:
            return
        if params.get("channel") not in self.writable:
            raise GuardError(f"refused {method} on {params.get('channel')}: this run may not write there")

    def call(self, method: str, **params: Any) -> dict:
        self._check_write(method, params)
        fields = {
            k: ("true" if v else "false") if isinstance(v, bool) else json.dumps(v) if isinstance(v, (dict, list)) else str(v)
            for k, v in params.items() if v is not None
        }
        if self.kind == "session":  # the web client sends the token as a form field
            fields["token"] = self.cred.token
        attempt, slowed = -1, 0
        while slowed < 30:
            # Every thread waits when one was told to, or they'd all keep running into the limit.
            while (wait := self._not_before.get(method, 0) - time.monotonic()) > 0:
                time.sleep(wait)
            attempt += 1
            try:
                r = self._http.post(self.base_url + method, data=fields, headers=self._headers(),
                                    timeout=30, allow_redirects=False)
            except requests.RequestException as e:
                # Repeating a read is harmless; repeating a post could send it twice.
                if method in READS and attempt < 3:
                    time.sleep(0.5 * 2**attempt)
                    continue
                raise NoAnswer(method, type(e).__name__) from None
            if r.status_code == 429:
                self._not_before[method] = time.monotonic() + min(float(r.headers.get("Retry-After") or 1), 120)
                slowed += 1
                continue
            try:
                body = r.json()
            except ValueError:
                body = None
            if not isinstance(body, dict):
                if method in READS and attempt < 3:
                    time.sleep(0.5 * 2**attempt)
                    continue
                raise NoAnswer(method, f"HTTP {r.status_code} without JSON")
            if not body.get("ok"):
                raise SlackError(method, str(body.get("error") or "unknown_error"), body)
            return body
        raise SlackError(method, "ratelimited")

    def pages(self, method: str, key: str, max_pages: int = 10, **params: Any) -> list[dict]:
        out: list[dict] = []
        cursor = None
        for _ in range(max_pages):
            body = self.call(method, cursor=cursor, **params)
            out += body.get(key) or []
            cursor = (body.get("response_metadata") or {}).get("next_cursor")
            if not cursor:
                break
        return out

    def login(self) -> SlackClient:
        me = self.call("auth.test")
        self.user_id = me.get("user_id", "")
        self.team = {"id": me.get("team_id", ""), "name": me.get("team", ""), "url": me.get("url", ""),
                     "user": me.get("user", ""), "org": me.get("enterprise_id") or ""}
        if self.team["id"].startswith("E"):  # a browser session can be for a whole Enterprise Grid org
            self.team["org"] = self.team["id"]
        return self

    def same_place(self, team: Mapping[str, str]) -> bool:
        """The same workspace, or the same Enterprise Grid org (where user IDs are shared)."""
        return self.team["id"] == team["id"] or bool(self.team["org"]) and self.team["org"] == team.get("org")

    def download(self, url: str, limit: int = 5_000_000) -> tuple[bytes, str]:
        """A private file's bytes and content type. The token only ever goes to Slack's own hosts."""
        for _ in range(5):
            if not self._trusted(url):
                raise SlackError("download", "the file isn't on a Slack host")
            headers = {**self._headers(), "Authorization": f"Bearer {self.cred.token}"}
            with self._http.get(url, headers=headers, timeout=60, allow_redirects=False, stream=True) as r:
                if r.is_redirect:
                    url = requests.compat.urljoin(url, r.headers["Location"])
                    continue
                if r.status_code != 200:
                    raise SlackError("download", f"HTTP {r.status_code}")
                data = r.raw.read(limit + 1, decode_content=True)
                if len(data) > limit:
                    raise SlackError("download", "the file is too big")
                return data, r.headers.get("content-type", "")
        raise SlackError("download", "too many redirects")


class _NoCookies(requests.cookies.cookielib.DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        return False
