"""The suite stays on this machine (tests/fixtures/offline.py)."""

from __future__ import annotations

import socket
import subprocess
import sys

import aiohttp
import httpx
import pytest
from tiktoken import load

from serving.http import AsyncHTTPClient
from tests.conftest import subprocess_env
from tests.fixtures import offline

pytest_plugins = ["pytester"]

#: Reserved for documentation (RFC 2606, RFC 5737), so nobody's if the rule fails.
NAME = "upstream.example"
ADDRESS = "203.0.113.7"


@pytest.mark.parametrize(
    "reach",
    [
        lambda sock: sock.connect((ADDRESS, 443)),
        lambda sock: sock.connect_ex((ADDRESS, 443)),
        lambda sock: sock.sendto(b"query", (ADDRESS, 53)),
        lambda sock: socket.getaddrinfo(NAME, 443),
        lambda sock: socket.gethostbyname(NAME),
        lambda sock: socket.gethostbyaddr(ADDRESS),
    ],
    ids=["connect", "connect_ex", "sendto", "getaddrinfo", "gethostbyname", "gethostbyaddr"],
)
def test_another_host_is_blocked_and_named(reach):
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock,
        pytest.raises(OSError, match=rf" ({NAME}|{ADDRESS}(:\d+)?) blocked: tests stay on this"),
    ):
        reach(sock)


async def test_the_gateways_clients_say_which_host_was_blocked():
    """As they report an upstream that is down, so the code under test takes it for one."""
    gateway = AsyncHTTPClient()
    with pytest.raises(aiohttp.ClientConnectorError, match=f"lookup of {NAME} blocked"):
        await gateway.json_post(f"https://{NAME}/v1", json={})
    await gateway.close()
    async with httpx.AsyncClient() as client:
        with pytest.raises(httpx.ConnectError, match=f"lookup of {NAME} blocked"):
            await client.get(f"https://{NAME}/v1")


@pytest.mark.parametrize("host", ["localhost", "127.8.9.1", "::1"])
def test_this_machine_stays_in_reach(host):
    assert offline.stays_here(host)


@pytest.mark.parametrize(
    "host", ["10.0.0.5", "2001:db8::7", "localhost.example", "127.0.0.1.example"]
)
def test_no_other_host_passes_for_this_machine(host):
    assert not offline.stays_here(host)


def test_what_the_c_library_answers_without_asking_is_left_to_it():
    """An address in another spelling, and a name that no lookup can carry."""
    assert socket.getaddrinfo("3405803783", 443)[0][4][0] == ADDRESS
    with pytest.raises(UnicodeError):
        socket.getaddrinfo("a..b", 443)


# In the three tests below, the kernel itself refuses a TCP connection to 255.255.255.255,
# without sending a packet. Its error tells that the rule let the connection through.


def test_only_a_test_marked_external_is_let_through(pytester):
    pytester.makeconftest("from tests.conftest import pytest_runtest_protocol")
    pytester.makepyfile(
        """
        import socket

        import pytest

        @pytest.fixture
        def refused():
            with socket.socket() as sock, pytest.raises(OSError) as raised:
                sock.connect(("255.255.255.255", 9))
            return str(raised.value)

        @pytest.mark.external
        def test_external(refused):
            assert "this machine" not in refused

        def test_the_next_one(refused):
            assert "this machine" in refused
        """
    )
    pytester.runpytest("-p", "no:cacheprovider").assert_outcomes(passed=2)


def test_tiktoken_may_download_its_file(monkeypatch):
    monkeypatch.setattr(offline, "_proxies", {})  # one would answer in the kernel's place
    with pytest.raises(OSError) as refused:
        load.read_file("http://255.255.255.255:9/")
    assert "this machine" not in str(refused.value)


def test_the_rule_is_back_once_the_last_one_that_lifted_it_is_done():
    """tiktoken may load in a thread that outlasts a test marked external."""

    def refusal() -> str:
        with socket.socket() as sock, pytest.raises(OSError) as raised:
            sock.connect(("255.255.255.255", 9))
        return str(raised.value)

    first, second = offline.lifted(), offline.lifted()
    first.__enter__()
    second.__enter__()
    first.__exit__(None, None, None)
    in_between = refusal()
    second.__exit__(None, None, None)
    assert "this machine" not in in_between
    assert "this machine" in refusal()


def test_a_run_without_a_configured_test_database_stays_here_too():
    script = (
        "from tests.fixtures import offline; offline.install()\n"
        f"print(offline.stays_here('localhost'), offline.stays_here('{ADDRESS}'))"
    )
    env = {k: v for k, v in subprocess_env().items() if not k.startswith("TEST_DB_")}
    run = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert run.stdout.split() == ["True", "False"], run.stderr


def test_a_proxy_is_no_way_out_and_the_test_database_stays_in_reach():
    """A proxy may listen on loopback, where a connection is let through."""
    script = (
        "import os; from tests.fixtures import offline; offline.install()\n"
        f"print(os.environ.get('HTTPS_PROXY'), offline.stays_here('{ADDRESS}'))\n"
        "with offline.lifted():\n"
        "    with offline.lifted(): pass\n"
        "    print(os.environ['HTTPS_PROXY'])"
    )
    env = subprocess_env(HTTPS_PROXY="http://127.0.0.1:9", TEST_DB_HOST=ADDRESS, TEST_DB_PORT="1")
    run = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)
    assert run.stdout.split() == ["None", "True", "http://127.0.0.1:9"], run.stderr
