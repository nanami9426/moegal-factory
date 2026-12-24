"""上传原件与视觉请求共用的图片校验和标准化。"""

from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from .contracts import WorkspaceError

FORMATS = {"JPEG": "image/jpeg", "PNG": "image/png", "GIF": "image/gif", "WEBP": "image/webp"}
MAX_IMAGE_PIXELS = 64 * 1024 * 1024
MAX_SOURCE_EDGE = 32768
MAX_SOURCE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_BYTES = 2 * 1024 * 1024
MAX_IMAGE_EDGE = 2048
MAX_TURN_IMAGES = 12
MAX_REQUEST_IMAGES = 24
MAX_REQUEST_BYTES = 24 * 1024 * 1024


def _signature(data: bytes) -> bool:
    return (data.startswith((b"\xff\xd8", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a"))
            or data.startswith(b"RIFF") and data[8:12] == b"WEBP")


def _open(data: bytes) -> tuple[Image.Image, str, bool]:
    if len(data) > MAX_SOURCE_BYTES:
        raise WorkspaceError(413, "图片原件超过 32 MiB。")
    try:
        with Image.open(BytesIO(data), formats=list(FORMATS)) as source:
            mime = FORMATS[source.format]
            if max(source.size) > MAX_SOURCE_EDGE or source.width * source.height > MAX_IMAGE_PIXELS:
                raise WorkspaceError(413, "图片像素数过大。")
            animated = getattr(source, "is_animated", False) or source.getexif().get(274, 1) != 1
            source.load()
            image = ImageOps.exif_transpose(source)
            # 首帧独立拷贝，后续编码不依赖已关闭的解码器。
            return image.copy(), mime, animated
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
        raise WorkspaceError(415, "无法解码图片，请重新导出。") from exc


def inspect_upload(path: Path, size: int, *, local: bool) -> dict[str, str | int]:
    """按文件头识别上传图片，让大模型等普通文件始终按流处理。

    Args:
        path: 已收齐且尚未发布的原件路径。
        size: 实际写入的字节数。
        local: 本机原件超出视觉处理上限时保留为普通附件。
    """
    if size > MAX_SOURCE_BYTES:
        return {}
    with path.open("rb") as stream:
        if not _signature(stream.read(12)):
            return {}
        stream.seek(0)
        return inspect_image(stream.read(size), oversized_as_file=local)


def inspect_image(data: bytes, *, oversized_as_file: bool = False) -> dict[str, str | int]:
    """识别真实图片格式，损坏图片保留错误标记。

    Args:
        data: 待检查的附件字节。
        oversized_as_file: 对超出解码安全上限的图片跳过视觉处理，按普通文件保存。
    """
    if not _signature(data):
        return {}
    try:
        image, mime, _ = _open(data)
    except WorkspaceError as exc:
        if oversized_as_file and (exc.status == 413 or isinstance(exc.__cause__, Image.DecompressionBombError)):
            return {}
        return {"image_error": str(exc)}
    return {"media_type": mime, "width": image.width, "height": image.height}


def normalize_image(
    data: bytes,
    *,
    edge: int = MAX_IMAGE_EDGE,
    limit: int = MAX_IMAGE_BYTES,
    preview: bool = False,
) -> tuple[bytes, str, int, int]:
    """按真实格式校验、等比缩放并限制传输体积，不修改原件。

    Args:
        data: 原件字节。
        edge: 输出最长边。
        limit: 输出字节上限。
        preview: 浏览器预览始终重新编码为静态 PNG/JPEG。
    """
    image, mime, animated = _open(data)
    if (not preview and not animated and mime != "image/gif"
            and max(image.size) <= edge and len(data) <= limit):
        return data, mime, image.width, image.height
    image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
    alpha = "A" in image.getbands() or "transparency" in image.info
    image = image.convert("RGBA" if alpha else "RGB")
    while True:
        buffer = BytesIO()
        # 小图尽量无损，避免文字截图因为 JPEG 压缩变得模糊。
        image.save(buffer, "PNG", optimize=True)
        result = buffer.getvalue()
        if len(result) <= limit:
            return result, "image/png", image.width, image.height
        if not alpha:
            buffer = BytesIO()
            image.save(buffer, "JPEG", quality=90, optimize=True)
            result = buffer.getvalue()
            if len(result) <= limit:
                return result, "image/jpeg", image.width, image.height
        if max(image.size) <= 32:
            raise WorkspaceError(413, "图片无法缩小到请求上限。")
        image.thumbnail((max(1, int(image.width * .75)), max(1, int(image.height * .75))),
                        Image.Resampling.LANCZOS)
