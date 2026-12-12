"""QQ 车道的问答服务：**只做检索回答这一段**，身份由调用方给

为什么这么切（DEVELOPMENT §2 单向依赖）：
    api / integrations  →  本文件（业务）  →  crud（读写库）
    身份判定与绑定码在 app/integrations/qq/binding.py，本文件**不 import 它**，
    只收一个已经算好的 user_id。这样两边都不会出现两套判定，
    也让「以谁的身份检索」这个问题在代码里只有一处答案。

RAG 全部复用既有链路（build_turn + answer_turn 的 stream=false 分支，
本来就是为不支持 SSE 的客户端留的）：提示词、三种打法、短期记忆折叠、
引用来源都和网页一致，这条车道**零新增模型代码**。

Session 由调用方注入：长连接那侧每条消息自己开一个，测试换成临时库的那个。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core import cache
from app.core.config import settings
from app.db.crud import chat_crud, qq_crud
from app.db.models import QqBinding
from app.rag import answer as answer_service
from app.rag.generation import get_registry
from app.rag.memory.base import MemoryNotConfiguredError
from app.services import kb_access

logger = logging.getLogger('app.services.qq_bot')

MODEL_UNAVAILABLE_HINT = '服务端还没配好大模型，暂时回答不了（/health 能看到具体原因）。'
NO_RESULT_HINT = '我在你有权访问的知识库里没找到相关内容。换个说法试试，或者先上传资料。'
INTERNAL_ERROR_HINT = '处理这条消息时出错了。我已经记进日志，稍后再发一次试试。'
TRUNCATED_MARK = '\n…（内容较长已截断，完整答案请在网页查看）'
BOT_SESSION_TITLE = 'QQ 机器人对话'


@dataclass(slots=True)
class BotReply:
    """一条要发回 QQ 的文本 + 观测数据

    ok=False 不是失败，而是「这个回答没价值/没资格」，
    桥接层据此决定计入 answered 还是 rejected，日志级别也不同。
    """

    text: str
    ok: bool = True
    kind: str = 'answer'
    meta: dict[str, Any] = field(default_factory=dict)


def truncate_answer(text: str) -> str:
    """按配置截断。留足余量给截断标记，别让它把最后一句挤掉

    上限存在的理由：被动回复有长度配额，超了是**整条发不出去**（不是自动发短的），
    所以宁可自己截也不要把失败留给平台。
    """
    limit = max(200, int(settings.QQ_BOT_MAX_ANSWER_CHARS))
    body = (text or '').strip()
    if len(body) <= limit:
        return body
    return body[: max(0, limit - len(TRUNCATED_MARK))] + TRUNCATED_MARK


def sources_block(sources: list[dict[str, Any]], limit: int = 3) -> tuple[str, int]:
    """引用来源 -> QQ 能读的文本 + 去重后的资料份数

    刻意只给「文件名 + 页码」不给链接：QQ 里的 URL 点不回我们的网页（没有公网），
    给一个点不动的链接比不给更糟。
    """
    lines: list[str] = []
    seen: set[str] = set()
    for item in sources or []:
        if not isinstance(item, dict):
            continue
        title = str(item.get('title') or item.get('document_title') or item.get('filename') or '').strip()
        if not title or title in seen:
            continue
        seen.add(title)
        page = item.get('page')
        lines.append('· ' + title + ('（第' + str(page) + '页）' if page else ''))
        if len(lines) >= limit:
            break
    return '\n'.join(lines), len(lines)


_ASK_WINDOW: dict[str, list[float]] = {}
_ASK_KEY_CEILING = 512


def _local_count(openid: str) -> int | None:
    """进程内 60 秒滑动窗口计数。返回当前窗口里的条数（含本次）"""
    now = time.monotonic()
    hits = [stamp for stamp in _ASK_WINDOW.get(openid, []) if stamp > now - 60]
    hits.append(now)
    _ASK_WINDOW[openid] = hits
    if len(_ASK_WINDOW) > _ASK_KEY_CEILING:  # 防止被随机 openid 撑爆内存
        for stale in [k for k, v in _ASK_WINDOW.items() if not v or v[-1] <= now - 60][:64]:
            _ASK_WINDOW.pop(stale, None)
    return len(hits)


def reset_ask_window(openid: str | None = None) -> None:
    """测试夹具用：清掉（或只清某个号的）提问窗口"""
    if openid is None:
        _ASK_WINDOW.clear()
    else:
        _ASK_WINDOW.pop(openid, None)


async def rate_limited(openid: str) -> bool:
    """每个 QQ 号每分钟最多 QQ_BOT_RATE_LIMIT_PER_MINUTE 问

    限流是保护措施不是功能前提，所以 Redis 不可用时**不许把机器人变成完全不理人**。
    但也不能反过来变成"没 Redis 就没有限流"：`cache.incr` 在 Redis 缺席时会退回
    **进程内**窗口（见 app/core/cache.py），所以这里照常拿得到计数，
    只是多 worker 部署时每个 worker 各限各的（宽松但不为零）。
    返回 None 只剩"redis 模块都导不出来"这一种极端情况，那时才放行。
    """
    limit = int(settings.QQ_BOT_RATE_LIMIT_PER_MINUTE)
    if limit <= 0 or not openid:
        return False
    count = await cache.incr(cache.build_key('qq', 'ask', 'v1', openid), 60)
    if count is None:
        # 没有 Redis 就换进程内窗口。这里**不能直接放行**：
        # 一问 = 一次真检索 + 一次真模型调用，是这条车道唯一的花钱入口，
        # 而"本机没装 Redis"是这个项目的常态（不是故障）。
        # 口径与 docs/DEPLOYMENT.md 一致：部署本来就是单 worker，
        # 进程内计数等于全局计数；真上多 worker 时它会退化成"每进程各限一份"，
        # 那也远好过完全没有。
        count = _local_count(openid)
    if count is None:
        return False
    if count > limit:
        logger.info('QQ 提问被限流 openid=%s count=%s limit=%s', openid[:8], count, limit)
        return True
    return False


async def resolve_session(
    user_id: Any, binding: QqBinding | None, db: AsyncSession
) -> Any | None:
    """这条车道的会话 id：复用绑定上那条，被删了就新开一轮并写回绑定

    为什么必须固定一条，而不是每条消息新建会话：
      每消息一个新会话 → 短期记忆的滑动窗口与摘要水位线永远是空的，
      多轮追问（那第二点呢）必然答不上 —— 这正是真机上「上下文很怪」的根因。
    走车主回落（binding=None）时同样只开一条，标题固定，
      免得会话列表被机器人刷屏。
    """
    if binding is not None and binding.session_id:
        session = await chat_crud.get_session(binding.session_id, user_id, db)
        if session is not None:
            return session.id

    kb_id = settings.qq_bot_default_kb_uuid
    if kb_id is not None:
        access = await kb_access.access_of(kb_id, user_id, db)
        if access is None or not access.can_read:
            logger.warning('默认库现在读不到，退回全部可读库 kb=%s user=%s', kb_id, user_id)
            kb_id = None

    session = await chat_crud.create_session(user_id, db, title=BOT_SESSION_TITLE, kb_id=kb_id)
    if session is None:
        return None
    if binding is not None:
        await qq_crud.set_binding_session(binding.id, session.id, db)
    logger.info('QQ 车道新建会话 user=%s session=%s kb=%s', user_id, session.id, kb_id or '-')
    return session.id


async def answer_for_user(
    user_id: Any, question: str, db: AsyncSession,
    *, binding: QqBinding | None = None, openid: str = '',
    session_factory: Any = None,
) -> BotReply:
    """以**已确定的内部账号**身份回答一轮

    和 HTTP 路由的差别只有三点：身份来自绑定表而不是 JWT；不做 SSE；
    同一会话同时只允许一路生成 —— 复用已有的 generation registry，
    手快点两次会烧两份 token，这条规矩在 QQ 上同样成立。
    """
    if not (question or '').strip():
        return BotReply('发一句问题就行，例如：报销流程是什么', ok=False, kind='empty')

    session_id = await resolve_session(user_id, binding, db)
    if session_id is None:
        logger.warning('QQ 车道建会话失败 user=%s（会话表写不进去）', user_id)
        return BotReply(INTERNAL_ERROR_HINT, ok=False, kind='error')

    generation = get_registry().acquire(user_id, session_id)
    if generation is None:
        return BotReply('上一条还在回答中，稍等一下再问（避免重复扣费）。', ok=False, kind='busy')

    plan = None
    try:
        plan = await answer_service.build_turn(
            session_id, user_id, question, db, top_k=settings.QQ_BOT_ANSWER_TOP_K
        )
        if plan is None:
            return BotReply('会话不存在或刚被删除，请再发一次问题。', ok=False, kind='error')
        result = await answer_service.answer_turn(
            plan, session_factory=session_factory or _session_factory(), auto_title=True
        )
    except MemoryNotConfiguredError as exc:
        # 模型没配是**可预期的配置问题**，必须单独兜：落到下面的通用 except
        # 会变成「处理出错了」，用户以为机器人坏了，实际是服务端配置（/health 看得到原因）
        logger.warning('QQ 车道模型未配置 user=%s: %s', user_id, str(exc)[:160])
        return BotReply(MODEL_UNAVAILABLE_HINT, ok=False, kind='model')
    except answer_service.AnswerError as exc:
        logger.warning('QQ 回答失败 user=%s trace=%s', user_id, exc.trace_id)
        return BotReply(MODEL_UNAVAILABLE_HINT, ok=False, kind='model')
    except Exception as exc:  # noqa: BLE001 - 单条消息不许把网关任务带崩
        logger.exception('QQ 回答异常 user=%s: %s', user_id, str(exc)[:200])
        return BotReply(INTERNAL_ERROR_HINT, ok=False, kind='error')
    finally:
        get_registry().release(generation)

    body = truncate_answer(str(result.get('answer') or '').strip() or NO_RESULT_HINT)
    source_text, source_count = sources_block(result.get('sources') or [])
    if source_text and body != NO_RESULT_HINT:
        body = body + '\n\n—— 依据 ' + str(source_count) + ' 份资料\n' + source_text
    if openid:
        await qq_crud.touch_last_seen(openid, db)

    logger.info(
        'QQ 已回答 user=%s session=%s 打法=%s 字数=%s 来源=%s',
        user_id, session_id, getattr(plan, 'answer_mode', '?'), len(body), source_count,
    )
    return BotReply(body, kind='answer', meta={
        'session_id': str(session_id),
        'user_id': str(user_id),
        'answer_mode': getattr(plan, 'answer_mode', ''),
        'sources': source_count,
    })


def _session_factory():
    """answer_turn 收尾落库要自己再开一个 Session（理由写在 app/rag/answer.py 顶部）

    单独抽一个函数只为可测：测试里把 chat_crud 指向临时库时，
    这个工厂也必须跟着换，否则收尾会写到那个没建表的全局内存库去。
    """
    from app.db.psql_config import AsyncSessionLocal

    return AsyncSessionLocal
