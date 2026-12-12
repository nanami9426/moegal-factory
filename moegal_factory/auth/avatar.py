from io import BytesIO
from struct import error as StructError

from PIL import Image

AVATAR_SIZE = (256, 256)
MAX_AVATAR_BYTES = 512 * 1024


def normalize_avatar(data: bytes) -> bytes:
    """验证裁剪后的静态 PNG，仅用像素重新生成头像。

    Args:
        data: 浏览器上传的 PNG 文件内容。

    Returns:
        不带原始文件元数据的 RGBA 图片。

    Raises:
        ValueError: 数据损坏、尺寸不符或包含动画。
    """
    try:
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            if image.size != AVATAR_SIZE or image.is_animated:
                raise ValueError("头像必须是 256 × 256 的静态 PNG 图片。")
            image.verify()
        # verify 会关闭图片，重新解码后只复制像素，避免保留 EXIF 和文本块。
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            pixels = image.convert("RGBA").tobytes()
    except (OSError, SyntaxError, StructError, Image.DecompressionBombError) as exc:
        raise ValueError("无法读取头像图片。") from exc
    output = BytesIO()
    Image.frombytes("RGBA", AVATAR_SIZE, pixels).save(output, format="PNG")
    return output.getvalue()
