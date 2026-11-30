"""Prepare and apply local graph-anchored source edits."""

import difflib
import hashlib
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
import uuid
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from cobol_lineage.build import OUTPUT


@dataclass(frozen=True)
class ByteEdit:
    file_path: str
    start_byte: int
    end_byte: int
    replacement: bytes


TX_ID = re.compile(r"[a-f0-9]{32}")


def digest(content):
    return hashlib.sha256(content).digest()


def source_file(root, name):
    relative = Path(name)
    path = root / relative
    if (relative.is_absolute() or ".." in relative.parts
            or path.resolve() != path or not path.is_file()
            or relative.parts[0] in {".git", ".codegraph"}):
        raise ValueError(f"Unsupported source path: {name}")
    return path


def replace_file(path, data):
    mode = stat.S_IMODE(path.stat().st_mode)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
            output.close()
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


class MutationEngine:
    def __init__(self, root, sync):
        self.root = root
        self.sync = sync
        self.state = root / OUTPUT

    def _journal(self):
        self.state.mkdir(parents=True, exist_ok=True)
        journal = self.state / "mutations.db"
        if journal.resolve() != journal:
            raise ValueError("Mutation journal must be a local file inside the project.")
        fd = os.open(journal, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        db = sqlite3.connect(journal, timeout=10)
        db.executescript("""
            CREATE TABLE IF NOT EXISTS plans (id TEXT PRIMARY KEY, status TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS files (
                tx TEXT NOT NULL, path TEXT NOT NULL, before BLOB NOT NULL, after BLOB NOT NULL,
                PRIMARY KEY(tx, path)
            );
        """)
        return db

    def discard_preview(self, tx_id):
        if not TX_ID.fullmatch(tx_id):
            raise ValueError("Invalid preview transaction ID.")
        with closing(self._journal()) as db, db:
            if db.execute("DELETE FROM plans WHERE id = ? AND status = 'previewed'", (tx_id,)).rowcount:
                db.execute("DELETE FROM files WHERE tx = ?", (tx_id,))

    def create_transaction(self, edits: list[ByteEdit], *, expected_hashes=None) -> str:
        groups = defaultdict(list)
        for edit in edits:
            path = source_file(self.root, edit.file_path)
            groups[path].append(edit)
        files = []
        for path, group in groups.items():
            before = path.read_bytes()
            if expected_hashes is not None and digest(before) != expected_hashes[path]:
                raise ValueError(f"Source changed while planning: {path}")
            data = before
            limit = len(before)
            previous = None
            group.sort(key=lambda edit: edit.start_byte, reverse=True)
            for edit in group:
                start, end = edit.start_byte, edit.end_byte
                if not 0 <= start <= end <= limit or start == previous:
                    raise ValueError(f"Invalid or overlapping edit in {path}")
                data = data[:start] + edit.replacement + data[end:]
                previous = limit = start
            if data != before:
                files.append((path.relative_to(self.root).as_posix(), before, data))
        if not files:
            raise ValueError("The mutation would change no files.")
        tx_id = uuid.uuid4().hex
        with closing(self._journal()) as db, db:
            db.execute("INSERT INTO plans VALUES (?, 'previewed')", (tx_id,))
            db.executemany("INSERT INTO files VALUES (?, ?, ?, ?)",
                           ((tx_id, *entry) for entry in files))
        return tx_id

    def diff(self, tx_id):
        with closing(self._journal()) as db:
            lines = []
            for path, before, after in db.execute(
                "SELECT path, before, after FROM files WHERE tx = ? ORDER BY path", (tx_id,)
            ):
                lines.extend(difflib.unified_diff(before.decode().splitlines(), after.decode().splitlines(),
                                                  f"a/{path}", f"b/{path}", n=2, lineterm=""))
            return "\n".join(lines)

    def change(self, tx_id, rollback=False, *, allow_path=None):
        if not TX_ID.fullmatch(tx_id):
            raise ValueError("Invalid transaction ID.")
        self.state.mkdir(parents=True, exist_ok=True)
        # Keep the lock separate from the persisted journal so status survives interruption.
        with closing(sqlite3.connect(self.state / "mutation.lock.db", timeout=10)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            with closing(self._journal()) as db:
                row = db.execute("SELECT status FROM plans WHERE id = ?", (tx_id,)).fetchone()
                allowed = {"applied", "applying", "rolling_back"} if rollback else {"previewed"}
                if not row or row[0] not in allowed:
                    raise ValueError("Transaction is unavailable for this operation.")
                changes = []
                for name, before, after in db.execute(
                    "SELECT path, before, after FROM files WHERE tx = ? ORDER BY path", (tx_id,)
                ):
                    if allow_path is not None and not allow_path(Path(name)):
                        raise ValueError(f"Transaction contains a read-only target: {name}")
                    path = source_file(self.root, name)
                    current = path.read_bytes()
                    expected = [after] if rollback else [before]
                    if rollback and row[0] != "applied":
                        expected.append(before)
                    if digest(current) not in {digest(content) for content in expected}:
                        raise ValueError(f"Source changed since the transaction: {name}. No changes applied.")
                    changes.append((path, current, before if rollback else after))

                def status(value):
                    with db:
                        db.execute("UPDATE plans SET status = ? WHERE id = ?", (value, tx_id))

                status("rolling_back" if rollback else "applying")
                written = []
                try:
                    for path, current, replacement in changes:
                        if path.read_bytes() != current:
                            raise ValueError(f"Concurrent edit detected: {path.name}")
                        if current != replacement:
                            replace_file(path, replacement)
                            written.append((path, current, replacement))
                    self.sync()
                except Exception:
                    conflict = False
                    for path, original, replacement in reversed(written):
                        if path.read_bytes() == replacement:
                            replace_file(path, original)
                        else:
                            conflict = True
                    if not conflict:
                        status(row[0])
                        try:
                            self.sync()
                        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                            raise ValueError("Source restored, but graph refresh failed. Run sync and rebuild lineage.") from None
                    raise
                status("reverted" if rollback else "applied")
        return f"Transaction {tx_id} {'reverted' if rollback else 'applied'} and graph refreshed."
