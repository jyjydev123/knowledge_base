"""文本长度/Token 估算

放在 services 层是因为**两层记忆和切块都要用它**，而它没有任何业务含义：
    - `app/services/chunker.py`：按长度切块、统计 chunks.token_count
    - `app/rag/memory/session.py`：短期窗口的 token 预算
    - `app/rag/memory/context.py`：估算这轮 prompt 大概多少 token

为什么不用 tiktoken：首次调用要联网下载词表，离线机器和 CI 上会直接卡住。
这里的口径是**估算**（中文 1 字 ≈ 1 token，其余 4 字符 ≈ 1 token），
用途是"预算控制"和"给前端看个大概"，不是计费依据 —— 需要精确值时
把 settings.SHORT_TERM_USE_TIKTOKEN 打开，并且**先在能联网的环境跑过一次**让词表落地。
"""

from __future__ import annotations

import re

_CJK_RE = re.compile(r"[㐀-䶿一-鿿　-〿＀-￯-]")


# 一份中文技术文档里**允许出现**的字符区块。之外的都算可疑字符。
# 为什么用"允许清单"而不是"黑名单"：PDF 嵌入字体缺 ToUnicode 时，抽出来的是字形码，
# 它们会随机落进阿拉伯文、佉卢文、谷瑟罗文这些根本不该出现的区块 —— 黑名单永远列不全，
# 而"中文技术文档里会出现哪些文字"这件事是能说清的。
_ALLOWED_RANGES: tuple[tuple[int, int], ...] = (
    (0x09, 0x0D),          # 制表/换行/回车
    (0x20, 0x7E),          # ASCII 可见字符（代码、英文术语、数字都在这儿）
    (0xA0, 0x24F),         # 拉丁扩展：带音标的作者名、拼音、货币符号
    (0x2000, 0x206F),      # 通用标点（引号、破折号、省略号）
    (0x2190, 0x21FF),      # 箭头
    (0x2200, 0x22FF),      # 数学符号
    (0x2500, 0x257F),      # 表格框线（PDF 转文本时表格线会留下来）
    (0x25A0, 0x25FF),      # 几何图形（项目符号）
    (0x3000, 0x303F),      # CJK 标点
    (0x3400, 0x4DBF),      # 中文扩展 A
    (0x4E00, 0x9FFF),      # 中文基本区
    (0xF900, 0xFAFF),      # 兼容汉字
    (0xFE30, 0xFE4F),      # CJK 兼容形式
    (0xFF00, 0xFFEF),      # 全角字符
)


def _is_allowed(char: str) -> bool:
    code = ord(char)
    for low, high in _ALLOWED_RANGES:
        if low <= code <= high:
            return True
    return False


def garbled_ratio(text: str | None, *, sample: int = 200_000) -> float:
    """可疑字符占比（0~1）。用来在入库**之前**识破"抽出来是乱码"的 PDF

    为什么必须有：一本《C++ primer 中文版》解析出 2131 块、平均可疑字符率 53.7%，
    而流程一路绿灯 —— 照常写 chunks、照常烧 embedding 配额、照常进检索候选，
    最后用户看到的是"知识库答不上"，怀疑的是检索而不是那份文件。
    这类文件必须在入库时就明确 failed，并把"该做什么"（换文字版/导出文本/OCR）说清楚。

    为什么采样：逐字符判断 130 万字是几百毫秒的纯 CPU 活，而这个数字只需要
    "够不够说明字体映射坏没坏"。采样前 sample 个字符，误判概率可以忽略。
    """
    if not text:
        return 0.0
    body = text[:sample] if sample > 0 else text
    total = len(body)
    if not total:
        return 0.0
    bad = sum(1 for char in body if not _is_allowed(char))
    return bad / total


def estimate_tokens(text: str | None) -> int:
    if not text:
        return 0
    cjk = len(_CJK_RE.findall(text))
    other = len(text) - cjk
    return cjk + (max(1, other // 4) if other else 0)


def char_len(text: str | None) -> int:
    return len(text or "")


__all__ = ["estimate_tokens", "char_len"]
