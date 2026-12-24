"""HTTP mode: one server process on this computer, shared by every MCP client.

Starts only with `--http --port PORT --key-file PATH`. Without `--http` the server
speaks stdio and nothing in this file runs.

It listens on 127.0.0.1 only. Every request needs `Authorization: Bearer <key>`,
except `GET /health`, which returns the running version and nothing else.
"""

import argparse
import ctypes
import functools
import hmac
import logging
import math
import os
import re
import socket
import sys
import threading
import time
from http import HTTPStatus
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

import anyio.to_thread
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.responses import JSONResponse, PlainTextResponse

EXIT_CONFIG = 78  # wrong setup: starting again cannot fix it
STOP_SECONDS = 8  # how long running calls may take to finish after Ctrl+C
USAGE = "--http --port PORT --key-file PATH"

logger = logging.getLogger(__name__)


# ----------------------------------------------------------------- configuration


class ConfigError(Exception):
    """Wrong setup. The text names what is wrong and never repeats a value."""


class Config(NamedTuple):
    port: int
    key: str
    version: str


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        # Not argparse's own text: it repeats what was typed, which could be the key.
        raise ConfigError(f"bad options. Expected: {USAGE}")


def _port(text: str) -> int:
    port = int(text)
    if not 1 <= port <= 65535:
        raise ValueError
    return port


def read_config(argv: List[str]) -> Config:
    parser = _Parser(add_help=False, allow_abbrev=False)
    parser.add_argument("--http", action="store_true", required=True)
    parser.add_argument("--port", type=_port, required=True)
    parser.add_argument("--key-file", required=True)
    options = parser.parse_args(argv)

    try:
        key = Path(options.key_file).read_text(encoding="utf-8-sig").strip()
    except (OSError, ValueError):
        raise ConfigError("the key file is missing or cannot be read") from None
    if not re.fullmatch(r"[!-~]{32,}", key):  # printable ASCII, no blanks inside
        raise ConfigError("the key file does not hold one key of 32 or more characters")

    version = os.environ.get("MCP_SERVICE_VERSION", "")
    if not re.fullmatch(r"[0-9a-f]{40}", version):
        raise ConfigError("MCP_SERVICE_VERSION is missing or is not a full commit id")
    return Config(options.port, key, version)


# -------------------------------------------------------------------------- logs


class SafeFormatter(logging.Formatter):
    """Prints the text of this module's own lines only.

    The tools and the libraries put arguments, results, headers and raw errors in
    their log text. For those lines it prints where they came from and the type of
    the exception being handled, and drops the text.
    """

    def format(self, record: logging.LogRecord) -> str:
        line = f"{self.formatTime(record)} {record.levelname} "
        if record.name == logger.name:
            return line + record.getMessage()
        line += f"{record.name} {record.filename}:{record.lineno}"
        error = (record.exc_info or sys.exc_info())[0]
        return f"{line} {error.__name__}" if error else line


def keep_logs_clean() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    logging.basicConfig(level=logging.WARNING, handlers=[handler], force=True)
    logger.setLevel(logging.INFO)
    logging.captureWarnings(True)

    # Python's own reports of an error go to stderr and hold its text. Same rule.
    logging.raiseExceptions = False
    sys.excepthook = lambda kind, *_: logger.critical("uncaught %s", kind.__name__)
    threading.excepthook = lambda args: logger.error(
        "uncaught %s in a thread", args.exc_type.__name__
    )
    sys.unraisablehook = lambda args: logger.error("ignored %s", args.exc_type.__name__)


# ------------------------------------------------------------------------- tools


_running: Dict[object, Tuple[str, float]] = {}  # tool name and start time, per call
_stopping = threading.Event()  # set by Ctrl+C: from then on no tool may start


class ServerStopping(Exception):
    """The caller of a refused call gets this text."""


def _in_thread(name: str, tool: Callable[..., Any]) -> Callable[..., Any]:
    def run(**arguments: Any) -> Any:
        # Asked here and not earlier: a call may have waited for a free thread.
        if _stopping.is_set():
            raise ServerStopping("the server is stopping. This call was not started")
        this_call = object()
        _running[this_call] = (name, time.monotonic())
        try:
            return tool(**arguments)
        finally:
            del _running[this_call]

    async def call(**arguments: Any) -> Any:
        started = time.monotonic()
        outcome = "cancelled"
        try:
            result = await anyio.to_thread.run_sync(functools.partial(run, **arguments))
            # The tools catch their own errors and return them as text.
            failed = isinstance(result, str) and result.startswith(("Error", "\u274c"))
            outcome = "reported a problem" if failed else "returned"
            return result
        except ServerStopping:
            outcome = "not started (server stopping)"
            raise
        except Exception as error:
            outcome = type(error).__name__
            raise
        finally:
            took = (time.monotonic() - started) * 1000
            logger.info("tool %s: %s after %d ms", name, outcome, took)

    return call


def run_tools_in_threads(mcp: FastMCP) -> None:
    """Let tool calls run side by side.

    The tools block until Monarch answers, and FastMCP calls them on the event
    loop. One slow call would hold up all others, and /health with them. Only the
    function is swapped: names, descriptions and schemas were made before this.
    """
    for tool in mcp._tool_manager.list_tools():
        if not tool.is_async:
            tool.fn, tool.is_async = _in_thread(tool.name, tool.fn), True


# --------------------------------------------------------------------------- app


def build_app(mcp: FastMCP, config: Config) -> Callable[..., Any]:
    hosts = [f"127.0.0.1:{config.port}", f"localhost:{config.port}"]
    origins = [f"http://{host}" for host in hosts]
    authorization = f"Bearer {config.key}".encode()

    mcp.settings.stateless_http = True
    mcp.settings.json_response = True
    # Checked below too, for every path. Set here because the library's default
    # depends on its version: 1.13.1 accepts any Host.
    mcp.settings.transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )
    mcp_app = mcp.streamable_http_app()

    def refusal(scope: Any, is_health: bool) -> Optional[HTTPStatus]:
        def header(name: bytes) -> List[bytes]:
            return [value for key, value in scope["headers"] if key == name]

        if not is_health:
            sent = header(b"authorization")
            if len(sent) != 1 or not hmac.compare_digest(sent[0], authorization):
                return HTTPStatus.UNAUTHORIZED
        if header(b"host") not in [[host.encode()] for host in hosts]:
            return HTTPStatus.MISDIRECTED_REQUEST
        # Only a browser sends Origin, and only a page of ours could match.
        if any(origin.decode("latin-1") not in origins for origin in header(b"origin")):
            return HTTPStatus.FORBIDDEN
        if is_health:
            return None
        if scope["path"] != "/mcp":
            return HTTPStatus.NOT_FOUND
        # GET would open a stream that a stateless server never writes to, and that
        # each client would hold open until the server stops.
        if scope["method"] != "POST":
            return HTTPStatus.METHOD_NOT_ALLOWED
        return None

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "lifespan":
            await mcp_app(scope, receive, send)
            return
        if scope["type"] != "http":
            return  # uvicorn runs with ws="none", so this does not happen

        # Nothing here reads the request body: a refusal never waits for it.
        is_health = scope["method"] == "GET" and scope["path"] == "/health"
        status = refusal(scope, is_health)
        if status is not None:
            logger.warning("HTTP %d", status)
            headers = {
                HTTPStatus.UNAUTHORIZED: {"WWW-Authenticate": "Bearer"},
                HTTPStatus.METHOD_NOT_ALLOWED: {"Allow": "POST"},
            }.get(status)
            await PlainTextResponse(status.phrase, status, headers)(
                scope, receive, send
            )
        elif is_health:
            await JSONResponse({"version": config.version})(scope, receive, send)
        else:
            await mcp_app(scope, receive, send)

    return app


# ------------------------------------------------------------------------ server


def _log_cut_off() -> None:
    now = time.monotonic()
    calls = [f"{name} ({now - since:.0f} s)" for name, since in list(_running.values())]
    logger.error(
        "forced exit %d s after Ctrl+C. Calls cut off: %s. "
        "A write among them may be partly done",
        STOP_SECONDS,
        ", ".join(calls) or "none",
    )


def _force_exit() -> None:
    """End the process and say which calls that cut off."""
    # In its own thread: a log write that is stuck must not keep the process alive.
    log = threading.Thread(target=_log_cut_off, daemon=True)
    log.start()
    log.join(timeout=1)
    os._exit(1)


class _Server(uvicorn.Server):
    def handle_exit(self, sig: int, frame: Any) -> None:
        """Ctrl+C: start nothing new, let running calls finish, then exit.

        A tool call is a thread, so one that hangs cannot be cancelled and would
        keep the process alive. The timer ends the process if that happens.
        """
        _stopping.set()
        self.should_exit = True
        timer = threading.Timer(STOP_SECONDS, _force_exit)
        timer.daemon = True
        timer.start()

    async def shutdown(self, sockets: Optional[List[socket.socket]] = None) -> None:
        # Calls that wait for a free thread all get one now, and are refused there.
        # Otherwise they would wait behind calls that may never end.
        anyio.to_thread.current_default_thread_limiter().total_tokens = math.inf
        await super().shutdown(sockets)


def serve(mcp: FastMCP, argv: List[str]) -> int:
    """Run until stopped. Returns the exit code."""
    keep_logs_clean()
    try:
        config = read_config(argv)
    except ConfigError as problem:
        logger.error("not started: %s", problem)
        return EXIT_CONFIG

    run_tools_in_threads(mcp)
    server = _Server(
        uvicorn.Config(
            build_app(mcp, config),
            host="127.0.0.1",
            port=config.port,
            http="h11",
            ws="none",
            lifespan="on",
            log_config=None,
            access_log=False,
            proxy_headers=False,
            server_header=False,
        )
    )
    if sys.platform == "win32":
        # A parent process can hand down "ignore Ctrl+C". Then every stop would be a
        # kill in the middle of whatever is running. This undoes it.
        ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
    server.run()
    return 0 if server.started else 1
