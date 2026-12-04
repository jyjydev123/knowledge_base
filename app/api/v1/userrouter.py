"""用户路由

所有接口统一返回 {"status": ..., "msg": ..., "data": ...} 结构
（data 的具体类型由 response_model=ApiResponse[...] 决定，Swagger 里能直接看到）。

失败时的处理方式:
    路由里直接 raise NotFoundError / ConflictError / UnauthorizedError ...，
    app/main.py 的异常处理器会把它们转成同样的格式，无需每个接口手写。

例外：`/forgot_password` 与 `/reset_password/verify` 是**匿名**接口（用户正登不进去才用它们），
不带 Authorization，也**不能**因为"查不到账号"就报 404/401 —— 那会变成账号枚举机。
两条接口的失败/不存在都收敛成同一句提示，见 app/services/password_reset.py
（忘记密码走的是 6 位数字验证码，不是长令牌链接：短码必须 bcrypt + 限尝试次数）。
"""

import logging
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Query, Request
from starlette.concurrency import run_in_threadpool

from app.api.deps import DB, AdminUser, CurrentToken, CurrentUser, ResetAccount
from app.core.config import settings
from app.core.exceptions import ConflictError, ParamError, UnauthorizedError
from app.core.security import (
    create_access_token,
    get_password_hash,
    token_expire_datetime,
    verify_password,
)
from app.db.crud import token_crud, user_crud
from app.db.models import UserRole
from app.rag.memory.store import get_long_term_memory
from app.schemas.common import ApiResponse, PageData, PageParams
from app.schemas.user_schemas import (
    AccountDelete,
    ForgotPasswordRequest,
    PasswordChange,
    PasswordResetConfirm,
    TokenResponse,
    UserCreate,
    UserLogin,
    UserResponse,
    UserUpdate,
)
from app.services import password_reset, user_cache

logger = logging.getLogger("app.api.user")

router = APIRouter(
    prefix="/user",
    tags=["users"],
)


@router.post(
    "/register",
    response_model=ApiResponse[UserResponse],
    summary="用户注册",
)
async def register_user(payload: UserCreate, db: DB):
    """注册新用户：用户名、邮箱都唯一，密码只存 bcrypt 哈希

    权限引导：用户名命中 .env 的 ADMIN_USERNAMES 时 role 直接给 admin，
    这样第一个管理员不用手工改库；之后的权限判断一律看 users.role。
    """
    if await user_crud.is_username_taken(payload.username, db):
        raise ConflictError(f"用户名 {payload.username} 已被注册")
    if await user_crud.is_email_taken(payload.email, db):
        raise ConflictError("该邮箱已被注册")

    role = UserRole.ADMIN if payload.username in settings.admin_usernames else UserRole.USER
    user = await user_crud.create_user(payload, get_password_hash(payload.password), db, role=role)
    if user is None:  # 并发注册撞了唯一索引
        raise ConflictError("用户名或邮箱已被注册，请更换后重试")

    return ApiResponse.ok(UserResponse.model_validate(user), msg="注册成功")


@router.post("/login", response_model=ApiResponse[TokenResponse], summary="用户登录")
async def login_user(payload: UserLogin, request: Request, db: DB):
    """登录：account 支持用户名或邮箱，成功后签发 JWT 并落库（便于退出登录）"""
    # account 在 UserLogin 里是 str|None（也可以只传 username），_resolve_account 校验器
    # 会把它补成非空，但类型上仍是 Optional —— 这里显式兜一次：拿不到就查空串，
    # 下面 `user is None` 那分支照样返回同一个 401，不暴露账号是否存在
    account = payload.account or payload.username or ""
    user = await user_crud.get_user_by_account(account, db)
    # 用户不存在和密码错误返回同一个提示，避免暴露账号是否存在
    if user is None or not verify_password(payload.password, user.hashed_password):
        raise UnauthorizedError("用户名或密码错误")

    expires_delta = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    token = create_access_token(user.id, expires_delta)
    client_ip = request.client.host if request.client else None
    await token_crud.save_token(
        token,
        user.id,
        token_expire_datetime(expires_delta),
        db,
        client_ip=client_ip,
        user_agent=request.headers.get("user-agent"),
    )
    await user_crud.touch_last_login(user, db)
    # last_login_at 变了 → 键必须失效，否则 /user/info 会显示上上次的登录时间
    await user_cache.invalidate(user.id)

    data = TokenResponse(
        access_token=token,
        token_type="bearer",
        expires_in=int(expires_delta.total_seconds()),
        user=UserResponse.model_validate(user),
    )
    return ApiResponse.ok(data, msg="登录成功")


@router.get("/info", response_model=ApiResponse[UserResponse], summary="获取用户信息")
async def get_user_info(current_user: CurrentUser):
    """查询当前登录用户的信息（只读车道：这条允许命中 Redis 缓存）

    用户身份完全由 get_current_user 从 Authorization 头解析出来，
    所以这里不需要（也不接受）user_id 参数 —— 传了也只会返回自己的信息，
    避免变成越权入口。查别人请走管理员接口 GET /user/list。
    """
    return ApiResponse.ok(UserResponse.model_validate(current_user), msg="获取成功")


@router.post("/logout", response_model=ApiResponse[None], summary="退出登录")
async def logout_user(
    current_user: CurrentUser,
    token: CurrentToken,
    db: DB,
):
    """退出登录：把当前 JWT 从 token 表删掉，之后再拿它请求就会 401"""
    await token_crud.revoke_token(token, db)
    # 刻意**不**删用户缓存：缓存里没有 token 状态，吊销与否每次都在 tokens 表判。
    # 这里要是也去删一把，就等于暗示"登出靠缓存生效"，那是错的因果。
    return ApiResponse.ok(msg="已退出登录")


@router.post("/update", response_model=ApiResponse[UserResponse], summary="修改用户资料")
async def update_user_info(payload: UserUpdate, current_user: CurrentUser, db: DB):
    """修改用户名 / 邮箱，只更新传了的字段"""
    if not payload.model_dump(exclude_unset=True):
        raise ParamError("没有需要更新的内容")

    if payload.username and payload.username != current_user.username:
        if await user_crud.is_username_taken(payload.username, db, exclude_id=current_user.id):
            raise ConflictError(f"用户名 {payload.username} 已被占用")
    if payload.email and payload.email != current_user.email:
        if await user_crud.is_email_taken(payload.email, db, exclude_id=current_user.id):
            raise ConflictError("该邮箱已被占用")

    # 写车道：current_user 有可能是缓存里的 transient 实例，直接改它等于改了个影子
    # （属性变了、commit 什么都没写、接口还返回 200 —— 这类 bug 只能靠"改之前回源"根治）
    user = await user_cache.load_for_write(current_user.id, db)
    if user is None:
        raise UnauthorizedError("账号不存在或已注销，请重新登录")

    user = await user_crud.update_user(user, payload, db)
    if user is None:
        raise ConflictError("用户名或邮箱已被占用，请更换后重试")

    # 旁路缓存的固定顺序：**先落库，再删键**（不是先更新缓存，也不是落库后写缓存）
    await user_cache.invalidate(user.id)
    return ApiResponse.ok(UserResponse.model_validate(user), msg="修改成功")


@router.post("/reset_password", response_model=ApiResponse[None], summary="修改密码")
async def reset_password(payload: PasswordChange, current_user: CurrentUser, db: DB):
    """改密码：需要校验原密码，改完后所有端上的 token 全部失效，需重新登录"""
    user = await user_cache.load_for_write(current_user.id, db)
    if user is None:
        raise UnauthorizedError("账号不存在或已注销，请重新登录")

    # hashed_password **不在缓存里**（密码哈希不进任何外部存储），所以验原密码必须回源
    if not verify_password(payload.old_password, user.hashed_password):
        raise UnauthorizedError("原密码不正确")

    await user_crud.set_password(user, get_password_hash(payload.new_password), db)
    revoked = await token_crud.revoke_all_user_tokens(user.id, db)
    await user_cache.invalidate(user.id)

    return ApiResponse.ok(msg=f"密码修改成功，请重新登录（已失效 token 数: {revoked}）")


@router.post(
    "/forgot_password",
    response_model=ApiResponse[None],
    summary="忘记密码：申请重置链接（匿名）",
)
async def forgot_password(
    payload: ForgotPasswordRequest,
    request: Request,
    db: DB,
    account: ResetAccount,
):
    """申请一个一次性密码重置**验证码**（TODO.md §6.1）

    **账号存在与否，响应完全一样**（200 + 同一句话）。这条接口是匿名的，
    只要它能区分"有/没有这个账号"，就变成了一台账号枚举机 —— 用户名 + 邮箱都是唯一索引，
    撞库成本几乎为零。所以：查不到 → 不发码但照样回成功；禁用/注销的账号同样回成功。

    验证码送到哪儿由 `RESET_DELIVERY` 决定：console=服务端日志（本机自测就抄日志）/
    file=var/reset/ 明文文件 / smtp=邮件。码本身**绝不出现在响应里**——否则任何人
    POST 一个账号就能拿到改密码的凭证，这条车道当场归零。
    申请太频繁返回 429（同账号冷却查库判定，同 IP 计数走 Redis；没 Redis 时只有前者生效）。
    """
    client_ip = request.client.host if request.client else None
    msg = await password_reset.send_code(payload.account, db, user=account, client_ip=client_ip)
    return ApiResponse.ok(msg=msg)


@router.post(
    "/reset_password/verify",
    response_model=ApiResponse[None],
    summary="忘记密码：用验证码设新密码（匿名）",
)
async def verify_password_reset(
    payload: PasswordResetConfirm,
    db: DB,
    account: ResetAccount,
):
    """凭 account + 验证码设新密码。没这个账号 / 码错 / 已过期 → 同一句「验证码无效或已过期」

    成功后做四件事（顺序在服务层，见 app/services/password_reset.py:verify_and_reset）：
    作废本码 → 改哈希 → 作废该账号其余未用的码 → 吊销全部 access token + 删用户缓存。
    最后那步是现成的：`get_current_user` 每次都在 tokens 表里验凭证且**永不进缓存**，
    所以删行 = 所有端立刻 401，不需要新机制。

    ⚠️ 响应里不说"还剩几次机会"：那种提示只在账号存在时才会出现，等于给枚举机递把手。
    """
    user, revoked = await password_reset.verify_and_reset(
        payload.account, payload.code, payload.new_password, db, user=account
    )
    return ApiResponse.ok(msg=f"密码已重置，请用新密码登录（已下线 {revoked} 个登录端）：{user.username}")


async def _clear_long_term_memory(user_id: str) -> int:
    """注销时清掉这个人的长期记忆，best-effort，**绝不让注销失败**

    为什么非要不 catch-all：用户行此刻已经提交了，抛错回不去（"注销失败"但密码已废、
    token 已吊销 = 半死状态比留几条孤儿记忆更糟）。记忆后端是同步的（连 PG / 读 JSONL），
    丢线程池跑，别占事件循环 —— 和 app/rag/chat.py 里的车道保持一致。

    为什么要显式清：**外键级联管不到它**。pgvector 车道只按 `cmetadata->>'user_id'` 关联
    （langchain 建的表到 users 没有外键），local 车道是 `var/memory/local/{user_id}.jsonl`。
    不写这一段就是"人注销了、库里还留着这个人的原话"。2026-11-28 实测确实漏过：
    删掉临时账号后 `long_term_memory` 里那条向量还在。
    磁盘原件不在这里处理 —— 用户行没了它就是孤儿，那是 `scripts/prune_data.py` 的活。
    """
    try:
        return await run_in_threadpool(get_long_term_memory().clear_user, user_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("注销账号：长期记忆清理失败 user_id=%s 原因=%s（账号已删除，不影响注销）", user_id, exc)
        return -1


@router.post("/delete", response_model=ApiResponse[None], summary="注销账号")
async def delete_user(payload: AccountDelete, current_user: CurrentUser, db: DB):
    """注销账号：需要密码确认，关联的 token / documents 由外键级联删除，长期记忆显式清理"""
    user = await user_cache.load_for_write(current_user.id, db)
    if user is None:
        raise UnauthorizedError("账号不存在或已注销，请重新登录")

    if not verify_password(payload.password, user.hashed_password):
        raise UnauthorizedError("密码不正确，无法注销账号")

    user_id = str(user.id)   # 删除之后再取属性拿到的是过期实例，先存下来
    if not await user_crud.delete_user(user, db):
        raise ConflictError("账号注销失败，请稍后重试")

    # 注销是硬删。键必须删掉：缓存不该依赖"token 级联删除反正会挡住"这种间接正确性
    await user_cache.invalidate(user_id)

    cleared = await _clear_long_term_memory(user_id)
    if cleared > 0:
        logger.info("注销账号：同时清掉 %s 条长期记忆 user_id=%s", cleared, user_id)

    return ApiResponse.ok(msg="账号已注销")


@router.get(
    "/list",
    response_model=ApiResponse[PageData[UserResponse]],
    summary="分页查询用户列表（管理员）",
)
async def list_users(
    db: DB,
    admin: AdminUser,
    page: Annotated[int, Query(ge=1, description="页码，从1开始")] = 1,
    size: Annotated[int, Query(ge=1, le=100, description="每页条数，最大100")] = 20,
):
    """管理员接口：分页查看用户，只返回 id/用户名/邮箱/创建时间"""
    params = PageParams(page=page, size=size)
    users, total = await user_crud.list_users(db, params.offset, params.limit)
    data = PageData(
        items=[UserResponse.model_validate(u) for u in users],
        total=total,
        page=params.page,
        size=params.size,
    )
    return ApiResponse.ok(data, msg="获取成功")
