"""Offline release rehearsal. Creates a new local backup, never deploys or restores in place."""

import argparse
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile

NEW = {"loyalty_events", "marketing_opt_in", "campaigns"}


def require(ok, description):
    if not ok:
        raise RuntimeError(description)


def state(c):
    records = {}
    for (name,) in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ):
        table = name.replace('"', '""')
        digest = sha256()
        for row in c.execute(f'SELECT * FROM "{table}" ORDER BY rowid'):
            digest.update(repr(row).encode("utf-8"))
            digest.update(b"\n")
        records[name] = digest.digest()
    require(c.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity check failed")
    return records, set(c.execute("PRAGMA foreign_key_check"))


def digest(path):
    total = sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            total.update(chunk)
    return total.hexdigest()


def backup(source, target):
    # Exclusive creation prevents an operator from overwriting an earlier snapshot.
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(descriptor)
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(target)) as dst,
    ):
        src.backup(dst)
        state(dst)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("destination", type=Path, help="New private local directory")
    args = parser.parse_args()
    source = args.database.resolve(strict=True)
    require(source.is_file(), "Expected SQLite file")
    dest = args.destination.absolute()
    os.umask(0o077)
    dest.mkdir(mode=0o700, parents=True, exist_ok=False)
    snap = dest / "before.db"
    backup(source, snap)
    fingerprint = digest(snap)
    (dest / "SHA256SUMS").write_text(f"{fingerprint}  before.db\n")
    with tempfile.TemporaryDirectory(dir=dest) as folder:
        sandbox = Path(folder)
        restored = sandbox / "restored.db"
        backup(snap, restored)
        with closing(sqlite3.connect(restored)) as c:
            before, fk = state(c)
            require(
                {"ops_runs", "exchange_orders", "desk_cases", "order_prompts"} <= before.keys(),
                "Expected Grand715 stage 3 or later",
            )
            active = c.execute(
                "SELECT COUNT(*) FROM exchange_orders WHERE status IN ('paid','pending','processing')"
            ).fetchone()[0]
            prompts = c.execute("SELECT COUNT(*) FROM order_prompts").fetchone()[0]
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        from scripts.test_alpha import offline

        sys.addaudithook(offline)
        os.environ.clear()
        os.environ.update(
            HOME=str(sandbox),
            LANG="C.UTF-8",
            DB_PATH=str(restored),
            BOT_TOKEN="111111:offline",
            ENCRYPTION_KEY=secrets.token_hex(32),
            ENCRYPTION_SALT=secrets.token_hex(16),
        )
        os.chdir(sandbox)
        try:
            import dotenv

            dotenv.load_dotenv = lambda *args, **kwargs: False
            from bot.services.db.init import init_db_sync, config

            require(Path(config.DB_PATH) == restored, "Wrong rehearsal database")
            for _ in range(2):
                init_db_sync()
                with closing(sqlite3.connect(restored)) as c:
                    after, links = state(c)
                    require(after.keys() == before.keys() | NEW, "Unexpected tables")
                    require(all(after[k] == v for k, v in before.items()), "Existing data changed")
                    require(links == fk, "Foreign key violations changed")
                    require(
                        all(
                            not c.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone()
                            for t in NEW - before.keys()
                        ),
                        "Unexpected initial records",
                    )
                    before = after
            require(digest(snap) == fingerprint, "Backup checksum mismatch")
            print(
                f"Restore and two migrations verified. Existing FK violations: {len(fk)}. Active orders: {active}. Open prompts: {prompts}."
            )
            if active or prompts:
                print("Wait for active work before switching versions.")
                return 2
            return 0
        finally:
            os.chdir(dest)


if __name__ == "__main__":
    raise SystemExit(main())
