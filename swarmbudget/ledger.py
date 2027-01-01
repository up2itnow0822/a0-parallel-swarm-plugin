"""Durable estimated USD reservations for workers on one installation."""

import os
import sqlite3
import stat
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .finops import BudgetExceededError


@dataclass(frozen=True)
class Attribution:
    agent_id: str
    turn_id: str
    task_id: str
    model: str
    input_tokens: int
    output_tokens: int

    def __post_init__(self):
        for identifier in (self.agent_id, self.turn_id, self.task_id, self.model):
            if not isinstance(identifier, str) or not identifier.strip():
                raise ValueError("Attribution requires nonempty string identifiers")


class SpendLedger:
    def __init__(
        self,
        path: Path,
        ceiling: Decimal,
        *,
        agent_ceiling: Decimal | None = None,
        turn_ceiling: Decimal | None = None,
    ):
        for cap in (ceiling, agent_ceiling, turn_ceiling):
            if cap is not None and (not cap.is_finite() or cap < 0):
                raise ValueError("Ledger ceilings must be finite and nonnegative")
        self.path = path
        self.ceiling = ceiling
        self.agent_ceiling = agent_ceiling
        self.turn_ceiling = turn_ceiling

    @staticmethod
    def _check_file(path, flags):
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_nlink != 1
            ):
                raise OSError("Unsafe ledger file")
        finally:
            os.close(fd)

    def _checked_parent(self, *, create):
        unresolved = self.path.parent.absolute()
        parent = Path(unresolved.anchor)
        # macOS supplies these root-owned aliases in normal temp paths.
        system_aliases = {Path("/var"): "/private/var", Path("/tmp"): "/private/tmp"}
        for part in unresolved.parts[1:]:
            if part == "..":
                raise OSError("Ledger path cannot contain parent traversal")
            parent = parent / part
            try:
                info = parent.lstat()
            except FileNotFoundError:
                if not create:
                    raise
                parent.mkdir(mode=0o700, exist_ok=True)
                info = parent.lstat()
            alias = system_aliases.get(parent)
            if (
                alias is not None
                and stat.S_ISLNK(info.st_mode)
                and sys.platform == "darwin"
                and info.st_uid == 0
                and os.readlink(parent) in (alias, alias[1:])
            ):
                parent = Path(alias)
                ancestor = parent.parent.lstat()
                if not stat.S_ISDIR(ancestor.st_mode) or ancestor.st_uid != 0 or ancestor.st_mode & 0o022:
                    raise OSError("Untrusted system alias target")
                info = parent.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid not in (0, os.geteuid())
                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
            ):
                raise OSError("Untrusted ledger ancestor")

        info = parent.lstat()
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise OSError("Ledger requires an owner-only directory")
        return parent

    def _checked_path(self, *, create):
        # SQLite reopens the filename inside the validated directory hierarchy.
        path = self._checked_parent(create=create) / self.path.name
        self._check_file(path, os.O_RDWR | os.O_CREAT if create else os.O_RDONLY)
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                self._check_file(path.with_name(path.name + suffix), os.O_RDONLY)
            except FileNotFoundError:
                pass
        return path

    @contextmanager
    def _connect(self, *, create=False):
        try:
            path = self._checked_path(create=create)
            mode = "rw" if create else "ro"
            with closing(sqlite3.connect(
                f"{path.as_uri()}?mode={mode}", uri=True, timeout=5, isolation_level=None,
            )) as db:
                if create:
                    db.execute("BEGIN IMMEDIATE")
                try:
                    yield db
                    if create:
                        db.execute("COMMIT")
                except BaseException:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
        except (OSError, sqlite3.Error, ArithmeticError, NotImplementedError, AttributeError):
            raise BudgetExceededError("Shared USD ledger unavailable") from None

    @staticmethod
    def _total(row):
        total = Decimal(row[0]) if row else Decimal(0)
        if not total.is_finite() or total < 0:
            raise BudgetExceededError("Shared USD ledger invalid")
        return total

    def reserve(self, amount: Decimal, attribution: Attribution | None = None) -> None:
        if not amount.is_finite() or amount < 0:
            raise ValueError("Reservation must be finite and nonnegative")
        if attribution is None and (self.agent_ceiling is not None or self.turn_ceiling is not None):
            raise BudgetExceededError("Scoped USD ceilings require agent and turn IDs")
        with self._connect(create=True) as db:
            db.execute("CREATE TABLE IF NOT EXISTS spend (id INTEGER PRIMARY KEY, usd TEXT NOT NULL)")
            total = self._total(db.execute("SELECT usd FROM spend WHERE id = 1").fetchone())
            if total + amount > self.ceiling:
                raise BudgetExceededError("Installation USD ceiling exhausted")
            if attribution is not None:
                self._record(db, amount, attribution)
            db.execute("INSERT OR REPLACE INTO spend VALUES (1, ?)", (str(total + amount),))

    def _record(self, db, amount, event):
        db.execute("""
            CREATE TABLE IF NOT EXISTS scope_spend (
                scope TEXT NOT NULL, identifier TEXT NOT NULL, usd TEXT NOT NULL,
                PRIMARY KEY (scope, identifier)
            )
        """)
        db.execute("""
            CREATE TABLE IF NOT EXISTS reservations (
                id INTEGER PRIMARY KEY, agent_id TEXT NOT NULL, turn_id TEXT NOT NULL,
                task_id TEXT NOT NULL, model TEXT NOT NULL,
                input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, usd TEXT NOT NULL
            )
        """)
        for scope, identifier, ceiling in (
            ("Agent", event.agent_id, self.agent_ceiling),
            ("Turn", event.turn_id, self.turn_ceiling),
        ):
            key = (scope, identifier)
            total = self._total(db.execute(
                "SELECT usd FROM scope_spend WHERE scope = ? AND identifier = ?", key
            ).fetchone())
            if ceiling is not None and total + amount > ceiling:
                raise BudgetExceededError(f"{scope} USD ceiling exhausted")
            db.execute("INSERT OR REPLACE INTO scope_spend VALUES (?, ?, ?)", (*key, str(total + amount)))
        db.execute("""
            INSERT INTO reservations (agent_id, turn_id, task_id, model, input_tokens, output_tokens, usd)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (event.agent_id, event.turn_id, event.task_id, event.model,
              event.input_tokens, event.output_tokens, str(amount)))

    def attribution_report(self) -> list[dict]:
        """Read committed, attributed reservations without changing the ledger."""
        with self._connect() as db:
            db.row_factory = sqlite3.Row
            if not db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'reservations'"
            ).fetchone():
                return []
            return [dict(row) for row in db.execute("SELECT * FROM reservations ORDER BY id")]
