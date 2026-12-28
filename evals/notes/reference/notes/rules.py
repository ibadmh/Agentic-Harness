"""What each field may hold. Everything raises Problem with the status to answer."""

import hashlib
import hmac
import os
import re
from datetime import UTC, datetime

STAMP = "%Y-%m-%dT%H:%M:%S.%fZ"


class Problem(Exception):
    def __init__(self, status: int, message: str, **extra: object):
        super().__init__(message)
        self.status, self.body = status, {"error": message, **extra}


def now() -> str:
    return datetime.now(UTC).strftime(STAMP)


def text(data: dict, name: str, default: str | None = None) -> str:
    value = data.get(name, default)
    if not isinstance(value, str):
        raise Problem(400, f"{name} must be text")
    return value


def email(data: dict) -> str:
    value = text(data, "email").strip().lower()
    before, _, after = value.partition("@")
    if len(value) > 254 or value.split() != [value] or not before or not after or "@" in after:
        raise Problem(400, "this is not an email address")
    return value


def password(data: dict, name: str = "password") -> str:
    value = text(data, name)
    if not 8 <= len(value) <= 200:
        raise Problem(400, "a password has 8 to 200 characters")
    return value


def hashed(value: str) -> str:
    salt = os.urandom(16)
    return f"{salt.hex()}:{hashlib.scrypt(value.encode(), salt=salt, n=2**13, r=8, p=1).hex()}"


def matches(value: str, stored: str) -> bool:
    salt, _, want = stored.partition(":")
    got = hashlib.scrypt(value.encode(), salt=bytes.fromhex(salt), n=2**13, r=8, p=1).hex()
    return hmac.compare_digest(got, want)


def title(data: dict) -> str:
    value = text(data, "title").strip()
    if not 1 <= len(value) <= 200:
        raise Problem(400, "a title has 1 to 200 characters")
    return value


def body(data: dict) -> str:
    value = text(data, "body", "")
    if len(value) > 50_000:
        raise Problem(400, "a body has at most 50,000 characters")
    return value


def tags(data: dict) -> list[str]:
    value = data.get("tags", [])
    if not isinstance(value, list) or not all(isinstance(t, str) for t in value):
        raise Problem(400, "tags must be a list of text")
    clean = {t.strip().lower() for t in value}
    for tag in clean:
        if not 1 <= len(tag) <= 30 or not all(c.isalnum() or c in "-_" for c in tag):
            raise Problem(400, f"not a tag: {tag!r}")
    if len(clean) > 10:
        raise Problem(400, "a note has at most 10 tags")
    return sorted(clean)


def moment(data: dict, name: str) -> str:
    value = text(data, name)
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z", value):
        raise Problem(400, f"{name} is not a time")
    try:
        datetime.strptime(value, STAMP)
    except ValueError:
        raise Problem(400, f"{name} is not a time") from None
    return value


def settings(data: dict) -> dict:
    for name, value in data.items():
        good = {
            "page_size": type(value) is int and 5 <= value <= 100,
            "theme": value in ("light", "dark", "system") if isinstance(value, str) else False,
            "show_email": isinstance(value, bool),
        }.get(name)
        if not good:
            raise Problem(400, f"{name} cannot be {str(value)[:40]!r}")
    return data
