"""The proxy and the token gateway, run in this process against servers on this machine."""

import asyncio
import json
import subprocess

import pytest

from agentic_harness import network
from agentic_harness.config import parse
from agentic_harness.docker import gateway, proxy
from agentic_harness.network import Network, SandboxError

CFG = parse("")


async def talk(port, *parts):
    """Send the parts and return all that comes back."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    for part in parts:
        writer.write(part)
        await writer.drain()
    try:
        return await asyncio.wait_for(reader.read(), 5)
    except ConnectionError:
        return b""
    finally:
        writer.close()


async def serve(handle):
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def through_proxy(rules, *parts):
    async def run():
        server, port = await serve(proxy.Proxy(*rules).handle)
        async with server:
            return await talk(port, *parts)

    return asyncio.run(run())


def connect_to(host, port=443):
    return f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode()


@pytest.fixture
def names(monkeypatch):
    """What each name leads to, and the addresses that the proxy then connected to."""
    known, used = {}, []

    async def resolve(host):
        return known[host]

    async def connect(addresses, port):
        used.append((addresses, port))
        raise ConnectionError

    monkeypatch.setattr(proxy, "resolve", resolve)
    monkeypatch.setattr(proxy, "connect", connect)
    known["used"] = used
    return known


@pytest.mark.parametrize(
    "address",
    ["192.168.1.10", "10.0.0.1", "172.17.0.1", "127.0.0.1", "169.254.169.254", "0.0.0.0",
     "100.119.1.2", "224.0.0.1", "240.0.0.1", "255.255.255.255", "::1", "::ffff:10.0.0.1",
     "::ffff:8.8.8.8", "64:ff9b::a00:1", "fd7a:115c:a1e0::1", "2606:4700::1111"],
)  # fmt: skip
def test_only_public_addresses(address, names):
    assert not proxy.public(address)
    names["evil.example"] = [address]
    assert b"403" in through_proxy(("agent", "open"), connect_to("evil.example"))
    names["evil.example"] = ["93.184.215.14", address]  # one good address does not help
    assert b"403" in through_proxy(("agent", "open"), connect_to("evil.example"))
    assert not names["used"]


def test_connects_to_the_address_that_was_checked(names, capsys):
    names["site.example"] = ["93.184.215.14"]
    answer = through_proxy(("agent", "open"), connect_to("Site.Example."))
    assert b"502" in answer and names["used"] == [(["93.184.215.14"], 443)]
    line = json.loads(capsys.readouterr().out)
    assert line.pop("at")
    assert line == {"kind": "agent", "host": "site.example", "port": 443, "allowed": True,
                    "sent": 0, "received": 0}  # fmt: skip
    # A server's own public address is as private as its home network.
    own = ("agent", "open", "", "10.1.1.1,93.184.215.14")
    assert b"403" in through_proxy(own, connect_to("site.example"))


def test_real_lookups_of_odd_names(capsys):
    for host in ("localhost", "127.1", "2130706433", "0x7f.1", "[::1]", "[::ffff:10.0.0.1]"):
        assert b"403" in through_proxy(("agent", "open"), connect_to(host)), host
    assert '"allowed": true' not in capsys.readouterr().out


def test_allowlist_and_ports(names):
    names["pypi.org"] = names["other.example"] = ["93.184.215.14"]
    listed = ("setup", "allowlist", "pypi.org,registry.npmjs.org")
    assert b"502" in through_proxy(listed, connect_to("pypi.org"))  # let through
    refused = [
        (listed, connect_to("other.example")),
        (listed, connect_to("open")),
        (listed, b"GET http://pypi.org/ HTTP/1.1\r\n\r\n"),
        (("agent", "open"), connect_to("other.example", 22)),
        (("agent", "open"), connect_to("other.example", 80)),
        (("agent", "open"), b"GET http://other.example:8080/ HTTP/1.1\r\n\r\n"),
        (("agent", "open"), b"GET https://other.example/ HTTP/1.1\r\n\r\n"),
        (("agent", "open"), b"POST http://other.example/ HTTP/1.1\r\nContent-Length: 1\r\n\r\nx"),
        (("agent", "open"), b"nonsense\r\n\r\n"),
        (("agent", "allowlist", "open"), connect_to("pypi.org")),
    ]
    for rules, request in refused:
        assert b"403" in through_proxy(rules, request), request
    assert len(names["used"]) == 1


def test_plain_http_sends_one_request_without_a_body(monkeypatch, capsys):
    got = []

    async def upstream(reader, writer):
        got.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\n\r\nhello")
        await asyncio.sleep(0.1)
        got.append(reader._buffer[:])
        writer.close()

    async def run():
        site, port = await serve(upstream)

        async def resolve(host):
            return ["93.184.215.14"]

        async def connect(addresses, _):
            return await asyncio.open_connection("127.0.0.1", port)

        monkeypatch.setattr(proxy, "resolve", resolve)
        monkeypatch.setattr(proxy, "connect", connect)
        server, at = await serve(proxy.Proxy("agent", "open").handle)
        async with site, server:
            first = (
                b"GET http://site.example/a?key=private HTTP/1.1\r\nHost: other.example\r\n"
                b"Proxy-Authorization: x\r\nConnection: keep-alive\r\nAccept: */*\r\n\r\n"
            )
            return await talk(at, first, b"POST / HTTP/1.1\r\nHost: site.example\r\n\r\n")

    assert asyncio.run(run()).endswith(b"hello")
    assert got == [
        b"GET /a?key=private HTTP/1.1\r\nHost: site.example\r\nConnection: close\r\n"
        b"Accept: */*\r\n\r\n", b"",
    ]  # fmt: skip
    log = capsys.readouterr().out
    assert "site.example" in log and "private" not in log
    assert json.loads(log)["received"] == 24


# -- the gateway -----------------------------------------------------------------------------

GOOD = b"POST /v1/messages HTTP/1.1\r\nHost: gateway:8080\r\nAuthorization: Bearer fake\r\n"


def test_gateway_swaps_only_the_sign_in():
    def sent(*lines):
        head = "\r\n".join(["POST /v1/messages?beta=true HTTP/1.1", *lines, "", ""]).encode()
        return gateway.rewrite(head, "api.example", "fake", "real").decode().split("\r\n")

    head = sent("host: gateway", "authorization: Bearer fake", "anthropic-beta: a,b",
                "connection: keep-alive", "content-length: 5")  # fmt: skip
    assert head == ["POST /v1/messages?beta=true HTTP/1.1", "Host: api.example",
                    "Connection: close", "authorization: Bearer real", "anthropic-beta: a,b",
                    "content-length: 5", "", ""]  # fmt: skip
    assert "X-Api-Key: real" in sent("X-Api-Key: fake")
    for bad in (["Authorization: Bearer wrong"], ["X-Api-Key: "], ["Accept: */*"],
                ["Authorization: Bearer fake", "X-Api-Key: wrong"]):  # fmt: skip
        with pytest.raises(gateway.Refused, match="401"):
            sent(*bad)
    for bad in ("X-Api-Key : fake", " folded", "a: b\nX-Api-Key: fake"):
        with pytest.raises(gateway.Refused, match="400"):
            sent("X-Api-Key: fake", bad)
    for first in (b"TRACE / HTTP/1.1", b"GET http://evil.example/ HTTP/1.1", b"GET / HTTP/1.0"):
        with pytest.raises(gateway.Refused, match="400"):
            gateway.rewrite(first + b"\r\nX-Api-Key: fake\r\n\r\n", "h", "fake", "real")


def with_gateway(upstream, use):
    """Run `use(port)` against a gateway in front of a stand-in for Claude's API."""

    async def run():
        api, port = await serve(upstream)
        async with api:
            handle = gateway.Gateway(f"http://127.0.0.1:{port}", "fake", "real").handle
            server, at = await serve(handle)
            async with server:
                return await asyncio.wait_for(use(at), 20)

    return asyncio.run(run())


def test_gateway_streams_and_takes_large_bodies_side_by_side(capsys):
    size = 5_000_000
    release = []

    async def upstream(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        assert b"Bearer real" in head and b"fake" not in head
        assert len(await reader.readexactly(size)) == size
        writer.write(b"HTTP/1.1 200 OK\r\n\r\nfirst")
        await writer.drain()
        while len(release) < 4:  # the end only comes once everyone has read the beginning
            await asyncio.sleep(0.01)
        writer.write(b" last")
        await writer.drain()
        writer.close()

    async def one(port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(GOOD + f"Content-Length: {size}\r\n\r\n".encode() + b"x" * size)
        assert (await reader.readuntil(b"first")).startswith(b"HTTP/1.1 200")
        release.append(1)
        assert await reader.read() == b" last"
        writer.close()

    async def use(port):
        await asyncio.gather(*(one(port) for _ in range(4)))
        await asyncio.sleep(0.1)

    with_gateway(upstream, use)
    out = capsys.readouterr().out
    lines = [json.loads(x) for x in out.splitlines()]
    assert len(lines) == 4 and all(x["allowed"] and x["sent"] == size for x in lines)
    assert "real" not in out and "fake" not in out and "/v1" not in out


def test_gateway_hangs_up_when_the_session_does():
    gone = []

    async def upstream(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\n\r\nfirst")
        await writer.drain()
        gone.append(await reader.read())  # returns when the gateway closes the connection
        writer.close()

    async def use(port):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(GOOD + b"\r\n")
        await reader.readuntil(b"first")
        writer.close()
        while not gone:
            await asyncio.sleep(0.01)

    with_gateway(upstream, use)


def test_gateway_refuses_and_reports_trouble(capsys):
    async def upstream(reader, writer):
        raise AssertionError("nothing may arrive")

    async def use(port):
        return await talk(port, GOOD.replace(b"fake", b"wrong") + b"\r\n")

    assert b"401" in with_gateway(upstream, use)
    assert json.loads(capsys.readouterr().out)["allowed"] is False

    async def not_tls(reader, writer):
        writer.write(b"hello")
        writer.close()

    async def dead():  # Claude is out of reach, here because the other side is not Claude
        api, port = await serve(not_tls)
        handle = gateway.Gateway(f"https://127.0.0.1:{port}", "fake", "real").handle
        server, at = await serve(handle)
        async with api, server:
            return await talk(at, GOOD + b"\r\n")

    assert b"502" in asyncio.run(dead())


# -- the harness side ------------------------------------------------------------------------


def test_what_a_container_is_given(tmp_path, monkeypatch):
    calls = []

    def fake(*args, check=True, env=None):
        calls.append((args, env))
        return ""

    class Follower:
        def __init__(self, *args, **kwargs):
            pass

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(network, "docker", fake)
    monkeypatch.setattr(subprocess, "Popen", Follower)
    cfg = parse('[sandbox]\ninternet = "open"\nallow_hosts = ["pypi.org"]\n')
    net = Network(cfg, tmp_path, "swe-r", {"CLAUDE_CODE_OAUTH_TOKEN": "the-real-one"})
    net.start()

    created = {args[2]: (args, env) for args, env in calls if args[0] == "create"}
    assert set(created) == {"swe-r.proxy-setup", "swe-r.proxy-agent", "swe-r.gateway-agent"}
    # `setup` keeps the allowlist, on a network where the sessions' proxy does not exist.
    assert created["swe-r.proxy-setup"][0][-4:-1] == ("setup", "allowlist", "pypi.org")
    assert created["swe-r.proxy-agent"][0][-4:-1] == ("agent", "open", "pypi.org")
    networks = {args[-1]: args[-2] for args, _ in calls if args[:2] == ("network", "connect")}
    assert networks == {"swe-r.proxy-setup": "swe-r.net-setup", "swe-r.proxy-agent":
                        "swe-r.net-agent", "swe-r.gateway-agent": "swe-r.net-agent"}  # fmt: skip
    for args, _ in calls:
        assert "the-real-one" not in " ".join(args)  # the process list is public
        if args[:2] == ("network", "create"):
            assert "--internal" in args and " ".join(args).count("=isolated") == 2
    assert created["swe-r.gateway-agent"][1]["SECRET"] == "the-real-one"

    monkeypatch.setattr(net, "down", lambda: [])
    given = net.secrets("agent")
    assert list(given) == ["CLAUDE_CODE_OAUTH_TOKEN"] and "the-real-one" not in given.values()
    assert net.secrets("setup") == net.secrets("check") == {}
    assert net.args("check") == ["--network", "none"]
    for kind in ("setup", "agent"):
        args = net.args(kind)
        assert "NO_PROXY=localhost,127.0.0.1,::1,gateway" in args
        assert ("ANTHROPIC_BASE_URL=http://gateway:8080" in args) == (kind == "agent")
    other = Network(cfg, tmp_path, "swe-s", {"CLAUDE_CODE_OAUTH_TOKEN": "the-real-one"})
    assert other.secrets("agent") != given  # every run has its own placeholder


def test_a_stopped_helper_is_an_outage(tmp_path, monkeypatch):
    net = Network(CFG, tmp_path, "swe-r", {})
    net._logs = {"swe-r.proxy-agent": None, "swe-r.gateway-agent": None}
    state = "/swe-r.proxy-agent true\n/swe-r.gateway-agent true\n"
    monkeypatch.setattr(network, "docker", lambda *a, **k: state)
    net.check()
    state = "/swe-r.proxy-agent true\n/swe-r.gateway-agent false\n"
    with pytest.raises(SandboxError, match="gateway-agent"):
        net.check()


def test_own_addresses():
    assert "127.0.0.1" in network.own_addresses()
