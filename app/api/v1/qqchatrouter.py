"""QQ 机器人车道接口（3 条业务 + 2 条运维）

和别的 router 不一样，这里**没有收消息的接口**：
收消息走 WebSocket 长连接（app/integrations/qq/gateway.py），
不是 HTTP 端点 —— 本项目没有公网 HTTPS，webhook 回调模式的前提不成立。

这 5 条接口管的是"人怎么接进来、车道怎么开关"：
    POST   /qqchat/bind-code            签发绑定码（给网页用，码只出现一次）
    GET    /qqchat/status               车道状态 + 我绑了哪些号
    DELETE /qqchat/bindings/{id}        解绑（按主键，前端不需要知道 openid 全串）
    POST   /qqchat/gateway/start        手动拉起长连接（管理员）
    POST   /qqchat/gateway/stop         手动停掉长连接（管理员）

为什么 start/stop 要开成接口而不是只靠 .env：
    QQ_BOT_START_ON_BOOT 默认 False（填完凭证就自动上线=替别人烧钱）。
    真机调试时要反复开关，改 .env + 重启 uvicorn 一轮要几十秒，
    一个按钮够了。它只影响本进程，重启后回到配置值 —— 这点在返回里写清楚。
"""

import logging

from fastapi import APIRouter

from app.api.deps import DB, AdminUser, CurrentUser
from app.core.config import settings
from app.core.exceptions import BusinessError, NotFoundError, ParamError
from app.db.crud import qq_crud
from app.integrations.qq import binding, bridge
from app.schemas.common import ApiResponse
from app.schemas.qqchat import QqBindCodeOut, QqStatusOut, QqUnbindOut

router = APIRouter(prefix="/qqchat", tags=["QQ bot"])

logger = logging.getLogger("app.api.qqchat")


@router.post("/bind-code", response_model=ApiResponse[QqBindCodeOut], summary="签发 QQ 绑定码")
async def create_bind_code(current_user: CurrentUser, db: DB):
    """给当前登录用户签发一个 6 位绑定码，用户把它发给机器人即完成绑定

    为什么不让用户自己填 openid（更常见的做法）：普通用户看不到自己的 openid，
    它只出现在机器人日志里。「把码发给机器人」零认知成本，
    而且天然证明**操作网页的人和发消息的人是同一个人** —— 这正是绑定要验的东西。

    码只在这一次返回里出现：库里存的是 bcrypt（6 位数字只有 10^6 种可能，
    存 sha256 等于没存），所以**没有"再显示一次"的接口**，过期只能重新签发。
    """
    if not settings.QQ_BOT_ENABLED:
        # 车道整体没开时直接说清楚，免得用户在网页拿到码、发给机器人却石沉大海
        raise BusinessError("QQ 机器人车道未启用（QQ_BOT_ENABLED=False），绑定码暂时用不上", status=503)

    result = await binding.issue_code(current_user.id, db)
    if result.get("failed"):
        raise BusinessError("绑定码签发失败，请刷新后重试")

    logger.info("已签发 QQ 绑定码 user=%s 有效至 %s", current_user.id, result["expires_at"])
    out = QqBindCodeOut(
        code=result["code"],
        expires_in=result["expires_in"],
        expires_at=result["expires_at"],
        how_to_use="/bind " + result["code"],
    )
    return ApiResponse.ok(out, msg="绑定码已生成，请在 %s 分钟内发给机器人" % (result["expires_in"] // 60))


@router.get("/status", response_model=ApiResponse[QqStatusOut], summary="QQ 车道状态（含我的绑定列表）")
async def get_status(current_user: CurrentUser, db: DB):
    """连接活着没、我绑了哪些号、车道卡在哪

    `block_reason` 是给运维看的：机器人不回话是最难自查的故障，
    与其让人猜，不如把「QQ_BOT_ENABLED=False」这种原因直接写进返回体。
    """
    snap = bridge.snapshot()
    mine = await binding.status_of(current_user.id, db)
    data = QqStatusOut(**{**snap, **mine})
    return ApiResponse.ok(data, msg="车道已连接" if snap["connected"] else "车道未连接")


@router.delete("/bindings/{binding_id}", response_model=ApiResponse[QqUnbindOut], summary="解除一个 QQ 号绑定")
async def delete_binding(
    binding_id: str,
    current_user: CurrentUser,
    db: DB,
):
    """按主键解绑。**双条件 (id, user_id)**：只给 id 就能拆别人的绑定，那是劫持

    为什么用主键而不是 openid：前端拿到的是掩码后的 openid（防复制），
    它手里只有 binding_id。让前端传 openid 等于逼接口返回全串，
    而全串出现在网页/日志里就有被别人拿去撞绑定流程的风险。
    """
    # 先取回来源再删：解绑之后要说"这个号还能不能直接问"，取决于它当初是怎么绑上的
    row = await qq_crud.get_binding_by_id(binding_id, current_user.id, db)
    if row is None:
        # 不区分"不存在"和"不是你的"：否则这个接口变成绑定 id 枚举机
        raise NotFoundError("这条绑定不存在，或者已经解绑过了")
    mode = await binding.unbind(row.openid, current_user.id, db)
    if mode == "none":
        # 取到行却删不掉 = 并发窗口里被别处删了。口径与上面一致：不暴露原因
        raise NotFoundError("这条绑定不存在，或者已经解绑过了")

    remaining = await qq_crud.list_bindings(current_user.id, db)
    logger.info("已解除 QQ 绑定 id=%s user=%s 来源=%s 剩余=%s", binding_id, current_user.id, mode, len(remaining))
    # 接口是登录用户自己点的，返回体必须说实话：白名单自动登记那行删了下轮会重建；
    # 用码绑的那行删了，只要号还在白名单，照样以车主身份读到全部库
    still = binding.whitelist_still_allows(row.openid)
    if mode == "whitelist":
        msg = ("这条绑定是白名单自动登记的，删除后下一句提问会重新登记回来（等于没解绑）。"
               "要真停掉请在服务端把它从 QQ_BOT_ADMIN_IDS 去掉")
    elif still:
        msg = ("已删除绑定记录，但这个号仍在白名单里：它会回落到车主账号继续提问。"
               "要真拦住请把它从 QQ_BOT_ADMIN_IDS 去掉，或打开 QQ_BOT_REQUIRE_BINDING")
    else:
        msg = "已解除绑定，这个号需要重新用绑定码才能提问"
    return ApiResponse.ok(QqUnbindOut(unbound=True, remaining=len(remaining), origin=mode, still_allowed=still),
        msg=msg,
    )


@router.post("/gateway/start", response_model=ApiResponse[dict], summary="手动拉起长连接（管理员）")
async def start_gateway(user: AdminUser):
    """填完 .env 之后不必重启服务就能试连

    为什么要开成接口而不是只靠 QQ_BOT_START_ON_BOOT：真机调试要反复开关，
    改 .env + 重启 uvicorn 一轮几十秒。它**只影响当前进程**，
    重启后回到配置值 —— 这点写进返回体，免得有人以为改好了配置。

    不抛异常：start() 自己返回 (bool, 说明)，把原因原样带出去更好排查。
    """
    started, detail = await bridge.start()
    if not started:
        raise ParamError("长连接没能启动：" + detail)
    return ApiResponse.ok(bridge.snapshot(), msg=detail)


@router.post("/gateway/stop", response_model=ApiResponse[dict], summary="停掉长连接（管理员）")
async def stop_gateway(user: AdminUser):
    """紧急关停用。停止后不再收新消息，**已经在跑的那一轮**会把答案落库但可能发不出去

    没连过时返回 200 + running=False，而不是 4xx：这个接口是**幂等**的
    （幂等键 = 长连接资源本身），对已经停下的东西再说一次"停"不是调用方的错误，
    运维脚本里"先停再启"不该因此断链。
    """
    await bridge.stop()
    snap = bridge.snapshot()
    if not snap["was_connected"]:
        logger.info("管理员 %s 请求停止 QQ 长连接（本来就没在跑）", user.username)
        return ApiResponse.ok(snap, msg="本来就没有在跑长连接（已确保停止）")
    logger.info("管理员 %s 手动停止了 QQ 长连接", user.username)
    return ApiResponse.ok(bridge.snapshot(), msg="长连接已停止（重启服务后会按 QQ_BOT_START_ON_BOOT 决定要不要再连）")
