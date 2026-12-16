"""Run the complete test suite without the operator's database, .env or network."""

import os
from pathlib import Path
import secrets
import socket
import sys
import tempfile


def offline(event, args):
    if event in ("socket.connect", "socket.sendto", "socket.getaddrinfo"):
        if event != "socket.getaddrinfo" and args[0].family == socket.AF_UNIX:
            return
        raise RuntimeError("Network disabled in alpha tests")


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(root))
    os.umask(0o077)
    cwd = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="grand715-tests-") as tmp:
        os.chdir(tmp)
        try:
            os.environ.clear()
            os.environ.update(
                LANG="C.UTF-8",
                HOME=tmp,
                DB_PATH="data/test_exchange.db",
                BOT_TOKEN="111111:offline",
                ENCRYPTION_KEY=secrets.token_hex(32),
                ENCRYPTION_SALT=secrets.token_hex(16),
            )
            sys.addaudithook(offline)
            import dotenv

            dotenv.load_dotenv = lambda *a, **k: False
            import pytest

            return pytest.main(["-q", "--tb=short", "-p", "no:cacheprovider", str(root / "tests")])
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    raise SystemExit(main())
