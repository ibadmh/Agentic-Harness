"""The JSON file. Changes happen under a lock, and are swapped in whole."""

import contextlib
import fcntl
import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

from .money import TallyError, parse_date, parse_name, parse_note
from .shares import split


def load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        for e in data["expenses"]:
            e["people"] = [(parse_name(n), w) for n, w in e["people"]]
            split(e["cents"], e["people"])
            parse_name(e["payer"]), parse_date(e["date"]), parse_note(e["note"])
            if type(e["id"]) is not int or type(e["cents"]) is not int:
                raise ValueError
        if type(data["last_id"]) is not int:
            raise ValueError
        return data
    except FileNotFoundError:
        return {"last_id": 0, "expenses": []}
    except (ValueError, KeyError, TypeError, AttributeError):
        raise TallyError(f"{str(path)!r} is not a valid tally file") from None


@contextlib.contextmanager
def changing(path: Path) -> Iterator[dict]:
    """Read, change and write the file while no other command can. An error writes nothing."""
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(folder, fcntl.LOCK_EX)
        data = load(path)
        yield data
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tally-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(temporary, path)
        except BaseException:
            os.unlink(temporary)
            raise
    finally:
        os.close(folder)


def append(data: dict, date: str, payer: str, cents: int, people: list, note: str) -> int:
    split(cents, people)
    data["last_id"] += 1
    data["expenses"].append(
        {"id": data["last_id"], "date": date, "payer": payer, "cents": cents, "people": people,
         "note": note}
    )  # fmt: skip
    return data["last_id"]


def ordered(data: dict) -> list[dict]:
    return sorted(data["expenses"], key=lambda e: (e["date"], e["id"]))
