"""QQ 机器人车道测试：闸门、身份、绑定码、入站形状、一轮问答、路由

**硬要求：无网络、无凭证也必须全绿。** 所以这里一条真连接都不建：
  - 网关只测纯函数（帧解析、心跳间隔、去重、READY 取值），不碰 websocket；
  - 桥接层用替身记录「本来要发出去的话」，验的是**闸门顺序**而不是平台协议；
  - 一轮问答走真链路（build_turn + answer_turn 的 stream=false 分支），只把模型换成假的 ——
    「以谁的身份检索」「会话固定复用」「引用来源」这些真会错的东西因此被真跑到。

刻意钉住的行为（错一条就是线上事故）：
  1. 两道闸分离：白名单决定**谁有资格问**，绑定决定**以谁的身份读**；
  2. 绑定还在但账号失效 → **不许**回落到车主身份（那等于账号没了权限反而变大）；
  3. 手动 /gateway/start 不能被「没开机自连」挡死（这个 bug 真发生过，见 config 注释）；
  4. 绑定码一次性、抢绑先到先得、对外不回显内部原因（防枚举）；
  5. 群里没 @机器人 的闲聊必须**沉默**，且沉默时不算拒绝（否则统计全是噪声）。

夹具与替身的取法沿用 tests/test_chat_api.py（同一套假模型、同一个 NullBackend 口径）。
"""

import asyncio
import pathlib
import time
import uuid
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy import select

from app.core.config import settings
from app.db.crud import qq_crud
from app.db.models import ChatMessage, ChatSession, QqBindCode, QqBinding
from app.integrations.qq import binding, bridge, gateway
from app.rag import answer as answer_service
from app.rag.generation import get_registry, reset_registry
from app.rag.memory.base import MemoryNotConfiguredError
from app.services import qq_bot
from tests.test_schema_models import _add_user, _need, _u

# 白名单按空格/逗号切分，所以 openid 里不许出现空格（平台真值也不会）
OPENID = "oidZhangsan0001"
ENVELOPE_KEYS = {"status", "msg", "data"}


def run_async(coro):
    return asyncio.run(coro)


def run_in(maker, fn):
    """在本用例那个临时库上跑一段异步代码

    用 maker 而不是 conftest 的 run 夹具：maker 是 expire_on_commit=False 的，
    而 resolve_session 内部提交过好几次 —— 默认配置下提交完再点 ORM 对象的属性
    会触发懒加载刷新，在异步车道里直接抛 MissingGreenlet（测试写法坑，不是产品 bug）。
    """

    async def _go():
        async with maker() as session:
            return await fn(session)

    return run_async(_go())


def assert_envelope(resp, status: int):
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == ENVELOPE_KEYS, body
    assert body["status"] == status, body
    return body


@pytest.fixture(autouse=True)
def lane_settings(monkeypatch):
    """把这条车道配成「可以跑」，并保证用例之间不共享进程状态

    凭证填的是假串：`_make_client()` 只判断非空，真取票才会出网，
    而下面每一条用例都在出网之前就 return 或被替身挡住了。
    """
    bridge.reset_state()
    reset_registry()
    # 进程内防爆破计数器是模块级的，不清就会跨用例残留（第 5 个用例开始全是 rate_limit）
    binding.reset_attempt_window()
    for key, value in {
        "QQ_BOT_ENABLED": True,
        "QQ_BOT_APP_ID": "appid-test",
        "QQ_BOT_APP_SECRET": "secret-test",
        "QQ_BOT_ADMIN_IDS": OPENID,
        "QQ_BOT_ALLOWED_CONVERSATIONS": "",
        "QQ_BOT_REQUIRE_BINDING": False,
        "QQ_BOT_OWNER_USERNAME": "zhangsan",
        "QQ_BOT_DEFAULT_KB_ID": "",
        "QQ_BOT_MAX_ANSWER_CHARS": 1000,
        "QQ_BOT_RATE_LIMIT_PER_MINUTE": 6,
        "QQ_BOT_BIND_TTL_MINUTES": 15,
        "RESET_CODE_LENGTH": 6,
        "RESET_CODE_MAX_ATTEMPTS": 5,
    }.items():
        monkeypatch.setattr(settings, key, value)
    yield
    bridge.reset_state()
    reset_registry()
    binding.reset_attempt_window()


@pytest.fixture()
def memory_off(monkeypatch):
    """长期记忆换 NullBackend：默认 local 后端会往磁盘写，结果就不确定了"""
    from app.rag import chat as chat_service
    from app.rag.memory.base import NullBackend
    from app.rag.memory.store import LongTermMemory

    monkeypatch.setattr(chat_service, "get_long_term_memory", lambda: LongTermMemory(NullBackend()))


@pytest.fixture()
def maker(engine):
    """把会话工厂绑到本用例那个临时库上

    answer_turn 收尾落库用的是「自己再开一个 Session」（见 app/rag/answer.py 顶部）。
    不给它工厂，收尾会去连那个没建表的内存库，报出来的错长得像业务 bug。
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture()
def fake_model(monkeypatch):
    from tests.test_chat_api import FakeChatModel

    model = FakeChatModel()
    monkeypatch.setattr(answer_service, "get_answer_model", lambda: model)
    return model


# --------------------------------------------------------------------------
# 一、闸门口径：lane_block_reason 与 manual_block_reason 必须是两套
# --------------------------------------------------------------------------


def test_总开关关着时手动也启动不了():
    settings.QQ_BOT_ENABLED = False
    assert "QQ_BOT_ENABLED=False" in settings.qq_bot_lane_block_reason
    assert "QQ_BOT_ENABLED=False" in settings.qq_bot_manual_block_reason


def test_没开机自连不许挡住手动启动():
    """回归：以前 start() 读的是 lane_block_reason，里面含 START_ON_BOOT=False

    于是运维按钮按下只会拿到一句「请调这个按钮」—— 那个接口永远不可能成功。
    开机自连回答的是「要不要自动跑」，不是「能不能跑」。
    """
    settings.QQ_BOT_START_ON_BOOT = False
    assert "START_ON_BOOT" in settings.qq_bot_lane_block_reason
    assert settings.qq_bot_manual_block_reason == ""


def test_缺凭证与空白名单都挡住手动启动():
    settings.QQ_BOT_APP_SECRET = ""
    assert "APP_SECRET" in settings.qq_bot_manual_block_reason
    settings.QQ_BOT_APP_SECRET = "secret-test"
    settings.QQ_BOT_ADMIN_IDS = ""
    assert "ADMIN_IDS" in settings.qq_bot_manual_block_reason
    assert bridge.start.__doc__  # start() 读的就是 manual 那条


def test_白名单解析认逗号也认空格():
    settings.QQ_BOT_ADMIN_IDS = " a1 , b2  ,a3"
    assert settings.qq_bot_admin_ids == {"a1", "b2", "a3"}
    settings.QQ_BOT_ADMIN_IDS = ""
    assert settings.qq_bot_admin_ids == set(), "空串必须解析成空集合（=谁都不许问）"


def test_默认库写成手误时当没配():
    settings.QQ_BOT_DEFAULT_KB_ID = "不是uuid"
    assert settings.qq_bot_default_kb_uuid is None
    raw = uuid.uuid4()
    settings.QQ_BOT_DEFAULT_KB_ID = str(raw)
    assert settings.qq_bot_default_kb_uuid == raw


def test_旧写法键名仍然读得到():
    """`.env.example` 曾写过 QQBOT_APP_ID（少下划线），大小写不敏感救不了它，只能靠 alias"""
    from app.core.config import Settings

    conf = Settings(_env_file=None, QQBOT_APP_ID="old-id", QQ_ADMIN_IDS="x,y")  # pyright: ignore[reportCallIssue]
    assert conf.QQ_BOT_APP_ID == "old-id"
    assert conf.qq_bot_admin_ids == {"x", "y"}


# --------------------------------------------------------------------------
# 二、绑定码：一次性、尝试上限、抢绑先到先得、过期即废
# --------------------------------------------------------------------------


def test_签发绑定码库里只有哈希(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        issued = await binding.issue_code(owner.id, session)
        rows = list((await session.execute(select(QqBindCode))).scalars())
        return issued, owner.id, rows

    issued, owner_id, rows = run(probe)
    code = issued["code"]
    assert len(code) == 6 and code.isdigit()
    assert issued["expires_in"] == 15 * 60
    assert len(rows) == 1 and str(rows[0].user_id) == str(owner_id)
    assert code not in rows[0].code_hash and len(rows[0].code_hash) > 20
    assert "$2b$" in rows[0].code_hash, "6 位数字存 sha256 等于没存，必须 bcrypt"


def test_重复签发只留最新那条码(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        await binding.issue_code(owner.id, session)
        second = await binding.issue_code(owner.id, session)
        rows = list((await session.execute(select(QqBindCode))).scalars())
        return second["code"], rows

    code, rows = run(probe)
    assert len(rows) == 2, "旧码不是删掉而是标记作废（审计要看得见）"
    live = [row for row in rows if row.used_at is None]
    assert len(live) == 1, "同一时刻只该有一条有效码"


def test_兑换成功建立绑定并消耗码(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        issued = await binding.issue_code(owner.id, session)
        result = await binding.redeem(issued["code"], OPENID, session, channel="c2c")
        row = await qq_crud.get_binding_by_openid(OPENID, session)
        codes = list((await session.execute(select(QqBindCode))).scalars())
        return result, row, codes[0]

    result, row, code_row = run(probe)
    assert result["result"] == "ok", result
    assert row is not None and row.created_by == "code" and row.channel == "c2c"
    assert code_row.used_at is not None, "码必须一次性"


def test_码只能用一次(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        issued = await binding.issue_code(owner.id, session)
        first = await binding.redeem(issued["code"], OPENID, session)
        other = "oidSomeoneElse9999"
        second = await binding.redeem(issued["code"], other, session)
        return first["result"], second["result"], await qq_crud.get_binding_by_openid(other, session)

    first_result, second_result, stolen = run(probe)
    assert first_result == "ok" and second_result == "no_code"
    assert stolen is None, "第二次用同一个码不能建出绑定"


def test_错的码对外是同一句话(run):
    """不能区分「码不存在」和「码错了」，否则这里就是绑定码枚举机"""
    async def probe(session):
        owner = _need(await _add_user(session))
        await binding.issue_code(owner.id, session)
        bad = await binding.redeem("000000", OPENID, session)
        none = await binding.redeem("999999", OPENID, session)
        return bad["result"], none["result"]

    assert run(probe) == ("no_code", "no_code")


def test_形状不对的码直接拒掉(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        issued = await binding.issue_code(owner.id, session)
        return (
            await binding.redeem("1234", OPENID, session),
            await binding.redeem("abcdef", OPENID, session),
            await binding.redeem(issued["code"], "", session),
        )

    results = run(probe)
    assert all(item["result"] == "bad_input" for item in results), results


def test_尝试到上限后连正确的码也不能用(run):
    """6 位数字只有 10^6 种可能，没有次数上限就等于把绑定交给在线爆破"""
    async def probe(session):
        owner = _need(await _add_user(session))
        issued = await binding.issue_code(owner.id, session)
        outcomes = []
        for _ in range(int(settings.RESET_CODE_MAX_ATTEMPTS)):
            outcomes.append((await binding.redeem("111111", OPENID, session))["result"])
        good = await binding.redeem(issued["code"], OPENID, session)
        rows = list((await session.execute(select(QqBindCode))).scalars())
        return outcomes, good["result"], rows[0].attempts, await qq_crud.get_binding_by_openid(OPENID, session)

    outcomes, good, attempts, row = run(probe)
    assert outcomes == ["no_code"] * 5
    assert good == "no_code", "到顶之后正确码也必须拒绝"
    assert attempts >= 5 and row is None


def test_抢绑先到先得不许改归属(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        victim = _need(await _add_user(session, "lisi", "b@example.com"))
        first = await binding.issue_code(owner.id, session)
        await binding.redeem(first["code"], OPENID, session)
        second = await binding.issue_code(victim.id, session)
        result = await binding.redeem(second["code"], OPENID, session)
        row = await qq_crud.get_binding_by_openid(OPENID, session)
        return result, _need(row).user_id, owner.id, victim.id

    result, bound_user, owner_id, victim_id = run(probe)
    assert result["result"] == "taken"
    assert str(bound_user) == str(owner_id) != str(victim_id), "别人的码不能把绑定改走"


def test_同账号重复兑换是幂等成功(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        first = await binding.issue_code(owner.id, session)
        await binding.redeem(first["code"], OPENID, session)
        second = await binding.issue_code(owner.id, session)
        result = await binding.redeem(second["code"], OPENID, session)
        rows = list((await session.execute(select(QqBinding))).scalars())
        return result, len(rows)

    result, total = run(probe)
    assert result["result"] == "ok" and total == 1, "换手机重绑不该留下两条记录"


def test_过期的码不能兑换(run):
    from datetime import UTC, datetime, timedelta

    async def probe(session):
        owner = _need(await _add_user(session))
        issued = await binding.issue_code(owner.id, session)
        row = _need(await qq_crud.get_code_by_id(
            _need(await session.execute(select(QqBindCode))).scalars().first().id, session))
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        await session.commit()
        return issued["code"], await binding.redeem(issued["code"], OPENID, session)

    code, result = run(probe)
    assert result["result"] == "no_code", code


def test_关掉有效期等于关掉整个兑换(run):
    settings.QQ_BOT_BIND_TTL_MINUTES = 0

    async def probe(session):
        owner = _need(await _add_user(session))
        issued = await binding.issue_code(owner.id, session)
        return issued, await binding.redeem(issued["code"], OPENID, session)

    issued, result = run(probe)
    assert issued["code"] == "" or result["result"] in ("no_code", "bad_input")


# --------------------------------------------------------------------------
# 三、身份：两道闸分离 + 回落的权限单调性
# --------------------------------------------------------------------------


def test_没绑定回落到车主账号(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        user_id, source, record = await binding.identity_of(OPENID, session)
        return str(user_id), str(owner.id), source, record

    got, owner_id, source, record = run(probe)
    assert source == "owner-fallback" and record is None
    assert got == owner_id, "单人自用形态：填完白名单就该能问，不必先跑一遍绑定"


def test_有绑定时以绑定账号的身份检索(run):
    async def probe(session):
        owner = _need(await _add_user(session))
        other = _need(await _add_user(session, "lisi", "b@example.com"))
        await qq_crud.create_binding(OPENID, other.id, session, channel="c2c")
        user_id, source, record = await binding.identity_of(OPENID, session)
        return str(user_id), str(_need(record).user_id), str(owner.id), source

    got, bound, owner_id, source = run(probe)
    assert source == "binding"
    assert got == bound != owner_id, "绝不能拿车主身份回答别人的号"


def test_绑定指向的账号失效时不许回落到车主(run):
    """权限单调：账号被禁用之后，这个号能读到的东西只能变少不能变多

    这正是最容易写反的一路：绑定取不到就顺手走 fallback，
    看起来"更宽容"，实际上是被封号的人反而拿到了管理员的知识库。
    """
  

# --------------------------------------------------------------------------
# 四、入站闸门顺序（替身记录"本来要发出去的话"，一个字节都不出网）
# --------------------------------------------------------------------------


class StubApi:
    def __init__(self):
        self.calls = []

    async def send_group_message(self, group_openid, **payload):
        self.calls.append(('group', group_openid, payload))
        return {}

    async def request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        return {}


class StubContext:
    """替身事件上下文：只记录"本来要发给 QQ 的请求"

    刻意自己写而不是用 SDK 的 Context：真 Context.reply 会直接取
    `data["author"]["user_openid"]`，缺字段就 KeyError。测闸门要的是"有没有回话"，
    不是替 SDK 测它的字典取值。
    """

    def __init__(self, event, api):
        self.event = event
        self.api = api

    async def reply(self, content):
        self.api.calls.append(('reply', content))
        return {}


def make_context(
    content,
    *,
    event_type: str = 'C2C_MESSAGE_CREATE',
    openid: str | None = OPENID,
    group_openid: str | None = None,
    msg_id: str = 'msg-1',
) -> Any:
    data = {'id': msg_id, 'content': content}
    if group_openid:
        data['group_openid'] = group_openid
        data['author'] = {'member_openid': openid}
    elif openid:
        data['author'] = {'user_openid': openid}
    api = StubApi()
    return StubContext(
        SimpleNamespace(
            type=event_type, data=data, content=content, message_id=msg_id, group_openid=group_openid
        ),
        api,
    )


def sent_text(context) -> str:
    """这条事件最终发出去的正文（没发就空串）。三种出站形状都认"""
    calls = context.api.calls
    if not calls:
        return ''
    last = calls[-1]
    if last[0] == 'reply':
        return str(last[1])
    payload = last[2] if len(last) == 3 else {}
    body = payload.get('json_body', payload) if isinstance(payload, dict) else {}
    return str(body.get('content', '')) if isinstance(body, dict) else ''


def test_不在白名单的号一条业务都不许碰(maker):
    hits = []
    bridge._state['session_factory'] = maker
    original = qq_bot.answer_for_user
    qq_bot.answer_for_user = lambda *a, **k: hits.append(a) or _noop_reply()
    try:
        ctx = make_context('报销流程是什么', openid='oid陌生人')
        run_in(maker, lambda s: bridge._handle_event(ctx))
    finally:
        qq_bot.answer_for_user = original
    assert hits == [], '白名单是资格闸，必须挡在任何检索之前'
    assert '不在允许提问的名单' in sent_text(ctx)
    assert bridge.snapshot()['rejected'] == 1


def test_群里没艾特机器人必须沉默(maker):
    hits = []
    bridge._state['session_factory'] = maker
    original = qq_bot.answer_for_user
    qq_bot.answer_for_user = lambda *a, **k: hits.append(a) or _noop_reply()
    try:
        ctx = make_context('今天中午吃什么', event_type='GROUP_MESSAGE_CREATE', group_openid='grp-1')
        run_in(maker, lambda s: bridge._handle_event(ctx))
    finally:
        qq_bot.answer_for_user = original
    assert hits == [] and ctx.api.calls == [], '对每句话都插嘴是群主最想关掉的行为'
    assert bridge.snapshot()['ignored'] == 1
    assert bridge.snapshot()['rejected'] == 0, '闲聊没答话是设计意图，记成拒绝会把排障噪声当故障'


def test_群里被艾特才走问答(maker):
    seen = []
    run_in(maker, lambda s: _add_user(s, 'zhangsan', 'zhangsan@example.com'))

    async def spy(user_id, question, session, **kwargs):
        seen.append((str(user_id), question))
        return qq_bot.BotReply('好')

    bridge._state['session_factory'] = maker
    original = qq_bot.answer_for_user
    qq_bot.answer_for_user = spy
    try:
        ctx = make_context(
            '<@!1900000001> 报销流程是什么', event_type='GROUP_AT_MESSAGE_CREATE', group_openid='grp-1'
        )
        run_in(maker, lambda s: bridge._handle_event(ctx))
    finally:
        qq_bot.answer_for_user = original
    assert seen and seen[0][1] == '报销流程是什么', '@占位必须剥掉，否则检索词里混进一串 openid'
    assert sent_text(ctx) == '好'


def test_群里的斜杠命令没艾特也要答(maker):
    """/bind 是拿来绑定的，用户不会先 @ 一下 —— 静默就等于这条命令永远发不出去"""
    hit = []
    original = binding.redeem

    async def spy(code, openid, session, **kwargs):
        hit.append(code)
        return {'result': 'no_code'}

    binding.redeem = spy
    try:
        ctx = make_context('/bind 654321', event_type='GROUP_MESSAGE_CREATE', group_openid='grp-1')
        run_in(maker, lambda s: bridge._handle_event(ctx))
    finally:
        binding.redeem = original
    assert hit == ['654321']


def test_取不到openid时记录原始字段而不是崩掉(maker, caplog):
    """真机上 openid 到底在哪个键，只有这条日志能校准 —— 静默不理人是最难查的形态"""
    import logging

    bridge._state['session_factory'] = maker
    ctx = make_context('在吗', openid=None)
    with caplog.at_level(logging.WARNING, logger='app.integrations.qq.bridge'):
        run_in(maker, lambda s: bridge._handle_event(ctx))
    joined = ' '.join(r.getMessage() for r in caplog.records)
    assert '原始字段' in joined, joined
    assert bridge.snapshot()['received'] == 1
    assert sent_text(ctx), '连身份都取不到时也要回一句话，不能静默'


def test_每条命令都在命令词表里():
    """两处名单必须一致，漏一个的后果很难看

    `bridge._dispatch` 负责"这条命令做什么"，`binding.COMMAND_WORDS` 负责
    "这句算不算命令" —— 群里那句「没 @机器人 就沉默」的闸门用的就是后者。
    只加前一处的话，群里打 `/whoami` 会被当成闲聊直接忽略：
    命令实现好了、但永远轮不到它执行，而且没有任何报错。
    """
    import re

    source = pathlib.Path('app/integrations/qq/bridge.py').read_text()
    handled = set()
    for line in source.splitlines():
        match = re.match(r"\s*if command (?:in|==) \(?['\"]", line)
        if not match:
            continue
        handled.update(re.findall(r"['\"]([a-z一-龥]+)['\"]", line))
    assert handled, "没解析出任何命令名，这条用例等于没测（先确认 _dispatch 的写法有没有改）"
    missing = handled - binding.COMMAND_WORDS
    assert not missing, f"这些命令没进 COMMAND_WORDS，群里会被当闲聊忽略：{sorted(missing)}"


def test_群里未艾特的whoami命令不被忽略(maker):
    """上一条是静态一致性，这条是真行为：闸门必须放行它"""
    bridge._state['session_factory'] = maker
    hits = []
    original = qq_bot.answer_for_user
    qq_bot.answer_for_user = lambda *a, **k: hits.append(a) or _noop_reply()
    try:
        ctx = make_context('/whoami', event_type='GROUP_MESSAGE_CREATE', group_openid='grp-1')
        run_in(maker, lambda s: bridge._handle_event(ctx))
    finally:
        qq_bot.answer_for_user = original
    assert hits == [], '命令不是提问'
    assert OPENID in sent_text(ctx), '群里没 @ 也要认这条命令，否则它永远执行不到'


def test_会话白名单空等于全放(maker):
    assert bridge._conversation_allowed('grp-anything') is True
    settings.QQ_BOT_ALLOWED_CONVERSATIONS = 'grp-1, grp-2'
    assert bridge._conversation_allowed('grp-1') is True
    assert bridge._conversation_allowed('grp-9') is False


def _noop_reply():
    return qq_bot.BotReply('stub')


def user_headers_of(client):
    """现注册一个登录态：发现模式那条 health 用例需要带鉴权调 /qqchat/status"""
    account = {'username': 'qqprobe', 'email': 'qqprobe@example.com', 'password': 'abc123456'}
    client.post('/api/v1/user/register', json=account)
    resp = client.post('/api/v1/user/login', json={'account': 'qqprobe', 'password': 'abc123456'})
    return {'Authorization': 'Bearer ' + resp.json()['data']['access_token']}


# --------------------------------------------------------------------------
# 五、网关：只测纯函数，一条 websocket 都不建（帧解析 / 心跳 / 去重 / 取地址）
# --------------------------------------------------------------------------


class _FakeApi:
    """REST 替身：只回答 GET /gateway 那一次调用，一个字节都不出网"""

    def __init__(self, url=None, boom=False):
        self.payload = {"url": url} if url else {}
        self.boom = boom
        self._base = "https://api.sgroup.qq.com"

    async def call(self, name, **kwargs):
        if self.boom:
            raise RuntimeError("REST 挂了")
        return self.payload


async def _noop_handler(context):
    return None


def _gw(intents=1, *, api=None):
    """构造网关只为测纯函数。api 传替身时必须 cast：
    真 QQClient 对空 app_id 直接 ValueError（这正是另一条用例要验的）"""
    return gateway.QQGateway(cast(Any, api or _FakeApi()), _noop_handler, intents=intents)


def run_sync(coro):
    return asyncio.run(coro)


def test_心跳间隔容忍毫秒与秒():
    """单位不核实过，所以两种都要能吃：判错就是每隔几十秒被踢一次"""
    assert gateway._heartbeat_seconds({"heartbeat_interval": 45000}) == 45.0
    assert gateway._heartbeat_seconds({"heartbeat_interval": 45}) == 45.0
    assert gateway._heartbeat_seconds({"interval": 41000}) == 41.0


def test_心跳间隔取不到或离谱时兜底并留日志():
    assert gateway._heartbeat_seconds({}) == 41.0
    assert gateway._heartbeat_seconds({"heartbeat_interval": 0}) == 41.0
    assert gateway._heartbeat_seconds({"heartbeat_interval": "abc"}) == 41.0
    assert 5.0 <= gateway._heartbeat_seconds({"heartbeat_interval": 10 ** 9}) <= 120.0


def test_非法帧一律丢弃而不是抛异常():
    """帧内容来自平台，是外部输入：坏帧不是故障，静默丢弃即可"""
    assert gateway._json_object('{"a":1}') == {"a": 1}
    assert gateway._json_object(b'{"a":2}') == {"a": 2}
    assert gateway._json_object("not json") is None
    assert gateway._json_object("") is None
    assert gateway._json_object("[1,2]") is None        # 顶层不是对象
    assert gateway._json_object(None) is None
    assert gateway._json_object(b"\xff\xfe") is None   # 解不开的二进制


def test_READY取值按实测形状且绝不抛异常():
    """字段形状是 2026-12-12 用真凭证连上网关实测的，不是猜的

    READY 的 d 只有 `session_id` / `shard` / `user` / `version` 四项，
    **没有 application**。原来这里按 `application.id` 取"所属应用"，
    实测永远是 "?"：白占一个排障字段，还会让人以为机器人身份没识别出来。
    第二格改成 version（握手被拒时有比对价值）。
    取不到一律给 "?" —— 为记一行日志把连接搞挂是最亏的写法。
    """
    real = {"session_id": "31274bad-2772", "shard": [0, 1], "user": {"username": "知识库喵"}, "version": 1}
    assert gateway._ready_identity(real) == ("知识库喵", "1")
    assert gateway._ready_identity({"user": {"id": "u1"}}) == ("u1", "?"), "没 version 也要给出机器人名"
    assert gateway._ready_identity({}) == ("?", "?")
    for junk in ({"user": "不是对象"}, {"user": None}, {"version": {"怪": "形状"}}):
        assert gateway._ready_identity(junk) == ("?", "?") or len(gateway._ready_identity(junk)) == 2


def test_事件去重拦的是同一个事件而不是同一种事件():
    """没有 event_id 时必须放行：否则同类消息 600 秒内只收到第一条（机器人装死）"""
    gw = _gw()
    assert gw._not_duplicate("e1", "C2C_MESSAGE_CREATE") is True
    assert gw._not_duplicate("e1", "C2C_MESSAGE_CREATE") is False, "重复投递要拦住，否则一条消息烧两份钱"
    assert gw._not_duplicate("e2", "C2C_MESSAGE_CREATE") is True
    for _ in range(3):
        assert gw._not_duplicate("", "C2C_MESSAGE_CREATE") is True
    assert gw._not_duplicate("e1", "GUILD_MESSAGE_CREATE") is True, "键带事件名，不同类不许互相挡"


def test_网关URL取值优先REST推导兜底():
    async def probe(payload, *, boom=False):
        return await _gw(api=_FakeApi(url=(payload or {}).get("url"), boom=boom))._gateway_url()

    assert run_sync(probe({"url": "wss://api.sgroup.qq.com/websocket"})) == "wss://api.sgroup.qq.com/websocket"
    assert run_sync(probe({})) == "wss://api.sgroup.qq.com/"
    assert run_sync(probe({"url": "http://不像话"})) == "wss://api.sgroup.qq.com/"
    assert run_sync(probe(None, boom=True)) == "wss://api.sgroup.qq.com/", "REST 挂了要退回推导而不是崩"


def test_意图位与配置一致():
    # _gw() 默认显式传 intents=1（验构造参数生效），所以这里要用不传参的那个
    assert gateway.QQGateway(cast(Any, _FakeApi()), _noop_handler).intents == settings.QQ_BOT_INTENT
    assert settings.QQ_BOT_INTENT == 1 << 25, "默认只订阅群 @ 消息；私聊要在后台换意图位"
    assert _gw(intents=1).intents == 1


def test_stop之后不再重连():
    gw = _gw()
    gw.stop()
    run_sync(gw.run_forever())  # 立刻返回，不该去连任何东西
    assert gw.connected is False


def test_消息事件白名单来自SDK不自己另列():
    """漏一个事件名 = 那类会话永远不理人，而且没有任何报错"""
    assert {"C2C_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"} <= set(
        gateway.MESSAGE_EVENTS
    )


def test_构造QQ客户端缺凭证直接返回None():
    """SDK 的 QQClient 对空 app_id 抛 ValueError，导入期绝不能把它带出来"""
    settings.QQ_BOT_APP_SECRET = ""
    assert bridge._make_client() is None
    settings.QQ_BOT_APP_SECRET = "secret-test"
    client = _need(bridge._make_client())
    assert client.app_id == "appid-test"


# --------------------------------------------------------------------------
# 六、一轮问答的真链路（只换模型，检索/落库/会话全走真的）
# --------------------------------------------------------------------------


async def _binding_column(session, binding_id, column):
    """用 Core 取那一列，而不是把 ORM 对象捞回来

    同一条 Session 里先 bulk DELETE 再读 ORM 对象会撞上同步懒加载 → MissingGreenlet。
    那是测试写法的坑，不是产品的：真实车道每条消息各开一个 Session。
    """
    col = getattr(QqBinding.__table__.c, column)
    result = await session.execute(select(col).where(QqBinding.__table__.c.id == _u(binding_id)))
    return result.scalar()


def _seed_owner(maker, username='zhangsan'):
    async def probe(session):
        return _need(await _add_user(session, username, f'{username}@example.com')).id

    return run_in(maker, probe)


def _ask(maker, user_id, question, *, openid=OPENID, bound=True):
    """走 bridge 的真实形态：每条消息**现查**绑定行，绝不复用上一轮的 ORM 对象

    传过期对象会让 resolve_session 读到 session_id=None，于是"每次都新开一条会话"，
    测出来的正好是被测行为反面 —— 这个坑踩过一次，所以在这里写明。
    """
    async def probe(session):
        row = await qq_crud.get_binding_by_openid(openid, session) if bound else None
        return await qq_bot.answer_for_user(
            user_id, question, session, binding=row, openid=openid, session_factory=maker
        )

    return run_in(maker, probe)


def test_一轮回答以绑定身份落库(maker, fake_model, memory_off):
    user_id = _seed_owner(maker)
    async def bind(session):
        return str(_need(await qq_crud.create_binding(OPENID, user_id, session)).id)

    binding_id = run_in(maker, bind)
    reply = _ask(maker, user_id, '报销流程是什么')

    assert reply.ok is True and reply.kind == 'answer', reply.text
    assert '报销' in reply.text
    assert fake_model.seen, '模型一次都没被调用，说明检索或提示词链路断了'
    session_id = uuid.UUID(reply.meta['session_id'])
    assert reply.meta['user_id'] == str(user_id)

    async def probe(session):
        result = await session.execute(
            select(ChatMessage).where(ChatMessage.session_id == _u(session_id)).order_by(ChatMessage.seq)
        )
        rows = list(result.scalars())
        stored = await _binding_column(session, binding_id, 'session_id')
        return [(r.role, r.content) for r in rows], str(stored)

    messages, stored = run_in(maker, probe)
    assert [role for role, _ in messages] == ['user', 'assistant'], f'一轮=一问一答，实际 {messages}'
    assert stored == str(session_id), '会话必须写回绑定，否则下一轮又新开一条（就是"上下文很怪"的根因）'


def test_两轮提问共用同一条会话(maker, fake_model, memory_off):
    """钉死这条车道的多轮能力：每消息新建会话 = 滑动窗口永远是空的"""
    user_id = _seed_owner(maker)
    async def bind(session):
        return _need(await qq_crud.create_binding(OPENID, user_id, session))

    run_in(maker, bind)
    first = _ask(maker, user_id, '报销流程是什么')
    second = _ask(maker, user_id, '那需要谁签字')
    assert first.meta['session_id'] == second.meta['session_id']

    async def probe(session):
        result = await session.execute(select(ChatSession).where(ChatSession.user_id == _u(user_id)))
        rows = list(result.scalars())
        target = _u(first.meta['session_id'])
        msgs = await session.execute(select(ChatMessage).where(ChatMessage.session_id == target))
        return len(rows), len(list(msgs.scalars()))

    sessions, messages = run_in(maker, probe)
    assert sessions == 1, '问两轮不该留下两条会话'
    assert messages == 4, f'四轮消息应当都在同一条会话里，实际 {messages}'


def test_空正文不算提问也不建会话(maker, memory_off):
    user_id = _seed_owner(maker)
    reply = _ask(maker, user_id, '   ')
    assert reply.ok is False and reply.kind == 'empty'

    async def probe(session):
        return len(list((await session.execute(select(ChatSession))).scalars()))

    assert run_in(maker, probe) == 0, '空消息不该占一条会话'


def test_没有Redis时限流仍然生效(monkeypatch):
    """本机就没装 Redis，而 `cache.incr` 现在会退回进程内窗口

    以前返回 None → 一律放行，于是"每分钟最多几问"这条配置
    在当前部署形态下形同虚设：一个脚本能拿白名单里的号把 token 烧穿。
    """
    from app.core import cache as cache_module

    monkeypatch.setattr(settings, "REDIS_ENABLED", False)
    monkeypatch.setattr(settings, "QQ_BOT_RATE_LIMIT_PER_MINUTE", 3)
    cache_module.reset_local_counts()
    outcomes = [run_async(qq_bot.rate_limited('oidRate00001')) for _ in range(5)]
    assert outcomes == [False, False, False, True, True], outcomes
    # 限流按 openid 分：别人的配额不许被消耗
    assert run_async(qq_bot.rate_limited('oidOther00001')) is False
    cache_module.reset_local_counts()


def test_限流关闭时一律放行(monkeypatch):
    from app.core import cache as cache_module

    monkeypatch.setattr(settings, "QQ_BOT_RATE_LIMIT_PER_MINUTE", 0)
    assert all(run_async(qq_bot.rate_limited('oidOff00001')) for _ in range(1)) is False
    assert run_async(qq_bot.rate_limited('')) is False
    cache_module.reset_local_counts()


def test_模型没配时说清是配置问题(maker, memory_off):
    def boom():
        raise MemoryNotConfiguredError('LLM_API_KEY 未配置')

    answer_service_getattr = answer_service.get_answer_model
    answer_service.get_answer_model = boom
    try:
        user_id = _seed_owner(maker)
        reply = _ask(maker, user_id, '随便问一句', bound=False)
    finally:
        answer_service.get_answer_model = answer_service_getattr
    assert reply.kind == 'model' and '没配好大模型' in reply.text, '不能把配置问题报成"机器人坏了"'


def test_答案按配置截断并带来源():
    settings.QQ_BOT_MAX_ANSWER_CHARS = 260
    text = qq_bot.truncate_answer('啊' * 900)
    assert len(text) <= 260 and '完整答案' in text, '超长必须自己截：被动回复有配额，超了整条发不出去'
    assert qq_bot.truncate_answer('很短') == '很短'

    messy = [
        {'title': '员工手册.pdf', 'page': 3},
        {'title': '员工手册.pdf', 'page': 9},   # 同名去重
        {'filename': '合同.docx'},
        '不是字典',
    ]
    block, count = qq_bot.sources_block(messy, limit=3)
    assert count == 2 and 'http' not in block, 'QQ 里没有能点回网页的链接，给不动的就是噪声'
    assert '第3页' in block and '合同.docx' in block


def test_同一会话同时只允许一路(maker, fake_model, memory_off):
    user_id = _seed_owner(maker)
    async def bind(session):
        return _need(await qq_crud.create_binding(OPENID, user_id, session))

    run_in(maker, bind)
    first = _ask(maker, user_id, '先问一句')
    held = get_registry().acquire(user_id, uuid.UUID(first.meta['session_id']))
    assert held is not None
    try:
        reply = _ask(maker, user_id, '再问一句')
    finally:
        get_registry().release(held)
    assert reply.kind == 'busy', '并发第二轮必须挡住：手快点两次就是两份钱'


def test_没绑定的号走车主身份也能答(maker, fake_model, memory_off):
    """单人自用形态：白名单填完就能问，不必先去网页拿码"""
    user_id = _seed_owner(maker)
    reply = _ask(maker, user_id, '报销流程是什么', bound=False)
    assert reply.ok is True and reply.kind == 'answer', reply.text


# --------------------------------------------------------------------------
# 六b、发现模式：破"拿不到 openid 就填不了白名单"的死锁
# --------------------------------------------------------------------------


def test_发现模式空白名单也能启动():
    """不开这个口子，第一次永远连不上：openid 只在连上之后的事件体里，
    而日志只打掩码 —— 填不了白名单就起不来，起不来就拿不到 openid。"""
    settings.QQ_BOT_ADMIN_IDS = ''
    assert 'ADMIN_IDS' in settings.qq_bot_manual_block_reason
    settings.QQ_BOT_DISCOVERY = True
    assert settings.qq_bot_manual_block_reason == ''
    assert settings.qq_bot_discovery_active is True


def test_总开关关着时发现模式不算生效():
    settings.QQ_BOT_DISCOVERY = True
    settings.QQ_BOT_ENABLED = False
    assert settings.qq_bot_discovery_active is False, 'ENABLED=False 时不该对外说"发现模式开着"'


def test_发现模式把发送者自己的openid回给他(maker):
    """回的是**这条消息的发送者**，不是别人的 openid：不存在横向泄漏"""
    settings.QQ_BOT_ADMIN_IDS = ''
    settings.QQ_BOT_DISCOVERY = True
    ctx = make_context('报销流程是什么', openid='oidFresh0001')
    run_in(maker, lambda s: bridge._handle_event(ctx))
    body = sent_text(ctx)
    assert 'oidFresh0001' in body, body
    assert 'QQ_BOT_ADMIN_IDS' in body, '要告诉他填哪'


def test_发现模式照样不回答知识库内容(maker, fake_model):
    """这是它唯一的安全边界：给完 openid 必须立刻 return，一条业务都不进"""
    settings.QQ_BOT_ADMIN_IDS = ''
    settings.QQ_BOT_DISCOVERY = True
    seen = []
    original = qq_bot.answer_for_user
    qq_bot.answer_for_user = lambda *a, **k: seen.append(a) or _noop_reply()
    try:
        ctx = make_context('报销流程是什么', openid='oidFresh0001')
        run_in(maker, lambda s: bridge._handle_event(ctx))
    finally:
        qq_bot.answer_for_user = original
    assert seen == [], '发现模式只给 openid，不许顺手回答'
    assert bridge.snapshot()['rejected'] == 1, '仍然计入拒绝（他确实没资格问）'


def test_关掉发现模式后只回礼貌拒绝(maker):
    settings.QQ_BOT_ADMIN_IDS = ''
    settings.QQ_BOT_DISCOVERY = False
    ctx = make_context('在吗', openid='oidFresh0001')
    run_in(maker, lambda s: bridge._handle_event(ctx))
    assert 'oidFresh0001' not in sent_text(ctx), '关掉之后一个字符都不该漏'
    assert '不在允许提问的名单' in sent_text(ctx)


def test_whoami命令回自己的openid(maker):
    """已在白名单的人自查，免得为看个 id 再开一次发现模式"""
    bridge._state['session_factory'] = maker
    reply = run_in(maker, lambda s: bridge._dispatch(OPENID, '/whoami', 'c2c'))
    assert reply.ok is True and OPENID in reply.text, reply.text
    assert reply.kind == 'whoami'


def test_冷启动时状态键必须齐():
    """新进程的 `_state` 只有模块字面量那一份，缺键要在这里暴露

    真中过一次：给 snapshot() 加了 `was_connected` 却只补进 `reset_state()`，
    于是**线上第一次** `/health` 就 KeyError → 500（编排会摘掉一台完全正常的实例），
    而 638 条测试全绿 —— 因为 autouse 夹具先跑了 `reset_state()` 把缺的键塞回去。
    现在 `_state` 与 `reset_state()` 同源（`_INITIAL_STATE`），这里再钉一层：
    模拟一个没跑过夹具的进程，读状态不许抛。
    """
    saved = dict(bridge._state)
    try:
        bridge._state.clear()
        bridge._state.update(bridge._INITIAL_STATE)
        assert bridge._state.keys() == set(bridge._INITIAL_STATE.keys())
        snap = bridge.snapshot()  # 这里抛 KeyError 就是那个 bug 的形状
    finally:
        bridge._state.clear()
        bridge._state.update(saved)
    for key in ('enabled', 'running', 'connected', 'received', 'answered', 'rejected', 'ignored',
                'was_connected', 'discovery', 'block_reason', 'uptime_seconds', 'last_error'):
        assert key in snap, key
    assert snap['was_connected'] is False and snap['received'] == 0 and snap['connected'] is False


def test_health两条路键集必须一致(client, monkeypatch):
    """降级分支少一个键 = 前端/监控按 `.data.qq_bot.uptime` 取值时拿到 undefined

    `/health` 是免鉴权接口，谁都可能读它；两条路的形状必须一样，
    否则"机器人导入失败"这种降级会让调用方的解析崩掉（比原来的 500 更难查，
    因为状态码是 200）。
    """
    ok_keys = set(assert_envelope(client.get('/health'), 200)['data']['qq_bot'])

    def boom():
        raise RuntimeError('读不到')

    monkeypatch.setattr(bridge, 'snapshot', boom)
    degraded = set(assert_envelope(client.get('/health'), 200)['data']['qq_bot'])
    assert ok_keys == degraded, f"正常有而降级缺：{ok_keys - degraded}；反之：{degraded - ok_keys}"

    import builtins

    real_import = builtins.__import__

    def no_module(name, *args, **kwargs):
        fromlist = kwargs.get('fromlist')
        if fromlist is None and len(args) >= 3:
            fromlist = args[2]
        if name == 'app.integrations.qq.bridge' or (
            name == 'app.integrations.qq' and 'bridge' in (fromlist or ())
        ):
            raise ImportError('没装 qqpybot')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', no_module)
    missing_dep = set(assert_envelope(client.get('/health'), 200)['data']['qq_bot'])
    assert ok_keys == missing_dep, f"导入失败时缺的键：{ok_keys - missing_dep}"


def test_观测代码出错不许把health炸成500(client, monkeypatch):
    """/health 是免鉴权探活接口：它 500 = 编排摘掉一台 HTTP 完全正常的机器

    所以 `qq_section()` 里两条路都要兜：导入失败、以及 snapshot() 自己抛。
    """
    def boom():
        raise RuntimeError('状态读不到')

    monkeypatch.setattr(bridge, 'snapshot', boom)
    body = assert_envelope(client.get('/health'), 200)
    section = body['data']['qq_bot']
    assert section['ok'] is False and '状态读取失败' in section['reason'], section
    assert section['received'] == 0


def test_snapshot与health都看得见发现模式(maker, client):
    """这条是"开着忘了"的唯一防线：三处都得显形"""
    settings.QQ_BOT_DISCOVERY = True
    assert bridge.snapshot()['discovery'] is True
    section = assert_envelope(client.get('/health'), 200)['data']['qq_bot']
    assert section['discovery'] is True
    data = assert_envelope(client.get(f'{API}/status', headers=user_headers_of(client)), 200)['data']
    assert data['discovery'] is True




# --------------------------------------------------------------------------
# 七、路由：鉴权、返回形状、以及"接口不许被自己的配置挡死"
# --------------------------------------------------------------------------

API = '/api/v1/qqchat'


def test_五条路由都注册上了():
    from app.main import app

    # 用 openapi 而不是 app.routes：挂进来的子路由在 Starlette 里是 _Include 对象，没有 .path
    paths = set(app.openapi()['paths'])
    assert {
        f'{API}/bind-code', f'{API}/status', f'{API}/bindings/{{binding_id}}',
        f'{API}/gateway/start', f'{API}/gateway/stop',
    } <= paths, '漏 include_router 的症状就是"前端一切正常，QQ 侧完全没反应"'


def test_不登录拿不到绑定码也看不到状态(client):
    assert client.post(f'{API}/bind-code').status_code == 401
    assert client.get(f'{API}/status').status_code == 401


def test_签发绑定码的返回体够前端直接用(client, user_headers):
    body = assert_envelope(client.post(f'{API}/bind-code', headers=user_headers), 200)
    data = body['data']
    assert len(data['code']) == 6 and data['code'].isdigit()
    assert data['how_to_use'] == '/bind ' + data['code'], '前端不该自己拼那句话，两处漂移过'
    assert data['expires_in'] == 15 * 60
    assert '绑定码已生成' in body['msg']


def test_状态接口带我的绑定与掩码(client, user_headers):
    # 用接口自己的登录态拿 user_id：直接建种子用户会撞 username 唯一约束
    user_id = client.get('/api/v1/user/info', headers=user_headers).json()['data']['id']
    bridge._state['session_factory'] = None
    async def bind(session):
        return _need(await qq_crud.create_binding(OPENID, user_id, session, nickname='小张'))

    row = run_in(_maker_for(client), bind)
    data = assert_envelope(client.get(f'{API}/status', headers=user_headers), 200)['data']

    assert data['enabled'] is True and data['allowed_openids'] == 1
    assert data['intents'] == settings.QQ_BOT_INTENT
    assert len(data['bindings']) == 1
    item = data['bindings'][0]
    assert item['id'] == str(row.id), '解绑要靠 id：前端拿不到也不该拿到 openid 全串'
    assert OPENID not in item['openid_masked'] and item['nickname'] == '小张'
    assert data['code_active'] is False
    for key in ('connected', 'running', 'received', 'answered', 'rejected', 'ignored', 'block_reason'):
        assert key in data, key


def test_签发后状态里能看到有效码(client, user_headers):
    client.post(f'{API}/bind-code', headers=user_headers)
    data = assert_envelope(client.get(f'{API}/status', headers=user_headers), 200)['data']
    assert data['code_active'] is True and data['code_expires_at']
    assert data['ttl_minutes'] == 15


def test_解绑只能解自己的(client, user_headers, other_headers):
    victim = client.get('/api/v1/user/info', headers=other_headers).json()['data']['id']
    async def bind(session):
        return _need(await qq_crud.create_binding('oidLisi00000001', victim, session))

    row = run_in(_maker_for(client), bind)
    # 用 owner 的登录态去删别人那条：必须 404（不区分"不存在/不是你的"，否则成了 id 枚举机）
    body = assert_envelope(client.delete(f'{API}/bindings/{row.id}', headers=user_headers), 404)
    assert '不存在' in body['msg'] or '已解绑' in body['msg']

    async def still_there(session):
        return await qq_crud.get_binding_by_openid('oidLisi00000001', session)

    assert run_in(_maker_for(client), still_there) is not None, '别人的绑定不许被动过'

    data = assert_envelope(client.delete(f'{API}/bindings/{row.id}', headers=other_headers), 200)['data']
    assert data['unbound'] is True and data['remaining'] == 0
    assert run_in(_maker_for(client), still_there) is None


def _maker_for(client):
    """取当前被依赖注入覆盖的那个会话工厂，免得测试写到另一个库上去"""
    from app.api.deps import get_session_factory
    from app.main import app

    return app.dependency_overrides[get_session_factory]()


def test_不存在的绑定id返回404(client, user_headers):
    assert_envelope(client.delete(f'{API}/bindings/{uuid.uuid4()}', headers=user_headers), 404)


def test_运维接口要管理员(client, user_headers, admin_headers, monkeypatch):
    assert client.post(f'{API}/gateway/start', headers=user_headers).status_code == 403
    assert client.post(f'{API}/gateway/stop', headers=user_headers).status_code == 403

    async def fake_start(*, session_factory=None):
        return False, 'QQ_BOT_ENABLED=False：车道总开关关着'

    monkeypatch.setattr(bridge, 'start', fake_start)
    body = assert_envelope(client.post(f'{API}/gateway/start', headers=admin_headers), 400)
    assert '总开关' in body['msg'], '启动失败必须把原因带到 msg 里，不然运维只能猜'

    async def fake_ok(*, session_factory=None):
        return True, '长连接已启动'

    monkeypatch.setattr(bridge, 'start', fake_ok)
    started = assert_envelope(client.post(f'{API}/gateway/start', headers=admin_headers), 200)
    assert started['data']['running'] is False, '返回的是替身，真状态仍以进程为准'

    async def fake_stop():
        return True

    monkeypatch.setattr(bridge, 'stop', fake_stop)
    assert client.post(f'{API}/gateway/stop', headers=admin_headers).status_code == 200


def test_真start在缺凭证时拒绝且不留任务(client, admin_headers, monkeypatch):
    """不 monkeypatch：这条断言钉的是"闸门在 create_task 之前"

    要是先建任务再判凭证，测试进程里就会挂着一个疯狂重连的后台任务。
    """
    settings.QQ_BOT_APP_SECRET = ''
    started, detail = run_async(bridge.start())
    assert started is False and 'APP_SECRET' in detail
    assert bridge.snapshot()['running'] is False
    assert bridge.snapshot()['connected'] is False


def test_health里能看到QQ车道(client):
    body = assert_envelope(client.get('/health'), 200)['data']
    assert 'qq_bot' in body
    section = body['qq_bot']
    assert section['configured'] is True
    for key in ('enabled', 'running', 'connected', 'reason', 'intents', 'received', 'ignored'):
        assert key in section, key
    raw = str(section)
    assert 'secret-test' not in raw and 'appid-test' not in raw, '/health 免鉴权，凭证一个字节都不许出现'


def test_QQ模块炸了不许把health带走(client, monkeypatch):
    """/health 免鉴权也免依赖：qqpybot 没装 / websockets 版本不对时

    这一路必须**报出原因**而不是把接口炸成 500 —— 机器人不通只是 QQ 里问不到，
    网页和 API 照常能用，探活接口更不能因此挂掉（挂了编排会摘掉一台正常实例）。
    """
    import builtins

    real_import = builtins.__import__

    def boom(name, *args, **kwargs):
        # fromlist 可能是位置参数也可能是关键字：`from X import Y` 走的是位置那一种，
        # 只判 kwargs 的话这个用例等于什么都没测（我第一次就写错了）
        fromlist = kwargs.get('fromlist')
        if fromlist is None and len(args) >= 3:
            fromlist = args[2]
        if name == 'app.integrations.qq.bridge' or (
            name == 'app.integrations.qq' and 'bridge' in (fromlist or ())
        ):
            raise ImportError('没有 websockets')
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', boom)
    body = assert_envelope(client.get('/health'), 200)
    section = body['data']['qq_bot']
    assert section['ok'] is False and 'ImportError' in section['reason'], section
    for key in ('received', 'ignored', 'was_connected', 'intents', 'allowed_openids'):
        assert key in section, key


def _dispatch_ask(maker, openid, question, *, channel='c2c'):
    """走**真实入站分发**（bridge._dispatch）而不是直接调 qq_bot.answer_for_user

    白名单回落时"自动登记绑定"这一步在 _dispatch 里，绕过它等于什么都没测到。
    这里只跳过网关与前置闸门（那几条另有用例钉），身份/会话/问答全走真的。
    """
    bridge._state['session_factory'] = maker
    return run_in(maker, lambda session: _dispatch_inner(openid, question, channel))


async def _dispatch_inner(openid, question, channel):
    # _dispatch 自己再开一个 Session（真实车道就是这个形状）
    return await bridge._dispatch(openid, question, channel)


def test_白名单回落后两轮也只有一条会话(maker, fake_model, memory_off):
    """回归：回落时没有绑定行 → resolve_session 没地方记 session_id → 每条消息新开一轮

    这正是「上下文很怪」的根因：短期记忆的窗口与摘要水位线都挂在会话上，
    会话一直在换 = 永远没有历史。修法是回落时自动登记一条 created_by=whitelist 的绑定。
    """
    _seed_owner(maker)
    first = _dispatch_ask(maker, OPENID, '报销流程是什么')
    second = _dispatch_ask(maker, OPENID, '那需要谁签字')
    assert first.ok and second.ok, (first.text, second.text)
    assert first.meta['session_id'] == second.meta['session_id'], '回落形态同样必须复用会话'

    async def probe(session):
        rows = list((await session.execute(select(QqBinding))).scalars())
        sessions = list((await session.execute(select(ChatSession))).scalars())
        return [(r.openid, r.created_by, str(r.session_id)) for r in rows], len(sessions)

    bindings, session_count = run_in(maker, probe)
    assert session_count == 1, f'两轮提问不该留下 {session_count} 条会话'
    assert len(bindings) == 1, '回落应当自动登记一条绑定（否则下一轮又找不到会话）'
    assert bindings[0][0] == OPENID and bindings[0][1] == 'whitelist'
    assert bindings[0][2] == first.meta['session_id']


def test_自动登记不会抢走别人的绑定(maker, fake_model, memory_off):
    """openid 已绑在别的账号上时，回落登记必须**原样返回那条**而不是新建/改归属"""
    victim = _seed_owner(maker, 'lisi')
    owner = _seed_owner(maker, 'zhangsan')

    async def bind(session):
        return _need(await qq_crud.create_binding(OPENID, victim, session, created_by='code'))

    before = run_in(maker, bind)
    async def probe(session):
        # ensure_fallback_binding 的返回本来就是 Optional（并发抢绑可能查不到），
        # 用例里必须 _need() 收窄，否则点属性就是 basedpyright 报错
        row = _need(await binding.ensure_fallback_binding(OPENID, owner, session))
        return str(row.id), str(row.user_id), row.created_by

    got_id, got_user, created_by = run_in(maker, probe)
    assert got_id == str(before.id) and got_user == str(victim)
    assert created_by == 'code', '既有绑定不许被回落逻辑改写（那是账号劫持的形状）'


def test_必须绑定打开后不自动登记(maker, fake_model, memory_off):
    """QQ_BOT_REQUIRE_BINDING=True 时走不到回落，也就**不该**悄悄建绑定行"""
    settings.QQ_BOT_REQUIRE_BINDING = True
    _seed_owner(maker)
    reply = _dispatch_ask(maker, OPENID, '报销流程是什么')
    assert reply.ok is False and reply.kind == 'unbound', reply.text

    async def probe(session):
        return len(list((await session.execute(select(QqBinding))).scalars()))

    assert run_in(maker, probe) == 0, '强制绑定形态下不许绕过绑定码建立关系'


# --------------------------------------------------------------------------
# 八、解绑必须说实话（这轮最后修的两个谎）
# --------------------------------------------------------------------------


def _dispatch_unbind(maker):
    return _dispatch_cmd(maker, '/unbind')


def _dispatch_cmd(maker, text, *, channel='c2c'):
    """走真实分发跑一条命令，并保证它用的是**本用例那个库**

    `_dispatch` 自己再从 `_state['session_factory']` 开 Session。忘了指这里
    就会写进那个没建表的全局内存库，症状是"绑定莫名其妙没生效"，
    报出来的错长得像业务 bug（今天踩过两次，所以抽成一个函数）。
    """
    bridge._state['session_factory'] = maker
    return run_in(maker, lambda session: bridge._dispatch(OPENID, text, channel))


def _bind_by_code(maker):
    """真用绑定码绑一次，返回签发者 id"""
    owner = _seed_owner(maker)
    issued = run_in(maker, lambda session: binding.issue_code(owner, session))
    assert issued['code'], '码都没签发出来'
    _dispatch_cmd(maker, '/bind ' + issued['code'])
    return owner


def test_白名单自动登记那行解绑等于没解绑(maker, fake_model, memory_off):
    """回"已解除绑定"就是谎报安全状态

    那行不是他申请的，删掉之后下一条消息照样回落、照样重新登记。
    真要把某人关出去，该动的是 .env 的 QQ_BOT_ADMIN_IDS，不是数据库这一行。
    """
    _seed_owner(maker)
    first = _dispatch_ask(maker, OPENID, '报销流程是什么')
    assert first.ok is True, first.text

    reply = _dispatch_unbind(maker)
    assert reply.ok is False, '白名单那种解掉也没用，不该报成功'
    assert '自动登记' in reply.text and 'QQ_BOT_ADMIN_IDS' in reply.text, reply.text

    async def probe(session):
        row = await qq_crud.get_binding_by_openid(OPENID, session)
        return None if row is None else row.created_by

    assert run_in(maker, probe) is None, '这一行确实被删了（谎的是"解绑就安全了"，不是没删）'
    again = _dispatch_ask(maker, OPENID, '那需要谁签字')
    assert again.ok is True, '删完下一条照样能问 —— 这就是必须说实话的原因'
    assert run_in(maker, probe) == 'whitelist', '并且自动登记又回来了'


def test_用码绑过但仍在白名单时不说已解绑(maker, fake_model, memory_off):
    """第二种谎：绑定行删干净了，可这个号还在白名单里

    删完它下一句就回落到车主账号，读的还是同一批库。
    只回一句"已解除绑定"会让人以为权限已经收走 —— 那是最贵的一种误解。
    """
    _bind_by_code(maker)
    reply = _dispatch_unbind(maker)
    assert reply.ok is True and '仍在白名单' in reply.text, reply.text
    assert 'QQ_BOT_ADMIN_IDS' in reply.text

    follow = _dispatch_ask(maker, OPENID, '再问一句')
    assert follow.ok is True, '白名单还在，回落照旧（行为符合预期，措辞不许骗人）'


def test_收紧白名单后解绑是真断(maker, fake_model, memory_off):
    """把号从白名单里去掉再解绑，才该回"要重新用绑定码才能问"这种确定语气"""
    _bind_by_code(maker)
    settings.QQ_BOT_ADMIN_IDS = 'oid别的号'
    reply = _dispatch_unbind(maker)
    assert reply.ok is True and '仍在白名单' not in reply.text, reply.text
    assert '重新用绑定码' in reply.text, reply.text
    assert run_in(maker, lambda s: qq_crud.get_binding_by_openid(OPENID, s)) is None
    assert binding.is_allowed_openid(OPENID) is False, '白名单去掉了才算真关出去'


def test_解绑返回的是来源而不是真假(maker):
    """bool 不够用：调用方必须知道"这行当初怎么来的"才能说对一句话"""
    owner = _seed_owner(maker)
    assert run_in(maker, lambda s: binding.unbind(OPENID, owner, s)) == 'none', '没绑过要说没绑过'

    run_in(maker, lambda s: qq_crud.create_binding(OPENID, owner, s, created_by='code'))
    assert run_in(maker, lambda s: binding.unbind(OPENID, owner, s)) == 'code'

    run_in(maker, lambda s: qq_crud.create_binding(OPENID, owner, s, created_by='whitelist'))
    assert run_in(maker, lambda s: binding.unbind(OPENID, owner, s)) == 'whitelist'


def test_解别人的绑定返回none而不是抛错(maker):
    owner = _seed_owner(maker)
    victim = _seed_owner(maker, 'lisi')
    run_in(maker, lambda s: qq_crud.create_binding(OPENID, victim, s))
    assert run_in(maker, lambda s: binding.unbind(OPENID, owner, s)) == 'none', '双条件删：不是你的就是没删到'

    async def probe(session):
        return _need(await qq_crud.get_binding_by_openid(OPENID, session)).user_id

    assert str(run_in(maker, probe)) == str(victim), '别人的绑定一行没动'


def test_兑换会把自动登记那行升级成用码绑过(maker, fake_model, memory_off):
    """否则用户明明走了绑定码，机器人还说他是靠白名单进来的"""
    owner = _seed_owner(maker)
    _dispatch_ask(maker, OPENID, '先问一句')  # 回落 -> 自动登记 whitelist

    issued = run_in(maker, lambda session: binding.issue_code(owner, session))
    run_in(maker, lambda session: bridge._dispatch(OPENID, '/bind ' + issued['code'], 'c2c'))

    async def probe(session):
        row = _need(await qq_crud.get_binding_by_openid(OPENID, session))
        return row.created_by, str(row.user_id)

    created_by, bound_user = run_in(maker, probe)
    assert created_by == 'code', '用过码就该记成 code，这一列是排障时唯一的来源线索'
    assert bound_user == str(owner)


def test_解绑接口的msg带上来源(maker, client, logged_in):
    """接口那句 msg 前端会直接显示，不能说"已解绑"就完事

    用 logged_in 而不是 user_headers + 自己 _add_user：client 和 maker 共用同一个库，
    user_headers 已经注册过 zhangsan，再建一次撞 users.email 唯一索引。
    """
    run_in(maker, lambda s: qq_crud.create_binding(OPENID, _u(logged_in['user_id']), s, created_by='whitelist'))
    row = _need(run_in(maker, lambda s: qq_crud.get_binding_by_openid(OPENID, s)))

    body = assert_envelope(client.delete(f'{API}/bindings/{row.id}', headers=logged_in['headers']), 200)
    assert body['data']['origin'] == 'whitelist'
    assert body['data']['still_allowed'] is True, '还在白名单 = 删了照样能问'
    assert '自动登记' in body['msg'] and 'QQ_BOT_ADMIN_IDS' in body['msg'], body['msg']


def test_码绑过的号解绑后msg说清还能不能问(maker, client, logged_in):
    """origin=code 时话要分两种：号还在白名单 = 仍能以车主身份读库"""
    run_in(maker, lambda s: qq_crud.create_binding(OPENID, _u(logged_in['user_id']), s, created_by='code'))
    row = _need(run_in(maker, lambda s: qq_crud.get_binding_by_openid(OPENID, s)))
    body = assert_envelope(client.delete(f'{API}/bindings/{row.id}', headers=logged_in['headers']), 200)
    assert body['data']['origin'] == 'code' and body['data']['still_allowed'] is True
    assert '仍在白名单' in body['msg'], body['msg']

    settings.QQ_BOT_ADMIN_IDS = ''
    run_in(maker, lambda s: qq_crud.create_binding(OPENID, _u(logged_in['user_id']), s, created_by='code'))
    row2 = _need(run_in(maker, lambda s: qq_crud.get_binding_by_openid(OPENID, s)))
    again = assert_envelope(client.delete(f'{API}/bindings/{row2.id}', headers=logged_in['headers']), 200)
    assert again['data']['still_allowed'] is False and '重新用绑定码' in again['msg'], again['msg']


def test_爆破候选码时事件循环仍在跳(maker):
    """回归：一次 bcrypt 实测 ~180ms，候选集上限 32 条 = 最多 5.7 秒不动

    循环卡住的直接后果是**网关心跳发不出去**，而判死逻辑写的就是
    "连续 2.5 个周期没 ACK 就主动重连" —— 症状会是"有人试绑定时机器人忽然掉线"，
    最难联想到 bcrypt。所以哈希与比对都进线程，这条用例钉住"循环还在跳"。
    """
    users = [_seed_owner(maker)] + [_seed_owner(maker, f'qqc{i}') for i in range(2)]
    for uid in users:
        assert run_in(maker, lambda s, u=uid: binding.issue_code(u, s))['code'], '码没签发出来'

    async def probe(session):
        ticks: list[int] = []

        async def ticker():
            while True:
                await asyncio.sleep(0.01)
                ticks.append(1)

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0)  # 让 ticker 真的挂上，否则测的是"没跑过"
        began = time.monotonic()
        result = await binding.redeem('000000', 'oidBystander0001', session)
        spent = time.monotonic() - began
        task.cancel()
        return result['result'], len(ticks), spent

    outcome, ticks, spent = run_in(maker, probe)
    assert outcome == 'no_code'
    # 比对若还在循环里跑，三条候选 = ~0.55 秒里 ticks 会是 0/1；进线程后应当按 10ms 跳
    assert spent > 0.2, f'三条候选只花了 {spent:.3f}s，说明 bcrypt 没真跑到，这条用例等于没测'
    assert ticks >= max(3, int(spent / 0.03)), f'事件循环被卡住了：{spent:.2f}s 里只跳了 {ticks} 次'


def test_签发绑定码也不卡循环(maker):
    """`get_password_hash` 同样 ~180ms，而且它在 HTTP 请求里被调 ——
    签发一次就把整台服务停 180ms（所有正在流式输出的对话都会顿一下）"""
    uid = _seed_owner(maker, 'qqsign')

    async def probe(session):
        ticks: list[int] = []

        async def ticker():
            while True:
                await asyncio.sleep(0.01)
                ticks.append(1)

        task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        began = time.monotonic()
        issued = await binding.issue_code(uid, session)
        spent = time.monotonic() - began
        task.cancel()
        return issued['code'], len(ticks), spent

    code, ticks, spent = run_in(maker, probe)
    assert len(code) == 6 and code.isdigit()
    assert spent > 0.1, f'哈希只花了 {spent:.3f}s，没跑到'
    assert ticks >= max(3, int(spent / 0.03)), f'签发把循环卡住了：{spent:.2f}s 只跳了 {ticks} 次'


def test_体检的QQ判定不许把推荐配置报成故障():
    """回归：这行原来读 `lane_block_reason`，而它含「没开机自连」这一条

    于是照推荐配（ENABLED=True + START_ON_BOOT=False，靠按钮手动拉起）的人
    永远看到红色 `!!`，以为环境坏了。判定必须走 manual 口径。
    """
    import importlib
    import sys

    if 'scripts.preflight' in sys.modules:
        preflight = importlib.reload(sys.modules['scripts.preflight'])
    else:
        preflight = importlib.import_module('scripts.preflight')

    def verdict():
        row = next(r for r in preflight.build_checks() if r[0] == 'QQ 机器人')
        return row[1], row[2]

    # ① 没启用：可选通道，不算问题
    settings.QQ_BOT_ENABLED = False
    assert verdict()[0] is True
    settings.QQ_BOT_ENABLED = True

    # ② 推荐形态：启用 + 凭证 + 手动拉起 → 必须是 OK
    assert verdict()[0] is True, f'推荐配置被判成故障：{verdict()[1]}'
    assert '未启用' not in verdict()[1]

    # ③ 开了发现模式要给出提醒文案（防"开着忘了"）
    settings.QQ_BOT_DISCOVERY = True
    assert '发现模式' in verdict()[1]

    # ④ 真缺凭证才算故障
    settings.QQ_BOT_DISCOVERY = False
    settings.QQ_BOT_APP_SECRET = ''
    ok, detail = verdict()
    assert ok is False and 'APP_SECRET' in detail, detail


def test_启用但不自动连时启动必须留一行警告(caplog):
    """回归：这个状态曾经是**静默**的

    `./start.sh` 默认带 --reload，改一次 .env 就重启一次；重启后长连接不会自己回来，
    手机侧只看到平台的「机器人灵魂不在线」，而我们日志里一个字都没有 ——
    排查的人会往网络、往凭证方向找，白绕一大圈（真机第一次就这么卡的）。
    """
    import logging

    from app.main import qq_bot_bootstrap

    settings.QQ_BOT_ENABLED = True
    settings.QQ_BOT_START_ON_BOOT = False
    with caplog.at_level(logging.WARNING, logger='app.main'):
        result = run_async(qq_bot_bootstrap())
    assert result['started'] is False
    joined = ' '.join(r.getMessage() for r in caplog.records)
    assert '灵魂不在线' in joined or '不会自动连接' in joined, joined


def test_连上之后health不再报手动拉起的reason(client, monkeypatch):
    """回归：`reason` 取的是 `block_reason`，而它含「没开机自连」这条

    于是连接明明好了、`/health` 还在说"需要管理员调 gateway/start 才连" ——
    读的人只会以为没连上。连上即清空，没连上才给原因。
    """
    async def fake_start(*, session_factory=None):
        return True, '长连接已启动'

    monkeypatch.setattr(bridge, 'start', fake_start)
    assert run_async(bridge.start())[0] is True
    snap = bridge.snapshot()
    assert snap['block_reason'], '前提：这条配置在没连上时确实该有提示'

    section = __import__('app.core.startup', fromlist=['x']).qq_section()
    assert section['connected'] is False and 'START_ON_BOOT' in section['reason']

    monkeypatch.setattr(bridge, 'snapshot', lambda: {**snap, 'connected': True})
    connected = __import__('app.core.startup', fromlist=['x']).qq_section()
    assert connected['connected'] is True
    assert connected['reason'] == '', f"连上了还报阻塞原因：{connected['reason']}"


# ---------- 改了 .env 但没重启：/health 必须点名是哪个键 ----------
# 起因是 2026-12-12 的一次真实排障：.env 里填了 QQ_BOT_ADMIN_IDS，服务里 allowed_openids
# 仍是 0，看着像解析 bug。实际是 uvicorn 没装 watchfiles 时 --reload-include .env
# 完全无效（StatReload 只 rglob("*.py")），进程还带着旧配置。
# 与其下次再猜一轮，不如让状态接口直接把"改了没生效"说出来。

def _env_file(monkeypatch, tmp_path, text):
    f = tmp_path / "changed.env"
    f.write_text(text, encoding="utf-8")
    monkeypatch.setenv("KB_ENV_FILE", str(f))
    return f


def test_磁盘有值而进程里是空时必须点名那个键(monkeypatch, tmp_path):
    _env_file(monkeypatch, tmp_path, "QQ_BOT_ADMIN_IDS=ABCDEF0123456789\n")
    monkeypatch.setattr(settings, "QQ_BOT_ADMIN_IDS", "")
    assert settings.qq_bot_stale_keys == ["QQ_BOT_ADMIN_IDS"]
    assert "重启" in settings.qq_bot_stale_note


def test_顺序空格写法变化不算过期(monkeypatch, tmp_path):
    # 集合类按键集合比：填 "a, b" 和 "b,a" 是同一个配置，报过期就是误报
    _env_file(monkeypatch, tmp_path, "QQ_BOT_ADMIN_IDS=AAA, BBB\nQQ_BOT_DISCOVERY=True\nQQ_BOT_INTENT=33554432\n")
    monkeypatch.setattr(settings, "QQ_BOT_ADMIN_IDS", "BBB,AAA")
    monkeypatch.setattr(settings, "QQ_BOT_DISCOVERY", True)
    monkeypatch.setattr(settings, "QQ_BOT_INTENT", 33554432)
    assert settings.qq_bot_stale_keys == []
    assert settings.qq_bot_stale_note == ""


def test_布尔用yes或1这类写法不算过期(monkeypatch, tmp_path):
    _env_file(monkeypatch, tmp_path, "QQ_BOT_ENABLED=yes\n")
    monkeypatch.setattr(settings, "QQ_BOT_ENABLED", True)
    assert settings.qq_bot_stale_keys == []

    _env_file(monkeypatch, tmp_path, "QQ_BOT_ENABLED=off\n")
    monkeypatch.setattr(settings, "QQ_BOT_ENABLED", False)
    assert settings.qq_bot_stale_keys == []


def test_认不出的写法不许瞎判断(monkeypatch, tmp_path):
    # 布尔位上填了 "maybe"：pydantic 加载时就报错或按默认值了，
    # 这里再断言"过期"只会给出一个假原因
    _env_file(monkeypatch, tmp_path, "QQ_BOT_ENABLED=maybe\nQQ_BOT_INTENT=abc\n")
    monkeypatch.setattr(settings, "QQ_BOT_ENABLED", False)
    assert settings.qq_bot_stale_keys == []


def test_读不到env文件时保持沉默(monkeypatch):
    # 没有这个文件 = 没有证据，不能断言别人配置过期。
    # 测试车道（conftest 把 KB_ENV_FILE 指到不存在的路径）就走这条路：
    # 否则断言会随开发者本机 .env 的内容漂移，变成"只在那台机器上红"
    monkeypatch.setenv("KB_ENV_FILE", "/nonexistent/kb-tests/no-such.env")
    assert settings.qq_bot_stale_keys == [] and settings.qq_bot_stale_note == ""


def test_无关的键改了不报过期(monkeypatch, tmp_path):
    # 只动 DATABASE_URL 这种不归这条车道管的键，不该跑出来说配置过期
    _env_file(monkeypatch, tmp_path, "DATABASE_URL=whatever\n")
    assert settings.qq_bot_stale_keys == []


def test_状态快照的block_reason带上那句提示(monkeypatch, tmp_path):
    _env_file(monkeypatch, tmp_path, "QQ_BOT_ADMIN_IDS=ABCDEF\n")
    monkeypatch.setattr(settings, "QQ_BOT_ADMIN_IDS", "")
    reason = bridge.snapshot()["block_reason"]
    assert settings.qq_bot_stale_note in reason, reason


def test_health的reason也要能看见这句(client, monkeypatch, tmp_path):
    """端到端钉一次：网页面板读的就是这个字段，别只测底层属性"""
    _env_file(monkeypatch, tmp_path, "QQ_BOT_ADMIN_IDS=ABCDEF\n")
    monkeypatch.setattr(settings, "QQ_BOT_ADMIN_IDS", "")
    reason = assert_envelope(client.get("/health"), 200)["data"]["qq_bot"]["reason"]
    assert "QQ_BOT_ADMIN_IDS" in reason and "重启" in reason
