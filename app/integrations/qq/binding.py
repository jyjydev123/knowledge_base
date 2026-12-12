"""QQ 号 ↔ 内部账号的绑定车道（验证码签发与兑换）

为什么必须有这一层（TODO §8 铁律）：机器人拿到的只有 openid，它不是我们的 user_id。
不做映射就只剩两种做法——借库主人身份回答（任何人问一句就能读走我全部知识库），
或者谁都不许读（这条车道等于没做）。所以先绑定，再**以发消息那个人自己的身份**检索。

为什么是"网页签发 6 位码 → 用户把码发给机器人"，而不是让用户填 openid：
  普通用户看不到自己的 openid（它不在 QQ 界面上，只在机器人日志里）。
  反过来"你给机器人发一句 /bind 6621，网页这边就绑上"是零认知成本的，
  而且它天然证明**操作网页的人和发消息的人是同一个人** —— 这正是要验的东西。

口令存储口径抄 PasswordResetCode：6 位数字只有 10^6 种可能，**存 sha256 等于没存**
（拿库的人几十毫秒能全枚举回来），必须 bcrypt + 尝试次数上限。
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import uuid as uuid_lib
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import build_key, incr, reset_local_counts
from app.core.config import settings
from app.core.security import get_password_hash, verify_password
from app.db.crud import qq_crud, user_crud

logger = logging.getLogger("app.integrations.qq.binding")

# 兑换尝试的限流窗口：这道闸比"尝试次数上限"更重要。
# 候选码是"全部未过期的码"（QQ 侧不给"这个码是谁签的"），逐个 bcrypt 比对，
# 不限流就等于允许任何人拿任意多的码来消耗 CPU ——  bcrypt 慢是防库泄漏的，
# 不能反过来变成拒绝服务的入口。
# 这句话是发给**完全不知道后端状态的人**看的，所以只描述他手上有的东西：
# 一个网页登录入口 + 一条发给机器人的命令。路径名写死在两个地方（这里和 /help）
# 将来前端改菜单必须同步，见 TODO.md 的 QQ 一节。
UNBOUND_HINT = (
    "还没有把你的 QQ 绑定到知识库账号。\n"
    "下一步：\n"
    "· 网页登录你的账号 →「我的」→ 机器人 → 获取绑定码\n"
    "· 然后把下面这句原样发给我：\n"
    "/bind 6位数字"
)

_ATTEMPT_WINDOW_SECONDS = 60
_ATTEMPT_MAX_PER_WINDOW = 8

# 兑换结果码（路由/桥接层据此决定回哪句话，**不要把内部原因漏给 QQ**）
REDEEM_OK = "ok"
REDEEM_NO_CODE = "no_code"        # 码不对/已用/已过期 —— 对外同一句话，防枚举
REDEEM_TAKEN = "taken"            # 这个 QQ 号已绑了别的账号
REDEEM_RATE_LIMIT = "rate_limit"  # 尝试太频繁
REDEEM_BAD_INPUT = "bad_input"


def new_bind_code() -> str:
    """6 位数字码。用 secrets（不是 random）：这是凭证，不是抽样"""
    return f"{secrets.randbelow(1_000_000):06d}"


def _codes_enabled() -> bool:
    return int(settings.QQ_BOT_BIND_TTL_MINUTES) > 0


async def issue_code(user_id: Any, db: AsyncSession) -> dict[str, Any]:
    """给当前登录用户签发一个绑定码。返回 {"code","expires_in","expires_at"}

    先作废该用户此前未用的码：同一时刻只留一条有效，
    既减少可猜目标，也避免"两个码都有效、用户发了旧的那个"这种说不清的状态。
    """
    code = new_bind_code()
    ttl = timedelta(minutes=max(1, int(settings.QQ_BOT_BIND_TTL_MINUTES)))
    expires_at = datetime.now(UTC) + ttl
    await qq_crud.revoke_user_codes(user_id, db)
    # bcrypt 一次实测 ~180ms：留在事件循环里就等于把**整个进程**（含 QQ 心跳）停 180ms。
    # 心跳判定是「2.5 个周期没 ACK 就重连」，所以这类同步 CPU 活一律进线程。
    code_hash = await asyncio.to_thread(get_password_hash, code)
    record = await qq_crud.create_bind_code(user_id, code_hash, expires_at, db)
    if record is None:
        return {"code": "", "expires_in": 0, "expires_at": None, "failed": True}
    logger.info("已签发 QQ 绑定码 user=%s 有效至 %s", user_id, expires_at.isoformat(timespec="seconds"))
    return {"code": code, "expires_in": int(ttl.total_seconds()), "expires_at": expires_at.isoformat()}


def reset_attempt_window(openid: str | None = None) -> None:
    """测试夹具用：清掉这个号（或全部）的尝试窗口。

    窗口本体已经下沉到 `app/core/cache.py`：Redis 缺席时 `incr()` 自己退回
    进程内计数。原来这里另写了一份 `_local_attempt_gate`，同一件事两处各一份
    —— 而两处口径还不一样（这边跟 `RESET_CODE_MAX_ATTEMPTS`、那边跟
    `_ATTEMPT_MAX_PER_WINDOW`），典型的"迟早只补一处漏另一处"。删掉，留入口。
    """
    if openid is None:
        reset_local_counts()
    else:
        reset_local_counts(build_key('qq', 'bind-attempt', openid))


async def _too_many_attempts(openid: str) -> bool:
    key = build_key("qq", "bind-attempt", openid)
    # Redis 缺席时 incr 会自动退回进程内窗口（见 app/core/cache.py），
    # 所以这里几乎总能拿到计数。**以前拿到 None 就直接放行**，
    # 而"本机没装 Redis"是常态 —— 等于 6 位数字码（10^6）没有频率上限。
    count = await incr(key, _ATTEMPT_WINDOW_SECONDS)
    if count is None:
        return False  # 只剩"Redis 模块都导不出来"这一种情况，保持 fail-open
    return int(count) > _ATTEMPT_MAX_PER_WINDOW


async def redeem(code: str, openid: str, db: AsyncSession, *, channel: str = "c2c") -> dict[str, Any]:
    """用户在机器人里发码 → 兑换成绑定关系

    返回 {"result": REDEEM_*, "user_id": 可选, "binding_id": 可选}

    比对方式：候选集是"未过期且未使用"的码（上限 32 条，通常个位数），逐条 verify_password
    —— 但**逐条比对在线程里**：一次 bcrypt 实测 ~180ms，留在事件循环里最坏能把
    网关心跳挤断（症状是"有人试绑定时机器人掉线"，见 docs/QQBOT.md §9.9）。
    之所以不能像忘记密码那样按账号定位：那条流程的请求自带 account，
    而这条流程只有 QQ 推来的消息，没人告诉我们这个码是谁签的。
    """
    code = (code or "").strip()
    openid = (openid or "").strip()
    if not code.isdigit() or len(code) != int(settings.RESET_CODE_LENGTH) or not openid:
        return {"result": REDEEM_BAD_INPUT}
    if not _codes_enabled():
        return {"result": REDEEM_NO_CODE}
    if await _too_many_attempts(openid):
        logger.warning("QQ 绑定码尝试过于频繁 openid=%s，本次直接拒绝", openid)
        return {"result": REDEEM_RATE_LIMIT}

    max_attempts = int(settings.RESET_CODE_MAX_ATTEMPTS)
    candidates = await qq_crud.list_redeemable_codes(db)
    live = [r for r in candidates if int(r.attempts or 0) < max_attempts]
    matched: Any = None
    for record in live:
        # 这条最贵：候选集上限 32 条，一条 bcrypt 实测 ~180ms，
        # 全在事件循环里跑完 = 5.7 秒不动 → 心跳发不出去 → 长连接自己判死重连。
        # 症状会是"有人试绑定时机器人忽然掉线"，最难联想到 bcrypt，所以必须进线程。
        if await asyncio.to_thread(verify_password, code, record.code_hash):
            matched = record
            break

    if matched is None:
        # 不区分"码不存在"和"码错了"：对外都是同一句话，否则就是绑定码枚举机
        #
        # **每条参与比对的码各 +1**。这是这道闸唯一不依赖 Redis 的形态：
        # 不计数就没有上界（"尝试次数上限"那行配置形同虚设），
        # 而每次兑换最贵的是 len(live) 次 bcrypt —— 计了数，成本就被封顶在
        # max_attempts × 在有效期内的码数，攻击者撞不动。
        for record in live:
            await qq_crud.bump_code_attempts(record.id, db)
        logger.info("QQ 绑定码无效 openid=%s 候选=%d", openid, len(live))
        return {"result": REDEEM_NO_CODE}

    await qq_crud.bump_code_attempts(matched.id, db)
    if int(matched.attempts or 0) + 1 >= max_attempts:
        await qq_crud.mark_code_used(matched.id, None, db)
        logger.info("QQ 绑定码尝试次数到上限，作废 code=%s", matched.id)

    # 抢绑判定：openid 已被占用且属于**别的账号** → 拒绝。
    # 同一账号重复兑换则当作幂等成功（用户重装 App、换手机时会走到这条）
    existing = await qq_crud.get_binding_by_openid(openid, db)
    if existing is not None and str(existing.user_id) != str(matched.user_id):
        logger.warning("QQ 绑定冲突：openid=%s 已绑在另一个账号上，拒绝改绑", openid)
        return {"result": REDEEM_TAKEN}

    if not await qq_crud.mark_code_used(matched.id, openid, db):
        # 并发兑换：另一条请求已经用掉了这个码
        return {"result": REDEEM_NO_CODE}

    if existing is not None:
        # 之前由白名单回落自动登记过 → 现在他真的用过码，把来源改对（不影响权限）
        if (existing.created_by or "") != "code":
            await qq_crud.set_binding_created_by(existing.id, "code", db)
        return {"result": REDEEM_OK, "user_id": matched.user_id, "binding_id": existing.id}

    binding = await qq_crud.create_binding(
        openid, matched.user_id, db, channel=channel, created_by="code"
    )
    if binding is None:
        return {"result": REDEEM_TAKEN}
    logger.info("QQ 绑定成功 openid=%s user=%s", openid, matched.user_id)
    return {"result": REDEEM_OK, "user_id": matched.user_id, "binding_id": binding.id}


# 每条消息的第一问：这个 QQ 号该以谁的身份检索 -> (user_id, 来源标记, 绑定行)
#
# 来源标记要进日志与 meta：排查「他为什么能读到这个库」时，
# 第一件要确认的就是这轮用的是绑定身份还是车主身份。判定只有两级：
#   1. qq_bindings 里有这个 openid -> 用绑定指向的账号（多用户的正确姿势）
#   2. 没有绑定 -> 回落到车主账号（QQ_BOT_OWNER_USERNAME，留空取 ADMIN_USERNAMES 第一个），
#      前提是 QQ_BOT_REQUIRE_BINDING=False 且这个号确实在白名单里
#
# 为什么要第 2 级：单人自用部署时你只有自己一个账号，填完 appid/secret/admin_ids
# 期望是「马上能问」。强制先走一遍绑定，第一次真机看到的是「机器人只顾着让我绑定」，
# 分不清是没接通还是设计如此。
# 安全后果必须写清：车主身份 = 白名单那个人能读你**全部**知识库（含被共享的库）。
# 要给不熟悉的人用就把 QQ_BOT_REQUIRE_BINDING 打开，让他绑到自己的账号。
#
# 绑定还在但账号不可用时**不许**回落到车主身份：那等于账号没了反而权限变大。
async def identity_of(openid: str, db: AsyncSession) -> tuple[Any | None, str, Any | None]:
    if not openid:
        return None, 'empty', None

    record = await qq_crud.get_binding_by_openid(openid, db)
    if record is not None:
        user = await user_crud.get_active_user_by_id(record.user_id, db)
        # is_active 必须单独看：get_active_user_by_id 只挡软删，停用是另一道闸
        # （下面那个回落分支就是这么写的）。少了这半句，"账号被停用"会变成一个
        # 反而更宽的口子：网页登不进去，却能透过机器人照常读库。
        # 权限只能变少不能变多 —— 停用/注销之后必须回 binding-dead。
        if user is None or not user.is_active:
            logger.warning('QQ 绑定指向的账号不可用 openid=%s user=%s', openid, record.user_id)
            return None, 'binding-dead', record
        return user.id, 'binding', record

    if settings.QQ_BOT_REQUIRE_BINDING or openid not in settings.qq_bot_admin_ids:
        return None, 'unbound', None

    for name in owner_candidates():
        user = await user_crud.get_user_by_username(name, db)
        if user is None or user.deleted_at is not None or not user.is_active:
            continue
        return user.id, 'owner-fallback', None

    logger.warning('QQ 想回落到车主身份但找不到可用账号（候选=%s）', owner_candidates())
    return None, 'no-owner', None


def owner_candidates() -> list[str]:
    # 回落账号的候选名：显式配的优先，其次 ADMIN_USERNAMES（排序保证可复现）
    explicit = (settings.QQ_BOT_OWNER_USERNAME or '').strip()
    names = [explicit] if explicit else sorted(settings.admin_usernames)
    return [n for n in names if n]


def unbound_hint(reason: str) -> str:
    # 取不到身份时回哪一句。集中一处，免得各处文案漂移
    if reason == 'binding-dead':
        return '你的绑定已失效（账号不存在或已被禁用），请在网页重新绑定。'
    if reason == 'no-owner':
        return '服务端还没有可用的账号：先在网页注册一个并填 QQ_BOT_OWNER_USERNAME。'
    return UNBOUND_HINT


async def ensure_fallback_binding(openid: str, user_id: Any, db: AsyncSession, *, channel: str = 'c2c'):
    """白名单回落到车主身份时，顺手建一条 `created_by=whitelist` 的绑定行

    为什么必须建：`qq_bindings.session_id` 是这条车道**唯一**记住"用哪条会话"的地方。
    没有那一行，`resolve_session()` 每来一条消息就新开一条会话，于是
      ① 短期记忆的滑动窗口与摘要水位线永远是空的 → 「那第二点呢」必然答不上，
      ② 会话列表被机器人刷屏（一人一天能灌进几十条）。
    而"白名单 + 车主回落"本来就是**同一个人**（管理员自己的号 → 管理员自己的账号），
    把这层关系落成一行不增加任何权限：闸门仍然是 QQ_BOT_ADMIN_IDS。

    只在 `QQ_BOT_REQUIRE_BINDING=False` 时才会走到这里 —— 打开就必须走绑定码，
    那时这条函数根本不会被调用（bridge 里判过 source）。

    已存在就原样返回（包括绑给别人那条）：调用方拿到的 record 只用于挂会话，
    身份仍然是 identity_of() 算出来的那个，不在这里改判。
    """
    existing = await qq_crud.get_binding_by_openid(openid, db)
    if existing is not None:
        return existing
    record = await qq_crud.create_binding(openid, user_id, db, channel=channel, created_by='whitelist')
    if record is None:
        # 并发：另一条消息刚建过。重新查一次，查不到也不影响本轮回答（只是记不住会话）
        return await qq_crud.get_binding_by_openid(openid, db)
    logger.info('已为白名单号自动登记绑定 openid=%s user=%s（来源=白名单回落，非绑定码）', _mask(openid), user_id)
    return record


async def resolve_user_id(openid: str, db: AsyncSession) -> Any | None:
    # 只要 user_id 的简化入口（拿不到就 None）。要区分原因请用 identity_of()
    user_id, _reason, _binding = await identity_of(openid, db)
    return user_id


def is_allowed_openid(openid: str) -> bool:
    """白名单：这个 QQ 号有没有资格提问。

    这是**资格**，不是**权限**：权限由绑定指向的账号 + kb_access 决定。
    两道闸缺一不可 —— 只有白名单，那还是库主人在回答；只有绑定，
    那任何人加了这个机器人都能拿自己的空账号不断问"为什么没资料"，白烧 token。
    """
    return openid in settings.qq_bot_admin_ids


async def status_of(user_id: Any, db: AsyncSession) -> dict[str, Any]:
    """网页用的绑定状态：绑了几个号、有没有还在生效的码"""
    bindings = await qq_crud.list_bindings(user_id, db)
    codes = [c for c in await qq_crud.list_user_codes(user_id, db) if c.used_at is None]
    now = datetime.now(UTC)
    live = [c for c in codes if (_as_utc(c.expires_at) or now) > now]
    return {
        "enabled": bool(settings.QQ_BOT_ENABLED),
        "bindings": [
            {
                "id": str(b.id), "openid_masked": _mask(b.openid),
                "channel": b.channel,
                "nickname": b.nickname,
                "session_id": str(b.session_id) if b.session_id else None,
                "last_seen_at": b.last_seen_at.isoformat() if b.last_seen_at else None,
                "created_at": b.created_at.isoformat() if b.created_at else None,
            }
            for b in bindings
        ],
        "code_active": bool(live),
        "code_expires_at": live[0].expires_at.isoformat() if live else None,
        "ttl_minutes": int(settings.QQ_BOT_BIND_TTL_MINUTES),
        "lane_block_reason": settings.qq_bot_lane_block_reason,
    }


async def unbind(openid: str, user_id: Any, db: AsyncSession) -> str:
    """解绑 -> `"code"` / `"whitelist"` / `"none"`（返回**怎么来的**，不是 bool）

    按 (openid, user_id) 双条件删：只给 openid 就能解绑，
    等于任何人拿到别人的 openid 字符串即可拆别人的绑定。

    为什么返回值必须是来源而不是真假：白名单回落会自动登记一行（见
    `ensure_fallback_binding`），对那种号说一句「已解除绑定」是**谎话**——
    他下一句照样以车主身份读到你的全部知识库。调用方要按来源换措辞。
    """
    record = await qq_crud.get_binding_by_openid(openid, db)
    if record is None or str(record.user_id) != str(user_id):
        return 'none'
    mode = 'code' if (record.created_by or 'code') == 'code' else 'whitelist'
    if not await qq_crud.delete_binding(openid, user_id, db):
        return 'none'
    return mode


def whitelist_still_allows(openid: str) -> bool:
    """删掉绑定之后，这个号还能不能直接问（白名单 + 允许回落 = 能）

    解绑话术必须诚实：用户点「解绑」想要的是"这个号再也读不到我的库"。
    要真断干净只有两条路 —— 从 `QQ_BOT_ADMIN_IDS` 里去掉，或
    `QQ_BOT_REQUIRE_BINDING=True`。这两条都要说给他听。
    """
    return (not settings.QQ_BOT_REQUIRE_BINDING) and openid in settings.qq_bot_admin_ids


# 必须覆盖 bridge._dispatch 里每一条命令（有回归用例比对，漏一个的后果见 is_command_text）
COMMAND_WORDS = {
    "bind", "unbind", "ping", "help", "start", "whoami", "openid",
    "状态", "帮助", "解绑", "绑定", "口令", "我是谁",
}


def is_command_text(text: str) -> bool:
    """这条正文是不是**下给机器人的命令**（而不是一个普通问题）

    闸门要的是"是不是命令"这个布尔值，而不是首词本身。
    拿 `extract_command()` 的首词来判会出漏子：任何一句话都有首词，
    于是"今天中午吃什么"也算命令 → 群里那条「没 @机器人 就沉默」的闸**永远不生效**，
    机器人会对群里的每一句闲聊插嘴（这是群主最想关掉的行为）。
    所以只认带 `/` 前缀、且命令词在白名单里的那几种写法。
    """
    head = (text or "").strip()
    while head.startswith("<@") and ">" in head:
        head = head.split(">", 1)[1].lstrip()
    if not head.startswith("/"):
        return False
    word = head[1:].strip().split(maxsplit=1)[0].lower() if len(head) > 1 else ""
    return word in COMMAND_WORDS


def extract_command(text: str) -> tuple[str, str]:
    """剥掉 QQ 的 @占位（<@!xxxx>）与 / 前缀，返回 (命令词, 参数)

    形状对齐 SDK 的 Bot.dispatch（bot.py:133-142），但这里必须自己做：
    长连接不走 Bot._receive，那套剥前缀/去重逻辑也就不会执行。

    返回的首词**可能是普通问题的一部分**（"help me 报销" → ("help","me 报销")），
    所以闸门判"是不是命令"请用 `is_command_text()`，别拿这里的返回值当命令存在性。
    """
    body = (text or "").strip()
    while body.startswith("<@") and ">" in body:
        body = body.split(">", 1)[1].lstrip()
    body = body.removeprefix("/").strip()
    if not body:
        return "", ""
    parts = body.split(maxsplit=1)
    return parts[0].lower(), (parts[1] if len(parts) > 1 else "")


def mask_openid(openid: str) -> str:
    return _mask(openid)


def _mask(openid: str) -> str:
    """openid 只在网页上显示头尾：它是平台标识，不是需要公开的字符串
    （全显示出来反而方便别人拿你的 openid 去撞绑定流程）"""
    value = openid or ""
    if len(value) <= 10:
        return value[:2] + "***"
    return f"{value[:5]}…{value[-4:]}"


def _as_utc(value: Any) -> datetime | None:
    """带时区的原样返回；裸时间按 UTC 解释；拿不到返回 None

    必须和 app/db/crud/reset_crud._as_utc 同一口径。自己拿 naive datetime 去比，
    PostgreSQL 会替你把列读成 aware（ TIMESTAMP WITH TIME ZONE ）而本地 SQLite 读成 naive，
    于是同一行代码一边能跑一边抛 "can\'t compare offset-naive and offset-aware datetimes"
    —— 一个只在自己机器上才复现的错最难查，所以这里统一过一遍。
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _uuid_or_none(raw: Any):
    if raw is None or isinstance(raw, uuid_lib.UUID):
        return raw
    try:
        return uuid_lib.UUID(str(raw))
    except (ValueError, TypeError):
        return None
