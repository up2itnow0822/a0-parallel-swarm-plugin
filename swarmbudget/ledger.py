"""Durable estimated USD reservation ceiling for workers on one installation."""

import os
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from .finops import BudgetExceededError


class SpendLedger:
    def __init__(self, path: Path, ceiling: Decimal):
        self.path = path
        self.ceiling = ceiling

    def reserve(self, amount: Decimal) -> None:
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.path.exists():
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    os.close(fd)
                except FileExistsError:
                    pass
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS spend (id INTEGER PRIMARY KEY, usd TEXT NOT NULL)")
                row = db.execute("SELECT usd FROM spend WHERE id = 1").fetchone()
                total = Decimal(row[0]) if row else Decimal(0)
                if not total.is_finite() or total < 0:
                    raise BudgetExceededError("Shared USD ledger is invalid")
                if total + amount > self.ceiling:
                    raise BudgetExceededError("Installation USD ceiling exhausted")
                db.execute("INSERT OR REPLACE INTO spend VALUES (1, ?)", (str(total + amount),))
        except (OSError, sqlite3.Error, ArithmeticError):
            raise BudgetExceededError("Shared USD ledger unavailable") from None
