"""QQ 机器人 WebSocket 长连接网关

为什么不用 qqpybot 自带的回调模式：那个 SDK **只有 HTTP webhook**（`bot.py` 里搜不到任何
websocket 代码），而 webhook 要求 QQ 服务器能主动访问到你的公网 HTTPS 地址 ——
本项目没有 HTTPS 也没有公网（TODO §5 已撤销）。长连接是本机**往外**连平台网关，
公网、证书、端口、内网穿透一次性全部不需要，代价是网关这一层得自己写。

复用了 SDK 里被验证过的部分（不重造）：
  * `QQClient.access_token()` —— 换票接口与缓存/提前刷新都在 SDK 里（client.py:62-77，读过源码）；
  * `Event` / `Context` —— 事件信封、消息正文、四类会话的回复分支都在 SDK 里（bot.py:24-78）；
  * `catalog.json` 的 `gateway_get`（GET /gateway「获取通用 WSS 接入点」）—— 域名和路径由官方目录给，
    不靠记忆硬编。

**本文件的网关协议没有对着官方文档逐字段核实过**（写它时这台机器没有 DNS，web 检索拿不到内容）。
2026-12-12 用真凭证连通过一次：接入点、op 码序列、心跳单位（平台给 41250 毫秒）、
READY 的字段清单都已实测，结论与实测表都在 `docs/QQBOT.md` §5；
**被动回复时效**与**断线事件是否补投**仍然没有依据，别把这里当文档读。
下面是按 QQ 开放平台网关与同类实现（Discord 风格网关）写的、并且**做了容错**的部分：
  op 10 HELLO / op 11 HEARTBEAT_ACK / op 12 RECONNECT / op 13 校验 /
  op 1 心跳（携带上次收到的 s）/ op 2 IDENTIFY（token+intents+shard）/ op 0 事件推送。
真机第一次连不上时按这个顺序看日志：
  ① 拿不到 token → appid/secret 错；② 连上就断 → intents 与后台勾选不一致；
  ③ IDENTIFY 后不返 READY → 机器人未上线或沙箱/生产域名用错。
逐条记录与判定口径写在 docs/QQBOT.md，验收清单在 TODO.md。

设计约束：
  * **一条事件都不许在事件循环里同步跑完**：一轮 RAG 要几十秒，
    直接 await 会把心跳挤掉 → 平台判定掉线。所以事件一律丢后台任务。
  * 心跳间隔来自 hello 帧，不写死（写死成"常见值"是最容易在换环境时炸的那类常量）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

from qqpybot.bot import MESSAGE_EVENTS, Context, Event
from qqpybot.client import QQClient
from websockets.asyncio.client import connect

from app.core.config import settings

logger = logging.getLogger("app.integrations.qq.gateway")

# 网关操作码。名字比数字好读，注释里留数字方便对着抓包看
OP_DISPATCH = 0        # 事件推送
OP_HEARTBEAT = 1       # 心跳（d = 上次收到的 s）
OP_IDENTIFY = 2        # 鉴权建会话
OP_HELLO = 10          # 网关握手，d.heartbeat_interval（单位不确定，见 _heartbeat_seconds）
OP_HEARTBEAT_ACK = 11  # 心跳回执
OP_RECONNECT = 12      # 要求重连
OP_VALIDATE = 13       # webhook 模式的 URL 校验，长连接不该收到

OnEvent = Callable[[Context], Awaitable[None]]


def _heartbeat_seconds(hello: dict[str, Any]) -> float:
    """从 hello 帧取心跳间隔，并容忍"毫秒/秒"两种单位

    这里刻意不写死常量：写死成 45 秒这类"常见值"，换一个环境（或平台调整间隔）
    就变成"每隔几分钟被踢一次"，而症状看起来像网络不稳，最难查。
    数值大于 1000 判定为毫秒；落在合理区间外就用兜底值并**打日志**（不静默）。
    """
    raw = hello.get("heartbeat_interval") or hello.get("interval")
    try:
        value = float(raw)  # type: ignore[arg-type]  # None/字符串都在下面兜，不做二次收窄
    except (TypeError, ValueError):
        logger.warning("QQ hello 帧里没有可用的 heartbeat_interval（d=%s），用兜底 41 秒", str(hello)[:200])
        return 41.0
    if value > 1000:  # 毫秒
        value /= 1000.0
    if not 1.0 <= value <= 300.0:
        logger.warning("QQ 心跳间隔异常 %.1fs，夹到 5~120s", value)
        value = min(120.0, max(5.0, value))
    return value


def _ready_identity(data: dict[str, Any]) -> tuple[str, str]:
    """从 READY 帧里挑出「机器人叫什么 / 平台给的会话版本」，只用于日志

    字段形状**已在 2026-12-12 用真凭证实测过**：READY 的 `d` 只有
    `session_id` / `shard` / `user` / `version` 四项 ——
    **没有 `application`**（原来这里按 `application.id` 取"所属应用"，
    实测下来永远是 "?"，白占一个排障字段，还让人误以为机器人身份没认出来）。
    所以第二格改成 `version`：它是平台侧的 API 版本，握手被拒时这一项有比对价值。

    取值一律放宽：任何一步拿不到都给 "?"，**绝不为记一行日志抛异常**（那会把连接搞挂）。
    """
    raw_user = data.get("user")
    user: dict[str, Any] = raw_user if isinstance(raw_user, dict) else {}
    bot_name = str(user.get("username") or user.get("id") or "?")
    version = str(data.get("version") or "?")
    return bot_name, version


class QQGateway:
    """单条长连接 + 自动重连。同一进程只应有一个实例（多连会重复收到同一事件）"""

    def __init__(
        self,
        api: QQClient,
        on_event: OnEvent,
        *,
        intents: int | None = None,
        on_state: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.api = api
        self.on_event = on_event
        self.intents = settings.QQ_BOT_INTENT if intents is None else int(intents)
        self.on_state = on_state
        self._stop = asyncio.Event()
        self._seq: int | None = None
        self._session_id = ""
        self._last_ack = time.monotonic()
        self._connected = False
        self._unknown_ops: set[int] = set()  # 同一未知 op 只告警一次，别刷屏
        # 在跑的消息处理任务。**实例属性而不是类属性**：
        # 类级可变对象会被所有实例共享，测试里同时起两个网关就会互相看到对方的任务
        self._tasks: set[asyncio.Task] = set()
        self._seen_event_ids: dict[str, float] = {}

    # ---------------- 对外状态 ----------------
    @property
    def connected(self) -> bool:
        return self._connected

    def stop(self) -> None:
        self._stop_requested = True
        self._stop.set()

    def _publish(self, **kw: Any) -> None:
        if self.on_state is None:
            return
        payload = {
            "connected": self._connected,
            "session_id": self._session_id,
            "intents": self.intents,
            "last_ack_age": round(time.monotonic() - self._last_ack, 1),
            **kw,
        }
        try:
            self.on_state(payload)
        except Exception:  # noqa: BLE001 - 观测回调不许把连接本身搞挂
            logger.debug("QQ 状态回调失败", exc_info=True)

    # ---------------- 主循环 ----------------
    async def run_forever(self) -> None:
        """断线重连，指数退避 + 抖动（避免同时恢复时一起冲击网关）"""
        attempt = 0
        while not self._stop.is_set():
            try:
                await self._run_once()
                attempt = 0  # 正常结束（收到 RECONNECT 后重新走握手）才算恢复
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 网关抖动是常态，不许冒泡到主任务
                self._connected = False
                self._publish(phase="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
                attempt += 1
                logger.warning("QQ 长连接断开（第 %s 次）：%s: %s", attempt, type(exc).__name__, str(exc)[:200])
            if self._stop.is_set():
                break
            base = min(float(settings.QQ_BOT_RECONNECT_MAX_SECONDS), 2.0 ** min(attempt, 6))
            delay = base + random.uniform(0, base * 0.25)
            logger.info("QQ 长连接 %.1fs 后重连", delay)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                continue

    async def _gateway_url(self) -> str:
        """取 wss 地址。优先 REST GET /gateway（路径来自 SDK 的官方目录，不靠记忆硬编）"""
        try:
            info = await self.api.call("gateway_get")
        except Exception as exc:  # noqa: BLE001 - 换域名/改版时这条最可能先失败
            logger.warning("GET /gateway 失败，改用推导地址：%s", str(exc)[:160])
            info = None
        url = ""
        if isinstance(info, dict):
            url = str(info.get("url") or info.get("wss") or "")
        if not url.startswith("wss://"):
            # 兜底：SDK 的 REST base 把 https 换成 wss。这是**推导**，不是文档值，
            # 所以只在接口没返回可用地址时才用它（真用了会在日志里留一条）
            # QQClient 没暴露 base 的公开属性，只能取私有成员：
            # 这一路只在 REST 没给出可用地址时才走，且紧跟着会打一条 warning 留痕
            url = self.api._base.replace("https://", "wss://").rstrip("/") + "/"
            logger.warning("使用推导出的网关地址 %s（若握手失败请核对开放平台文档）", url)
        return url

    async def _run_once(self) -> None:
        url = await self._gateway_url()
        logger.info("连接 QQ 网关 %s intents=%s sandbox=%s", url, self.intents, settings.QQ_BOT_SANDBOX)
        async with connect(
            url,
            max_size=2 * 1024 * 1024,
            close_timeout=5,
            open_timeout=settings.QQ_BOT_CONNECT_TIMEOUT,
            # 平台自己在 op=1 上做心跳，再用 websocket 层的 ping 会变成两套心跳互相干扰
            ping_interval=None,
        ) as ws:
            self._seq = None
            self._session_id = ""
            hb_task: asyncio.Task | None = None
            try:
                while not self._stop.is_set():
                    raw = await asyncio.wait_for(ws.recv(), timeout=settings.QQ_BOT_RECV_TIMEOUT)
                    payload = _json_object(raw)
                    if payload is None:
                        continue
                    op = payload.get("op")
                    data = payload.get("d")
                    name = payload.get("t")
                    if isinstance(payload.get("s"), int):
                        self._seq = payload["s"]

                    if op == OP_HELLO:
                        interval = _heartbeat_seconds(data if isinstance(data, dict) else {})
                        await self._identify(ws, payload)
                        hb_task = asyncio.create_task(self._heartbeat(ws, interval), name="qq-heartbeat")
                        continue
                    if op == OP_HEARTBEAT_ACK:
                        self._last_ack = time.monotonic()
                        continue
                    if op == OP_RECONNECT:
                        logger.info("QQ 网关要求重连（op=12）")
                        break
                    if op == OP_VALIDATE:
                        # webhook 模式的 URL 校验，长连接里出现说明后台配置成了回调模式
                        logger.warning("收到 op=13（webhook 校验）：开放平台的接收方式请选**长连接**")
                        continue
                    if op == OP_DISPATCH:
                        await self._dispatch(name, data, payload)
                        continue
                    if op not in self._unknown_ops:
                        self._unknown_ops.add(op if op is not None else -1)
                        logger.warning("QQ 网关未知操作码 op=%s t=%s", op, name)
            finally:
                if hb_task is not None:
                    hb_task.cancel()
                was = self._connected
                self._connected = False
                if was:
                    self._publish(phase="disconnected")
                    logger.info("QQ 长连接已关闭 session=%s", self._session_id or "-")

    async def _identify(self, ws, hello: dict[str, Any]) -> None:
        token = await self.api.access_token()
        await ws.send(
            json.dumps(
                {
                    "op": OP_IDENTIFY,
                    "d": {
                        "token": f"QQBot {token}",
                        "intents": self.intents,
                        "shard": [0, 1],
                        "properties": {"os": "linux", "platform": "python", "bot": "knowledge_base"},
                    },
                },
                ensure_ascii=False,
            )
        )
        logger.info(
            "已发送 IDENTIFY（token 长度 %s，properties 含实例标识 pid=%s；"
            "若后台填的机器人与本进程不是同一个，握手会被拒）",
            len(token),
            os.getpid(),
        )

    async def _heartbeat(self, ws, interval: float) -> None:
        """心跳循环。jitter 0.1 是这类网关的常见做法，避免整点齐发

        真死了的信号是"连续两个周期没收到 ACK"，这时主动断开重连，
        而不是继续挂着一条永远不会恢复的连接（症状是"机器人看起来在线但不理人"）。
        """
        try:
            while not self._stop.is_set():
                await asyncio.sleep(interval * (0.9 + random.random() * 0.2))
                if self._stop.is_set():
                    break
                if time.monotonic() - self._last_ack > interval * 2.5:
                    logger.warning("QQ 心跳连续 %.0fs 无回执，主动重连", time.monotonic() - self._last_ack)
                    await ws.close(code=4000, reason="heartbeat timeout")
                    return
                await ws.send(json.dumps({"op": OP_HEARTBEAT, "d": self._seq}))
        except asyncio.CancelledError:
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("QQ 心跳任务退出：%s: %s", type(exc).__name__, str(exc)[:160])

    async def _dispatch(self, name: Any, data: Any, payload: dict[str, Any]) -> None:
        if name == "READY":
            self._connected = True
            if isinstance(data, dict):
                self._session_id = str(data.get("session_id") or "")
                bot_name, version = _ready_identity(data)
                logger.info(
                    "QQ 长连接就绪 session=%s 机器人=%s 平台版本=%s（READY 已实测，无 application 字段）",
                    self._session_id or "-", bot_name, version,
                )
            self._publish(phase="ready")
            return
        if name == "RESUMED":
            self._connected = True
            logger.info("QQ 长连接已恢复（RESUMED）")
            self._publish(phase="resumed")
            return
        if not isinstance(name, str) or not isinstance(data, dict):
            return

        event_id = payload.get("id")
        if not self._not_duplicate(str(event_id or ""), name):
            logger.debug("QQ 重复投递 %s id=%s，忽略", name, event_id)
            return

        event = Event(name, data, str(event_id) if event_id else None)
        # 非消息事件（群增删、成员变化等）只记一行，别让它进业务：
        # 这些事件的 d 里没有 content，喂给处理器只会制造 traceback
        if name not in MESSAGE_EVENTS:
            logger.debug("QQ 事件 %s（未处理）", name)
            self._publish(phase="event-ignored", event=name)
            return
        self._publish(phase="event", event=name)

        # 关键：**不 await**。一轮 RAG 几十秒，同步等会把心跳挤掉
        task = asyncio.create_task(self._safe_handle(Context(event, self.api)), name=f"qq-{name}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _safe_handle(self, context: Context) -> None:
        try:
            await self.on_event(context)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 单条消息失败不许带崩连接
            logger.exception("处理 QQ 消息失败 event=%s", context.event.type)

    def _not_duplicate(self, event_id: str, name: str) -> bool:
        """重复投递拦截：webhook 模式下 SDK 自己有这套（600s/4096 条 LRU），
        长连接是另一条入口，所以这道闸必须自己补上 ——
        否则同一条 @消息 会生成两份答案、烧两份 token"""
        if not event_id:
            return True
        now = time.monotonic()
        for key, stamp in list(self._seen_event_ids.items()):
            if stamp < now - 600:
                self._seen_event_ids.pop(key, None)
        key = f"{name}:{event_id}"
        if key in self._seen_event_ids:
            return False
        self._seen_event_ids[key] = now
        if len(self._seen_event_ids) > 4096:
            self._seen_event_ids.pop(next(iter(self._seen_event_ids)), None)
        return True


def _json_object(raw: Any) -> dict[str, Any] | None:
    """帧内容 -> dict。非法 JSON / 非对象一律丢弃（外部输入，不是故障）"""
    if isinstance(raw, bytes | bytearray):
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        logger.debug("QQ 网关返回无法解析的帧：%s", raw[:200])
        return None
    return payload if isinstance(payload, dict) else None
