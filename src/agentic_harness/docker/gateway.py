"""Holds the Claude sign-in, so that sessions do not have to. Standard library only.

    PLACEHOLDER=... SECRET=... python3 gateway.py <https://host of the API>

A session sends its requests here with a placeholder in place of the sign-in. The gateway swaps
in the real one and passes everything else on as it came, in both directions and without waiting
for the end, so that long answers stream. Every request gets a connection of its own.

Each request becomes one JSON line on stdout. Headers, paths and contents are never logged.
"""

import asyncio
import contextlib
import hmac
import json
import os
import re
import ssl
import sys
import time
from urllib.parse import urlsplit

PORT = 8080


class Refused(Exception):
    pass


def rewrite(head: bytes, host: str, placeholder: str, secret: str) -> bytes:
    """The head of the request as Claude's API should see it."""
    first, *headers = head.decode("latin-1").rstrip("\r\n").split("\r\n")
    # TRACE would send the sign-in back to the session.
    if not re.fullmatch(r"(GET|HEAD|POST|PUT|PATCH|DELETE|OPTIONS) /[^\s\0]* HTTP/1\.1", first):
        raise Refused("400 Bad Request")
    kept, known = [first, f"Host: {host}", "Connection: close"], False
    for line in headers:
        if not re.fullmatch(r"[A-Za-z0-9_-]+:[^\r\n\0]*", line):
            raise Refused("400 Bad Request")
        name, _, value = line.partition(":")
        value = value.strip()
        if name.lower() in {"authorization", "x-api-key"}:
            prefix = "Bearer " if name.lower() == "authorization" else ""
            if not hmac.compare_digest(value.encode(), f"{prefix}{placeholder}".encode()):
                raise Refused("401 Unauthorized")
            known = True
            line = f"{name}: {prefix}{secret}"
        if name.lower() not in {"host", "connection", "keep-alive"}:
            kept.append(line)
    if not known:
        raise Refused("401 Unauthorized")
    return ("\r\n".join(kept) + "\r\n\r\n").encode("latin-1")


async def pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> int:
    """Copy until either side is done, then hang up. Returns the number of bytes."""
    count = 0
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
            count += len(data)
    except OSError:
        pass
    finally:
        writer.close()
    return count


class Gateway:
    def __init__(self, upstream: str, placeholder: str, secret: str):
        url = urlsplit(upstream)
        self.host = url.hostname or ""
        self.tls = ssl.create_default_context() if url.scheme == "https" else None
        self.port = url.port or (443 if self.tls else 80)
        self.placeholder, self.secret = placeholder, secret

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": "claude", "host": self.host,
                "port": self.port, "allowed": False, "sent": 0, "received": 0}  # fmt: skip
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            head = rewrite(head, self.host, self.placeholder, self.secret)
            line["allowed"] = True
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port, ssl=self.tls), 20
            )
            up_writer.write(head)
            line["sent"], line["received"] = await asyncio.gather(
                pump(reader, up_writer), pump(up_reader, writer)
            )
        except Refused as e:
            await answer(writer, str(e))
        except asyncio.LimitOverrunError:
            await answer(writer, "431 Request Header Fields Too Large")
        except asyncio.IncompleteReadError:  # connected and said nothing
            writer.close()
            return
        except OSError:  # Claude Code tries again after a 502, and the harness waits it out
            await answer(writer, "502 Bad Gateway")
        print(json.dumps(line), flush=True)


async def answer(writer: asyncio.StreamWriter, status: str) -> None:
    error = {"type": "api_error", "message": f"token gateway: {status[4:]}"}
    body = json.dumps({"type": "error", "error": error}).encode()
    with contextlib.suppress(OSError):
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
    writer.close()


async def main() -> None:
    gateway = Gateway(sys.argv[1], os.environ["PLACEHOLDER"], os.environ["SECRET"])
    server = await asyncio.start_server(gateway.handle, "0.0.0.0", PORT)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
