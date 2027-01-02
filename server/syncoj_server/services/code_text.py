"""代码按什么编码显示（§12.17）：先 UTF-8，再 GB18030，都不是就说认不出，不用替换字符凑合。

老编辑器存的中文注释多是 GBK（GB18030 的子集）。按 UTF-8 硬读会变成一片 ``�``，教师看不出
是选手写坏了还是页面没认出来。落盘、下载与 ``sha256`` 始终是原始字节，这里只管显示。
"""

from __future__ import annotations

from typing import Optional

__all__ = ["ENCODINGS", "decode", "decode_or_fail"]

ENCODINGS = ("utf-8", "gb18030")


def decode(data: bytes) -> Optional[str]:
    """两种编码都读不通时返回 ``None``。"""
    for encoding in ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return None


def decode_or_fail(data: bytes, name: Optional[str] = None) -> str:
    """认不出编码时抛 422 ``encoding_unknown``。"""
    text = decode(data)
    if text is None:
        # 用到才导入：相似度的子进程只要 decode，不该顺带拉起整个 web 框架
        from ..errors import ApiError

        raise ApiError(
            422, "encoding_unknown", "认不出%s的文字编码（不是 UTF-8 或 GBK），请下载后查看" % (
                "「%s」" % name if name else "这份代码"))
    return text
