"""HTTP mode, tested from outside: real processes, real requests, a fake Monarch.

conftest.py cannot protect a child process, so child_env() builds each child's whole
environment: a keyring that refuses everything, no Monarch login, empty profile folders.
"""

import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from monarch_mcp_server import http_service, server
from tests import http_child as fake

KEY = "test-key-" + "k" * 40
WRONG_KEY = "wrong-key-" + "w" * 40
VERSION = "0123456789abcdef0123456789abcdef01234567"
WINDOWS = os.name == "nt"
# How a service manager starts the server. -I ignores PYTHON* variables.
COMMAND = [sys.executable, "-I", "-B", "-X", "utf8", "-m", "monarch_mcp_server.server"]
CHILD = [sys.executable, "-B", "-X", "utf8", str(Path(fake.__file__).resolve())]


# --------------------------------------------------------------------- helpers


def child_env(home, **extra):
    env = {name: os.environ[name] for name in ("SystemRoot",) if name in os.environ}
    for name in "HOME USERPROFILE APPDATA LOCALAPPDATA TEMP TMP TMPDIR".split():
        env[name] = str(home)
    # Empty, not absent: a .env file cannot fill in a variable that exists.
    env.update(MONARCH_EMAIL="", MONARCH_PASSWORD="")
    env.update(PYTHON_KEYRING_BACKEND="keyring.backends.fail.Keyring")
    return {**env, "MCP_SERVICE_VERSION": VERSION, **extra}


class Service:
    def __init__(self, home, program, **env):
        self.home = home
        (home / "key.txt").write_text(f"\n {KEY} \n", encoding="utf-8-sig")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.output = open(home / "output.txt", "w+", encoding="utf-8")
        self.process = subprocess.Popen(
            program + ["--http", "--port", str(self.port), "--key-file", "key.txt"],
            cwd=home,
            env=child_env(home, **env),
            stdin=subprocess.DEVNULL,
            stdout=self.output,
            stderr=self.output,
            # Its own console without a window, so Ctrl+C reaches only this process.
            creationflags=subprocess.CREATE_NO_WINDOW if WINDOWS else 0,
        )

    def wait_until_up(self):
        deadline = time.monotonic() + 60
        while True:
            assert self.process.poll() is None, "the server stopped during its start"
            assert time.monotonic() < deadline, "the server did not start"
            try:
                return self.request("GET", "/health", key=None)
            except OSError:
                time.sleep(0.05)

    def request(self, method="POST", path="/mcp", body=None, key=KEY, **headers):
        """Returns (status, body text)."""
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"
        headers.setdefault("Accept", "application/json, text/event-stream")
        headers.setdefault("Content-Type", "application/json")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            if response.headers.get_content_type() == "text/event-stream":
                return response.status, "a stream that may never end"
            return response.status, response.read().decode()
        finally:
            connection.close()

    def rpc(self, method, **params):
        message = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        status, text = self.request(body=json.dumps(message))
        assert status == 200, text
        return json.loads(text)

    def call(self, tool, **arguments):
        result = self.rpc("tools/call", name=tool, arguments=arguments)["result"]
        return result["content"][0]["text"]

    def wait_for_files(self, pattern, count):
        deadline = time.monotonic() + 20
        while len(list(self.home.glob(pattern))) < count:
            assert time.monotonic() < deadline, f"fewer than {count} files {pattern}"
            time.sleep(0.02)

    def press_ctrl_c(self):
        if not WINDOWS:
            self.process.send_signal(signal.SIGINT)
            return
        # The way NSSM does it: join the process's console and send Ctrl+C there.
        code = (
            "import ctypes, sys; k = ctypes.windll.kernel32; k.FreeConsole();"
            "ok = k.AttachConsole(int(sys.argv[1])); k.SetConsoleCtrlHandler(None, 1);"
            "sys.exit(not (ok and k.GenerateConsoleCtrlEvent(0, 0)))"
        )
        subprocess.run(
            [sys.executable, "-c", code, str(self.process.pid)],
            check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def read_output(self):
        self.output.flush()
        return (self.home / "output.txt").read_text(encoding="utf-8")


@contextmanager
def running(home, program=CHILD, **env):
    service = Service(home, program, **env)
    try:
        service.wait_until_up()
        yield service
    finally:
        service.process.kill()
        service.process.wait()
        service.output.close()


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    with running(tmp_path_factory.mktemp("service")) as running_service:
        yield running_service


PING = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})


# ------------------------------------------------------------------ who gets in


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        f"Bearer {WRONG_KEY}",
        f"Bearer {KEY[:-1]}",
        f"Bearer {KEY}x",
        "Bearer ",
        KEY,
        f"Basic {KEY}",
        f"Bearer {KEY}\u00e9",
    ],
)
@pytest.mark.parametrize(
    "method, path",
    [("POST", "/mcp"), ("GET", "/mcp"), ("POST", "/health"), ("GET", "/other")],
)
def test_no_key_or_a_wrong_key_gets_401(service, method, path, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    status, text = service.request(method, path, PING, key=None, **headers)
    assert (status, text) == (401, "Unauthorized")


def test_two_authorization_headers_get_401(service):
    with socket.create_connection(("127.0.0.1", service.port), timeout=10) as raw:
        raw.sendall(
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{service.port}\r\n"
            f"Authorization: Bearer {KEY}\r\nAuthorization: Bearer {WRONG_KEY}\r\n"
            "Content-Length: 0\r\n\r\n".encode()
        )
        assert raw.recv(100).startswith(b"HTTP/1.1 401 ")


def test_401_does_not_wait_for_the_body(service):
    with socket.create_connection(("127.0.0.1", service.port), timeout=10) as raw:
        raw.sendall(
            f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{service.port}\r\n"
            "Content-Length: 1000000\r\n\r\n".encode()
        )
        assert raw.recv(100).startswith(b"HTTP/1.1 401 ")


@pytest.mark.parametrize("method, path", [("POST", "/mcp"), ("GET", "/health")])
@pytest.mark.parametrize(
    "header, value, expected",
    [
        ("Host", "evil.example", 421),
        ("Host", "evil.example:{port}", 421),
        ("Host", "127.0.0.1", 421),
        ("Host", "127.0.0.1:1", 421),
        ("Host", "127.0.0.1:{port}.evil.example", 421),
        ("Origin", "http://evil.example", 403),
        ("Origin", "http://127.0.0.1:1", 403),
        ("Origin", "https://127.0.0.1:{port}", 403),
        ("Origin", "null", 403),
        ("Origin", "", 403),
    ],
)
def test_foreign_host_or_origin_is_refused_even_with_the_key(
    service, method, path, header, value, expected
):
    value = value.format(port=service.port)
    assert service.request(method, path, PING, **{header: value})[0] == expected


def test_own_host_names_are_accepted(service):
    for host in "127.0.0.1", "localhost":
        name = f"{host}:{service.port}"
        assert service.request(body=PING, Host=name)[0] == 200
        assert service.request(body=PING, Origin=f"http://{name}")[0] == 200


def test_listens_on_loopback_only(service):
    others = {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None)}
    for address in others - {"127.0.0.1"}:
        with pytest.raises(OSError):
            socket.create_connection((address, service.port), timeout=0.3).close()


# ------------------------------------------------------------- what they can do


def test_ping_needs_no_session(service):
    assert service.rpc("ping") == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_only_post_mcp_is_served(service):
    # A GET stream per client would keep the server from stopping in time.
    assert service.request("GET")[0] == 405
    assert service.request("DELETE")[0] == 405
    assert service.request("GET", "/other")[0] == 404
    assert service.request("POST", "/health")[0] == 404


async def all_tools():
    """What stdio and HTTP must both list, schemas and descriptions included."""
    tools = [
        tool.model_dump(mode="json", by_alias=True, exclude_none=True)
        for tool in await server.mcp.list_tools()
    ]
    assert len(tools) == 38
    return tools


async def test_lists_all_tools(service):
    assert service.rpc("tools/list")["result"]["tools"] == await all_tools()


async def test_a_real_client_can_use_it(service):
    url = f"http://127.0.0.1:{service.port}/mcp"
    headers = {"Authorization": f"Bearer {KEY}"}
    async with (
        httpx.AsyncClient(headers=headers) as http_client,
        streamable_http_client(url, http_client=http_client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        assert len((await session.list_tools()).tools) == 38
        result = await session.call_tool("get_accounts", {})
        assert fake.RESULT in result.content[0].text


def test_a_tool_returns_its_result(service):
    assert fake.RESULT in service.call("get_accounts")


def test_five_calls_run_at_the_same_time(service):
    # The fake answers only when all five are inside. In a queue they never are.
    with ThreadPoolExecutor(5) as pool:
        calls = [
            pool.submit(service.call, "get_subscription_details") for _ in range(5)
        ]
        assert [json.loads(call.result()) for call in calls] == [{"together": True}] * 5


# --------------------------------------------------------------------- /health


def test_health_is_the_version_and_nothing_else(service):
    status, text = service.request("GET", "/health", key=None)
    assert (status, json.loads(text)) == (200, {"version": VERSION})


def test_health_answers_while_tools_run_and_ctrl_c_lets_them_finish(tmp_path):
    with running(tmp_path) as service, ThreadPoolExecutor(1) as pool:
        call = pool.submit(service.call, "get_institutions")
        service.wait_for_files("started.*", 1)
        begun = time.monotonic()
        assert service.request("GET", "/health", key=None)[0] == 200
        assert time.monotonic() - begun < 5
        assert not call.done()

        service.press_ctrl_c()
        time.sleep(1)
        assert service.process.poll() is None
        with pytest.raises(OSError):
            service.request("GET", "/health", key=None)  # nothing new is taken
        (tmp_path / "release").touch()
        assert fake.RESULT in call.result()
        assert service.process.wait(timeout=10) == 0


def test_a_call_that_has_not_started_is_refused_after_ctrl_c(tmp_path):
    argument = SECRETS["argument"]
    with running(tmp_path) as service, ThreadPoolExecutor(45) as pool:
        busy = [pool.submit(service.call, "get_institutions") for _ in range(40)]
        service.wait_for_files("started.*", 40)  # every thread is taken
        update = {"transaction_id": argument}
        waiting = [
            pool.submit(service.call, "update_transaction", **update) for _ in range(5)
        ]
        time.sleep(1)  # let them reach the queue
        assert not any(call.done() for call in waiting)

        service.press_ctrl_c()
        # They get their answer while all threads are still busy.
        for call in waiting:
            assert "server is stopping. This call was not started" in call.result(5)
        assert not any(call.done() for call in busy)
        (tmp_path / "release").touch()
        assert all(fake.RESULT in call.result() for call in busy)
        assert service.process.wait(timeout=10) == 0
        output = service.read_output()
    assert list(tmp_path.glob("sent.*")) == []
    line = "tool update_transaction: not started (server stopping) after"
    assert output.count(line) == 5
    assert argument not in output


@pytest.mark.parametrize("stuck_log", ["", "1"])
def test_ctrl_c_ends_a_server_whose_tool_hangs(tmp_path, stuck_log):
    env = {"TEST_STUCK_LOG": stuck_log}
    with running(tmp_path, **env) as service, ThreadPoolExecutor(1) as pool:
        call = pool.submit(service.call, "get_institutions")
        service.wait_for_files("started.*", 1)
        begun = time.monotonic()
        service.press_ctrl_c()
        assert service.process.wait(timeout=20) == 1
        assert time.monotonic() - begun < 10
        assert call.exception() is not None
        named = re.search(r"cut off: get_institutions \(\d+ s\)", service.read_output())
        assert bool(named) != bool(stuck_log)


# ------------------------------------------------------------------ exit codes


def run(home, *arguments, **env):
    done = subprocess.run(
        COMMAND + list(arguments),
        cwd=home,
        env=child_env(home, **env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    return done.returncode, done.stdout + done.stderr


@pytest.mark.parametrize(
    "arguments, env, named",
    [
        ("--http --port 1 --key-file absent.txt", {}, "key file"),
        ("--http --port 1 --key-file key.txt", {"MCP_SERVICE_VERSION": ""}, "VERSION"),
        (f"--http --port 1 --key-file key.txt --key {KEY}", {}, "bad options"),
        # Meant as HTTP mode, so it must not start stdio without a word.
        ("--http=1 --port 1 --key-file key.txt", {}, "bad options"),
        ("--port=1", {}, "bad options"),
        ("--key-file key.txt", {}, "bad options"),
    ],
)
def test_wrong_setup_exits_78_and_names_it(tmp_path, arguments, env, named):
    (tmp_path / "key.txt").write_text(KEY)
    code, output = run(tmp_path, *arguments.split(), **env)
    assert code == 78
    assert named in output
    assert KEY not in output


def config_error(arguments):
    with pytest.raises(http_service.ConfigError) as caught:
        http_service.read_config(arguments.split())
    return str(caught.value)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        KEY[:31].encode(),
        f"{KEY}\n{KEY}".encode(),
        f"{KEY}\u00e9".encode(),
        b"\xff" * 64,
    ],
)
def test_unusable_key_file(tmp_path, monkeypatch, content):
    monkeypatch.setenv("MCP_SERVICE_VERSION", VERSION)
    (tmp_path / "key.txt").write_bytes(b" " + content + b"\n")
    assert "key file" in config_error("--http --port 1 --key-file key.txt")


@pytest.mark.parametrize("version", [None, "v1.2.3", VERSION[:-1], VERSION + "0"])
def test_unusable_version(tmp_path, monkeypatch, version):
    monkeypatch.delenv("MCP_SERVICE_VERSION", raising=False)
    if version:
        monkeypatch.setenv("MCP_SERVICE_VERSION", version)
    (tmp_path / "key.txt").write_text(KEY)
    message = config_error("--http --port 1 --key-file key.txt")
    assert "MCP_SERVICE_VERSION" in message


@pytest.mark.parametrize(
    "arguments",
    [
        "--http",
        "--http --port 1",
        "--http --key-file key.txt",
        "--http --port 0 --key-file key.txt",
        "--http --port 65536 --key-file key.txt",
        f"--http --port {KEY} --key-file key.txt",
        "--http --port 1 --key-file key.txt --host 0.0.0.0",
        "--http --port 1 --key key.txt",
        "--http=1 --port 1 --key-file key.txt",
        "--port 1 --key-file key.txt",
    ],
)
def test_bad_options(arguments):
    message = config_error(arguments)
    assert message == f"bad options. Expected: {http_service.USAGE}"


@pytest.mark.parametrize("options", [[], ["--http", "--port", "1"]])
def test_a_stray_env_file_supplies_nothing_in_http_mode(tmp_path, options):
    # A copy of the package, so that the .env file above it is ours and not a real one.
    package = Path(server.__file__).parent
    shutil.copytree(package, tmp_path / "libraries" / package.name)
    planted = "MCP_SERVICE_VERSION", "MONARCH_EMAIL", "MONARCH_PASSWORD"
    # FastMCP opens .env by itself. What it finds there must not count either.
    library = "FASTMCP_HOST=0.0.0.0\nFASTMCP_DEBUG=true\nFASTMCP_LOG_LEVEL=DEBUG\n"
    lines = "".join(f"{name}=planted\n" for name in planted)
    (tmp_path / ".env").write_text(lines + library)
    (tmp_path / "start.py").write_text(
        "import os, sys; sys.path.insert(0, 'libraries')\n"
        "from monarch_mcp_server import server\n"
        "assert 'libraries' in server.__file__\n"
        "settings = server.mcp.settings\n"
        "assert settings.host == '127.0.0.1'\n"
        "assert (settings.debug, settings.log_level) == (False, 'INFO')\n"
        f"print([os.environ.get(name) for name in {planted}])\n"
    )
    env = child_env(tmp_path)
    for name in planted:
        del env[name]
    command = [sys.executable, "-I", "start.py", *options]
    printed = subprocess.check_output(command, cwd=tmp_path, env=env, text=True)
    assert printed.strip() == str([None] * 3 if options else ["planted"] * 3)


def test_port_in_use_is_not_78(tmp_path):
    # Something a later try can fix, so the service manager must try again.
    (tmp_path / "key.txt").write_text(KEY)
    with socket.socket() as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        port = str(other.getsockname()[1])
        code, _ = run(tmp_path, "--http", "--port", port, "--key-file", "key.txt")
    assert code not in (0, 78)


# ------------------------------------------------------------------------ logs

SECRETS = {
    "key": KEY,
    "wrong key": WRONG_KEY,
    "login token": fake.TOKEN,
    "tool result": fake.RESULT,
    "exception text": fake.ERROR,
    "argument": "made-up-argument-5512",
    "tool name": "made-up-tool-6623",
    "path": "made-up-path-8834",
    "host": "made-up-host-1145.example",
    "origin": "made-up-origin-2256.example",
    "body": "made-up-body-3367",
}


def output_of_a_bad_day(home, **env):
    """All that the server prints, at every level, while things succeed and fail."""
    with running(home, **env) as service:
        argument = SECRETS["argument"]
        assert fake.RESULT in service.call("get_accounts")
        assert fake.ERROR in service.call(
            "get_transaction_details", transaction_id=argument
        )
        service.call("get_transactions", limit=argument)  # refused by the schema
        service.call(SECRETS["tool name"], value=argument)
        service.request(body=PING, key=WRONG_KEY)
        service.request("GET", f"/{SECRETS['path']}?{argument}")
        service.request(body=PING, Host=SECRETS["host"])
        service.request(body=PING, Origin=f"http://{SECRETS['origin']}")
        service.request(body=SECRETS["body"])
        service.request(body=json.dumps({"jsonrpc": SECRETS["body"]}))
        unknown = {"jsonrpc": "2.0", "id": 1, "method": SECRETS["body"]}
        service.request(body=json.dumps(unknown))
        service.press_ctrl_c()
        assert service.process.wait(timeout=10) == 0
        return service.read_output()


def test_logs_hold_no_secret_and_no_account_data(tmp_path):
    output = output_of_a_bad_day(tmp_path)
    assert [name for name, text in SECRETS.items() if text in output] == []
    # What is left still says what happened.
    assert "tool get_accounts: returned after" in output
    assert "tool get_transaction_details: reported a problem after" in output
    assert "tool get_transactions: " not in output  # refused before the tool ran
    assert "uncaught RuntimeError in a thread" in output
    assert "ERROR some.library http_child.py:" in output
    assert re.search(
        r"ERROR monarch_mcp_server.server server.py:\d+ RuntimeError", output
    )
    assert "HTTP 401" in output and "HTTP 421" in output and "HTTP 403" in output


def test_the_log_test_can_fail(tmp_path):
    """The same traffic with ordinary log lines does leak. Otherwise it proves nothing."""
    output = output_of_a_bad_day(tmp_path, TEST_RAW_LOGS="1")
    leaked = {name for name, text in SECRETS.items() if text in output}
    assert leaked >= {"login token", "exception text", "argument", "body"}


@contextmanager
def monarch_stand_in(answers):
    """A local web server in Monarch's place. Gives each answer once, in order."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            seen.append((self.headers["Authorization"], self.rfile.read(length)))
            status, body = answers[len(seen) - 1]
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as web:
        threading.Thread(target=web.serve_forever, daemon=True).start()
        yield web.server_port, seen
        web.shutdown()


@pytest.mark.parametrize("raw", [False, True])
def test_logs_stay_clean_with_the_real_vendor_library(tmp_path, raw):
    """Repeat of the log test without the fake client. Raw log lines must leak."""
    argument = SECRETS["argument"]
    details = "get_transaction_details", {"transaction_id": argument}
    accounts = json.dumps({"data": {"accounts": [{"displayName": fake.RESULT}]}})
    errors = json.dumps({"errors": [{"message": f"{fake.ERROR} {argument}"}]})
    calls = [
        (("get_accounts", {}), (200, accounts)),
        (details, (200, errors)),
        (details, (500, fake.ERROR)),
        (details, (401, errors)),
        (details, (200, f"not JSON: {fake.ERROR}")),
    ]
    with monarch_stand_in([answer for _, answer in calls]) as (port, seen):
        env = {"TEST_STAND_IN": str(port), "NO_PROXY": "*"}
        if raw:
            env["TEST_RAW_LOGS"] = "1"
        with running(tmp_path, **env) as service:
            results = [service.call(tool, **given) for (tool, given), _ in calls]
            output = service.read_output()
    assert fake.RESULT in results[0]
    assert all(result.startswith("Error") for result in results[1:])
    assert len(seen) == len(calls)
    assert all(fake.TOKEN in sent and body for sent, body in seen)
    assert all(argument.encode() in body for _, body in seen[1:])
    leaked = {name for name, text in SECRETS.items() if text in output}
    if raw:
        assert leaked >= {"tool result", "exception text", "argument"}
    else:
        assert leaked == set()
        assert output.count("tool get_transaction_details: reported a problem") == 4


# ------------------------------------------------- the real start command, stdio


def test_child_processes_cannot_reach_a_real_login(tmp_path):
    code = "import keyring; print(type(keyring.get_keyring()).__module__)"
    command = [sys.executable, "-I", "-c", code]
    printed = subprocess.check_output(command, env=child_env(tmp_path), text=True)
    assert printed.strip() == "keyring.backends.fail"


def test_real_start_command_serves(tmp_path):
    with running(tmp_path, COMMAND) as service:
        assert service.request(body=PING, key=None)[0] == 401
        assert service.request(body=PING, key=WRONG_KEY)[0] == 401
        assert service.rpc("ping")["result"] == {}
        assert "No authentication token" in service.call("check_auth_status")


async def test_stdio_is_still_the_default(tmp_path):
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    process = subprocess.Popen(
        COMMAND,
        cwd=tmp_path,
        env=child_env(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
    )
    with process:
        process.stdin.write("".join(json.dumps(m) + "\n" for m in messages))
        process.stdin.flush()
        json.loads(process.stdout.readline())
        tools = json.loads(process.stdout.readline())["result"]["tools"]
    assert tools == await all_tools()


async def test_no_tool_blocks_the_others():
    """Swapping the functions leaves every schema as it was, and misses no tool."""
    from mcp.server.fastmcp import FastMCP

    copy = FastMCP("copy")
    for tool in server.mcp._tool_manager.list_tools():
        copy.add_tool(tool.fn, name=tool.name, annotations=tool.annotations)
    before = [tool.model_dump() for tool in await copy.list_tools()]
    http_service.run_tools_in_threads(copy)
    assert [tool.model_dump() for tool in await copy.list_tools()] == before
    assert all(tool.is_async for tool in copy._tool_manager.list_tools())
