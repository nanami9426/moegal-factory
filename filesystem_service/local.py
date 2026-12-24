"""本机存储布局。上传原件直接位于 PowerShell 工作目录的 user_upload 子目录。"""

import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from .contracts import Kind, WorkspaceError
from .files import safe_stat


@dataclass(frozen=True)
class LocalStorage:
    """管理本机目录，逐层检查命令可能创建的链接和 Windows 目录联接。

    Args:
        root: Harness 配置的工作目录根路径。前后台命令共用此路径。
    """

    root: Path

    def directory(self, *parts: str, create: bool = False) -> Path:
        """仅接受服务端构造的目录分量，避免跟随链接创建、读取或删除文件。

        Args:
            parts: 系统目录名及由 UUID 构造的目录名。
            create: 写入前按层级创建缺少的目录。查询和清理不创建目录。
        """
        current = self.root
        for index, part in enumerate(("", *parts)):
            current = current / part
            if create:
                current.mkdir(parents=index == 0, exist_ok=True)
            try:
                if not stat.S_ISDIR(safe_stat(current).st_mode):
                    raise WorkspaceError(409, "本机工作目录被同名文件占用。")
            except FileNotFoundError:
                # 允许对已清理的目录重复执行删除。
                return self.root.joinpath(*parts)
        return current

    def draft(self, owner: UUID, item: UUID, *, create: bool = False) -> Path:
        return self.directory(".uploads", "draft", str(owner), create=create) / str(item)

    def workspace(
        self,
        kind: Kind,
        owner: UUID,
        scope: UUID,
        *,
        create: bool = False,
    ) -> Path:
        """统一文件服务和本机命令的工作目录，拒绝重新创建已删除的工作区。

        Args:
            kind: 项目或普通聊天。
            owner: 已鉴权账号。
            scope: 对应的项目或会话编号。
            create: 是否在第一次写入或执行命令时创建目录。
        """
        if create:
            marker = self.directory(f"{kind}s", ".removed", str(owner)) / str(scope)
            if self.check_file(marker):
                raise WorkspaceError(410, "项目已删除。" if kind == "project" else "聊天已删除。")
        return self.directory(f"{kind}s", str(owner), str(scope), create=create)

    def uploads(self, kind: Kind, owner: UUID, scope: UUID, *, create: bool = False) -> Path:
        if create:
            self.workspace(kind, owner, scope, create=True)
        return self.directory(f"{kind}s", str(owner), str(scope), "user_upload", create=create)

    def remove(self, kind: Kind, owner: UUID, scope: UUID) -> None:
        """清理指定会话或项目的完整目录，上传区的清理走独立接口。

        Args:
            kind: 会话或项目。
            owner: 当前账号编号。
            scope: 服务端已确认删除的会话或项目编号。
        """
        folder = self.workspace(kind, owner, scope)
        if folder.exists():
            shutil.rmtree(folder)

    @staticmethod
    def check_file(path: Path) -> bool:
        """返回普通文件是否存在，遇到链接或同名目录拒绝访问。"""
        try:
            if not stat.S_ISREG(safe_stat(path).st_mode):
                raise WorkspaceError(409, "同名目录已存在。")
        except FileNotFoundError:
            return False
        return True

    def publish(self, source: Path, target: Path) -> None:
        """在本机同一卷内发布草稿，重试时不覆盖用户已写入的文件。

        Args:
            source: 按上传编号暂存的草稿路径。
            target: 经过文件名和父目录检查的 user_upload 内路径。
        """
        if not self.check_file(source):
            if self.check_file(target):
                return  # 已移动成功，但数据库还没收到确认。
            raise WorkspaceError(404, "草稿已删除或过期。")
        try:
            if os.name == "nt":
                # Windows rename 遇到同名文件会失败，不能使用会直接覆盖的 replace。
                source.rename(target)
            else:
                # POSIX rename 会覆盖文件。用硬链接原子地占用目标名，再释放草稿名。
                os.link(source, target)
                source.unlink()
        except FileExistsError:
            raise WorkspaceError(409, "上传目录已有同名文件，请更换名称。") from None
