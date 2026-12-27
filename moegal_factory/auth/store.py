import asyncio
import hashlib
import secrets
import time
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from pydantic import BaseModel, Field

from ..models.capabilities import Effort
from ..storage import Connection, Pool

SESSION_SECONDS = 7 * 24 * 3600
hasher = PasswordHasher()


class User(BaseModel):
    id: str
    username: str
    avatar_version: str | None = None


class Account(User):
    """网页账号信息。仅在返回账号信息时读取偏好，避免每个流式事件都加载模型列表。"""

    hidden_model_ids: list[str]
    model_efforts: dict[str, Effort] = Field(default_factory=dict)


class DuplicateUsername(Exception):
    pass


class TooManyAttempts(Exception):
    pass


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AuthStore:
    def __init__(self, pool: Pool):
        self.pool = pool
        self.dummy_hash = hasher.hash(secrets.token_urlsafe())
        self.hash_slots = asyncio.Semaphore(4)

    async def _issue(self, db: Connection, user: User) -> tuple[User, str]:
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
            inserted = await db.fetchval(
                "INSERT INTO users VALUES ($1,$2,$3,$4) ON CONFLICT(name_key) DO NOTHING RETURNING id",
                user.id, name, name.casefold(), encoded,
            )
            if not inserted:
                raise DuplicateUsername
            return await self._issue(db, user)

    async def local_session(self) -> tuple[User, str]:
        """为此库唯一的本机身份签发普通登录会话，多个窗口首次打开时也复用同一 ID。"""
        async with self.pool.acquire() as db, db.transaction():
            await db.execute(
                """INSERT INTO users(id,username,name_key,password_hash)
                   VALUES ($1,'本机用户','local',$2) ON CONFLICT (name_key) DO NOTHING""",
                str(uuid4()), self.dummy_hash,
            )
            row = await db.fetchrow("""
                SELECT u.id,u.username,a.version AS avatar_version FROM users u
                LEFT JOIN user_avatars a ON a.user_id=u.id WHERE u.name_key='local'
            """)
            return await self._issue(db, User(**row))

    async def login(self, name: str, password: str, source: str) -> tuple[User, str] | None:
        now = int(time.time())
        async with self.pool.acquire() as db, db.transaction():
            await db.execute("DELETE FROM login_attempts WHERE expires <= $1", now)
            deadline = await db.fetchval("""INSERT INTO login_attempts VALUES ($1,1,$2)
                ON CONFLICT(source) DO UPDATE SET attempts=login_attempts.attempts+1
                WHERE login_attempts.attempts < 10 RETURNING expires""", source, now + 300)
            if deadline is None:
                raise TooManyAttempts
            row = await db.fetchrow("""
                SELECT u.id, u.username, u.password_hash, a.version AS avatar_version
                FROM users u LEFT JOIN user_avatars a ON a.user_id=u.id WHERE u.name_key=$1
            """, name.casefold())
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
            user = User(id=row["id"], username=row["username"], avatar_version=row["avatar_version"])
            return await self._issue(db, user)

    async def resolve(self, token: str) -> User | None:
        row = await self.pool.fetchrow("""
            SELECT u.id, u.username, a.version AS avatar_version
            FROM login_sessions s JOIN users u ON u.id=s.user_id
            LEFT JOIN user_avatars a ON a.user_id=u.id
            WHERE s.digest=$1 AND s.expires>$2
        """, token_digest(token), int(time.time()))
        return User(**row) if row else None

    async def get_avatar(self, user_id: str, version: str | None) -> bytes | None:
        return await self.pool.fetchval("""
            SELECT png FROM user_avatars WHERE user_id=$1 AND (CAST($2 AS TEXT) IS NULL OR version=$2)
        """, user_id, version)

    async def account(self, user: User) -> Account:
        hidden = await self.pool.fetchval(
            "SELECT hidden_model_ids FROM user_model_preferences WHERE user_id=$1", user.id,
        )
        rows = await self.pool.fetch("SELECT model_id, effort FROM user_model_efforts WHERE user_id=$1", user.id)
        return Account(
            **user.model_dump(), hidden_model_ids=hidden or [],
            model_efforts={row["model_id"]: row["effort"] for row in rows},
        )

    async def set_model_effort(self, user: User, model_id: str, effort: Effort | None) -> None:
        """只更新所选模型，避免并行保存其他模型或重置显示名单时互相覆盖。

        Args:
            user: 登录账号。
            model_id: 带供应商前缀的完整 ID。
            effort: 已校验的强度，None 清除偏好，字符串 none 表示关闭思考。
        """
        if effort is None:
            await self.pool.execute(
                "DELETE FROM user_model_efforts WHERE user_id=$1 AND model_id=$2", user.id, model_id,
            )
        else:
            await self.pool.execute("""
                INSERT INTO user_model_efforts (user_id, model_id, effort) VALUES ($1, $2, $3)
                ON CONFLICT (user_id, model_id) DO UPDATE SET effort=EXCLUDED.effort
            """, user.id, model_id, effort)

    async def set_hidden_models(self, user: User, hidden: list[str]) -> Account:
        """保存隐藏名单，未配置的账号和新上线的模型默认全部显示。

        Args:
            user: 当前登录账号。
            hidden: 用户取消勾选的完整模型 ID，空列表表示恢复默认。
        """
        if hidden:
            await self.pool.execute("""
                INSERT INTO user_model_preferences (user_id, hidden_model_ids) VALUES ($1, $2)
                ON CONFLICT (user_id) DO UPDATE SET hidden_model_ids=EXCLUDED.hidden_model_ids
            """, user.id, hidden)
        else:
            await self.pool.execute("DELETE FROM user_model_preferences WHERE user_id=$1", user.id)
        return await self.account(user)

    async def set_avatar(self, user: User, png: bytes | None) -> User:
        """替换当前账号的头像，返回带有最新头像版本的账号信息。

        Args:
            user: 已通过登录校验的账号。
            png: 已校验并重新编码的图片，传入 None 时恢复默认头像。
        """
        if png is None:
            await self.pool.execute("DELETE FROM user_avatars WHERE user_id=$1", user.id)
            version = None
        else:
            version = uuid4().hex
            await self.pool.execute("""
                INSERT INTO user_avatars (user_id, version, png) VALUES ($1, $2, $3)
                ON CONFLICT (user_id) DO UPDATE SET version=EXCLUDED.version, png=EXCLUDED.png
            """, user.id, version, png)
        return user.model_copy(update={"avatar_version": version})

    async def revoke(self, token: str):
        await self.pool.execute("DELETE FROM login_sessions WHERE digest=$1", token_digest(token))
