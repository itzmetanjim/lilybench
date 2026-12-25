"""Reading a benchmark script from Slack (canvas or file), the web or disk."""

from __future__ import annotations

import ipaddress
import re
import socket
from html.parser import HTMLParser
from importlib import resources
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import requests

from .slack import SlackClient

SLACK_LINK_RE = re.compile(r"^<([^|>]+)(?:\|[^>]*)?>$")
FILE_ID_RE = re.compile(r"\bF[A-Z0-9]{8,}\b")


def unwrap_slack_link(token: str) -> str:
    m = SLACK_LINK_RE.match(token)
    return m.group(1) if m else token


# Slack canvases download as Quip-backed HTML (divs/paragraphs, mention
# "chips" wrapped in <control><a>@ID</a></control>, not real markdown). This
# reconstructs plain text good enough for our block parser: headings become
# "#"-prefixed lines, <br> and block tags start new lines, mention chips
# become normal <@ID> tokens, and any other tag (e.g. stray <i> from the
# canvas editor's autoformatting) is stripped while keeping its text.
class _CanvasHTMLToText(HTMLParser):
    BLOCK_TAGS = {"p", "div", "li", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self):
        super().__init__()
        self.lines = []
        self._buf = []
        self._control_depth = 0
        self._control_buf = []

    def _flush_line(self):
        self.lines.append("".join(self._buf))
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag in self.BLOCK_TAGS:
            if self._buf:
                self._flush_line()
            if len(tag) == 2 and tag[0] == "h" and tag[1].isdigit():
                self._buf.append("#" * int(tag[1]) + " ")
        elif tag == "br":
            self._flush_line()
        elif tag == "control":
            self._control_depth += 1
            self._control_buf = []

    def handle_endtag(self, tag):
        if tag in self.BLOCK_TAGS:
            self._flush_line()
        elif tag == "control":
            self._control_depth = max(0, self._control_depth - 1)
            if self._control_depth == 0:
                text = "".join(self._control_buf).strip()
                text = text[1:] if text.startswith("@") else text
                self._buf.append(f"<@{text}>")
                self._control_buf = []

    def handle_data(self, data):
        if self._control_depth > 0:
            self._control_buf.append(data)
        else:
            self._buf.append(data)

    def get_text(self):
        if self._buf:
            self._flush_line()
        return "\n".join(self.lines)


def canvas_html_to_text(html: str) -> str:
    parser = _CanvasHTMLToText()
    parser.feed(html)
    return parser.get_text().replace("\u00a0", " ")


def _decode(data: bytes, content_type: str) -> str:
    text = data.decode("utf-8", "replace")
    if "html" in content_type or text.lstrip().startswith("<"):
        return canvas_html_to_text(text)
    return text


def _public_host(host: str) -> bool:
    try:
        found = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return True  # can't tell here (e.g. behind a proxy); the request itself will say
    return all(ipaddress.ip_address(a[4][0].split("%")[0]).is_global for a in found)


def fetch_url(url: str, limit: int = 1_000_000) -> str:
    """Anyone in the channel can name the URL, so only public https pages are fetched."""
    for _ in range(5):
        u = urlsplit(url)
        if u.scheme != "https" or not u.hostname or not _public_host(u.hostname):
            raise ValueError("script URLs must be public https addresses")
        with requests.get(url, timeout=30, allow_redirects=False, stream=True) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers["Location"])
                continue
            r.raise_for_status()
            data = r.raw.read(limit + 1, decode_content=True)
            if len(data) > limit:
                raise ValueError("the script is too big")
            return data.decode("utf-8", "replace")
    raise ValueError("too many redirects")


def builtin_suites() -> list[str]:
    return sorted(p.name[:-3] for p in resources.files("lilybench").joinpath("suites").iterdir() if p.name.endswith(".md"))


def fetch_script(raw: str, client: SlackClient | None = None, allow_files: bool = False) -> str:
    """``raw`` is a built-in suite's name, a canvas/file ID or link, a URL or (from the CLI) a path."""
    token = unwrap_slack_link(raw)
    if token in builtin_suites():
        return resources.files("lilybench").joinpath("suites", token + ".md").read_text("utf-8")
    if allow_files and Path(token).is_file():
        return Path(token).read_text("utf-8")
    host = urlsplit(token).hostname or ""
    if (m := FILE_ID_RE.search(token)) and (not host or host.endswith("slack.com")):
        if client is None:
            raise ValueError("reading a canvas needs a Slack token")
        f = client.call("files.info", file=m.group(0))["file"]
        return _decode(*client.download(f.get("url_private_download") or f["url_private"]))
    if host:
        return fetch_url(token)
    raise ValueError(f"no such script: {token} (built in: {', '.join(builtin_suites())})")
