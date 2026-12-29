"""Whose phone a registration is, when ``APNS_REQUIRE_ACCOUNT`` is on: the account the gateway
verified, taken as it was sent. ``push-forget-account`` accepts the same values and no others."""

from __future__ import annotations

import re

from fastapi import Request
from fieldkit import people

# An OpenID Connect subject: at most 255 ASCII characters, here only visible ones. No comma: a
# proxy joins a repeated header with one.
_SUBJECT = re.compile(r"[!-+\--~]{1,255}")


def exact(account: str) -> bool:
    return _SUBJECT.fullmatch(account) is not None


def signed_in(request: Request) -> str | None:
    """None, which fieldkit answers with 403, unless the header came once with one account."""
    sent = request.headers.getlist(people.ACCOUNT)
    return sent[0] if len(sent) == 1 and exact(sent[0]) else None
