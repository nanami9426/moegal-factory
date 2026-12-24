"""沙箱挂载、配额和网关租约共用的工作区定位规则。"""

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


def ensure_directory(path: Path, uid: int, gid: int) -> None:
    """在已核对的父目录内建一层目录，让文件服务可以访问。

    Args:
        path: 待创建的宿主机目录，禁止目录链接。
        uid: 文件服务账号的 UID。
        gid: 文件服务账号的 GID。
    """
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if path.is_symlink() or not path.is_dir():
            raise FileNotFoundError("Workspace directory unavailable") from None
    else:
        os.chown(path, uid, gid)


@dataclass(frozen=True)
class Workspace:
    """绑定一个项目或普通聊天，所有路径由节点根据已校验的 ID 生成。

    Args:
        root: 已验证开启配额的 XFS 卷。
        owner: 账号 UUID。
        kind: 工作区类型，决定目录和配额的命名空间。
        key: 项目或普通会话 UUID。
    """

    root: Path
    owner: str
    kind: Literal["project", "session"]
    key: str

    @property
    def base(self) -> Path:
        return self.root if self.kind == "project" else self.root / ".sessions"

    @property
    def directory(self) -> Path:
        return self.base / self.owner / self.key

    @property
    def uploads(self) -> Path:
        return self.root / ".uploads" / self.kind / self.owner / self.key / "user_upload"

    @property
    def lease(self) -> Path:
        return self.base / ".leases" / f"{self.owner}.{self.key}"

    @property
    def busy(self) -> Path:
        return self.lease.with_name(self.lease.name + ".busy")

    def job_marker(self, job: str) -> Path:
        return self.lease.with_name(self.lease.name + ".job." + job)

    def check(self) -> None:
        """确认当前工作区仍存在且没有被删除或重定向。"""
        if (self.base / ".removed" / self.owner / self.key).exists():
            raise FileNotFoundError("Workspace removed")
        if self.directory.resolve() != self.directory or not self.directory.is_dir():
            raise FileNotFoundError("Workspace unavailable")

    def prepare(self, uid: int, gid: int, *, create_session: bool) -> None:
        """在网关与协调器共用的锁内准备工作区和只读原件目录。

        Args:
            uid: 文件服务账号的 UID。
            gid: 文件服务账号的 GID。
            create_session: 命令首次使用普通会话时建目录，配额接口只接收已有目录。
        """
        if create_session and self.kind == "session":
            # 删除请求也持有同一把锁，核对墓碑后才能创建，禁止迟到的命令复活目录。
            if (self.base / ".removed" / self.owner / self.key).exists():
                raise FileNotFoundError("Workspace removed")
            ensure_directory(self.directory.parent, uid, gid)
            ensure_directory(self.directory, uid, gid)
        self.check()
        # 没有附件也挂载空目录，防止先执行的命令占用后续上传的挂载点。
        parent = self.root
        for part in self.uploads.relative_to(self.root).parts:
            parent = parent / part
            ensure_directory(parent, uid, gid)

    def quota_number(self, db: sqlite3.Connection) -> int:
        """复用已有项目配额编号，给同名普通会话分配独立编号。

        Args:
            db: 工作区卷中的配额映射数据库，沿用既有 projects 表。
        """
        key = self.key if self.kind == "project" else "session:" + self.key
        db.execute("INSERT OR IGNORE INTO projects(owner,project) VALUES(?,?)", (self.owner, key))
        number, = db.execute("SELECT id FROM projects WHERE owner=? AND project=?", (self.owner, key)).fetchone()
        return number + 10000
