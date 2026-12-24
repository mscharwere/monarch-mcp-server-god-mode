"""The real server with a fake Monarch behind it. Started by test_http_service.py.

    python tests/http_child.py --http --port PORT --key-file FILE

The keyring is conftest's in-memory one. The fake client never opens a connection.
With TEST_STAND_IN=PORT the real vendor library is used instead, and talks to a stand-in
that the test runs on that port. Anything outside this computer is refused either way.
"""

import logging
import os
import sys
import threading
import time
import uuid
import warnings
from contextlib import contextmanager
from pathlib import Path

import keyring
from monarchmoney import MonarchMoneyEndpoints

import monarch_mcp_server.secure_session as session
from monarch_mcp_server import http_service, server

TOKEN = "made-up-login-token-4417"
RESULT = "Made-up Checking 9921"
ERROR = "made-up vendor error for account 7730"
five_at_once = threading.Barrier(5)


class FakeMonarch:
    def __init__(self, token):
        assert token == TOKEN
        self.token = token

    async def get_accounts(self):
        return {"accounts": [{"id": "1", "displayName": RESULT}]}

    async def get_subscription_details(self):
        """Returns only if five calls are inside at the same moment."""
        five_at_once.wait(timeout=10)
        return {"together": True}

    async def get_institutions(self):
        """Blocks until the test creates the file `release`."""
        if os.environ.get("TEST_STUCK_LOG"):
            logging.getLogger().handlers[0].acquire()
        Path(f"started.{uuid.uuid4().hex}").touch()
        while not Path("release").exists():
            time.sleep(0.02)
        return {"institutions": [RESULT]}

    async def update_transaction(self, **fields):
        """A write. Leaves a file for each one that is really sent."""
        Path(f"sent.{uuid.uuid4().hex}").touch()
        return {"updateTransaction": fields}

    async def get_transaction_details(self, transaction_id):
        """Everything that can go wrong at once, each with data in its text."""
        text = f"{ERROR} {transaction_id} {self.token}"

        def fail():
            raise RuntimeError(text)

        thread = threading.Thread(target=fail)
        thread.start()
        thread.join()
        warnings.warn(text)
        logging.getLogger("some.library").debug("sent %s", text)
        logging.getLogger("some.library").error("%d", text)  # a broken log call
        with disk_full():
            logging.getLogger("some.library").error("lost %s", text)
        fail()


@contextmanager
def disk_full():
    """Writing a log line fails. Python would then report the line's arguments."""

    class Full:
        def write(self, text):
            raise OSError("disk full")

    handler = logging.getLogger().handlers[0]
    stream = handler.setStream(Full())
    yield
    handler.stream = stream


def only_this_computer(event, args):
    # Both events: asyncio on Windows connects without "socket.connect", but not
    # without looking up the name first.
    host = {"socket.connect": lambda: args[1][0], "socket.getaddrinfo": lambda: args[0]}
    if event in host and host[event]() not in ("127.0.0.1", "::1", "localhost", None):
        raise OSError("the tests do not use the network")


def log_everything():
    """Every logger at its lowest level, as the log rule asks."""
    clean()
    logging.getLogger().setLevel(logging.DEBUG)
    http_service.logger.setLevel(logging.DEBUG)
    if os.environ.get("TEST_RAW_LOGS"):  # shows that the log test can fail
        logging.getLogger().handlers[0].setFormatter(logging.Formatter())


if __name__ == "__main__":
    import conftest  # noqa: F401  (importing it replaces the keyring)

    sys.addaudithook(only_this_computer)
    if port := os.environ.get("TEST_STAND_IN"):
        MonarchMoneyEndpoints.BASE_URL = f"http://127.0.0.1:{int(port)}"
    else:
        session.MonarchMoney = FakeMonarch
    keyring.set_password(session.KEYRING_SERVICE, session.KEYRING_USERNAME, TOKEN)
    clean, http_service.keep_logs_clean = http_service.keep_logs_clean, log_everything
    server.main()
