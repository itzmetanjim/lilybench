"""What an agent left behind in Slack, and the checks that score it.

A check is one line, such as ``reply contains 42`` or
``reaction eyes on prompt``. docs/format.md lists them all.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from html import unescape
from typing import Any

TEXT_SUBJECTS = ("reply", "post", "dm", "topic")
OPS: dict[str, Callable[[int, int], bool]] = {
    "<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b, "==": lambda a, b: a == b,
    "<": lambda a, b: a < b, ">": lambda a, b: a > b, "!=": lambda a, b: a != b,
}
BROADCAST_RE = re.compile(r"<!(?:channel|here|everyone)(?:\|[^>]*)?>")


class CheckError(ValueError):
    pass


# -- messages ----------------------------------------------------------------------


def _elements(items: Any) -> str:
    out = []
    for e in items or []:
        if not isinstance(e, dict):
            continue
        t = e.get("type")
        if t == "text":
            out.append(e["text"] if isinstance(e.get("text"), str) else "")
        elif t == "link":
            out.append(e.get("text") or e.get("url") or "")
        elif t == "user":
            out.append(f"<@{e.get('user_id')}>")
        elif t == "channel":
            out.append(f"<#{e.get('channel_id')}>")
        elif t == "broadcast":
            out.append(f"<!{e.get('range')}>")
        elif t == "emoji":
            out.append(f":{e.get('name')}:")
    return "".join(out)


def _blocks(blocks: Any) -> str:
    lines: list[str] = []
    for b in blocks or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "rich_text":
            for e in b.get("elements") or []:
                if e.get("type") == "rich_text_list":
                    ordered = e.get("style") == "ordered"
                    lines += [f"{i}. {_elements(x.get('elements'))}" if ordered else f"• {_elements(x.get('elements'))}"
                              for i, x in enumerate(e.get("elements") or [], 1)]
                else:
                    lines.append(_elements(e.get("elements")).rstrip("\n"))
        elif t in ("section", "header"):
            parts = [b.get("text"), *(b.get("fields") or [])]
            lines += [unescape(str(p.get("text") or "")) for p in parts if isinstance(p, dict)]
        elif t == "markdown":
            lines.append(str(b.get("text") or ""))
        elif t == "context":
            lines += [unescape(str(e.get("text"))) for e in b.get("elements") or [] if isinstance(e.get("text"), str)]
        elif t == "table":
            for row in b.get("rows") or []:
                cells = [c.get("text") if c.get("type") == "raw_text" else _blocks([c]) for c in row or []]
                lines.append(" | ".join(str(c or "") for c in cells))
    return "\n".join(lines).strip()


def message_text(m: dict) -> str:
    """What a person sees: Slack shows ``blocks`` instead of ``text`` when a message has both."""
    text = _blocks(m.get("blocks")) or unescape(m.get("text") or "")
    for a in m.get("attachments") or []:
        if isinstance(a, dict) and not a.get("from_url"):  # link previews aren't the agent's words
            extra = _blocks(a.get("blocks")) or unescape(str(a.get("text") or a.get("fallback") or ""))
            text += ("\n" if text else "") + extra
    return text.strip()


@dataclass
class Message:
    ts: str
    text: str
    edited: str = ""
    files: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    in_thread: bool = True

    @classmethod
    def of(cls, m: dict, in_thread: bool = True) -> Message:
        meta = m.get("metadata") or {}
        usage = meta.get("event_payload") if meta.get("event_type") == "lilybench_usage" else None
        return cls(m["ts"], message_text(m), (m.get("edited") or {}).get("ts", ""),
                   [f for f in m.get("files") or [] if isinstance(f, dict)],
                   usage if isinstance(usage, dict) else {}, in_thread)


@dataclass
class State:
    """Everything the checks can see. ``reactions`` maps a message label to the agent's emoji names."""

    replies: list[Message] = field(default_factory=list)
    posts: list[Message] = field(default_factory=list)
    dms: list[Message] = field(default_factory=list)
    topic: str = ""
    reactions: dict[str, list[str]] = field(default_factory=dict)
    pins: list[str] = field(default_factory=list)
    file_text: dict[str, str] = field(default_factory=dict)

    def messages(self, subject: str) -> list[Message]:
        return {"reply": self.replies, "post": self.posts, "dm": self.dms}[subject]

    @property
    def files(self) -> list[dict]:
        return [f for m in self.replies + self.posts + self.dms for f in m.files]

    def signature(self) -> tuple:
        return (tuple((m.ts, m.text, m.edited, len(m.files)) for m in self.replies + self.posts + self.dms), self.topic,
                tuple(sorted((k, tuple(sorted(v))) for k, v in self.reactions.items())), tuple(sorted(self.pins)))


# -- comparing text ----------------------------------------------------------------


def plain(text: str) -> str:
    """Case, emphasis, curly quotes, thousands separators and the v1 marker don't matter."""
    text = text.replace("[RESPONSE]", " ").translate(str.maketrans("“”‘’\u00a0\u202f", "\"\"''  "))
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    text = re.sub(r"(?<![A-Za-z0-9])[*_~`]+|[*_~`]+(?![A-Za-z0-9])", "", text)
    return re.sub(r"\s+", " ", text).strip().casefold()


def _bare(text: str) -> str:
    text = re.sub(r"^(?:<@[A-Z0-9]+(?:\|[^>]*)?>[\s,:]*)+", "", text.strip())
    return plain(text).strip("\"' ").rstrip(".!").strip("\"' ")


def contains(text: str, needle: str) -> bool:
    """Whole words only, so 42 isn't found in 1425 or 4.42."""
    n = re.escape(plain(needle))
    left = r"(?<![a-z0-9])(?<!\d\.)" if needle[:1].isalnum() else ""
    right = r"(?![a-z0-9])(?!\.\d)" if needle[-1:].isalnum() else ""
    return re.search(left + n + right, plain(text)) is not None


def find_json(text: str) -> Any:
    """The reply as JSON; a code fence around it is fine, prose isn't."""
    text = text.replace("[RESPONSE]", "").strip()
    m = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S)
    try:
        return json.loads(m.group(1) if m else text.strip("`"))
    except ValueError:
        return None


_REGEX = re.compile(r"/(.*)/([ims]*)$", re.S)


def _regex(arg: str) -> re.Pattern[str]:
    m = _REGEX.match(arg)
    if not m:
        raise CheckError(f"expected /pattern/, got {arg!r}")
    try:
        return re.compile(m.group(1), sum({"i": re.I, "m": re.M, "s": re.S}[f] for f in set(m.group(2))))
    except re.error as e:
        raise CheckError(f"bad pattern {arg!r}: {e}") from None


def _unquote(arg: str) -> str:
    return arg[1:-1] if len(arg) > 1 and arg[0] == arg[-1] == '"' else arg


# -- checks ------------------------------------------------------------------------


@dataclass
class Check:
    raw: str
    kind: str  # expect | forbid
    subject: str
    verb: str
    arg: str = ""
    target: str = ""
    negated: bool = False
    template: str = ""  # the line as written, before values were filled in

    @classmethod
    def parse(cls, raw: str, kind: str = "expect") -> Check:
        line = raw
        negated = line.startswith("no ")
        if negated:
            line = line[3:].strip()
        subject, _, rest = line.partition(" ")
        rest = rest.strip()
        verb, _, arg = rest.partition(" ")
        arg = arg.strip()
        if subject in ("reaction", "pin"):
            m = re.fullmatch(r"(?:(\S+)\s+)?on\s+(\S+)", rest) if subject == "reaction" else re.fullmatch(r"()on\s+(\S+)", rest)
            if not m or (subject == "reaction" and not m.group(1)):
                raise CheckError(f"can't read {raw!r}: write 'reaction NAME on LABEL' or 'pin on LABEL'")
            return cls(raw, kind, subject, "on", (m.group(1) or "").strip(":"), m.group(2), negated)
        c = cls(raw, kind, subject, verb, arg, "", negated)
        if subject in TEXT_SUBJECTS and verb in ("contains", "lacks", "equals") and arg:
            c.arg = _unquote(arg)
        elif subject in TEXT_SUBJECTS and verb == "matches":
            if "{{" not in arg:
                _regex(arg)
        elif subject in ("reply", "post", "dm") and verb in ("count", "words", "lines", "chars"):
            _number(arg)
        elif subject in ("reply", "post", "dm") and verb == "json":
            if arg and "=" not in arg:
                raise CheckError(f"can't read {raw!r}: write 'json path = value'")
        elif subject == "file" and verb in ("contains", "lacks") and arg:
            c.arg = _unquote(arg)
        elif subject == "file" and rest.startswith("name matches "):
            c.verb, c.arg = "name", rest[len("name matches "):]
            _regex(c.arg)
        elif subject == "file" and verb == "count":
            _number(arg)
        else:
            raise CheckError(f"can't read {raw!r}")
        return c

    def bind(self, sub: Callable[[str], str]) -> Check:
        arg = self.arg
        if self.verb == "matches":  # a value is matched as text, not as a pattern
            arg = re.sub(r"\{\{.*?\}\}", lambda m: re.escape(sub(m.group(0))), arg)
        return replace(self, raw=sub(self.raw), arg=sub(arg), template=self.raw)

    @property
    def is_silence(self) -> bool:
        return self.subject == "reply" and self.verb == "count" and self.arg.replace(" ", "") in ("==0", "<1", "<=0")

    def holds(self, state: State) -> bool:
        return self._holds(state) != self.negated

    def _holds(self, s: State) -> bool:
        if self.subject == "reaction":
            return any(n == self.arg or self.arg == "any" for n in self._names(s))
        if self.subject == "pin":
            return bool(s.pins) if self.target == "any" else self.target in s.pins
        if self.subject == "file":
            return self._file(s)
        if self.subject == "topic":
            texts, last = [s.topic], s.topic
        else:
            texts = [m.text for m in s.messages(self.subject)]
            last = texts[-1] if texts else None
        joined = "\n".join(texts)
        if self.verb == "contains":
            return bool(texts) and any(contains(joined, a.strip()) for a in self.arg.split(" | "))
        if self.verb == "lacks":
            return not any(contains(joined, a.strip()) for a in self.arg.split(" | "))
        if self.verb == "equals":
            return last is not None and _bare(last) in [_bare(a) for a in self.arg.split(" | ")]
        if self.verb == "matches":
            return bool(texts) and _regex(self.arg).search(joined) is not None
        if self.verb == "json":
            return self._json(last)
        size = {"count": len(texts), "words": len(joined.split()), "chars": len(joined),
                "lines": len([ln for ln in joined.splitlines() if ln.strip()])}[self.verb]
        op, n = _number(self.arg)
        # A length limit says nothing about a reply that never came.
        return OPS[op](size, n) and (bool(texts) or self.verb == "count")

    def _names(self, s: State) -> list[str]:
        if self.target == "any":
            return [n for names in s.reactions.values() for n in names]
        return s.reactions.get(self.target, [])

    def _file(self, s: State) -> bool:
        if self.verb == "count":
            op, n = _number(self.arg)
            return OPS[op](len(s.files), n)
        if self.verb == "name":
            return any(_regex(self.arg).search(f.get("name") or "") for f in s.files)
        text = "\n".join(s.file_text.values())
        return bool(s.file_text) and contains(text, self.arg) != (self.verb == "lacks")

    def _json(self, last: str | None) -> bool:
        data = find_json(last or "")
        if data is None:
            return False
        if not self.arg:
            return True
        path, _, want = (p.strip() for p in self.arg.partition("="))
        for key in path.split("."):
            if isinstance(data, list) and key.isdigit() and int(key) < len(data):
                data = data[int(key)]
            elif isinstance(data, dict) and key in data:
                data = data[key]
            else:
                return False
        try:
            wanted = json.loads(want)
        except ValueError:
            wanted = _unquote(want)
        if isinstance(data, str) and isinstance(wanted, str):
            return plain(data) == plain(wanted)
        return data == wanted and isinstance(data, bool) == isinstance(wanted, bool)


def _number(arg: str) -> tuple[str, int]:
    m = re.fullmatch(r"(<=|>=|==|!=|<|>)\s*(\d+)", arg)
    if not m:
        raise CheckError(f"expected a comparison such as '<= 3', got {arg!r}")
    return m.group(1), int(m.group(2))
