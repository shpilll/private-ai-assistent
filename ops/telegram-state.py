import contextlib
import os
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import sys
import tempfile
from zipfile import ZIP_DEFLATED, ZipFile


STATE = Path("/state")
ARCHIVE = Path("/tmp/telegram-state.zip")
NAME = re.compile(r"[1-9][0-9]{0,19}-[1-9][0-9]{0,19}--?[1-9][0-9]{0,19}\.sqlite3")
MAX_DATABASES = 32
MAX_BYTES = 64 * 1024 * 1024


def check(db):
    if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
        raise ValueError("Invalid SQLite adapter state")


def backup():
    sources = []
    for path in STATE.iterdir():
        if NAME.fullmatch(path.name):
            if path.is_symlink() or not path.is_file():
                raise ValueError("Invalid SQLite state file")
            sources.append(path)
    if not sources:
        return
    if len(sources) > MAX_DATABASES:
        raise ValueError("Too many SQLite adapter databases")
    with tempfile.TemporaryDirectory() as work, ZipFile(ARCHIVE, "x", ZIP_DEFLATED) as archive:
        size = 0
        for source in sorted(sources):
            copy = Path(work) / source.name
            with contextlib.closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as live:
                with contextlib.closing(sqlite3.connect(copy)) as snapshot:
                    pages = live.execute("PRAGMA page_count").fetchone()[0]
                    page_size = live.execute("PRAGMA page_size").fetchone()[0]
                    if pages * page_size > MAX_BYTES - size:
                        raise ValueError("SQLite adapter state exceeds its size limit")
                    live.backup(snapshot)
                    check(snapshot)
            size += copy.stat().st_size
            if size > MAX_BYTES:
                raise ValueError("SQLite adapter state exceeds its size limit")
            archive.write(copy, copy.name)
    print("archive-ready")


def restore():
    if any(STATE.iterdir()):
        raise ValueError("Telegram target volume is not empty")
    with tempfile.TemporaryDirectory() as work, ZipFile(ARCHIVE) as archive:
        entries = archive.infolist()
        if not 1 <= len(entries) <= MAX_DATABASES or sum(item.file_size for item in entries) > MAX_BYTES:
            raise ValueError("SQLite adapter archive exceeds its size limit")
        names = {item.filename for item in entries}
        if len(names) != len(entries) or any(not NAME.fullmatch(name) for name in names):
            raise ValueError("Invalid SQLite adapter archive name")
        for entry in entries:
            copy = Path(work) / entry.filename
            with archive.open(entry) as source, copy.open("xb") as file:
                shutil.copyfileobj(source, file)
            with contextlib.closing(sqlite3.connect(f"{copy.as_uri()}?mode=ro&immutable=1", uri=True)) as db:
                check(db)
        for name in names:
            source = Path(work) / name
            with source.open("rb") as file, (STATE / name).open("xb") as destination:
                shutil.copyfileobj(file, destination)


if __name__ == "__main__":
    os.umask(0o077)
    signal.alarm(90)
    try:
        {"backup": backup, "restore": restore}[sys.argv[1]]()
    except (OSError, sqlite3.Error, ValueError):
        sys.exit("Telegram adapter state operation failed")
