"""qq_bindings / qq_bind_codes 的读写

规矩（DEVELOPMENT §2）：这里**不抛 HTTP 异常**，查不到返回 None，
唯一索引冲突 rollback 后返回 None，提示语由调用方决定。

绑定关系按 openid 查（每条消息都要问一次"这人是谁"），
按 user_id 查是网页那条"我绑了哪些号"的列表。
"""

import uuid as uuid_lib
from datetime import UTC, datetime

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.crud import reset_crud
from app.db.models import QqBindCode, QqBinding
from app.db.rows import affected_rows


def _expires_after(record: QqBindCode, cutoff) -> bool:
    """这条码在 cutoff 之后还有效吗（无时区的按 UTC 解释，口径同 reset_crud）"""
    expires = reset_crud._as_utc(record.expires_at)
    return bool(expires and expires > cutoff)


def list_active_codes(db: AsyncSession, *, limit: int = 32):
    """给服务层用的别名，语义更直白"""
    return list_redeemable_codes(db, limit=limit)


def _to_uuid(raw):
    if raw is None or isinstance(raw, uuid_lib.UUID):
        return raw
    try:
        return uuid_lib.UUID(str(raw))
    except (ValueError, TypeError):
        return None


# ---------------- 绑定关系 ----------------
async def get_binding_by_openid(openid: str, db: AsyncSession) -> QqBinding | None:
    if not openid:
        return None
    result = await db.execute(select(QqBinding).where(QqBinding.openid == openid))
    return result.scalars().first()


async def list_bindings(user_id, db: AsyncSession) -> list[QqBinding]:
    uid = _to_uuid(user_id)
    if uid is None:
        return []
    result = await db.execute(
        select(QqBinding).where(QqBinding.user_id == uid).order_by(QqBinding.created_at)
    )
    return list(result.scalars().all())


async def create_binding(
    openid: str,
    user_id,
    db: AsyncSession,
    *,
    channel: str = "c2c",
    nickname: str | None = None,
    session_id=None,
    created_by: str = "code",
) -> QqBinding | None:
    """新建绑定。openid 已被别人占着 → None（调用方回"这个号已经绑过其它账号"）

    先到先得：换绑必须先由**原账号**在网页上解绑，
    不能因为"又来了一次兑换"就改归属，那是账号劫持。
    """
    uid = _to_uuid(user_id)
    if uid is None or not openid:
        return None
    record = QqBinding(
        openid=openid[:64],
        user_id=uid,
        channel=(channel or "c2c")[:16],
        nickname=(nickname or "")[:64] or None,
        session_id=_to_uuid(session_id),
        created_by=(created_by or "code")[:16],
        last_seen_at=datetime.now(UTC),
    )
    db.add(record)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return None
    await db.refresh(record)
    return record


async def set_binding_session(binding_id, session_id, db: AsyncSession) -> bool:
    bid = _to_uuid(binding_id)
    sid = _to_uuid(session_id)
    if bid is None or sid is None:
        return False
    result = await db.execute(
        update(QqBinding).where(QqBinding.id == bid).values(session_id=sid)
    )
    await db.commit()
    return affected_rows(result) > 0


async def touch_last_seen(openid: str, db: AsyncSession) -> None:
    """记录"这个号最后一次说话"。失败不打扰主流程（纯观测数据）"""
    if not openid:
        return
    await db.execute(
        update(QqBinding)
        .where(QqBinding.openid == openid)
        .values(last_seen_at=datetime.now(UTC))
    )
    await db.commit()


async def set_binding_created_by(binding_id, created_by: str, db: AsyncSession) -> bool:
    """把白名单自动登记那行升级成"确实拿绑定码绑过"（created_by=code）

    为什么要改这一列：它不参与任何权限判定，只回答"这行是怎么来的"。
    不升级的话用户明明走了绑定码，机器人还会回一句"你是靠白名单进来的"，
    运维照着 .env 去删号，删完发现照样能问 —— 一行旧数据把人带沟里。
    """
    bid = _to_uuid(binding_id)
    if bid is None:
        return False
    result = await db.execute(
        update(QqBinding).where(QqBinding.id == bid).values(created_by=(created_by or "code")[:16])
    )
    await db.commit()
    return affected_rows(result) > 0


async def delete_binding(openid: str, user_id, db: AsyncSession) -> bool:
    """**按 (openid, user_id) 双条件删**：只给 openid 就能解绑别人的号，那是劫持"""
    uid = _to_uuid(user_id)
    if uid is None or not openid:
        return False
    result = await db.execute(
        delete(QqBinding).where(QqBinding.openid == openid, QqBinding.user_id == uid)
    )
    await db.commit()
    return affected_rows(result) > 0


async def delete_bindings_of_user(user_id, db: AsyncSession) -> int:
    uid = _to_uuid(user_id)
    if uid is None:
        return 0
    result = await db.execute(delete(QqBinding).where(QqBinding.user_id == uid))
    await db.commit()
    return affected_rows(result)


# ---------------- 一次性绑定码 ----------------
async def create_bind_code(user_id, code_hash: str, expires_at: datetime, db: AsyncSession) -> QqBindCode | None:
    uid = _to_uuid(user_id)
    if uid is None or not code_hash:
        return None
    record = QqBindCode(user_id=uid, code_hash=code_hash, expires_at=expires_at)
    db.add(record)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return None
    await db.refresh(record)
    return record


async def list_redeemable_codes(db: AsyncSession, *, limit: int = 32) -> list[QqBindCode]:
    """取出"还没过期也还没用过"的码，交给服务层逐个 verify_password

    为什么不能像 password_reset 那样按 user_id 直接查：
      忘记密码那条流程里，请求**自带 account**，所以能先定位人再验他的码；
      绑定这条流程的消息只来自 QQ，平台不给"这个码是谁签发的"，
      所以只能拿候选集逐个比对。候选集靠 expires_at/used_at 自己收敛
      （单人项目通常是个位数），服务层再对尝试频率做限流兜住成本。
    """
    # 刻意不在 SQL 里比 expires_at：SQLite 读回来的 datetime 不带时区，
    # 和带时区的时间比大小在 PG / SQLite 上结果不一样，而「过期即废」是安全属性。
    # 统一交给服务层判（和 password_reset 同一口径：reset_crud._as_utc）。
    result = await db.execute(
        select(QqBindCode)
        .where(QqBindCode.used_at.is_(None))
        .order_by(QqBindCode.created_at.desc())
        .limit(limit)
    )
    codes = list(result.scalars().all())
    cutoff = reset_crud.utc_now()
    return [c for c in codes if _expires_after(c, cutoff)]


async def get_code_by_id(code_id, db: AsyncSession) -> QqBindCode | None:
    cid = _to_uuid(code_id)
    if cid is None:
        return None
    result = await db.execute(select(QqBindCode).where(QqBindCode.id == cid))
    return result.scalars().first()


async def list_user_codes(user_id, db: AsyncSession, *, limit: int = 10) -> list[QqBindCode]:
    uid = _to_uuid(user_id)
    if uid is None:
        return []
    result = await db.execute(
        select(QqBindCode).where(QqBindCode.user_id == uid).order_by(QqBindCode.created_at.desc()).limit(limit)
    )
    return list(result.scalars().all())


async def bump_code_attempts(code_id, db: AsyncSession) -> None:
    """尝试次数 +1。UPDATE 就地改，不 SELECT 回 ORM（省一次往返）"""
    cid = _to_uuid(code_id)
    if cid is None:
        return
    await db.execute(
        update(QqBindCode)
        .where(QqBindCode.id == cid)
        .values(attempts=QqBindCode.attempts + 1)
    )
    await db.commit()


async def mark_code_used(code_id, openid: str | None, db: AsyncSession) -> bool:
    """标记已用。**带上 used_at IS NULL 条件**：并发兑换时只有第一次算成功"""
    cid = _to_uuid(code_id)
    if cid is None:
        return False
    result = await db.execute(
        update(QqBindCode)
        .where(QqBindCode.id == cid, QqBindCode.used_at.is_(None))
        .values(
            used_at=datetime.now(UTC),
            openid=(openid or "")[:64] or None,
        )
    )
    await db.commit()
    return affected_rows(result) > 0


async def revoke_user_codes(user_id, db: AsyncSession) -> int:
    """签发新码前把该用户旧的未用码作废：同一时刻只有一条有效，少一个可猜目标"""
    uid = _to_uuid(user_id)
    if uid is None:
        return 0
    now = datetime.now(UTC)
    result = await db.execute(
        update(QqBindCode)
        .where(QqBindCode.user_id == uid, QqBindCode.used_at.is_(None))
        .values(used_at=now)
    )
    await db.commit()
    return affected_rows(result)


async def purge_expired_codes(db: AsyncSession) -> int:
    """清理过期码（和 password_reset 的 purge 同一口径：可丢弃的派生数据）"""
    now = datetime.now(UTC)
    result = await db.execute(
        delete(QqBindCode).where(QqBindCode.expires_at < now, QqBindCode.used_at.is_not(None))
    )
    await db.commit()
    return affected_rows(result)

async def get_binding_by_id(binding_id, user_id, db: AsyncSession) -> QqBinding | None:
    """按 (主键, user_id) 双条件取一行。网页解绑前要用它知道 created_by

    路由手里只有 binding_id（openid 给前端的是掩码），但"这行是怎么来的"
    决定了删除之后该说什么话，所以必须先取回来再删。
    """
    bid, uid = _to_uuid(binding_id), _to_uuid(user_id)
    if bid is None or uid is None:
        return None
    result = await db.execute(select(QqBinding).where(QqBinding.id == bid, QqBinding.user_id == uid))
    return result.scalars().first()


async def delete_binding_by_id(binding_id, user_id, db: AsyncSession) -> bool:
    # 按主键 + user_id 双条件删。给网页用的那条：
    # 前端只拿到掩码后的 openid（防复制），所以它手里有的是 binding_id 而不是 openid。
    # 少了 user_id 这个条件，就是任何人拿一个 id 就能拆别人的绑定。
    bid = _to_uuid(binding_id)
    uid = _to_uuid(user_id)
    if bid is None or uid is None:
        return False
    result = await db.execute(
        delete(QqBinding).where(QqBinding.id == bid, QqBinding.user_id == uid)
    )
    await db.commit()
    return affected_rows(result) > 0

