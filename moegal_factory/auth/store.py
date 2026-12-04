import asyncio
import hashlib
import secrets
import time
from uuid import uuid4

import asyncpg
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from pydantic import BaseModel

SESSION_SECONDS = 7 * 24 * 3600
hasher = PasswordHasher()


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
    def __init__(self, pool: asyncpg.Pool):
        self.pool = pool
        self.dummy_hash = hasher.hash(secrets.token_urlsafe())
        self.hash_slots = asyncio.Semaphore(4)

    async def _issue(self, db, user: User) -> tuple[User, str]:
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        await db.execute("DELETE FROM login_sessions WHERE expires <= $1", now)
        await db.execute("INSERT INTO login_sessions VALUES ($1,$2,$3)",
                         token_digest(token), user.id, now + SESSION_SECONDS)
        return user, token

    async def register(self, name: str, password: str) -> tuple[User, str]:
        user = User(id=str(uuid4()), username=name)
        async with self.hash_slots:
            encoded = await asyncio.to_thread(hasher.hash, password)
        async with self.pool.acquire() as db, db.transaction():
            try:
                await db.execute("INSERT INTO users VALUES ($1,$2,$3,$4)", user.id, name, name.casefold(), encoded)
            except asyncpg.UniqueViolationError as exc:
                raise DuplicateUsername from exc
            return await self._issue(db, user)

    async def login(self, name: str, password: str, source: str) -> tuple[User, str] | None:
        now = int(time.time())
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("DELETE FROM login_attempts WHERE expires <= $1", now)
            deadline = await db.fetchval("""INSERT INTO login_attempts VALUES ($1,1,$2)
                ON CONFLICT(source) DO UPDATE SET attempts=login_attempts.attempts+1
                WHERE login_attempts.attempts < 10 RETURNING expires""", source, now + 300)
            if deadline is None:
                raise TooManyAttempts
            row = await db.fetchrow("SELECT id, username, password_hash FROM users WHERE name_key=$1", name.casefold())
        try:
            async with self.hash_slots:
                await asyncio.to_thread(hasher.verify, row["password_hash"] if row else self.dummy_hash, password)
        except VerifyMismatchError:
            return None
        if row is None:
            return None
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("UPDATE login_attempts SET attempts=attempts-1 WHERE source=$1 AND expires=$2",
                             source, deadline)
            return await self._issue(db, User(id=row["id"], username=row["username"]))

    async def resolve(self, token: str) -> User | None:
        row = await self.pool.fetchrow("""SELECT u.id,u.username FROM login_sessions s JOIN users u ON u.id=s.user_id
                                        WHERE s.digest=$1 AND s.expires>$2""", token_digest(token), int(time.time()))
        return User(**row) if row else None

    async def revoke(self, token: str):
        await self.pool.execute("DELETE FROM login_sessions WHERE digest=$1", token_digest(token))
