"""The only way out of a sandbox container. Standard library only.

    python3 proxy.py <kind> <allowlist or open> <hosts> <this machine's own addresses>

HTTPS clients ask a proxy to CONNECT to a host by name, so the name can be checked while the
traffic itself stays encrypted. "allowlist" lets only the listed hosts through. "open" lets any
public site through, and also plain http, but only to read: GET and HEAD.

A name can point anywhere, so the address it leads to is what counts: it has to be a public one,
and the connection goes to exactly the address that was checked. IPv6 is not used, because the
devices of a home network have public-looking IPv6 addresses.

Each request becomes one JSON line on stdout. Paths and contents are never logged.
"""

import asyncio
import contextlib
import ipaddress
import json
import re
import socket
import sys
import time
from urllib.parse import urlsplit

PORT = 8888
HOP_HEADERS = {
    "host", "connection", "keep-alive", "upgrade", "te", "trailer", "transfer-encoding",
    "content-length", "expect",
}  # fmt: skip


def public(address: str) -> bool:
    """Whether an address is on the internet: not this machine, a home network or a VPN."""
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:  # IPv6, also when it wraps an IPv4 address
        return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


async def resolve(host: str) -> list[str]:
    found = await asyncio.get_running_loop().getaddrinfo(
        host, None, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    return [str(info[4][0]) for info in found]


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


class Refused(Exception):
    pass


class Proxy:
    def __init__(self, kind: str, mode: str, hosts: str = "", own: str = ""):
        self.kind = kind
        self.open = mode == "open"
        self.hosts = {h.lower() for h in hosts.split(",")}
        self.own = set(own.split(","))  # a server's own address can be a public one

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "kind": self.kind, "host": "",
                "port": 0, "allowed": False, "sent": 0, "received": 0}  # fmt: skip
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
            first, *headers = head.decode("latin-1").rstrip("\r\n").split("\r\n")
            method, target, _ = first.split(" ")
            url = urlsplit(f"//{target}" if method == "CONNECT" else target)
            host = (url.hostname or "").rstrip(".")
            port = url.port or (443 if url.scheme == "https" else 80)
            line.update(host=host[:255], port=port)
            self.check(method, url.scheme, host, port)
            addresses = await asyncio.wait_for(resolve(host), 20)
            if not all(public(a) and a not in self.own for a in addresses):
                raise Refused("not a public address")
            line["allowed"] = True
            up_reader, up_writer = await connect(addresses, port)
            if method != "CONNECT":  # one request, and nothing that follows it
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                request = plain_request(method, host, path, headers)
                up_writer.write(request)
                line["sent"] = len(request)
                line["received"] = await pump(up_reader, writer)
                up_writer.close()
            else:
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                line["sent"], line["received"] = await asyncio.gather(
                    pump(reader, up_writer), pump(up_reader, writer)
                )
        except (Refused, ValueError, asyncio.LimitOverrunError) as e:
            await answer(writer, "403 Forbidden", str(e))
        except asyncio.IncompleteReadError:  # connected and said nothing
            writer.close()
            return
        except OSError as e:
            await answer(writer, "502 Bad Gateway", type(e).__name__)
        print(json.dumps(line), flush=True)

    def check(self, method: str, scheme: str, host: str, port: int) -> None:
        if not host or not host.isascii() or ":" in host:
            raise Refused("not a usable host name")
        if method == "CONNECT":
            if port != 443:
                raise Refused("only port 443")
            if not self.open and host not in self.hosts:
                raise Refused("this host is not on the list")
        elif not self.open or scheme != "http" or port != 80 or method not in {"GET", "HEAD"}:
            raise Refused("use https; plain http is only for reading public sites")


def plain_request(method: str, host: str, path: str, headers: list[str]) -> bytes:
    """The request without a body and without what was meant for the proxy."""
    kept = [f"{method} {path} HTTP/1.1", f"Host: {host}", "Connection: close"]
    for line in headers:
        name = line.partition(":")[0].lower()
        if not re.fullmatch(r"[A-Za-z0-9_-]+:[^\r\n\0]*", line):
            raise ValueError("malformed header")
        if name not in HOP_HEADERS and not name.startswith("proxy-"):
            kept.append(line)
    return ("\r\n".join(kept) + "\r\n\r\n").encode("latin-1")


async def connect(
    addresses: list[str], port: int
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    for address in addresses[:3]:
        with contextlib.suppress(OSError):
            return await asyncio.wait_for(asyncio.open_connection(address, port), 10)
    raise ConnectionError


async def answer(writer: asyncio.StreamWriter, status: str, reason: str) -> None:
    body = f"sandbox proxy: {reason}\n".encode()
    with contextlib.suppress(OSError):
        writer.write(f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n".encode())
        writer.write(b"Connection: close\r\n\r\n" + body)
        await writer.drain()
    writer.close()


async def main() -> None:
    server = await asyncio.start_server(Proxy(*sys.argv[1:]).handle, "0.0.0.0", PORT)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
