"""QQ 机器人车道的出参模型

这里没有入参模型：入站的是 QQ 推来的事件，形状由平台决定，
验签与解析都在 app/integrations/qq/gateway.py，不该由我们约束它。

一条容易踩的规矩：路由里用 ** 解包构造模型时，模型里没定义的键会被
pydantic 静默丢掉（不报错也不警告），症状是接口少返回字段却查不出原因。
所以 bridge.snapshot() 与 binding.status_of() 加了键，这里必须同步加。
"""

from datetime import datetime

from pydantic import BaseModel, Field


class QqBindCodeOut(BaseModel):
    """签发绑定码。**码只在这次返回里出现**：库里存的是 bcrypt，之后查不回来

    所以刻意没有「重新显示绑定码」的接口 —— 过期只能重新签发。
    """

    code: str = Field(description="绑定码，原样发给机器人即可")
    expires_in: int = Field(default=0, description="有效期秒数，前端拿来算倒计时")
    expires_at: str = Field(default="", description="过期时间 ISO8601")
    how_to_use: str = Field(default="", description="原样发给机器人的那句话")


class QqBindingOut(BaseModel):
    """一个已绑定的 QQ 号。openid 只回头尾掩码，不给全串

    为什么给掩码还要给 id：解绑必须有个能定位记录的键。用 openid 当键就逼接口
    返回全串，而全串出现在网页/日志里等于把「可被拿去撞绑定流程的标识」公开；
    id 是随机 UUID，泄漏了也没用（解绑还要求 user_id 匹配）。
    """

    id: str = Field(description="解绑要用它，不是 openid 全串")
    openid_masked: str
    channel: str = Field(description="当初从哪类会话绑的：c2c / group / guild")
    nickname: str | None = None
    session_id: str | None = Field(default=None, description="这条车道复用的会话")
    last_seen_at: datetime | None = Field(default=None, description="这个号最后一次说话")
    created_at: datetime | None = None


class QqStatusOut(BaseModel):
    """车道状态：给网页和运维看，**不含任何凭证**（app_secret / token 一律不外泄）"""

    # —— 来自 bridge.snapshot()：进程内的连接状态 ——
    enabled: bool
    running: bool
    connected: bool
    gateway_session_id: str = ""
    intents: int = Field(default=0, description="订阅的意图位，必须与开放平台后台勾选一致")
    sandbox: bool = False
    discovery: bool = Field(default=False, description='发现模式：把发送者自己的 openid 回给他（用完请关）')
    allowed_openids: int = Field(default=0, description="白名单里的 QQ 号数量")
    received: int = 0
    answered: int = 0
    rejected: int = Field(default=0, description="白名单/身份/限流挡掉的条数")
    ignored: int = Field(default=0, description="群里没 @机器人 的闲聊，主动不说话（不算故障）")
    was_connected: bool = Field(default=False, description="本次 stop() 之前是否连着（运维接口的措辞要用它）")
    last_event: str = ""
    last_error: str = ""
    last_reply_error: str = ""
    uptime_seconds: float = 0
    block_reason: str = Field(default="", description="跑不起来的原因，空=可以跑")
    # —— 来自 binding.status_of()：这个账号自己的绑定情况 ——
    bindings: list[QqBindingOut] = Field(default_factory=list)
    code_active: bool = Field(default=False, description="手里还有没用掉也没过期的码")
    code_expires_at: str | None = None
    ttl_minutes: int = 0
    lane_block_reason: str = ""


class QqUnbindOut(BaseModel):
    unbound: bool
    remaining: int = Field(description="该账号还绑着几个号")
    origin: str = Field(description="这行当初怎么来的：code=绑定码，whitelist=白名单自动登记")
    still_allowed: bool = Field(description="删完之后这个号是否仍能提问（还在白名单=能）")
