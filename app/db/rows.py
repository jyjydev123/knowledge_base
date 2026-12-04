"""DML 返回值的取数 helper

SQLAlchemy 2.0 把 `AsyncSession.execute()` 的返回类型标成 `Result[...]`，
而 `rowcount` 其实长在子类 `CursorResult` 上：UPDATE/DELETE 运行时**确实**返回 CursorResult，
但检查器看不见，于是每个 `result.rowcount` 都是一条
`Cannot access attribute "rowcount" for class "Result[...]"`。

集中在这里 cast 一次，理由有两个：
  1. 9 个 crud 调用点各写一遍 `cast(CursorResult[Any], ...)` 早晚有人漏；
  2. 更糟的绕法是 `getattr(result, "rowcount", 0)` 或 try/except —— 那会把
     "这条语句真的没返回行数"（比如误用了 select）一起咽掉，问题就查不出来了。
"""

from typing import Any, cast

from sqlalchemy.engine import CursorResult, Result


def affected_rows(result: Result[Any]) -> int:
    """这次 UPDATE/DELETE 影响了几行。None 或负数（部分驱动不支持）一律当 0"""
    return int(cast("CursorResult[Any]", result).rowcount or 0)


__all__ = ["affected_rows"]
