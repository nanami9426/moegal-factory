import hashlib
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import BoundedSemaphore
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from pydantic import BaseModel

SESSION_SECONDS = 7 * 24 * 3600
hasher = PasswordHasher()
# Limit concurrent Argon2 memory usage when registration and login requests overlap.
hash_slots = BoundedSemaphore(4)


class User(BaseModel):
    id: str
    username: str


class DuplicateUsername(Exception):
    pass


class TooManyAttempts(Exception):
    pass


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AuthStore:
    def __init__(self, path: Path):
        self.path = path
        self.dummy_hash = hasher.hash(secrets.token_urlsafe())
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY, username TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS login_sessions (
                    digest TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), expires INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS login_expiry ON login_sessions(expires);
                CREATE TABLE IF NOT EXISTS login_attempts (
                    source TEXT PRIMARY KEY, attempts INTEGER NOT NULL, expires INTEGER NOT NULL
                );
            """)

    def _issue(self, db: sqlite3.Connection, user: User) -> tuple[User, str]:
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        db.execute("DELETE FROM login_sessions WHERE expires <= ?", (now,))
        db.execute("INSERT INTO login_sessions VALUES (?, ?, ?)", (token_digest(token), user.id, now + SESSION_SECONDS))
        return user, token

    def register(self, name: str, password: str) -> tuple[User, str]:
        user = User(id=str(uuid4()), username=name)
        with hash_slots:
            encoded = hasher.hash(password)
        with closing(sqlite3.connect(self.path)) as db, db:
            try:
                db.execute("INSERT INTO users VALUES (?, ?, ?, ?)", (user.id, name, name.casefold(), encoded))
            except sqlite3.IntegrityError as exc:
                raise DuplicateUsername from exc
            return self._issue(db, user)

    def login(self, name: str, password: str, source: str) -> tuple[User, str] | None:
        # Reserve a slot before the expensive hash so concurrent requests share the same limit.
        now = int(time.time())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM login_attempts WHERE expires <= ?", (now,))
            slot = db.execute("""INSERT INTO login_attempts VALUES (?, 1, ?)
                ON CONFLICT(source) DO UPDATE SET attempts=attempts+1 WHERE attempts < 10""", (source, now + 300))
            if slot.rowcount == 0:
                raise TooManyAttempts
            deadline, = db.execute("SELECT expires FROM login_attempts WHERE source=?", (source,)).fetchone()
            row = db.execute("SELECT id, username, password_hash FROM users WHERE name_key=?", (name.casefold(),)).fetchone()
        try:
            with hash_slots:
                hasher.verify(row[2] if row else self.dummy_hash, password)
        except VerifyMismatchError:
            return None
        if row is None:
            return None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE login_attempts SET attempts=attempts-1 WHERE source=? AND expires=?", (source, deadline))
            return self._issue(db, User(id=row[0], username=row[1]))

    def resolve(self, token: str) -> User | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("""SELECT u.id, u.username FROM login_sessions s JOIN users u ON u.id=s.user_id
                WHERE s.digest=? AND s.expires>?""", (token_digest(token), int(time.time()))).fetchone()
        return User(id=row[0], username=row[1]) if row else None

    def revoke(self, token: str) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM login_sessions WHERE digest=?", (token_digest(token),))

