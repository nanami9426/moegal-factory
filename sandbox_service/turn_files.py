"""仅在已挂载工作区的容器内运行。命令参数与文件内容通过标准输入输出交换。"""

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

if __name__ == "__main__":
    # python -I -S 不加载工作目录、环境变量或用户安装的包，只加入镜像的只读程序目录。
    sys.path.insert(0, "/opt/moegal")

from filesystem_service.disk import (
    WorkspaceError, anchored_target, delete_memory, directory_entries, file_errors, file_metadata,
    file_role, path_parts, read_text_bytes, safe_stat, text_bytes, text_version, write_text_file,
)
from filesystem_service.disk_operations import apply_operation, open_regular_file


def run_operation(root: Path, request: dict[str, Any]) -> dict | list:
    """在当前沙箱挂载的目录中执行一次受限文件操作。

    Args:
        root: 程序固定的工作区根目录。请求中不能指定根目录。
        request: 协调器已校验的工具参数，kind 来自轮次绑定。
    """
    kind, path, action = request["kind"], request["path"], request["action"]
    if kind not in ("project", "session"):
        raise WorkspaceError(403, "未知工作区。")
    if action == "manage_file":
        operation = request.get("operation")
        if not operation or operation["path"] != path:
            raise WorkspaceError(422, "请指定一致的文件操作路径。")
        apply_operation(root, root / "user_upload", **operation)
        return {}

    parts = path_parts(path, allow_root=action == "list_directory")
    role = file_role(path)
    if role == "memory" and kind != "project":
        raise WorkspaceError(403, "普通聊天没有项目记忆。")
    if role == "upload" and (kind != "project" or action not in ("read_file", "list_directory")):
        raise WorkspaceError(403, "上传原件只读，请通过附件接口访问。")
    version = request.get("expected_version")
    data = None
    if action == "write_file":
        if request.get("content") is None:
            raise WorkspaceError(422, "请指定文件正文。")
        data = text_bytes(request["content"])
    with file_errors(), anchored_target(root, parts, make_parents=data is not None and version is None) as target:
        if data is not None:
            return {"path": path, "version": write_text_file(target, data, version)}
        if action == "delete_memory_file":
            if kind != "project" or len(parts) < 2 or parts[0] != "memory" or not version:
                raise WorkspaceError(403, "仅能按版本删除项目记忆文件。")
            delete_memory(target, version)
            return {}
        if action == "list_directory":
            if not stat.S_ISDIR(safe_stat(target).st_mode):
                raise WorkspaceError(422, "请选择目录。")
            # 末级也不能跟随软链接。目录枚举基于已经固定的句柄。
            fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                entries = directory_entries(Path("/proc/self/fd") / str(fd))
            finally:
                os.close(fd)
            if kind == "session" and not parts:
                return [entry for entry in entries if file_role(entry["name"]) == "regular"]
            return entries
        if action == "read_file":
            raw, content = read_text_bytes(target)
            return {"path": path, "content": content, "version": text_version(raw)}
        if action == "file_info":
            return file_metadata(path, safe_stat(target))
        if action == "read_binary":
            offset, length = request.get("offset", 0), request.get("length", 256)
            if offset < 0 or not 1 <= length <= 4096:
                raise WorkspaceError(422, "请指定非负偏移和 1 到 4096 的字节数。")
            with open_regular_file(target) as stream:
                size = os.fstat(stream.fileno()).st_size
                if offset >= size and (offset or size):
                    raise WorkspaceError(416, "读取位置超出文件范围。")
                stream.seek(offset)
                return {"hex": stream.read(length).hex()}
    raise WorkspaceError(422, "未知文件操作。")


def main() -> None:
    """将工作区错误转为结构化结果，不向调用方返回堆栈或宿主机路径。"""
    try:
        request = json.load(sys.stdin.buffer)
        result = run_operation(Path("/workspace"), request)
        response = {"status": 200, "result": result}
    except WorkspaceError as error:
        response = {"status": error.status, "detail": str(error)}
    sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    main()
