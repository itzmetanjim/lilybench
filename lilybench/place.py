"""Running in another channel than the one lilybench was mentioned in.

Anyone who can mention the bot could otherwise make it post anywhere it is, and read the answers
from outside. So the other channel has to allow it, in its description.
"""

from __future__ import annotations

import re
from html import unescape

from .slack import SlackClient, SlackError

CHANNEL_RE = re.compile(r"<#([CG][A-Z0-9]{5,})(?:\|[^>]*)?>|([CG][A-Z0-9]{5,})")
ALLOW_ALL = "[!LILYBENCH_ALLOW_FROM_ALL_CHANNELS]"
# Slack may have turned the ID into a channel link.
ALLOW_RE = re.compile(rf"\[!LILYBENCH_ALLOW_FROM_CHANNEL\s+(?:{CHANNEL_RE.pattern})\s*\]")


def read_channel(words: list[str]) -> tuple[str, list[str]]:
    """The ID in ``channel=…``, or nothing, and the other options."""
    given = [w.partition("=")[2] for w in words if w.startswith("channel=")]
    if not given:
        return "", words
    m = CHANNEL_RE.fullmatch(given[0])
    if len(given) > 1 or not m:
        raise ValueError("I need one channel: `channel=` and then the channel, picked from the list Slack shows after `#`, "
                         "or its ID, like `channel=C0123ABCD`")
    return m.group(1) or m.group(2), [w for w in words if not w.startswith("channel=")]


def allows(text: str, asked_in: str) -> bool:
    """Whether a channel description lets benchmarks be started from the channel ``asked_in``."""
    text = unescape(text)
    return ALLOW_ALL in text or any(asked_in in m.groups() for m in ALLOW_RE.finditer(text))


def _joined(bot: SlackClient, channel: str) -> dict | None:
    """The channel, if the bot is in it. Reading a public one works from outside too."""
    try:
        info = bot.call("conversations.info", channel=channel)["channel"]
        inside = info.get("is_member")
        if inside is None:
            inside = bot.user_id in bot.pages("conversations.members", "members", 50, channel=channel, limit=1000)
    except SlackError as e:
        if e.error in ("channel_not_found", "not_in_channel"):
            return None
        raise ValueError(f"couldn't look at <#{channel}> ({e.error}), so I won't run anything there") from None
    return info if inside else None


def check_place(bot: SlackClient, asked_in: str, channel: str) -> None:
    """Raise unless a run asked for in one channel may take place in the other. Always looks at Slack, never at anything saved."""
    info = _joined(bot, channel)
    if info is None:
        raise ValueError(f"I'm not in <#{channel}>, or there's no such channel, so I won't run anything there. "
                         "Invite me in that channel first: `/invite @lilybench`")
    if _joined(bot, asked_in) is None:
        raise ValueError("I'm not in this channel, so I won't run anything in another one from here. Invite me here first: `/invite @lilybench`")
    if allows((info.get("purpose") or {}).get("value") or "", asked_in):
        return
    topic = allows((info.get("topic") or {}).get("value") or "", asked_in)
    raise ValueError(f"the description of <#{channel}> doesn't allow benchmarks from this channel, so I didn't run anything there. "
                     f"Add this to that channel's description{', not its topic, where it is now' if topic else ' (not its topic)'}:\n"
                     f"```\n[!LILYBENCH_ALLOW_FROM_CHANNEL {asked_in}]\n```\n"
                     f"or, to allow every channel I'm in:\n```\n{ALLOW_ALL}\n```")
