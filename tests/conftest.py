"""pytest 公共 fixture

测试不依赖真实的 PostgreSQL：每个用例一个临时文件 SQLite。
（主键在 Python 端就生成 uuid，见 app/db/models.py，所以换库不用改代码）
"""

import asyncio
import os

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("SECRET_KEY", "test-secret-key")
os.environ.setdefault("ADMIN_USERNAMES", "admin")
os.environ.setdefault("SQL_ECHO", "False")
# 测试车道**不往仓库的 logs/ 写文件**：跑一次全量会往里塞几万行噪声（和 data/ 里那些孤儿目录
# 一样的下场）。日志层的文件行为在 tests/test_logging_conf.py 里用 tmp_path 显式测。
os.environ.setdefault("LOG_TO_FILE", "False")
# 上传接口默认会丢一个后台解析任务，而测试里全局引擎是**没建表的内存库**：
# 任务跑了只会制造 "no such table" 噪声。索引逻辑用 process_document(session=...) 直接测。
os.environ.setdefault("DOCUMENT_INDEX_ON_UPLOAD", "False")
# 测试车道**不许把原件写进仓库的 data/**。上传那几组用例走的是真路径规则
# （settings.DATA_DIR 默认 "data"），文件真写到工作区，而库是跑完就丢的临时 SQLite ——
# 于是每跑一次全量 data/ 下就多几十个 data/{uuid}/{uuid}/* 孤儿（2026-11-28 实测一轮 15 个，
# 详见 README「为什么 data/ 会莫名多出一堆 uuid 目录」）。现在整棵树挪到 data/test-run， 
# 会话结束由 _cleanup_scratch_dirs 连根删掉：data/ 重新只装用户真的上传过的原件。
# 用 setdefault：外部（CI/本地）显式指定就听外部的，下面那个清理也有护栏，不会误删真目录。
os.environ.setdefault("DATA_DIR", "data/test-run")
# 同理：local 记忆车道的 JSONL 以前直接写进 var/memory/local/，跑完留一地 uuid 文件
os.environ.setdefault("MEMORY_DIR", "var/test-memory")
# 同理：回答导出（md/docx/pdf）会往 var/exports 写真文件，测试跑完必须连根清掉，
# 否则 var/exports 会变成第二个「莫名多出一堆 uuid 目录」的地方。
os.environ.setdefault("EXPORT_DIR", "var/test-exports")
# 长期记忆的业务默认已经是 pgvector（唯一生产车道），但测试连的是临时 SQLite：
# 走 pgvector 只会在第一次读写时撞一次"连不上"然后降级成不记，断言全是空，
# 那等于把 68 条记忆用例变成"什么也没测"。所以测试车道显式钉在离线 self-test 后端 local。
# （store.py 里"pgvector 连不上不再自动退 local"这条规矩，正是为了让这种选择必须是显式的）
os.environ.setdefault("MEMORY_BACKEND", "local")
# 测试车道**永远不碰真 Redis**（本机可能装着 redis、也可能没装；CI 机器上更是随机）。
# 缓存的行为用假客户端在 tests/test_cache_user.py 里显式测，
# 而 /health 之类的用例必须保持确定性 —— 一个靠外部服务状态的测试比没写更糟。
os.environ.setdefault("REDIS_ENABLED", "False")

# 两个 key 必须**硬置空**，不能用 setdefault：Settings 读的是 `.env` 文件，
# 本机一旦填了真 key，"没配 key 就该明确报错"的用例就不再报错（DID NOT RAISE），
# 而短期记忆折叠那条会**真的联网调 DeepSeek**，摘要内容变成模型自由发挥 → 断言随机失败，
# 顺带烧配额。环境变量优先级高于 .env 文件，所以空串能把配置里的值压住。
# （需要"有 key"场景的用例自己在 monkeypatch 里造，不靠本机环境。）
os.environ["LLM_API_KEY"] = ""
os.environ["EMBEDDING_API_KEY"] = ""
# QQ 车道**必须在测试车道彻底断开**：真机上你会把 .env 填成
# QQ_BOT_ENABLED=True + QQ_BOT_START_ON_BOOT=True（那正是上线形态），
# 而这里的每一条 `with TestClient(app)` 都会走 lifespan ——
# 不钉死的话测试进程会去连真的 QQ 网关，拿临时 SQLite 当业务库回答真消息，
# 顺带留下几十个疯狂重连的后台任务。凭证一起置空：双保险，
# 就算哪天有人只改了 ENABLED 也连不上。
os.environ["QQ_BOT_ENABLED"] = "False"
os.environ["QQ_BOT_START_ON_BOOT"] = "False"
os.environ["QQ_BOT_APP_ID"] = ""
os.environ["QQ_BOT_APP_SECRET"] = ""
os.environ["QQ_BOT_ADMIN_IDS"] = ""
# 剩下的行为开关也一起钉：真机联调时你会把 DISCOVERY 打开（首次拿 openid 的必经动作），
# 而它一改，"白名单为空就该拒绝"这类断言的语义就反了 —— 测试会红得毫无道理，
# 而且只在"已经填过 .env 的那台机器"上复现。口径同上面两个 API key：硬置空，不用 setdefault。
os.environ["QQ_BOT_DISCOVERY"] = "False"
os.environ["QQ_BOT_REQUIRE_BINDING"] = "False"
os.environ["QQ_BOT_OWNER_USERNAME"] = ""
os.environ["QQ_BOT_DEFAULT_KB_ID"] = ""
os.environ["QQ_BOT_ALLOWED_CONVERSATIONS"] = ""
# 「改了 .env 但没重启」检测（settings.qq_bot_stale_keys）读的是**磁盘上的 .env 文件**，
# 而上面这批用的是 os.environ —— 两者永远不一致（本机 .env 里填的是真 openid），
# 不指到一个不存在的路径，block_reason 就会多出一句"配置还没生效"，
# 把所有对着这句话断言的用例搞成"只在这台机器上红"。指过去之后它恒定返回空表。
os.environ["KB_ENV_FILE"] = "/nonexistent/kb-tests/no-such.env"   # 字面量：此处 Path 还没 import

from pathlib import Path  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402

from app.api.deps import get_session_factory
from app.core import cache as cache_module
from app.db import models  # noqa: F401,E402  建表前必须导入，否则表不在 metadata 里
from app.db.base import Base  # noqa: E402
from app.db.psql_config import get_db  # noqa: E402


def _create_tables(url: str) -> None:
    """用独立的事件循环建表，避免连接跨 loop 复用"""
    ddl_engine = create_async_engine(url, poolclass=NullPool)

    async def _run() -> None:
        async with ddl_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_run())
    asyncio.run(ddl_engine.dispose())


def _make_session_maker(engine):
    return async_sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)


@pytest.fixture(scope="session", autouse=True)
def _cleanup_scratch_dirs():
    """会话结束把测试自己造的 data/test-run、var/test-memory、var/test-exports 连根删掉

    护栏：只认这两个**固定名字**。DATA_DIR/MEMORY_DIR 被外部改成别的路径时（setdefault 让外部赢）
    这里直接跳过 —— 宁可留几个临时目录，也不能拿 rmtree 去赌用户的原件。
    """
    yield
    import shutil

    from app.core.config import settings

    for raw, marker in (
        (settings.DATA_DIR, "test-run"),
        (settings.MEMORY_DIR, "test-memory"),
        (settings.EXPORT_DIR, "test-exports"),
    ):
        root = Path(str(raw or ""))
        if root.name != marker:
            continue
        shutil.rmtree(root, ignore_errors=True)
        print(f"\n[conftest] 已清理测试临时目录 {root}")


@pytest.fixture(autouse=True)
def _reset_local_counters():
    """每条用例前清掉进程内限流/防爆破计数器

    `cache.incr` 在 Redis 缺席时会退回进程内窗口（因为本机没装 Redis，
    而限流不能因此失效）。既然是进程级状态，就必须像 registry 一样按用例清零，
    否则跑到第十几条 forgot_password 的用例会莫名拿到 429 —— 那种失败
    换个执行顺序就消失，比真 bug 更难查。
    """
    cache_module.reset_local_counts()
    yield
    cache_module.reset_local_counts()


@pytest.fixture()
def db_url(tmp_path) -> str:
    """每个用例一个独立的库文件"""
    return f"sqlite+aiosqlite:///{tmp_path / 'kb_test.db'}"


@pytest.fixture()
def engine(db_url):
    _create_tables(db_url)
    eng = create_async_engine(db_url, poolclass=NullPool)

    # SQLite 默认不启用外键，级联删除/约束相关用例必须打开它
    @event.listens_for(eng.sync_engine, "connect")
    def _fk_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    yield eng
    asyncio.run(eng.dispose())


@pytest.fixture()
def run(engine):
    """在 ORM 上直接跑一段异步代码，用来造种子数据：

        doc = run(lambda session: make_document(session, kb_id=..., owner_id=...))
    """
    maker = _make_session_maker(engine)

    def _runner(fn):
        async def _inner():
            async with maker() as session:
                return await fn(session)

        return asyncio.run(_inner())

    return _runner


@pytest.fixture()
def client(engine):
    from app.main import app

    maker = _make_session_maker(engine)

    async def override_get_db():
        async with maker() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = override_get_db
    # 流式车道收尾落库用的是「自己再开一个 Session」（app/api/deps.get_session_factory）。
    # 不覆盖它，SSE 测试就会去连那个没建表的内存库：报错信息还特别像业务 bug。
    app.dependency_overrides[get_session_factory] = lambda: maker
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


# ---------------- 注册 / 登录相关夹具 ----------------
@pytest.fixture()
def register(client):
    def _register(username: str = "zhangsan", email: str = "zhangsan@example.com", password: str = "abc123456"):
        return client.post(
            "/api/v1/user/register",
            json={"username": username, "email": email, "password": password},
        )

    return _register


@pytest.fixture()
def login(client):
    def _login(account: str, password: str = "abc123456"):
        return client.post("/api/v1/user/login", json={"account": account, "password": password})

    return _login


def _login_headers(client, username: str, password: str = "abc123456") -> dict:
    resp = client.post("/api/v1/user/login", json={"account": username, "password": password})
    return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}


@pytest.fixture()
def user_headers(client, register) -> dict:
    """普通用户 zhangsan 的登录态"""
    register(username="zhangsan", email="zhangsan@example.com")
    return _login_headers(client, "zhangsan")


@pytest.fixture()
def admin_headers(client, register) -> dict:
    """管理员登录态（用户名命中 ADMIN_USERNAMES，注册时 role 直接给 admin）"""
    register(username="admin", email="admin@example.com")
    return _login_headers(client, "admin")


@pytest.fixture()
def other_headers(client, register) -> dict:
    """另一个普通用户 lisi 的登录态"""
    register(username="lisi", email="lisi@example.com")
    return _login_headers(client, "lisi")


@pytest.fixture()
def logged_in(client, register) -> dict:
    """注册 + 登录 zhangsan，返回 {"headers":..., "user_id":...}，供需要种子数据的用例使用"""
    register(username="zhangsan", email="zhangsan@example.com")
    data = client.post("/api/v1/user/login", json={"account": "zhangsan", "password": "abc123456"}).json()["data"]
    return {
        "headers": {"Authorization": f"Bearer {data['access_token']}"},
        "user_id": data["user"]["id"],
    }
