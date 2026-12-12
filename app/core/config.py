"""全局配置

所有配置都可以写进 .env（或环境变量），字段名大小写不敏感。
DATABASE_URL 兼容旧写法 PSQL_URL；两者都不填时使用下面的默认值，
这样在还没配置数据库时项目依然可以被 import / 生成 OpenAPI 文档。
"""

import os
import time
import uuid
from typing import Literal

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 默认连接串：postgresql+asyncpg://用户名:密码@主机:端口/库名
DEFAULT_DATABASE_URL = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/knowledge_base"
DEFAULT_SECRET_KEY = "dev-only-secret-key-please-change-me"

# 阿里云百炼（DashScope）的 OpenAI 兼容端点：embedding 模型默认走这里。
# 换区域/换站点只改这一个常量或 .env 里的 EMBEDDING_BASE_URL：
#   国际站 https://dashscope-intl.aliyuncs.com/compatible-mode/v1
#   专属域名 https://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1
DEFAULT_EMBEDDING_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"

# 通义 text-embedding-v3/v4 允许的向量维度（v4 比 v3 多 1536/2048 两档）。
# 维度是**不可逆**的：collection 一旦写过向量就定死了，改维度必须连 EMBEDDING_DIMS
# 带 collection 名一起换。所以这里在启动时就拦，而不是等第一次插入报维度不一致。
DASHSCOPE_EMBEDDING_DIMS: dict[str, tuple[int, ...]] = {
    "text-embedding-v3": (64, 128, 256, 512, 768, 1024),
    "text-embedding-v4": (64, 128, 256, 512, 768, 1024, 1536, 2048),
}
# 一次 embedding 请求最多带几条文本：v3/v4 都是 10 条，超了直接 400。
# langchain 的 OpenAIEmbeddings 默认 chunk_size=1000，不显式改就必踩这个坑。
DASHSCOPE_EMBEDDING_BATCH_LIMIT = 10

# 占位 key 的样子：your_api_key_here / sk-xxxx / changeme 这类。
# 认成「未配置」很重要 —— 否则开发期每个请求都真去连一次远端、拿一个 401，
# 慢且 noisy，还容易被误判成"网络或模型有问题"。
_PLACEHOLDER_HINTS = ("your_", "_here", "placeholder", "changeme", "xxxx")


# 进程启动时刻（近似值，取本模块首次 import 的时间，UTC epoch 秒）。
# pydantic-settings 只在实例化那一次读 .env，之后磁盘怎么改都不影响内存里的值，
# 这个基准就是判断"配置是不是过期了"唯一的锚点。
BOOT_AT = time.time()

# 判定"改了这个键必须重启才生效"的那几项。刻意不含 APP_SECRET：
# 它的值属于机密，比较结果一旦被拼进 /health 就有泄露面，
# 而它变了通常伴随 APP_ID 一起变（那一行已经足够指出"配置过期"）。
_ENV_SENSITIVE_KEYS = (
    "QQ_BOT_ADMIN_IDS",
    "QQ_BOT_ENABLED",
    "QQ_BOT_DISCOVERY",
    "QQ_BOT_START_ON_BOOT",
    "QQ_BOT_REQUIRE_BINDING",
    "QQ_BOT_INTENT",
    "QQ_BOT_SANDBOX",
    "QQ_BOT_ALLOWED_CONVERSATIONS",
)


def read_env_file(path: str | None = None) -> dict[str, str]:
    """把 .env 里**当前磁盘上**的键值读出来（只读 KEY=VALUE，注释和 export 前缀都跳过）

    不用 python-dotenv：它不在依赖里，为一行 mtime 对比再加一个包不值当。
    路径可用 KB_ENV_FILE 覆盖 —— 测试必须覆盖它，否则会读到开发者本机真实的 .env，
    既不确定（那台机器填了什么没人知道）又把本机配置暴露进测试断言。
    """
    target = path or os.environ.get("KB_ENV_FILE", ".env")
    out: dict[str, str] = {}
    try:
        with open(target, encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return out
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#") or "=" not in text:
            continue
        if text.startswith("export "):
            text = text[len("export "):].lstrip()
        key, _, value = text.partition("=")
        out[key.strip().upper()] = value.strip().strip("'\"")
    return out


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---------------- 应用信息 ----------------
    APP_NAME: str = "AI知识库系统"
    APP_DESCRIPTION: str = "这是一个ai知识库系统"
    APP_VERSION: str = "0.1.0"
    # 环境变量只认 APP_DEBUG：裸 DEBUG 是个被用烂的名字（node 的 debug 包、各种 shell 都设过，
    # 本机就有 DEBUG=release），字段名直接叫 DEBUG 会被外面的值污染成非法布尔 → 应用起不来。
    DEBUG: bool = Field(default=True, validation_alias="APP_DEBUG")
    API_V1_PREFIX: str = "/api/v1"

    # ---------------- 数据库 ----------------
    DATABASE_URL: str = Field(
        default=DEFAULT_DATABASE_URL,
        validation_alias=AliasChoices("DATABASE_URL", "PSQL_URL"),
    )
    # 开发时想看打印的 SQL 就把 SQL_ECHO 设成 True
    SQL_ECHO: bool = False
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20

    # ---------------- JWT ----------------
    SECRET_KEY: str = DEFAULT_SECRET_KEY
    ALGORITHM: str = "HS256"
    # 单位：分钟，默认 1 天
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24
    # 引导用：注册时命中这里列出的用户名，users.role 直接给 admin
    # （库里已有 role 字段，权限判断一律看 role，这个配置只负责「第一个管理员从哪来」）
    ADMIN_USERNAMES: str = "admin"

    # ---------------- LLM（对话模型）----------------
    # 对话模型和向量模型**是两件事、通常也是两家**：DeepSeek 只提供 chat，没有 embedding 接口，
    # 所以本项目 embedding 固定走阿里云百炼的 OpenAI 兼容模式（text-embedding-v3）。
    # 两组字段各自独立：LLM_* 管问答，EMBEDDING_* 管向量化与向量检索。
    # 两个字段都留了旧名字的别名（OPENAI_API_KEY / OPENAI_BASE_URL），app/rag 里沿用老写法也能读到。
    LLM_API_KEY: str = Field(
        default="",
        validation_alias=AliasChoices("LLM_API_KEY", "OPENAI_API_KEY"),
    )
    # 端点的旧名字有三种写法，全都认：.env 里现在用的是 OPENAI_API_BASE_URL
    LLM_BASE_URL: str = Field(
        default="https://api.deepseek.com/v1",
        validation_alias=AliasChoices("LLM_BASE_URL", "OPENAI_BASE_URL", "OPENAI_API_BASE_URL"),
    )
    LLM_MODEL: str = "deepseek-chat"
    LLM_TEMPERATURE: float = 0.2
    LLM_TIMEOUT_SECONDS: int = 60
    EMBEDDING_API_KEY: str = Field(
        default="",
        validation_alias=AliasChoices("EMBEDDING_API_KEY", "OPENAI_EMBEDDING_API_KEY"),
    )
    # 默认端点已经是百炼兼容模式：只要填一个 EMBEDDING_API_KEY 就能跑，
    # 想换 OpenAI 本体/别的兼容网关就把这里改成对方的 /v1。
    EMBEDDING_BASE_URL: str = Field(
        default=DEFAULT_EMBEDDING_BASE_URL,
        validation_alias=AliasChoices("EMBEDDING_BASE_URL", "OPENAI_EMBEDDING_BASE_URL"),
    )
    EMBEDDING_MODEL: str = "text-embedding-v3"
    EMBEDDING_DIMS: int = 1024             # 一旦建过库就不能改，改维度要重建 collection
    # 每次 embedding 请求带的文本条数。百炼 v3/v4 的上限是 10（见上面常量），
    # 这里必须 <= 上限；VECTOR_INDEX_BATCH_SIZE 是"一批多少条切块"，两者是不同的层。
    EMBEDDING_BATCH_SIZE: int = DASHSCOPE_EMBEDDING_BATCH_LIMIT

    # ---------------- 视觉描述（A 路线：图片 → 文字 → 现有切块/向量链路）----------------
    # 只做一件事：把一张图变成一段**可检索的文字**。产出直接交给 chunker，
    # 所以图片描述和 md/pdf 走同一套切块、同一张 chunks 表、同一个 pgvector ——
    # 刻意不新开"多模态检索"这条链路（检索层不用动，才有办法用 --kb 做权限范围）。
    # key 默认复用百炼那把：视觉模型和 text-embedding-v3 在同一个兼容模式网关下，
    # 已经配过 EMBEDDING_API_KEY 的项目不必再配第三把凭证。
    # 模型名 2026-11-28 实测改过：本账号（sk-ws-… 工作空间 key）名下**没有** qwen-vl-max，
    # 调它直接 404 Model not exist；`GET /models` 里能用的视觉类是
    # qwen3-vl-plus / qwen-vl-ocr / qwen3.5-ocr，其中 qwen3-vl-plus 实测能逐字转录 + 描述，
    # 所以默认走它。换账号时先查一次模型列表，别看文档抄（各家开通情况不一样）。
    VISION_MODEL: str = "qwen3-vl-plus"
    VISION_API_KEY: str = Field(default="", validation_alias=AliasChoices("VISION_API_KEY", "DASHSCOPE_API_KEY"))
    VISION_BASE_URL: str = Field(
        default=DEFAULT_EMBEDDING_BASE_URL,
        validation_alias=AliasChoices("VISION_BASE_URL", "DASHSCOPE_BASE_URL"),
    )
    VISION_TIMEOUT_SECONDS: int = 60
    VISION_MAX_TOKENS: int = 700          # 描述不是写论文，超了就截
    VISION_PROMPT: str = ""               # 空 = 用 app/services/vision.py 里的默认提示词（想改措辞不必改代码）
    # 送模型前的两道闸：先等比缩到 VISION_MAX_PIXELS，再卡字节数。
    # 手机相册原图动辄 8MB+，直接 base64 上去就是 11MB 请求体，慢、贵、还容易 413。
    VISION_MAX_PIXELS: int = 1568         # qwen-vl 内部也是按 tile 切的，缩到这一档基本不丢信息
    VISION_MAX_IMAGE_BYTES: int = 4 * 1024 * 1024
    # 图片车道总开关：True 且视觉可用 → 上传后 status=pending 进解析流；否则维持 stored（只存不解析）
    IMAGE_PARSE_ENABLED: bool = True
    # 扫描件 PDF 兜底：整篇提不到字时把页面栅格化后交给视觉模型。
    # **默认关**：一页一次付费请求，50 页的扫描件就是 50 次，必须让人明确决定；
    # 另外栅格化要 pymupdf（可选依赖），没装时开了这个开关也只会给一条说清楚原因的 failed。
    SCANNED_PDF_VISION: bool = False
    SCANNED_PDF_MAX_PAGES: int = 5

    # ---------------- 磁盘布局（唯一真源，别再在别处写死 "data"）----------------
    # data/ 只装**用户上传的原件**（外加 data/share/ 里被授权人传的那份）；
    # 可重建的派生物（local 记忆车道的 jsonl、以后可能有的解析临时文件）一律进 var/。
    # 为什么可配置：测试要把这两棵树指到临时目录，否则每跑一次 pytest 工作区就多几十个孤儿目录。
    DATA_DIR: str = "data"
    VAR_DIR: str = "var"

    # ---------------- 长期记忆（跨会话，按 user_id 隔离）----------------
    # 默认 **pgvector**：长期记忆只认 PostgreSQL 一条路（业务要求：不留第二份记忆数据）。
    # pgvector = langchain_postgres.PGVector：真语义向量，需要 PG 库 + pgvector 扩展 + EMBEDDING_API_KEY
    # off      = 全链路 no-op（灰度或不想让记忆进 prompt 时用）
    # local    = 本地 JSONL + 词面 hash：**仅供离线自测**，不是生产选项，也**不再是任何降级的目标**。
    #            以前 pgvector 连不上会自动退 local，那等于"生产上悄悄换了套记忆存储"，
    #            两份数据两套行为，是最难发现的一类问题；现在连不上就明确不记（见 memory_lane_block_reason）。
    MEMORY_BACKEND: Literal["local", "pgvector", "off"] = "pgvector"
    MEMORY_DIR: str = "var/memory"     # 注意在 var/：这是派生物，不是知识库文件（导出的回答同理，见 EXPORT_DIR）
    MEMORY_TOP_K: int = 3
    MEMORY_SCORE_THRESHOLD: float = 0.5    # 低于这个相似度不进 prompt；调高会漏，调低会混噪音
    MEMORY_DEDUP_THRESHOLD: float = 0.95   # 高于这个相似度不再重复写
    MEMORY_MAX_ITEMS_PER_USER: int = 500   # 每用户保留条数上限，超出按最旧淘汰
    MEMORY_AUTO_WRITE: bool = True         # 每轮问答后是否自动落长期记忆
    MEMORY_EXTRACT_FACTS: bool = True      # True=用 LLM 抽「用户事实」再写；False=写一轮对话的摘要
    MEMORY_PG_COLLECTION: str = "long_term_memory"
    # 知识库文档向量的 collection（与记忆分开，见 app/rag/memory/save.py 的说明）
    DOCUMENT_VECTOR_COLLECTION: str = "kb_documents"
    VECTOR_INDEX_BATCH_SIZE: int = 64
    # 上传/重新索引成功后**立刻**给这篇文档烧 embedding（默认关：填了 key 也不该悄悄开始花钱）。
    # 关掉时向量库要靠 scripts/index_documents.py 手动建。为什么这个开关值得注意：
    # 从没跑过脚本的库在 vector/hybrid 车道上是**全空**的，症状是"刚传的文件问不到"，
    # 而 documents.status 一路显示 indexed，日志里一条线索都没有。
    DOCUMENT_VECTOR_INDEX_ON_UPLOAD: bool = False

    # ---------------- 上传限制（手机端必须卡死）----------------
    # 为什么不是"前端限制了就行"：客户端的限制只是体验优化，服务端才是唯一有效的闸。
    # 移动网络上传大文件失败的代价（用户等 3 分钟然后 413）远高于拒收一个 21MB 的文件。
    UPLOAD_MAX_SIZE_MB: int = 20        # 文档（pdf/docx/pptx/md/txt）
    IMAGE_MAX_SIZE_MB: int = 8          # 图片（jpg/png/webp/gif/bmp）：多模态问答预留的车道
    # 内容嗅探读多少个字节就够（只对齐 magic number，绝不为嗅探而读完整文件）
    UPLOAD_SNIFF_BYTES: int = 16
    # 空文件（0 字节）默认拒收：它进库只会变成一条永远解析失败的记录
    UPLOAD_REJECT_EMPTY: bool = True

    # ---------------- 文本质量闸门 ----------------
    # 有些 PDF 的嵌入字体没有 ToUnicode 映射，pdfminer 只能拿到字形编码 → 提出来的全是乱码。
    # 实测一本《C++ primer 中文版》2131 块，平均可疑字符率 53.7%（前 40 块里 36 块超 5%）。
    # 这种内容进库的后果不是"答不上"，而是**更坏的三件事**：照常烧 embedding 配额、
    # 污染检索候选（乱码块会挤掉真命中的块）、以及用户以为"知识库坏了"。
    # 所以在切块之前判一次比例，超了就明确 failed，并写清是文件的锅（换文字版/OCR）。
    # 0 = 关掉这道闸。
    PARSE_GARBLED_MAX_RATIO: float = 0.15

    # ---------------- Redis（旁路缓存 cache-aside）----------------
    # 铁律：缓存只当**加速器**，永远不是数据源。连不上/超时/键没有，一律回源数据库，
    # 且**绝不因为缓存失败而让接口报错**（fail-open）。反过来，写操作必须先落库再删键，
    # 顺序反了就会留下"库里改了、缓存还是旧的"这种最难查的 bug。
    REDIS_ENABLED: bool = True          # False = 整套缓存旁路直接关掉，行为退回纯数据库
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    REDIS_SOCKET_TIMEOUT_SECONDS: float = 0.5   # 比一次数据库查询还慢的缓存不如不要
    REDIS_MAX_CONNECTIONS: int = 20
    CACHE_KEY_PREFIX: str = "kb"        # 所有键都带这个前缀，清缓存时能按前缀扫，不会误伤同机其它应用
    USER_CACHE_TTL_SECONDS: int = 300   # 用户身份缓存的存活时间；改密/禁用/注销都会立刻删键

    # ---------------- 文档索引（M2 后半）----------------
    # 上传成功后是否立刻丢给 BackgroundTasks 解析切块。
    # 测试车道设 False：那里的全局引擎是没建表的内存库，任务跑了只会制造噪声；
    # 切块入库本身用 process_document(session=...) 直接测。
    DOCUMENT_INDEX_ON_UPLOAD: bool = True

    # ---------------- 短期记忆（单个会话内的上下文窗口）----------------
    SHORT_TERM_ENABLED: bool = True
    SHORT_TERM_MAX_TURNS: int = 6          # 一轮 = 一问一答；超出就把最老的轮次压进摘要
    SHORT_TERM_TOKEN_BUDGET: int = 2000    # 窗口 token 预算，和轮数哪个先到就压哪个
    SHORT_TERM_SUMMARY_MAX_CHARS: int = 400
    SHORT_TERM_TTL_SECONDS: int = 4 * 60 * 60   # 会话闲置多久算过期（过期即丢窗口）
    SHORT_TERM_MAX_SESSIONS: int = 512          # 进程内最多缓存多少个会话，超出按 LRU 淘汰
    SHORT_TERM_PERSIST: bool = False            # True 时把窗口落 var/memory/sessions/，重启不丢
    SHORT_TERM_USE_TIKTOKEN: bool = False       # 默认用字符启发式：tiktoken 首次要联网下载词表

    # ---------------- 对话（M5：/aichat 会话与问答）----------------
    # 检索总开关。关掉之后问答仍然能跑（只是没有【参考资料】），
    # 前端联调时可以拿它对比「模型凭记忆答」和「凭资料答」的差别。
    CHAT_RETRIEVAL_ENABLED: bool = True
    CHAT_RETRIEVAL_TOP_K: int = 4          # 进 prompt 的资料块数（比 MEMORY_TOP_K 大一点：文档片段更碎）
    CHAT_RETRIEVAL_MAX_CHARS: int = 12000  # 资料总长上限，超了从后往前丢，防止一个长块吃掉整个窗口
    CHAT_SNIPPET_CHARS: int = 320          # 单块进 prompt 的截断长度（引用列表里也是这个）

    # ---------------- 检索质量（2026-11-28 真机实测之后调的，别当"顺手改大"看）----------------
    # 起因：问"这份 PDF 讲了什么"时，44 块的培养方案只有 **2 块 ×320 字 ≈ 4.5%** 进得了上下文，
    # 模型于是诚实地回答"资料里没有"。不是模型笨，是喂给它的东西不够。
    # 每篇文档最多贡献几块。0 = 按 top_k 自动算 max(2, top_k//2)。
    # 原来固定 2 的坑：本项目最常见的形态是"一个库一篇文档"，固定 2 等于永远只看两块，
    # 而那两块通常是标题页和第一段。
    CHAT_HITS_PER_DOCUMENT: int = 0
    # 全貌类问题（"这份方案有哪些课程/整体讲了什么"）走**整篇通读**车道，而不是 top-k 片段。
    # 为什么必须单独一条：top-k 无论调到多大都回答不了"有哪些课程"——课程表散在 40 个块里，
    # 而词面分数并不偏爱它们。代价是 token：所以只在命中问题特征、且整篇不超过下面字数时才走。
    CHAT_DOC_READ_ENABLED: bool = True
    # 通读预算。**这条数值是按真实文档定的**：那份《计算机科学与技术专业人才培养方案》
    # 切块后总字数 25303，写 24000 的后果是"通读车道永远差一口气不触发"，
    # 而症状看起来像"改了代码没生效"。40000 字 ≈ 4 万 token，DeepSeek 128k 窗口放得下，
    # 一次全貌问题的输入成本约 0.04 元 —— 只在问题命中全貌特征时才花，细节问题走片段。
    CHAT_DOC_READ_MAX_CHARS: int = 40000
    # 候选块里有多少比例来自同一篇文档，才认为"这个问题指向这一篇"（0~1）。
    # 为什么要这一道：通读的是哪一篇一旦选错，答案就从"有据"变成"张冠李戴"，
    # 而那比少给几块资料严重得多。
    CHAT_DOC_READ_MIN_SHARE: float = 0.6
    # 通读时最多取多少块（防呆：一本被切成 5000 块的书即使字数侥幸没过上限也不该整篇喂）
    CHAT_DOC_READ_MAX_CHUNKS: int = 800
    # 追问里出现指代（"那本书/这些课程/上面提到的"）时，把上一轮用户问题并进检索串。
    # 中文 2-gram 检索对"主要有什么课程需要另外那一本书"这种无实体问句几乎必然脱靶，
    # 而历史里就有"培养方案"这个实体。**不用 LLM 改写**：省一次付费调用，且行为可测可解释。
    CHAT_QUERY_MERGE_HISTORY: bool = True
    # ---------------- 检索车道 ----------------
    # keyword = 只在 DB 里做词面 ILIKE + 词频排序：不联网、不依赖 pgvector，永远可用
    # vector  = 只走 pgvector 语义召回（需要 EMBEDDING_API_KEY + PostgreSQL）
    # hybrid  = 两路都跑，按 chunk_id 去重合并（召回最全，代价是两倍延迟）
    # 默认仍是 keyword：填了 embedding key 也不自动改变线上行为，切车道是**显式决定**；
    # 车道不可用时（没 key / SQLite / 远端失败）会退回 keyword 并在 mode 里如实标记。
    RETRIEVAL_LANE: Literal["keyword", "vector", "hybrid"] = "keyword"
    # 向量召回的相似度下限（COSINE 归一到 0~1，0=不过滤）。调高会漏，调低会混噪音进来。
    RETRIEVAL_MIN_SCORE: float = 0.0

    # ---------------- 回答打法（answer mode：只读库 / 分析 / 总结）----------------
    # 三种提示词见 app/rag/prompts.py。为什么默认开自动判断：用户不知道该选哪个才是常态，
    # 判错的代价只是"多读几块/多花点 token"，前端随时能一键改回；
    # 关掉它就是"系统别替我决定打法"的部署口径，此时统一用 ANSWER_MODE_DEFAULT。
    ANSWER_MODE_AUTO: bool = True
    ANSWER_MODE_DEFAULT: str = "kb"      # 判不出来 / 关掉自动时用哪个：kb / analyze / summary
    # 总结打法比默认多召回几块（44 块的培养方案只召回 4 块一定写成流水账）。
    # 这里给的是**上限保护**：实际 top_k = CHAT_RETRIEVAL_TOP_K + 打法的 top_k_bonus。
    ANSWER_TOP_K_CEILING: int = 12

    # ---------------- 回答导出（总结要落成文件）----------------
    # 落在 var/exports（派生物），**不是 data/**：data/ 只装知识库原件，这条规矩写在
    # app/services/process_document.py 顶部。导出的东西随时能从库里重生成，删了不心疼。
    EXPORT_DIR: str = "var/exports"
    EXPORT_RETENTION_DAYS: int = 7       # 写新文件时顺手清掉过期的（本地跑没人管磁盘会涨）
    EXPORT_MAX_CHARS: int = 200000       # 一条回答导出上限，防止把整本书塞进 docx
    # pdf 车道的实现方式：auto = 有 LibreOffice 就用它转（本机实测可用），没有再看 reportlab，
    # 两个都没有就明确报「PDF 车道未就绪」而不是返回一个坏文件。
    EXPORT_PDF_ENGINE: Literal["auto", "soffice", "reportlab", "disabled"] = "auto"
    EXPORT_PDF_TIMEOUT_SECONDS: int = 90  # soffice 冷启动要几秒，别和模型超时混成一个数

    CHAT_STREAM_HEARTBEAT_SECONDS: float = 15.0  # 0=不发心跳；反代/手机的空闲超时一般 30~60s
    CHAT_AUTO_TITLE_CHARS: int = 30        # 首轮用问题自动命名时截取多少个字符
    # 僵尸生成：上一路流要是被硬杀且没走到 finally，这一路会一直占着"该会话正在生成"的键。
    # 超过这个秒数就允许被新请求顶掉（同时把旧的取消掉），而不是永远 409。
    CHAT_STALE_GENERATION_SECONDS: int = 600

    # ---------------- 启动检查 / 健康检查 ----------------
    # 表不齐就不让进程起来（生产/Docker 建议 True）。默认 False：不改现有行为，
    # 但 /health 会如实返回 503，编排系统和 CI 看得到。
    DB_STRICT_STARTUP: bool = False
    # 仅开发用：启动时 metadata.create_all。正式环境应该走迁移（TODO.md P1 的 alembic）
    AUTO_CREATE_TABLES: bool = False
    # 探库超时：远端不可达时 TCP 连接会挂在内核重试里，没超时 /health 自己就成故障源
    HEALTH_CHECK_TIMEOUT_SECONDS: float = 2.0

    # ---------------- 日志（app/core/logging_conf.py，TODO.md §6.3）----------------
    # 为什么这些值必须存在：项目里十几处 `logging.getLogger("app.*")` 长期**没有任何 handler**
    # —— uvicorn 的 LOGGING_CONFIG 只配 uvicorn/uvicorn.error/uvicorn.access，不碰 root，
    # 而 logging.lastResort 只放行 WARNING 以上。结果是 logger.info 全部静默丢弃，
    # 排错时"后端什么都没打"其实是被丢了，不是没执行。setup_logging() 就是补这一层。
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    LOG_TO_CONSOLE: bool = True          # 容器里靠 stdout 就够了（docker logs / journald）
    LOG_TO_FILE: bool = True             # 本机跑 ./start.sh all 时，后端那个窗口的滚走历史全靠它
    LOG_DIR: str = "logs"
    LOG_FILE_NAME: str = "app.log"
    LOG_MAX_BYTES: int = 10 * 1024 * 1024    # 单文件 10MB 滚动
    LOG_BACKUP_COUNT: int = 5                # 留 5 份 = 最多 60MB，不会哪天把磁盘吃掉
    # True = 由中间件打一条带耗时的访问日志（`POST /api/v1/... → 200 1834.2ms`），
    # 同时把 uvicorn.access 压掉，避免同一个请求打两遍。False = 交回 uvicorn 自己打。
    LOG_ACCESS_LINES: bool = True

    # ---------------- 忘记密码 / 密码重置（TODO.md §6.1）----------------
    # 6 位数字验证码：库里存的是 **bcrypt**（不是 sha256 —— 10^6 种可能的东西用快哈希
    # 等于明文，见 app/db/crud/reset_crud.py 顶部）。丢了只能重新申请，没有"再发同一个码"。
    RESET_CODE_LENGTH: int = 6
    RESET_CODE_TTL_MINUTES: int = 10
    # 同一条码最多试错几次就到顶作废。**这是短码的命根子**：没有它，匿名接口可以无限试 10^6
    RESET_CODE_MAX_ATTEMPTS: int = 5
    # 同一账号两次申请的最小间隔（**查数据库**判定，Redis 关掉时限流依然生效）
    RESET_REQUEST_COOLDOWN_SECONDS: int = 60
    # 同一 IP 在窗口内最多申请多少次（走 Redis 计数器；Redis 不在就只靠上面那条兜底）
    RESET_REQUEST_IP_LIMIT: int = 10
    RESET_REQUEST_IP_WINDOW_SECONDS: int = 3600
    # 送达通道：console=把验证码打进服务端日志（=本机自测用的"模拟发送"，只适合单人本地部署）
    #           file   =写进 var/reset/（磁盘上是等于一次改密码机会的明文，用完整即删）
    #           smtp   =真的发邮件，需要下面 SMTP_* 五项
    RESET_DELIVERY: Literal["console", "file", "smtp"] = "console"
    RESET_FILE_DIR: str = "var/reset"     # 在 var/ 下：这是可丢弃的派生物，不是知识库文件
    RESET_FILE_RETENTION_HOURS: int = 24
    # 只有 RESET_DELIVERY=smtp 才用到。密码走环境变量，绝不写进代码或提交进 git
    SMTP_HOST: str = ""
    SMTP_PORT: int = 465
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM: str = ""
    SMTP_SSL: bool = True                 # True=隐式 TLS(465)；False=STARTTLS(587)

    # ---------------- QQ 机器人（WebSocket 长连接车道）----------------
    # 为什么是长连接而不是 HTTP 回调：本项目没有 HTTPS 也没有公网（TODO §5 已撤销），
    # qqpybot 自带的回调模式要求 QQ 服务器能主动访问到你的地址，这条前置现在不成立。
    # 长连接是本机**往外**连平台网关，公网/证书/端口全部不需要。
    # 三个 key 只进 .env，绝不写进代码或提交。
    # alias 同时认旧写法：.env.example 里曾经写过没有下划线的 QQBOT_APP_ID，
    # 而 pydantic-settings 的大小写不敏感**不包含**下划线差异（QQBOT_APP_ID ≠ QQ_BOT_APP_ID），
    # 不加 alias 就会出现「.env 填了、值却是空」这种最难查的配置问题。
    QQ_BOT_APP_ID: str = Field(
        default="", validation_alias=AliasChoices("QQ_BOT_APP_ID", "QQBOT_APP_ID")
    )
    QQ_BOT_APP_SECRET: str = Field(
        default="", validation_alias=AliasChoices("QQ_BOT_APP_SECRET", "QQBOT_APP_SECRET")
    )
    # 允许向机器人提问的 QQ 号（openid，逗号分隔）。空 = 谁都不能问。
    # 注意它和「绑定表」是**两道不同的闸**：白名单只决定“这个人有没有资格问”，
    # 真正决定“他能读到哪些库”的是 qq_bindings 指向的那个内部账号（TODO §8 铁律：
    # 以发消息人的身份检索）。少了前一道闸，任何拿到机器人入口的人都能烧 token。
    QQ_BOT_ADMIN_IDS: str = Field(
        default="", validation_alias=AliasChoices("QQ_BOT_ADMIN_IDS", "QQ_ADMIN_IDS")
    )
    QQ_BOT_ENABLED: bool = False          # 车道总开关：False 时不连网关、不建任务
    QQ_BOT_SANDBOX: bool = Field(
        default=False, validation_alias=AliasChoices("QQ_BOT_SANDBOX", "QQBOT_IS_SANDBOX")
    )  # True = 沙箱环境（网关与 API 域名都换 sandbox.*）          # True = 沙箱环境（网关与 API 域名都换 sandbox.*）
    QQ_BOT_START_ON_BOOT: bool = False
    # 必须显式打开才连：长连接会**替全服用户提问**（每条都真烧 token），
    # 填完 key 就自动上线是不负责任的默认值。
    # 意图位：订阅哪些事件由这个整数决定，**必须和开放平台后台勾选的意图一致**。
    # 本机无公网，这个位没能对着文档核（TODO §9 真机清单第 1 项）：
    # 机器人一条消息都收不到时，先怀疑这里和后台勾选不匹配，再怀疑代码。
    QQ_BOT_INTENT: int = 1 << 25
    # 会话白名单（群 group_openid / 单聊 openid，逗号分隔）。默认空 = 全放（个人自用）。
    # 和钉钉那节刻意相反（那边默认全拒）：这里已经有 QQ 号白名单 + 绑定账号双闸，
    # 再加一道默认全拒只会让真机测试第一步就“机器人不理我”，查半天是空列表。
    # 发现模式：把**发消息那个人自己的 openid 回给他**。
    # 它存在的唯一理由是破一个死锁：白名单要填 openid，而 openid 只有连上之后、
    # 消息进来之后才会出现在事件体里 —— 也就是说第一次永远连不上（连不上的时候
    # 日志还只打掩码，抄不到全串）。开了这个开关，第一条消息就会拿到自己的 openid，
    # 复制进 QQ_BOT_ADMIN_IDS 即可，然后**立刻把它关掉**。
    #
    # 风险（必须写清，因为它是"放宽"类开关）：
    #   * 任何人加了机器人都能收到一句"你的 openid 是 …"。这不泄露别人的 openid
    #     （只回给发送者本人），也不回答任何知识库内容（白名单那道闸照旧），
    #     代价是可能被陌生人白刷一条回复；
    #   * 所以它默认 False，且 snapshot / /health / 网页都会显示 discovery=true，
    #     免得开着忘了。
    QQ_BOT_DISCOVERY: bool = False
    # 运行期由管理员通过 POST /api/v1/qqchat/allow-openid 追加的号。
    # 为什么要有它：发现模式拿到 openid 之后，原来的路子是"改 .env → 重启服务"，
    # 而真机调试时那一步最劝退（手机在手上，电脑上去编辑文件、重启、再发一遍）。
    # 只影响当前进程 —— 和 /gateway/start 同一条规矩，重启后回到 .env。
    # 所以界面与返回体都必须说"这是临时的"，正式名单仍然写进 QQ_BOT_ADMIN_IDS。
    QQ_BOT_RUNTIME_ALLOW: str = ""
    QQ_BOT_ALLOWED_CONVERSATIONS: str = ""
    # 白名单里的 QQ 号在**还没绑定**时，以哪个内部账号的身份回答。
    # 留空 = 回落到 ADMIN_USERNAMES 的第一个账号（单人自用部署：机器人读的就是你自己的库）。
    # 这条是刻意做的"开箱即用"：否则填完 appid/secret/admin_ids 之后
    # 每条消息都回"请先绑定"，看起来像没接通。
    # 安全后果必须写清：以管理员身份回答 = 白名单里那个人能读你**全部**知识库。
    # 要给别人用，就让他走绑定码绑到自己的账号，并把 QQ_BOT_REQUIRE_BINDING 打开。
    QQ_BOT_OWNER_USERNAME: str = ""
    QQ_BOT_REQUIRE_BINDING: bool = False   # True = 关掉上面的回落，未绑定一律只回提示
    # 绑定会话固定到某个库；空 = 用该账号读得到的全部库。必须是 UUID，否则当没配
    QQ_BOT_DEFAULT_KB_ID: str = ""
    QQ_BOT_ANSWER_TOP_K: int = 4          # 机器人车道固定召回量（QQ 屏幕小，不给它总结打法的加量）
    QQ_BOT_MAX_ANSWER_CHARS: int = 1000   # 超长截断：被动回复有长度上限，超了整条发不出去
    QQ_BOT_RATE_LIMIT_PER_MINUTE: int = 6  # 每个 QQ 号每分钟最多几问（防手快点两次烧两份钱）
    QQ_BOT_PORT: int = 8082               # 预留：以后要 webhook 模式时用的独立端口（当前未使用）
    QQ_BOT_CONNECT_TIMEOUT: float = 20.0
    # 收消息的空闲超时。必须**大于心跳间隔**（hello 给的通常 41s 左右），
    # 否则群里没人说话时这条连接会被自己判成死连接、每 90 秒重连一次。
    QQ_BOT_RECV_TIMEOUT: float = 90.0
    QQ_BOT_RECONNECT_MAX_SECONDS: int = 60
    QQ_BOT_BIND_TTL_MINUTES: int = 15

    # ---------------- 跨域 ----------------
    # 逗号分隔，例如 http://localhost:5173,http://127.0.0.1:5173
    CORS_ORIGINS: str = "*"

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _origins_to_str(cls, value):
        """允许 .env 里写成 JSON 数组或者普通字符串"""
        if isinstance(value, list):
            return ",".join(str(v) for v in value)
        return value if value is not None else "*"

    @model_validator(mode="after")
    def _fill_blank_values(self):
        """.env 里写了空的 key（例如 `PSQL_URL =`）时，回退到默认值而不是报错"""
        if not self.DATABASE_URL or not self.DATABASE_URL.strip():
            self.DATABASE_URL = DEFAULT_DATABASE_URL
        if not self.SECRET_KEY or not self.SECRET_KEY.strip():
            self.SECRET_KEY = DEFAULT_SECRET_KEY
        for name, default in (
            ("LLM_BASE_URL", "https://api.deepseek.com/v1"),
            ("LLM_MODEL", "deepseek-chat"),
            ("EMBEDDING_MODEL", "text-embedding-v3"),
            ("EMBEDDING_BASE_URL", DEFAULT_EMBEDDING_BASE_URL),
            ("VISION_MODEL", "qwen3-vl-plus"),
            ("VISION_BASE_URL", DEFAULT_EMBEDDING_BASE_URL),
            ("MEMORY_DIR", "var/memory"),
            ("MEMORY_PG_COLLECTION", "long_term_memory"),
        ):
            value = getattr(self, name)
            if value is None or not str(value).strip():
                setattr(self, name, default)
        return self

    @model_validator(mode="after")
    def _check_embedding_setup(self):
        """embedding 模型的两个硬约束放在启动时查，别等第一次写向量才炸

        维度选错 = 往库里写不可逆的脏数据；批量超限 = 每个请求都 400。
        两者都是配置写错，当场报错比运行时慢慢漏出来好查得多。
        """
        allowed = DASHSCOPE_EMBEDDING_DIMS.get(self.EMBEDDING_MODEL)
        if allowed is not None and self.EMBEDDING_DIMS not in allowed:
            raise ValueError(
                f"EMBEDDING_MODEL={self.EMBEDDING_MODEL} 只支持这些维度 {allowed}，"
                f"当前 EMBEDDING_DIMS={self.EMBEDDING_DIMS}；"
                "注意维度一旦建过 collection 就不能改，换维度要换一个 collection 名重建"
            )
        limited = self.EMBEDDING_MODEL in DASHSCOPE_EMBEDDING_DIMS
        if limited and self.EMBEDDING_BATCH_SIZE > DASHSCOPE_EMBEDDING_BATCH_LIMIT:
            raise ValueError(
                f"EMBEDDING_BATCH_SIZE={self.EMBEDDING_BATCH_SIZE} 超过百炼的单请求上限 "
                f"{DASHSCOPE_EMBEDDING_BATCH_LIMIT}（超过会被服务端直接 400）"
            )
        if self.EMBEDDING_BATCH_SIZE < 1:
            raise ValueError("EMBEDDING_BATCH_SIZE 至少是 1")
        return self

    @property
    def admin_usernames(self) -> set[str]:
        return {name.strip() for name in self.ADMIN_USERNAMES.split(",") if name.strip()}

    # ---------------- QQ 机器人车道的派生值 ----------------
    def _split_set(self, raw: str) -> set[str]:
        """逗号/空格分隔的字符串 -> 集合。白名单类配置统一走这里，别再各处写 split"""
        return {part.strip() for part in raw.replace(",", " ").split() if part.strip()}

    @property
    def qq_bot_admin_ids(self) -> set[str]:
        """允许提问的 QQ 号（openid）集合。空集合 = 谁都不许问（不是“谁都能问”）

        含运行期临时追加的那批（`QQ_BOT_RUNTIME_ALLOW`）：判定只看这一个属性，
        所以"加完立刻能问"不需要改任何一条闸门的代码。
        """
        return self._split_set(self.QQ_BOT_ADMIN_IDS) | self._split_set(self.QQ_BOT_RUNTIME_ALLOW)

    @property
    def qq_bot_stale_keys(self) -> list[str]:
        """磁盘 .env 与进程内存值不一致的键名（按 `_ENV_SENSITIVE_KEYS` 的顺序）

        为什么不用「.env 的 mtime 比进程启动时间新就算过期」：那样改一行无关注释、
        或改了个不影响这条车道的键，/health 就会一路红到有人重启为止。
        **常年误报的警告等于没有警告**，所以这里逐键比对真实值，只有"改了但没生效"才开口。

        比对口径和加载时一致：集合类按键集合比（顺序和空格变化不算改动），
        布尔按 pydantic 能认的那几种写法，整数允许 0x/0b 前缀。
        读不到 .env（没这个文件 / 测试没配 KB_ENV_FILE）时返回空表 —— 宁可不说话，
        也不要凭一个不存在的路径断言别人配置错了。
        """
        on_disk = read_env_file()
        if not on_disk:
            return []
        stale: list[str] = []
        for key in _ENV_SENSITIVE_KEYS:
            if key not in on_disk:
                continue
            disk_raw = on_disk[key]
            mem = getattr(self, key, None)
            if mem is None:
                continue
            if isinstance(mem, bool):
                lowered = disk_raw.strip().lower()
                if lowered in ("1", "true", "yes", "on"):
                    same = True
                elif lowered in ("0", "false", "no", "off", ""):
                    same = False
                else:
                    continue  # 认不出来的写法交给 pydantic 去报错，这里不下判断
                if same != mem:
                    stale.append(key)
            elif isinstance(mem, int):
                try:
                    disk_val = int(disk_raw.strip(), 0)
                except ValueError:
                    continue
                if disk_val != mem:
                    stale.append(key)
            else:
                if self._split_set(str(disk_raw)) != self._split_set(str(mem)):
                    stale.append(key)
        return stale

    @property
    def qq_bot_stale_note(self) -> str:
        """给 /health 的一句话说明；空串 = 配置没有"改了没生效"的项

        这个信号值钱的点在于：症状是"我明明填了 QQ_BOT_ADMIN_IDS，机器人还是不理我"，
        而 /health 里 allowed_openids=0 看着像解析 bug —— 实际只是进程还是旧配置。
        2026-12-12 就为这句话排了一轮。
        """
        keys = self.qq_bot_stale_keys
        if not keys:
            return ""
        return "磁盘上的 .env 与进程内的值不一致（还没生效）：" + "、".join(keys) + "，重启后端才生效"

    @property
    def qq_bot_allowed_conversations(self) -> set[str]:
        return self._split_set(self.QQ_BOT_ALLOWED_CONVERSATIONS)

    @property
    def qq_bot_credentials_ready(self) -> bool:
        """appid/secret 齐了没。**只判断非空**：占位串在这里没法区分，
        真拿假凭证去连网关会一直重连失败，那种噪声由 /health 的 reason 来说明"""
        return bool(self.QQ_BOT_APP_ID.strip()) and bool(self.QQ_BOT_APP_SECRET.strip())

    @property
    def qq_bot_ready(self) -> bool:
        return not self.qq_bot_lane_block_reason

    @property
    def qq_bot_discovery_active(self) -> bool:
        """发现模式是否真的生效（总开关关着时它没意义）"""
        return bool(self.QQ_BOT_DISCOVERY and self.QQ_BOT_ENABLED)

    @property
    def qq_bot_lane_block_reason(self) -> str:
        """这条车道现在跑不起来的原因；空串 = 可以跑

        口径和 vision/memory/reset 三条车道完全一致：**降级必须看得见**。
        机器人不回复是最糟糕的故障形态（用户只会以为“知识库没答案”），
        所以 /health 与 ./start.sh check 必须能一句话指出卡在哪。
        """
        if not self.QQ_BOT_ENABLED:
            return "QQ_BOT_ENABLED=False，长连接不启动（QQ 机器人不会回复任何消息）"
        if not self.qq_bot_credentials_ready:
            return "没配 QQ_BOT_APP_ID / QQ_BOT_APP_SECRET：拿不到 access_token，连不上网关"
        if not self.qq_bot_admin_ids and not self.QQ_BOT_DISCOVERY:
            return "QQ_BOT_ADMIN_IDS 为空：没有任何 QQ 号被允许提问（消息会被礼貌拒绝）"
        if not self.QQ_BOT_START_ON_BOOT:
            return "QQ_BOT_START_ON_BOOT=False：需要管理员调 POST /api/v1/qqchat/gateway/start 才连"
        return ""

    @property
    def qq_bot_manual_block_reason(self) -> str:
        """**手动**启动长连接时的前置条件；空串 = 可以连

        必须和 `qq_bot_lane_block_reason` 分开，否则是个自相矛盾的闸：
        那条属性把"QQ_BOT_START_ON_BOOT=False"也算成阻塞原因，
        而 bridge.start() 拿它当拒绝条件 —— 结果"没配开机自连"这个状态
        恰好让 /gateway/start 永远返回失败，也就是**这个接口永远不可用**
        （运维页那个按钮按下去只会看到一句"请调这个按钮"）。
        开机自连只是"要不要自动跑"，不是"能不能跑"：手动拉起时不该拦。
        而 QQ_BOT_ENABLED 是总开关（紧急关停用），手动启动必须尊重它。
        """
        if not self.QQ_BOT_ENABLED:
            return "QQ_BOT_ENABLED=False：车道总开关关着（先改配置再启动）"
        if not self.qq_bot_credentials_ready:
            return "没配 QQ_BOT_APP_ID / QQ_BOT_APP_SECRET：拿不到 access_token，连不上网关"
        if not self._split_set(self.QQ_BOT_ADMIN_IDS) and not self.QQ_BOT_DISCOVERY:
            return "QQ_BOT_ADMIN_IDS 为空：连上了也不会有人能被放行，先把你的 QQ 号填进去"
        return ""

    @property
    def qq_bot_default_kb_uuid(self):
        """配置里的默认库；写成非 UUID 时当没配（不能让一个手误把机器人整条车道打死）"""
        raw = (self.QQ_BOT_DEFAULT_KB_ID or "").strip()
        try:
            return uuid.UUID(raw) if raw else None
        except (ValueError, TypeError):
            return None


    # ---- 兼容旧写法：app/rag/agent.py 里读的是 settings.OPENAI_API_KEY ----
    @property
    def OPENAI_API_KEY(self) -> str:
        return self.LLM_API_KEY

    @property
    def OPENAI_BASE_URL(self) -> str:
        return self.LLM_BASE_URL

    @staticmethod
    def _usable_key(value: str) -> bool:
        """非空、且不像占位符，才认为真的能拿去调远端"""
        text = (value or "").strip().lower()
        if not text:
            return False
        if any(hint in text for hint in _PLACEHOLDER_HINTS):
            return False
        return not set(text.removeprefix("sk-")) <= {"x", "0", "-", "_"}

    @property
    def llm_ready(self) -> bool:
        """能真正调 LLM 吗（没配 key 时记忆层自动降级成规则式摘要，不报错也不白跑一次网络）"""
        return self._usable_key(self.LLM_API_KEY)

    @property
    def embedding_ready(self) -> bool:
        return self._usable_key(self.EMBEDDING_API_KEY)

    @property
    def vision_api_key(self) -> str:
        """真正拿去调视觉模型的那把 key：VISION_API_KEY 优先，没填就回落到百炼的 embedding key"""
        return self.VISION_API_KEY or self.EMBEDDING_API_KEY

    @property
    def vision_ready(self) -> bool:
        return self.IMAGE_PARSE_ENABLED and self._usable_key(self.vision_api_key)

    @property
    def vision_lane_block_reason(self) -> str:
        """视觉车道不能真跑的原因，空串 = 可以跑

        和 vector_lane_block_reason / memory_lane_block_reason 同一口径：
        降级必须**看得见**。图片没描述出来会变成"库里有一张搜不到的图"，
        用户只会以为检索坏了，所以这里必须能被 /health 和 ./start.sh check 读到。
        """
        if not self.IMAGE_PARSE_ENABLED:
            return "IMAGE_PARSE_ENABLED=False，图片只落盘不解析（status=stored）"
        if not self._usable_key(self.vision_api_key):
            return "未配置 VISION_API_KEY（留空则复用 EMBEDDING_API_KEY，百炼两处同一把）"
        return ""

    @property
    def embedding_is_dashscope(self) -> bool:
        """当前 embedding 模型是不是百炼的 v3/v4（影响 dimensions 参数与批量上限）"""
        return self.EMBEDDING_MODEL in DASHSCOPE_EMBEDDING_DIMS

    @property
    def memory_lane_block_reason(self) -> str:
        """长期记忆这条车道**不能真跑**的原因；空串 = 可以跑

        存在的意义是"降级可见"：连不上 PG 时行为是不记（不是偷偷换成本地文件），
        但运维必须能从 /health 一眼看出为什么不记，否则线上会一直以为记忆在生效。
        """
        if self.MEMORY_BACKEND == "off":
            return "MEMORY_BACKEND=off，长期记忆整条链路不记"
        if self.MEMORY_BACKEND == "local":
            return "MEMORY_BACKEND=local 是离线自测车道：记忆只写本机 JSONL，多 worker/线上都不通用"
        if self.DATABASE_URL.startswith("sqlite"):
            return "MEMORY_BACKEND=pgvector 但 DATABASE_URL 是 SQLite：长期记忆不记（请换 PostgreSQL）"
        if not self.embedding_ready:
            return "MEMORY_BACKEND=pgvector 但没配 EMBEDDING_API_KEY：长期记忆不记"
        return ""

    @property
    def vector_lane_ready(self) -> bool:
        """向量检索/向量入库这条路现在能不能真跑（缺 key 或连的是 SQLite 就不行）"""
        return self.embedding_ready and not self.DATABASE_URL.startswith("sqlite")

    @property
    def smtp_ready(self) -> bool:
        """SMTP 通道配齐了吗（缺一项就当没配，别等第一次发邮件才炸）"""
        return bool((self.SMTP_HOST or "").strip()) and bool((self.SMTP_FROM or self.SMTP_USER).strip())

    @property
    def reset_lane_block_reason(self) -> str:
        """「忘记密码」这条车道现在送不出去的原因；空串 = 可以送

        口径和 vision/memory/vector 三条车道一致：**降级必须看得见**。
        这里最关键的一条是 console 车道 —— 它把带令牌的链接打进服务端日志，
        等于"谁能看日志谁就能改密码"，单人本地部署可以接受，多用户/外网就不行，
        所以必须让 ./start.sh check 和运维都一眼看到当前用的是哪条通道。
        """
        if self.RESET_CODE_TTL_MINUTES <= 0:
            return "RESET_CODE_TTL_MINUTES<=0，验证码一签发就过期（等于关掉忘记密码）"
        if int(self.RESET_CODE_LENGTH) < 4:
            return "RESET_CODE_LENGTH<4，验证码短到可以盲猜（等于把改密码接口开放）"
        if int(self.RESET_CODE_MAX_ATTEMPTS) <= 0:
            return "RESET_CODE_MAX_ATTEMPTS<=0 等于不限尝试次数，6 位数字会被在线爆破"
        if self.RESET_DELIVERY == "smtp" and not self.smtp_ready:
            return "RESET_DELIVERY=smtp 但 SMTP_HOST/SMTP_FROM 没配齐：验证码发不出去"
        if self.RESET_DELIVERY == "file" and not (self.RESET_FILE_DIR or "").strip():
            return "RESET_DELIVERY=file 但 RESET_FILE_DIR 为空：没地方落文件"
        return ""

    @property
    def reset_lane_warning(self) -> str:
        """车道能跑、但有安全代价时给一句话（不改行为，只让 check 能提醒）"""
        if self.RESET_DELIVERY == "console":
            return "console 车道=把验证码打进日志（终端/ logs/app.log 抄码），仅适合单人本地部署；多用户请换 smtp"
        if self.RESET_DELIVERY == "file":
            return "file 车道=验证码落在 var/reset/ 明文文件（0600），用完即删，多人环境请换 smtp"
        return ""

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]


settings = Settings()
