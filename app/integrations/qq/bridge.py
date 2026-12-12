"""长连接与本项目之间的胶水层

三个文件各管一段（DEVELOPMENT §2）：
    gateway.py  只管传输：连上、握手、心跳、重连、把帧变成 Event
    binding.py  只管绑定车道：白名单资格、绑定码签发/兑换、openid → 内部账号
    **本文件**  只管两件事：① 每条消息自己开一个数据库 Session；② 入站/出站的形状适配

为什么这条车道要自己开 Session：HTTP 请求的 Session 由 get_db 依赖注入给，
而长连接收到的事件**不是请求**，没有任何地方会递给它一个 Session。
用完必须关，否则连接池被一条条消息慢慢占死（症状是跑着跑着网页开始转圈）。

进程内计数（received/answered/rejected）给 /health 和排障看，**刻意不落库**：
可丢弃的观测数据不值得为它加一张表。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any
from urllib.parse import quote

from qqpybot.bot import Context

from app.core.config import settings
from app.db.psql_config import AsyncSessionLocal
from app.integrations.qq import binding
from app.integrations.qq.gateway import QQGateway
from app.services import qq_bot

logger = logging.getLogger('app.integrations.qq.bridge')

NL = chr(10)  # 消息里的换行：写在常量区，别在字符串里塞转义符
IMG_MARK = '[图片]'
_AT_TAG = re.compile(r'<at [^>]*>')

# 初值只有这一份，`_state` 与 reset_state() 都从它派生。
# 曾经写成"模块级字面量 + reset_state 里另一串键"两份，加字段时只补了后者 ——
# 于是**新起的进程**第一次调 /health 就 KeyError→500（编排会摘掉一台完全正常的实例），
# 而测试全绿，因为夹具先跑了 reset_state() 把缺的键塞回去。一份初值就没这个坑。
_INITIAL_STATE: dict[str, Any] = {
    'started': False, 'task': None, 'gateway': None, 'connected': False, 'session_id': '',
    'received': 0, 'answered': 0, 'rejected': 0, 'ignored': 0, 'was_connected': False,
    'last_error': '', 'last_event': '', 'last_reply_error': '', 'since': 0.0,
}

_state: dict[str, Any] = dict(_INITIAL_STATE)


def snapshot() -> dict[str, Any]:
    """进程内状态，给 /health 和 status 接口用。**不含 app_secret / access_token**"""
    return {
        'enabled': bool(settings.QQ_BOT_ENABLED),
        'running': bool(_state['started']),
        'connected': bool(_state['connected']),
        'gateway_session_id': _state['session_id'],
        'intents': int(settings.QQ_BOT_INTENT),
        'sandbox': bool(settings.QQ_BOT_SANDBOX),
        'discovery': bool(settings.qq_bot_discovery_active),
        'allowed_openids': len(settings.qq_bot_admin_ids),
        'received': int(_state['received']),
        'answered': int(_state['answered']),
        'rejected': int(_state['rejected']),
        'ignored': int(_state['ignored']),
        # stop() 之前的那一刻连上没。stop 会把状态清零，所以必须提前记下来，
        # 否则 /gateway/stop 分不清"停掉了一条活连接"和"本来就没在跑"
        'was_connected': bool(_state['was_connected']),
        'last_event': _state['last_event'],
        'last_error': _state['last_error'],
        'last_reply_error': _state['last_reply_error'],
        'uptime_seconds': round(time.monotonic() - _state['since'], 1) if _state['started'] else 0,
        # block_reason 是这条车道唯一的"人话诊断位"：网页面板和 /health 都在读它，
        # 所以把「改了 .env 但没重启」也放这里，而不是新加一个键
        # （新键要同时改 _INITIAL_STATE / 两条降级路径 / 前端类型，共 4 处才会漂移）。
        'block_reason': (settings.qq_bot_lane_block_reason + '；' + settings.qq_bot_stale_note)
        if settings.qq_bot_stale_note else settings.qq_bot_lane_block_reason,
    }


def reset_state() -> None:
    """测试夹具用：用例之间不许共享累计计数。键与 _INITIAL_STATE 同源，不可能漂移"""
    _state.update(_INITIAL_STATE)


# ---------------- 入站形状 ----------------
# 这几个函数里的字段名**没有对着官方文档逐个核实过**（本机没有 DNS，抓不到 wiki）。
# 所以一律写成宽松取值 + 取不到时把原始键打进日志：真机第一条消息的日志
# 就能把真实字段名校准，而不是静默不理人。
def openid_of(data: dict[str, Any]) -> str:
    """谁发的消息。群事件在 author.member_openid，单聊在 author.user_openid"""
    for key in ('member_openid', 'user_openid', 'openid'):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    author = data.get('author')
    if isinstance(author, dict):
        for key in ('member_openid', 'user_openid', 'openid', 'id'):
            value = author.get(key)
            if isinstance(value, str) and value:
                return value
    return ''


def conversation_of(data: dict[str, Any]) -> tuple[str, str]:
    """-> (会话标识, 通道类型 group/guild/c2c)。会话标识用于白名单与审计"""
    for key, kind in (('group_openid', 'group'), ('guild_id', 'guild'), ('channel_id', 'guild')):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value, kind
    return openid_of(data), 'c2c'


def rich_text_of(raw: Any) -> str:
    """事件正文 -> 纯文本。部分通道的 content 不是字符串，而是一段 **JSON 文本**

    QQ 的富消息把正文塞在 `{\"text\":\"...\",\"image\":\"https://...\"}` 这种信封里
    （频道消息还有 atoms 数组）。这类形状**没有对着官方文档核实**，所以按宽容处理：
    能解析就取 text / atoms[*].data.text，解析不了就原样当纯文本。
    不这么做的话（真机上最先撞到的就是它）用户发一句话，
    检索关键词变成 ``ver 1.0.0 image https`` 这种垃圾，答案必然是「没找到相关内容」。
    """
    if isinstance(raw, dict):
        payload = raw
    elif isinstance(raw, str) and raw.strip().startswith('{'):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return raw.strip()
        if not isinstance(parsed, dict):
            return raw.strip()
        payload = parsed
    else:
        return (raw or '').strip() if isinstance(raw, str) else ''

    text = str(payload.get('text') or payload.get('content') or '').strip()
    atoms = payload.get('atoms')
    if isinstance(atoms, list):
        extra = [
            str(item.get('data', {}).get('text') or '').strip()
            for item in atoms
            if isinstance(item, dict) and isinstance(item.get('data'), dict)
        ]
        text = (text + ' ' + ' '.join(x for x in extra if x)).strip()
    if payload.get('image'):
        # 图片消息：文本车道读不了图（SCANNED_PDF_VISION 那条视觉车道只在解析文档时用）。
        # 这里留一个字面标记，好让"发图片没回答"在日志里看得出来，而不是当成空问题
        text = (text + ' ' + IMG_MARK).strip()
    return text


def plain_question(raw: Any) -> str:
    """正文 -> 可检索的问题。剥掉 @机器人 / <at> 占位与富消息信封

    为什么必须剥：<@!123456> 报销流程 里那串数字不是问题的一部分，
    留着做关键词检索等于拿 openid 去查文档，分数被拖垮。
    SDK 的 dispatch 也会剥一次（bot.py:133-136），但长连接不走那条路，所以这里自己来。
    """
    text = rich_text_of(raw)
    while text.startswith('<@') and '>' in text:
        text = text.split('>', 1)[1].strip()
    text = _AT_TAG.sub(' ', text)
    return ' '.join(text.split())[:1000]


def clean_question(raw: Any) -> str:
    """兼容旧调用名（测试与外部脚本按这个名字在用）"""
    return plain_question(raw)


# ---------------- 状态回调 ----------------
def _on_gateway_state(payload: dict[str, Any]) -> None:
    phase = payload.get('phase')
    if phase in ('ready', 'resumed'):
        _state['connected'] = True
        _state['session_id'] = str(payload.get('session_id') or '')
        _state['last_error'] = ''
    elif phase == 'disconnected':
        _state['connected'] = False
    elif phase == 'error':
        _state['connected'] = False
        _state['last_error'] = str(payload.get('error') or '')[:300]
    elif phase == 'event':
        # 连接是绿的却一条事件都没收到，最常见的解释就是 intents 和后台勾选不一致。
        # 所以这行日志是真机上最值钱的一条线索，别省
        _state['last_event'] = str(payload.get('event') or '')
        logger.info('收到 QQ 事件 t=%s', _state['last_event'])


# ---------------- 启停 ----------------
async def start(*, session_factory: Any = None) -> tuple[bool, str]:
    """拉起长连接 -> (是否启动, 说明)。不抛异常，由调用方决定怎么提示

    为什么要显式闸门而不是填了 key 就连：
      长连接会替**所有**被允许的 QQ 号提问，每一条都真烧 token 与 embedding 配额。
      填完凭证就自动上线，等于在没人盯着的时候把计费接口开在公网上。
    """
    # 用 manual 那条口径：不能因为"没开机自连"就拒绝手动拉起（见 config 里的注释）
    block = settings.qq_bot_manual_block_reason
    if block:
        return False, block
    if _state['started']:
        return True, '长连接已经在跑（重复启动被忽略）'

    api = _make_client()
    if api is None:
        return False, 'QQClient 构造失败（appid/secret 非法）'

    gateway = QQGateway(api, _handle_event, on_state=_on_gateway_state)
    try:
        task = asyncio.create_task(gateway.run_forever(), name='qq-gateway')
    except RuntimeError as exc:  # 不在事件循环里（脚本直接调）
        logger.warning('QQ 长连接无法启动：%s', exc)
        return False, '当前上下文没有事件循环：' + type(exc).__name__

    if session_factory is not None:
        _state['session_factory'] = session_factory
    _state.update(started=True, task=task, gateway=gateway, since=time.monotonic(), last_error='')
    logger.info(
        'QQ 长连接已启动 intents=%s sandbox=%s 允许提问的号=%s 个',
        settings.QQ_BOT_INTENT, settings.QQ_BOT_SANDBOX, len(settings.qq_bot_admin_ids),
    )
    if not settings.qq_bot_admin_ids:
        logger.warning(
            'QQ_BOT_ADMIN_IDS 为空：连上之后所有提问都会被礼貌拒绝。'
            '（注意 .env 只在进程启动时读一次：填完必须重启服务才生效，'
            ' uvicorn 不带 --reload-include .env 时改文件不会重载）'
        )
    return True, '长连接已启动'


async def stop() -> bool:
    # 先抓"停之前连上没"，再清状态：调用方要据此决定回哪句话
    _state['was_connected'] = bool(_state['started'] or _state['connected'])
    gateway = _state.get('gateway')
    task = _state.get('task')
    if not _state['was_connected'] and gateway is None and task is None:
        # 什么都没在跑：幂等返回，但**别打"已停止"** —— 那行假日志会让排障的人
        # 以为这里曾经有过一条连接，进而去查一个不存在的问题
        return False
    if isinstance(gateway, QQGateway):
        gateway.stop()
    if isinstance(task, asyncio.Task) and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # noqa: BLE001 - 关停只关心停干净
            logger.debug('QQ 长连接关停时异常', exc_info=True)
    _state.update(started=False, task=None, gateway=None, connected=False, since=0.0)
    logger.info('QQ 长连接已停止')
    return True


def _make_client():
    """懒构造 SDK 客户端。

    为什么不在导入时构造：QQClient.__init__ 对空 app_id/secret **直接 ValueError**
    （client.py:28-30），而 .env 里没填 QQ 凭证是常态 ——
    导入期抛异常会让整个应用起不来，一条没启用的车道不许影响其它功能。
    """
    from qqpybot.client import QQClient

    if not settings.qq_bot_credentials_ready:
        return None
    try:
        return QQClient(
            settings.QQ_BOT_APP_ID.strip(),
            settings.QQ_BOT_APP_SECRET.strip(),
            sandbox=settings.QQ_BOT_SANDBOX,
        )
    except ValueError as exc:
        logger.error('QQ 客户端构造失败：%s', exc)
        return None


# ---------------- 事件处理 ----------------
async def _handle_event(context: Context) -> None:
    """网关已验过形状，这里只做分发。任何异常都不许冒泡回网关（会带崩连接）"""
    event = context.event
    _state['received'] += 1
    data = event.data if isinstance(event.data, dict) else {}
    openid = openid_of(data)
    conversation, channel = conversation_of(data)
    question = clean_question(event.content)

    if not openid:
        # 打印原始字段名：这是真机上校准 openid 到底在哪个键的唯一机会
        logger.warning('QQ 消息取不到 openid，event=%s 原始字段=%s', event.type, sorted(data.keys()))
        await _reply(context, '', binding.UNBOUND_HINT)
        return

    logger.info(
        '收到 QQ 消息 通道=%s 会话=%s 发信人=%s 正文=%s',
        channel, conversation[:12] or '?', binding.mask_openid(openid), (question or '(空)')[:60],
    )

    if not binding.is_allowed_openid(openid):
        _state['rejected'] += 1
        logger.info('QQ 号不在白名单，已拒绝 openid=%s', binding.mask_openid(openid))
        if settings.qq_bot_discovery_active:
            # 发现模式：把**他自己的** openid 回给他。这里没有越权——
            # 每条事件里那个字段本来就是发送者本人，他看不到别人的 openid，
            # 也拿不到任何知识库内容（下面照旧 return，一条业务都不进）
            logger.warning('发现模式已回 openid 全串（用完请关掉 QQ_BOT_DISCOVERY）')
            await _reply(context, openid, discovery_text(openid, channel))
            return
        await _reply(context, openid, '这个 QQ 号不在允许提问的名单里，请联系管理员。')
        return

    if conversation and not _conversation_allowed(conversation):
        _state['rejected'] += 1
        logger.info('会话不在白名单，已忽略 conversation=%s', conversation[:12])
        await _reply(context, openid, '这个会话没有被允许，请直接私聊我。')
        return

    # 群里只回「点名找我的」：@机器人 或下了命令。纯闲聊一律沉默 ——
    # 机器人对每句话都插嘴是群主最想关掉的行为。
    # GROUP_AT_MESSAGE_CREATE 本身就是被 @ 才推的，所以这道闸只在开了全量群消息时才生效
    raw_body = (event.content or '').lstrip()
    # 富文本消息解析完，<@! 前缀已经不在正文里了，所以这里再认一次原串
    at_me = raw_body.startswith('<@') or (event.content or '').lstrip().startswith('<@')
    is_command = binding.is_command_text(raw_body)
    if channel == 'group' and not at_me and not is_command:
        # 计入 ignored 而不是 rejected：闲聊被忽略是设计意图，
        # 记成拒绝会让 /health 里"拒绝数"和"有人在乱问"划上等号，排障时全是噪声
        _state['ignored'] += 1
        logger.info('群消息没 @机器人 也不是命令，已忽略 conversation=%s', conversation[:12])
        return

    reply = await _dispatch(openid, question, channel)
    _state['answered' if reply.ok else 'rejected'] += 1
    await _reply(context, openid, reply.text)


def discovery_text(openid: str, channel: str) -> str:
    """发现模式回的那句话。刻意同时给出命令写法，省得他再去猜怎么填"""
    return NL.join([
        '当前白名单里没有这个号，所以我还不能回答问题。',
        '你的 openid（管理员要填进 QQ_BOT_ADMIN_IDS 的就是它）：',
        openid,
        '填好后回我一句 /ping 就能验证。',
        '（通道：' + channel + '。这个串只对发送者本人可见，看不到别人的。）',
    ])


def _conversation_allowed(conversation: str) -> bool:
    # 会话白名单。空 = 全放（个人自用）。刻意和钉钉那节相反：
    # 这里前面已有 QQ 号白名单 + 身份绑定两道闸，再叠一道默认全拒
    # 只会让真机第一步就「机器人不理我」，而原因藏在空列表里
    allowed = settings.qq_bot_allowed_conversations
    return not allowed or conversation in allowed
async def _dispatch(openid: str, question: str, channel: str):
    """命令与提问的分发。每条各开一个 Session，跑完即关（不关会占死连接池）"""
    factory = _state.get('session_factory') or AsyncSessionLocal
    command, argument = binding.extract_command(question)
    text = (question or '').strip()

    if command in ('whoami', '我是谁', 'openid'):
        # 已在白名单的人自查用。给全串：他自己本来就在名单里，这不是秘密
        return qq_bot.BotReply('你的 openid：' + openid, kind='whoami')

    if command in ('help', '帮助', 'start'):
        return qq_bot.BotReply(_help_text(), kind='help')

    if command in ('ping', '状态'):
        async with factory() as db:
            return await _status_reply(db, openid)

    if command in ('unbind', '解绑'):
        async with factory() as db:
            user_id = await binding.resolve_user_id(openid, db)
            mode = await binding.unbind(openid, user_id, db)
        # 措辞必须说实话。两种谎话都要挡掉：
        #   ① 白名单自动登记那行删了会立刻重建 → 等于没解绑；
        #   ② 用码绑的那行确实删掉了，但只要这个号还在白名单里，
        #      下一条消息照样回落到车主身份读到全部知识库 → "已解绑"同样是谎话。
        # 要真断干净只有两条路：从 QQ_BOT_ADMIN_IDS 去掉，或 QQ_BOT_REQUIRE_BINDING=True。
        if mode == 'none':
            return qq_bot.BotReply('你还没有绑定账号，无需解绑。', ok=False, kind='unbind')
        if mode == 'whitelist':
            return qq_bot.BotReply(
                '这条绑定是按白名单自动登记的，删掉下一句会重新登记回来，等于没解绑。\n'
                '要真停掉这个号：在服务端把它从 QQ_BOT_ADMIN_IDS 里去掉。',
                ok=False, kind='unbind',
            )
        if binding.whitelist_still_allows(openid):
            return qq_bot.BotReply(
                '已删除绑定记录。但这个号仍在白名单里，下一条提问会回落到车主账号继续读你的库。\n'
                '要真拦住：把它从 QQ_BOT_ADMIN_IDS 去掉，或把 QQ_BOT_REQUIRE_BINDING 设为 True。',
                ok=True, kind='unbind',
            )
        return qq_bot.BotReply('已解除绑定，这个号要重新用绑定码才能问。', ok=True, kind='unbind')


    if command == 'bind':
        async with factory() as db:
            result = await binding.redeem(argument, openid, db, channel=channel)
        return qq_bot.BotReply(_bind_message(result), ok=result.get('result') == 'ok', kind='bind')

    # 只发了 6 位数字、没带 /bind：**仅在还没绑定时**认下来。
    # 已绑定的人发纯数字更可能是在问东西（编号、年份那种），别抢走它
    if text.isdigit() and len(text) == int(settings.RESET_CODE_LENGTH):
        async with factory() as db:
            if await binding.resolve_user_id(openid, db) is None:
                result = await binding.redeem(text, openid, db, channel=channel)
                return qq_bot.BotReply(_bind_message(result), ok=result.get('result') == 'ok', kind='bind')

    async with factory() as db:
        user_id, source, record = await binding.identity_of(openid, db)
        if source == 'owner-fallback':
            # 没有绑定行 = 没地方存 session_id = 每条消息都新开一轮（上下文全丢）。
            # 白名单回落本来就是管理员自己的号问自己的库，登记一行不放大权限
            record = await binding.ensure_fallback_binding(openid, user_id, db, channel=channel)
        if user_id is None:
            return qq_bot.BotReply(binding.unbound_hint(source), ok=False, kind='unbound')
        if await qq_bot.rate_limited(openid):
            return qq_bot.BotReply(
                '提问太频繁了，每分钟最多 ' + str(settings.QQ_BOT_RATE_LIMIT_PER_MINUTE) + ' 问，缓一下再发。',
                ok=False, kind='rate',
            )
        logger.info('QQ 身份 openid=%s user=%s 来源=%s', binding.mask_openid(openid), user_id, source)
        return await qq_bot.answer_for_user(
            user_id, text, db, binding=record, openid=openid,
            session_factory=_state.get('session_factory'),
        )


def _bind_message(result: dict) -> str:
    """兑换结果 -> 回给用户的话。**内部原因不外泄**（否则就是绑定码枚举机）"""
    code = result.get('result')
    if code == 'ok':
        return '绑定成功。现在直接发问题就能查你自己的知识库了。'
    if code == 'taken':
        return '这个 QQ 号已经绑定过账号了。要换绑请先在网页解除原绑定。'
    if code == 'rate_limit':
        return '尝试太频繁了，等一分钟再来。'
    return '绑定码不正确或已过期。' + binding.UNBOUND_HINT


def _help_text() -> str:
    return NL.join([
        '我是知识库机器人。',
        '直接发问题，从**你自己账号能读到的知识库**里检索回答。',
        '· /bind 6位数字  绑定账号：网页登录 →「我的」→ 机器人 → 获取绑定码',
        '/unbind：把这条绑定删掉（白名单里的号仍可直接问，要断干净请让管理员移出名单）',
        '/ping：看连接与绑定状态',
        '每分钟最多 ' + str(settings.QQ_BOT_RATE_LIMIT_PER_MINUTE) + ' 问。',
    ])


async def _status_reply(db, openid):
    snap = snapshot()
    if snap['connected']:
        link = '已连上，等你提问'
    elif snap['running']:
        link = '已启动未就绪：intents 与后台勾选不一致，或 token 取不到'
    else:
        link = '未启动'
    user_id = await binding.resolve_user_id(openid, db)
    return _ping_lines(link, user_id, snap)


def _ping_lines(link, user_id, snap):
    lines = ['知识库机器人状态', '· 长连接：' + link]
    if snap['block_reason']:
        lines.append('· 车道提示：' + snap['block_reason'])
    lines.append('· 你的绑定：' + ('已绑定' if user_id else '未绑定（去网页拿绑定码）'))
    tail = (
        f"· 本次进程：收到 {snap['received']} / 已答 {snap['answered']}"
        f" / 拒绝 {snap['rejected']} / 忽略 {snap['ignored']}"
    )
    lines.append(tail)
    lines.append('· 允许提问的 QQ 号：' + str(snap['allowed_openids']) + ' 个')
    if snap['last_reply_error']:
        lines.append('· 上次发送失败：' + snap['last_reply_error'])
    if snap['last_error']:
        lines.append('· 上次连接错误：' + snap['last_error'])
    return qq_bot.BotReply(NL.join(lines), kind='ping')


async def _reply(context, openid, text):
    body = (text or '').strip()
    if not body:
        return
    limit = max(200, int(settings.QQ_BOT_MAX_ANSWER_CHARS))
    body = body[:limit]
    event = context.event
    payload = {'content': body, 'msg_type': 0}
    if event.message_id:
        payload['msg_id'] = event.message_id
    try:
        group = event.group_openid
        if group:
            await context.api.send_group_message(group, **payload)
            return
        author = event.data.get('author') if isinstance(event.data, dict) else {}
        target = (author or {}).get('user_openid') or openid
        if target and event.type == 'C2C_MESSAGE_CREATE':
            await context.api.request('POST', '/v2/users/' + quote(target, safe='') + '/messages', json_body=payload)
            return
        await context.reply(body)
    except Exception as exc:
        _state['last_reply_error'] = type(exc).__name__ + ': ' + str(exc)[:200]
        logger.warning('QQ 回复发送失败 event=%s: %s', event.type, str(exc)[:200])
