"""数据库表定义 —— 表结构的唯一真源

约定（详见 DEVELOPMENT.md 第 5 节）:
    1. 主键统一 uuid，并且在 Python 端就生成（default=uuid.uuid4），
       不依赖数据库方言函数，换库/跑 SQLite 测试都能用；
    2. 时间统一 DateTime(timezone=True) + server_default CURRENT_TIMESTAMP；
    3. 属于用户的数据一律冗余一个 owner_id，列表/检索只加一个 WHERE 就能隔离，
       不用为了鉴权去 join 父表（越权是这类系统最容易出的洞，宁可冗余）；
    4. 建表用 scripts/init_db.py（由本文件生成），init_db.sql 只是它的一份可读快照；
    5. 状态字段用 varchar + 本文件里的 StrEnum 常量，不建数据库枚举类型
       （PG 的 CREATE TYPE 改值很痛，varchar + CHECK/常量更灵活）；
    6. 会话与消息已落库（chat_sessions / chat_messages）。「忘记密码」需要的
       password_reset_codes 表**已经加了**（见本文件 PasswordResetCode）；
       表结构目前只欠一列（TODO.md §7）：chat_sessions.agent → TODO.md §5，M8 一并加
       chunks.embedding 已经**决定不加**：文档向量存在 PGVector 自己的 langchain_pg_* 两张表里，
       靠 metadata 的 chunk_id 对应回 chunks 行（模型已定：百炼 text-embedding-v3 / 1024 维）。
       好处是换 embedding 只重建 collection、不动表结构；代价是检索必须回表（已实现）。
"""

import uuid
from datetime import datetime
from enum import StrEnum

import sqlalchemy as sa
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

# 主键类型集中定义，换库时只改这一处。
# 用 SQLAlchemy 2.0 的通用 Uuid（不是 PG 专有的 postgresql.UUID）：
#   PG 上渲染成原生 uuid，SQLite 上自动退化成 CHAR(32) 并负责 str<->uuid 转换，
#   这样测试库和线上库都能用同一份模型。
UUID_TYPE = sa.Uuid(as_uuid=True)
# json 列：PG 用 jsonb，其它库用 json
JSON_TYPE = JSON().with_variant(JSONB, "postgresql")


class UserRole(StrEnum):
    """users.role；注册时命中 settings.ADMIN_USERNAMES 才会是 admin"""

    USER = "user"
    ADMIN = "admin"


class KbVisibility(StrEnum):
    """knowledge_bases.visibility"""

    PRIVATE = "private"  # 仅 owner + kb_shares 里授权过的用户可见
    PUBLIC = "public"    # 全站登录用户只读（不需要逐条授权）


class KbPermission(StrEnum):
    """knowledge_bases 的访问级别（owner 隐式拥有全部权限，不入表）"""

    READ = "read"    # 能看库信息/文档列表/详情/下载/状态
    WRITE = "write"  # READ 的一切 + 上传/删除文档（含别人传的，团队库语义）


# 权限高低比较用这个顺序；owner 单独用 is_owner 判断（改库设置/删库/授权只有 owner 能做）
PERMISSION_LEVEL = {KbPermission.READ: 1, KbPermission.WRITE: 2}


class DocStatus(StrEnum):
    """documents.status 流转: pending -> parsing -> chunking -> indexed / failed

    stored 是**旁路**，不在这条流转里：图片这类"文件已落盘但不走文本解析"的资源。
    为什么单开一个值而不是复用 pending：
      1. pending 会被重索引/启动捡漏逻辑当成"待处理"再跑一遍解析，图片解析必失败，
         白白把 status 变成 failed 并写一条误导性的 error_msg；
      2. /documents/status 的计数要能区分"卡在解析里"和"本来就不解析"，
         混在 pending 里这两个永远分不开。
    """

    STORED = "stored"    # 已落盘、不参与文本解析（图片/多媒体，等 OCR 或多模态车道接管）
    PENDING = "pending"
    PARSING = "parsing"
    CHUNKING = "chunking"
    INDEXED = "indexed"
    FAILED = "failed"


class TimestampMixin:
    """created_at / updated_at；updated_at 由 SQLAlchemy 在 UPDATE 时刷新"""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), nullable=True
    )


class SoftDeleteMixin:
    """软删除：NULL 表示未删除，查询一律 WHERE deleted_at IS NULL"""

    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class User(Base, TimestampMixin, SoftDeleteMixin):
    """账号表。注意：注销目前走硬删除（级联清掉库/文档/块），软删列先留着"""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    username: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    # 权限：先靠 role 区分，取代之前 .env 里 ADMIN_USERNAMES 的判断
    role: Mapped[str] = mapped_column(
        String(20), default=UserRole.USER, server_default=text("'user'"), nullable=False
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"), nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    tokens: Mapped[list["Token"]] = relationship(back_populates="user", cascade="all, delete-orphan")
    chat_sessions: Mapped[list["ChatSession"]] = relationship(back_populates="user")
    knowledge_bases: Mapped[list["KnowledgeBase"]] = relationship(
        back_populates="owner", cascade="all, delete-orphan"
    )

    @property
    def is_admin(self) -> bool:
        return self.role == UserRole.ADMIN


class Token(Base):
    """已签发的登录凭证

    这里存的不是 JWT 原文而是它的 sha256（token_hash）：
    数据库被拖走也拿不去直接可用的凭证；校验时把请求带上来的 token 哈希后查。
    """

    __tablename__ = "tokens"
    __table_args__ = (
        Index("ix_tokens_user_expires", "user_id", "expires_at"),
        Index("ix_tokens_expires", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    client_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)  # IPv6 最长 45
    user_agent: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )

    user: Mapped["User"] = relationship(back_populates="tokens")


class PasswordResetCode(Base):
    """"忘记密码"的一次性**数字验证码**（服务 app/services/password_reset.py）

    和上一版（长令牌 + 邮件链接）的区别不只是格式，而是**存储算法必须换**：
      * 长令牌（43 字符 urlsafe）熵足够，sha256 直出即可 —— 和 tokens 表同一口径；
      * 6 位数字只有 10^6 种可能，**sha256 等于没存**（拿库的人几十毫秒就能全枚举回来）。
        所以这里存的是 bcrypt（自带盐 + 慢哈希），配合 attempts 上限使用。
        这也是为什么本表用 `get_password_hash`/`verify_password` 而不是 hashlib。

    各列挡的事：
      * expires_at  → 过期即废（默认 10 分钟，RESET_CODE_TTL_MINUTES，比链接版更短，因为码好猜）
      * used_at     → 一次性：用过/作废之后即使没过期也不能再用
      * attempts    → 错误尝试计数，到 RESET_CODE_MAX_ATTEMPTS 直接作废该条（防在线爆破 10^6）
      * user_id CASCADE → 注销账号时不留孤儿码
      * channel     → 当时用哪条通道送的（console/file/smtp），排障用："他说没收到" 时能定位

    刻意**不建** user 的 relationship：校验全程按 account 找用户再取码，不需要反向关系，
    多一个关系就多一处 async 里忘 selectinload 就炸的隐患。
    """

    __tablename__ = "password_reset_codes"
    __table_args__ = (
        # 热路径两条：按用户取"最近一条未用的码"（校验）与按 expires_at 扫（purge）
        Index("ix_pwd_code_user_created", "user_id", "created_at"),
        Index("ix_pwd_code_expires", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    code_hash: Mapped[str] = mapped_column(String(72), nullable=False)   # bcrypt 串固定 60 字符，留余量
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # 申请来源，排障用（"这个码是谁从哪台设备申请的"）。和 tokens 一样是可空字符串
    client_ip: Mapped[str | None] = mapped_column(String(45), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )


class KnowledgeBase(Base, TimestampMixin, SoftDeleteMixin):
    """知识库（总表）：一个用户可建多个库，文档挂在库下面

    description 就是这个库的「具体说明」：装什么内容、给谁用、口径怎么定，
    后面做问答时可以直接把它拼进 prompt，让模型知道资料范围。
    """

    __tablename__ = "knowledge_bases"
    __table_args__ = (
        UniqueConstraint("owner_id", "name", name="uq_kb_owner_name"),
        Index("ix_kb_owner_updated", "owner_id", "updated_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(
        Text, default="", server_default=text("''"), nullable=False
    )
    visibility: Mapped[str] = mapped_column(
        String(16), default=KbVisibility.PRIVATE, server_default=text("'private'"), nullable=False
    )

    # ---- 入库配置（解析/切块参数，M1-M2 用；向量方案定了再填下面两项）----
    chunk_size: Mapped[int] = mapped_column(Integer, default=800, server_default=text("800"), nullable=False)
    chunk_overlap: Mapped[int] = mapped_column(Integer, default=120, server_default=text("120"), nullable=False)
    embedding_model: Mapped[str | None] = mapped_column(String(100), nullable=True)  # 例: bge-m3
    embedding_dim: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)   # 必须和向量列维度一致

    # ---- 统计与版本：文档增删/重索引时由 document_crud.bump_kb_version() 一起更新 ----
    #      version 每次内容变化 +1，前端可据此判断要不要刷新缓存；检索结果也带上它做审计
    document_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"), nullable=False)
    last_indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    owner: Mapped["User"] = relationship(back_populates="knowledge_bases")
    documents: Mapped[list["Document"]] = relationship(back_populates="knowledge_base", cascade="all, delete-orphan")
    shares: Mapped[list["KbShare"]] = relationship(
        "KbShare", back_populates="knowledge_base", cascade="all, delete-orphan", foreign_keys="KbShare.kb_id"
    )


class Document(Base, TimestampMixin, SoftDeleteMixin):
    """上传的原始文件（一行 = 一个文件）"""

    __tablename__ = "documents"
    __table_args__ = (
        # 同一个库里同一个文件不重复入库（sha256 判重）
        UniqueConstraint("kb_id", "file_hash", name="uq_document_kb_file_hash"),
        Index("ix_document_owner_status", "owner_id", "status"),
        Index("ix_document_kb_created", "kb_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    kb_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False
    )
    # 冗余：鉴权过滤只认它
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    title: Mapped[str] = mapped_column(String(255), nullable=False)     # 展示用
    filename: Mapped[str] = mapped_column(String(255), nullable=False)  # 用户上传时的原始名
    # 存储路径约定（与 services/process_document.delete_document_file 一致）：
    #   data/{user_id}/{kb_id}/{document_id}.{ext}    相对进程 CWD，start.sh 在项目根启动
    file_path: Mapped[str] = mapped_column(String(512), nullable=False)
    file_size: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"), nullable=False)
    mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    file_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # sha256 hex

    status: Mapped[str] = mapped_column(
        String(16), default=DocStatus.PENDING, server_default=text("'pending'"), nullable=False
    )
    error_msg: Mapped[str | None] = mapped_column(Text, nullable=True)

    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)

    knowledge_base: Mapped["KnowledgeBase"] = relationship(back_populates="documents")
    chunks: Mapped[list["Chunk"]] = relationship(back_populates="document", cascade="all, delete-orphan")


class Chunk(Base):
    """切块后的正文，检索的基本单位

    还没有 embedding 列（用户已确认 pgvector 先不处理）：等向量化方案定了再加
    vector(N) 列 + HNSW 索引，并同步 knowledge_bases.embedding_model/embedding_dim。
    """

    __tablename__ = "chunks"
    __table_args__ = (
        UniqueConstraint("document_id", "seq", name="uq_chunk_document_seq"),
        Index("ix_chunk_owner_kb", "owner_id", "kb_id"),
        Index("ix_chunk_kb", "kb_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    kb_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )

    seq: Mapped[int] = mapped_column(Integer, nullable=False)  # 块在文档内的序号，从 0 开始
    content: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)

    # 定位信息，回答时好标出处
    page: Mapped[int | None] = mapped_column(Integer, nullable=True)
    heading: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 不叫 metadata 是为了避开 SQLAlchemy 的 Base.metadata；库里列名同样用 extra
    extra: Mapped[dict] = mapped_column(
        JSON_TYPE, default=dict, server_default=text("'{}'"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )

    document: Mapped["Document"] = relationship(back_populates="chunks")


class ChatRole(StrEnum):
    """chat_messages.role

    和 app/rag/memory/base.ChatRole 取值一致，但 **db 层不 import rag**
    （依赖方向只能自上而下：rag → services → db），所以这里独立定义一份。
    """

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"
    TOOL = "tool"


class ChatSession(Base, TimestampMixin):
    """一次对话的头部信息（会话列表、标题、压缩后的早期摘要）

    为什么必须落库而不是放进程内存 —— 三条都是手机端/上线后会真遇到的：
      1. "关掉 App 再打开还在"是基本要求，进程内窗口重启即丢；
      2. 多 worker 部署时每个进程各存一份，同一个会话会"看运气"；
      3. 长期记忆要按 conversation_id 关联回来，会话不存下来就没法关联。

    summary 存的是**早期对话被压缩后的摘要**（不是最后一条消息）：
    读历史 = summary + 最近若干轮；窗口长度由配置决定，超出就把最老的轮次并进 summary。
    """

    __tablename__ = "chat_sessions"
    __table_args__ = (
        Index("ix_chat_session_user_last", "user_id", "last_message_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # 问答范围。删库时会话要留着，所以是 SET NULL 而不是 CASCADE
    kb_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("knowledge_bases.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(
        String(255), default="新对话", server_default=text("'新对话'"), nullable=False
    )
    summary: Mapped[str] = mapped_column(Text, default="", server_default=text("''"), nullable=False)
    # 摘要水位线：seq <= summary_seq 的消息**已经折进 summary 了**，
    # 下次压缩必须从这条线之后开始，否则同一段对话会被反复折叠、摘要越滚越长。
    summary_seq: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    message_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    user: Mapped["User"] = relationship(back_populates="chat_sessions")
    knowledge_base: Mapped["KnowledgeBase | None"] = relationship()
    # passive_deletes=True：删会话时不先把消息全查出来，直接靠外键级联
    messages: Mapped[list["ChatMessage"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", passive_deletes=True,
        order_by="ChatMessage.seq",
    )


class ChatMessage(Base):
    """一条消息。seq 是会话内序号（从 1 起），分页、续播、判重都靠它"""

    __tablename__ = "chat_messages"
    __table_args__ = (
        # 会话内序号唯一：并发写同一条 seq 直接撞库，而不是悄悄多出两条重复消息
        UniqueConstraint("session_id", "seq", name="uq_chat_message_session_seq"),
        Index("ix_chat_message_session_created", "session_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("chat_sessions.id", ondelete="CASCADE"), nullable=False
    )
    # 冗余 owner：鉴权过滤只认它，和 documents/chunks 一个口径（不靠 join 会话表）
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(
        String(16), default=ChatRole.USER, server_default=text("'user'"), nullable=False
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    token_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    # 答案引用的原文位置：[{document_id, chunk_id, score, page, heading}]，前端点来源用
    sources: Mapped[list] = mapped_column(
        JSON_TYPE, default=list, server_default=text("'[]'"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )

    session: Mapped["ChatSession"] = relationship(back_populates="messages")


class KbShare(Base, TimestampMixin):
    """知识库授权表：把某个库共享给另一个用户（read / write）

    规则（见 DEVELOPMENT.md 权限矩阵）：
        - 只有 owner 能增删授权；owner 不需要这张表，隐式拥有全部权限；
        - write ⊃ read，所以这里只存一个 permission 字段，取最高一条即可（uq 保证不重复）；
        - knowledge_bases.visibility=public 是「全站只读」的快捷方式，不走这张表；
        - 删库/改库设置/改授权一律 owner，被授权人哪怕 write 也不行。
    """

    __tablename__ = "kb_shares"
    __table_args__ = (
        UniqueConstraint("kb_id", "grantee_id", name="uq_kb_share_kb_grantee"),
        Index("ix_kb_share_grantee", "grantee_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    kb_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("knowledge_bases.id", ondelete="CASCADE"), nullable=False
    )
    grantee_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    # 谁授的权，用于审计；授权人注销后不牵连删除这条记录（库本身会随 owner 删除而级联）
    granted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    permission: Mapped[str] = mapped_column(
        String(16), default=KbPermission.READ, server_default=text("'read'"), nullable=False
    )

    knowledge_base: Mapped["KnowledgeBase"] = relationship("KnowledgeBase", back_populates="shares")
    grantee: Mapped["User"] = relationship("User", foreign_keys=[grantee_id])


class QqBinding(Base, TimestampMixin):
    """QQ 号（openid）↔ 内部账号的映射 —— 机器人车道的**唯一权限来源**

    为什么必须有这张表（TODO §8 铁律）：机器人收到的消息里只有 openid，
    它不是我们的 user_id，也**不能**当 user_id 用。检索必须落到某个真实账号上，
    否则只剩两种做法，都会把权限做穿：
        * 借库主人的身份回答 → 任何被允许提问的人都能读走我全部知识库；
        * 谁都不许读 → 机器人答不出东西，这条车道等于没做。
    所以：先绑定，再以**发消息那个人自己的身份**检索，读不到的库就是读不到。

    各列挡的事：
      * openid UNIQUE     → 一个 QQ 号只能绑一个账号。抢绑时**先到先得**，
                            换绑必须先由登录用户在网页上解绑（不能凭一条消息改归属）
      * user_id CASCADE   → 注销账号时映射自动消失，不留孤儿（否则 openid 被复用时
                            会指向一个不存在的用户，机器人从此只回"未绑定"，查不到原因）
      * session_id SET NULL → 这条车道的会话**固定复用一条**。放在这里而不是给
                            chat_sessions 加 agent 列：改动面最小，删了映射只是重新开始对话，
                            不丢历史。会话被删时置空 → 下一条消息自动新开一轮
      * channel           → 当初从哪类会话绑的（c2c/group/guild），排障用
      * nickname          → 绑定时对方给的昵称快照，仅用于网页上"这是哪个号"的可读展示。
                            **不参与任何判定**（昵称是对方可以随便改的字符串）
      * last_seen_at      → 这个号最后一次说话的时间，/health 与运维页判断车道是否还活着

    openid 是**平台内**的稳定标识，不是手机号也不是 QQ 号，明文入库可以接受；
    但库里一旦泄漏，攻击者仍然只能拿到"哪些号绑了哪些账号"，拿不到密码或 token。
    """

    __tablename__ = "qq_bindings"
    __table_args__ = (
        # 热路径两条：按 openid 查绑定（每条消息都要）、按 user_id 查我绑了几个号（网页列表）
        Index("ix_qq_binding_user", "user_id"),
        Index("ix_qq_binding_last_seen", "last_seen_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    openid: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID_TYPE, ForeignKey("chat_sessions.id", ondelete="SET NULL"), nullable=True
    )
    channel: Mapped[str] = mapped_column(
        String(16), default="c2c", server_default=text("'c2c'"), nullable=False
    )
    nickname: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str] = mapped_column(
        String(16), default="code", server_default=text("'code'"), nullable=False
    )  # code=绑定码兑换 / whitelist=白名单回落时自动登记（见 binding.ensure_fallback_binding）
       #  这一列**不参与任何权限判定**，只回答"这行是怎么来的"：解绑时该说哪句实话靠它
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class QqBindCode(Base):
    """一次性**绑定验证码**：网页签发给 QQ 号，用户把码发给机器人完成认领

    形状刻意抄 PasswordResetCode，因为要挡的是同一类东西（短码在线爆破）：
    6 位数字只有 10^6 种可能，**存 sha256 等于没存**，必须 bcrypt + 尝试次数上限。

    为什么走验证码而不是直接告诉用户 openid 让他填：
      普通用户拿不到自己的 openid（它不在 QQ 界面上，只在机器人日志里）。
      反过来"你在机器人里发一句 /bind 6621，网页这边就绑上"是零认知成本的，
      而且天然证明**操作网页的人和发消息的人是同一个人**（这正是要验的事）。

    各列挡的事：
      * code_hash bcrypt  → 见上。库里看不到明文码，因此也不提供"再显示一次"
      * user_id CASCADE   → 账号注销，未用的码立刻作废
      * expires_at        → QQ_BOT_BIND_TTL_MINUTES，默认 15 分钟：比忘记密码更短，
                            因为这条流程是人在手机前主动完成的，不需要长窗口
      * used_at           → 一次性：兑换/作废之后即使没过期也不能再用
      * attempts          → 到上限直接作废该条（同一号连续瞎猜也猜不到）
      * openid            → 兑换成功时写入，用于审计"这个码被哪个号用掉了"。
                            **不建唯一约束**：抢绑失败的那次尝试也要留痕，
                            否则将来查"为什么这个号绑不上"完全没有线索
    """

    __tablename__ = "qq_bind_codes"
    __table_args__ = (
        Index("ix_qq_bind_code_user_created", "user_id", "created_at"),
        Index("ix_qq_bind_code_expires", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID_TYPE, primary_key=True, default=uuid.uuid4)
    code_hash: Mapped[str] = mapped_column(String(72), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID_TYPE, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    openid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP"), nullable=False
    )
