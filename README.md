# knowledge_base

一个 AI 本地知识库。

**根目录**

- **[TODO.md](TODO.md)** —— 还差什么没实现（§1 就是一张**能照着打的真机验收清单**），做功能先看这里
- **[DEVELOPMENT.md](DEVELOPMENT.md)** —— 开发规范（分层、统一返回格式、命名、鉴权、测试、Git、依赖）

**docs/ —— 专项说明**

| 文件 | 管什么 | 什么时候看 |
| --- | --- | --- |
| [docs/TESTING.md](docs/TESTING.md) | 测试体系：怎么跑、`conftest` 的六条环境钉子、写用例的六条规矩、ruff 基线 | 加/改用例，或者"我这测试为什么红了" |
| [docs/TESTPLAN.md](docs/TESTPLAN.md) | 真机验收计划：`TC-*` 用例表（数据库/文档/磁盘/视觉/检索/对话/权限/记忆/缓存/手机） | 现在开始照着打勾 |
| [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) | 部署：依赖矩阵、从零装、`.env` 全表、systemd/Compose/手机壳、反代 SSE、上线检查表、升级回滚 | 要把它放到服务器或手机上 |
| [docs/OPERATIONS.md](docs/OPERATIONS.md) | 运维排障：命令速查、`/health` 怎么读、备份恢复演练、容量估算、**18 条故障对照表** | 跑起来之后出问题 |

## 目录结构

```
.                               # 项目根 = Python 导入根（所以一律 from app.xxx import ...）
├── pyproject.toml              # uv 项目定义 + pytest / ruff 配置
├── uv.lock                     # 完整锁定文件
├── .venv/                      # 虚拟环境（根目录，已 gitignore）
├── requirements*.txt           # 给 pip 用户的等价清单
├── init_db.sql                 # 由 models.py 生成的 PG 建表快照（勿手改）
├── start.sh                    # 启动脚本：api（默认）/ web / all / check，见「快速开始」
├── scripts/preflight.py        # 体检实现：数据库/LLM/Embedding/向量/记忆/Redis/上传限制（只读配置不联网）
├── scripts/
│   ├── init_db.py              # 建表 / --drop 重置 / --check / --snapshot 生成 SQL
│   ├── parse_document.py       # 解析预览 CLI：看一个文件被切成哪些块（M2 排错用）
│   ├── index_documents.py      # 文档向量化入库 CLI（按 document_id 幂等；--query 走线上同一条检索）
│   ├── prune_data.py           # 磁盘↔数据库对账（默认 dry-run；只删文件、连不上库就退出）
│   ├── preflight.py            # ./start.sh check 的实现（只读配置，不连任何服务）
│   └── try_memory.py           # 记忆层自检 CLI（不建库不联网也能跑）
├── docs/                       # 测试说明 / 真机验收计划 / 部署 / 运维排障（见上面的文档索引）
├── tests/                      # 接口测试 + 表结构测试
├── frontend/                   # Vue 3 + Vite + TS + Naive UI（第一版已实现，见下面「前端」一节）
│   ├── src/api/                # 唯一出网口：client(信封解包/401) · endpoints(33 条) · sse(流式) · types
│   ├── src/views/              # 9 个页面 + 404：登录 · 重置密码 · 知识库 · 随手记 · 文档 · 授权 · 对话 · 搜索 · 我的
│   ├── src/stores|router|utils # Pinia 登录态 · 路由守卫与 hash 回退 · token 存取(壳里换 Preferences)
│   └── src/components/         # MarkdownBlock(过 DOMPurify) · SourceList · StatusTag · KbFormModal
├── data/                      # **只有用户上传的原件**：data/{user_id}/{kb_id}/ + data/share/{kb_id}/
├── var/                       # 可重建的派生物（local 记忆车道的 jsonl 等），别和 data/ 混
└── app/                        # 后端代码包
    ├── main.py                 # FastAPI 入口 + 统一返回格式的异常处理器
    ├── api/
    │   ├── deps.py             # 公共依赖：DB Session、当前登录用户、管理员、KBReader/KBWriter/KBManager
    │   └── v1/
    │       ├── userrouter.py       # 用户路由
    │       ├── kbrouter.py         # 知识库路由（M0 本体 5 条 + 共享授权 3 条）
    │       ├── documentrouter.py   # 文档路由（上传/图片上传/列表/详情/下载/删除/状态/重索引）
    │       ├── searchrouter.py     # POST /search：纯检索，不叫模型作答（与问答共用同一条检索）
    │       └── aichatrouter.py     # 对话路由（会话 CRUD + SSE 问答 + 停止 + 导出回答 + agent 目录）
    ├── core/
    │   ├── config.py           # .env 配置
    │   ├── security.py         # 密码哈希 + JWT 签发/解析
    │   ├── document_hash.py    # 上传文件的流式 sha256 + 体积上限
    │   ├── cache.py            # Redis 旁路缓存：客户端、fail-open 降级、键规矩（**只当加速器**）
    │   └── exceptions.py       # 业务异常（统一包成 status/msg/data）
    ├── db/
    │   ├── base.py             # DeclarativeBase
    │   ├── models.py           # 表结构唯一真源：User / Token / KnowledgeBase / Document / Chunk / KbShare
    │   ├── psql_config.py      # 异步引擎、Session、get_db 依赖
    │   └── crud/               # 数据访问层（只读写库，不抛 HTTP 异常）
    ├── services/               # 业务算法层
    │   ├── kb_access.py        # 知识库权限矩阵与越权语义的唯一实现处
    │   ├── process_document.py # 存储路径规则、落盘、删除、解析→切块→入库编排
    │   ├── chunker.py          # 切块纯函数：按 heading 分组 + 滑窗（长度取 kb.chunk_size）
    │   ├── vector_index.py     # 把 chunks 向量化写入 pgvector（按 document_id 幂等）
    │   ├── file_types.py       # 上传类型策略唯一来源：文档/图片两套白名单 + 魔数嗅探
    │   ├── user_cache.py       # 用户身份的旁路缓存（只读车道 / 写车道分开）
    │   ├── text_metrics.py     # token 估算（切块与短期窗口共用一份口径）
    │   └── parsers/            # 格式解析：base / registry / pdf / docx / pptx / markdown
    └── rag/                    # 大模型侧
        ├── llm.py              # LLM 调用唯一入口（没配 key 自动降级，不让 import 炸）
        ├── chat.py             # 会话**存取**层：chat_sessions/chat_messages 是唯一存储
        ├── answer.py           # 一轮问答的**编排**：范围→检索→上下文→模型→落库（流式/一次性两条车道）
        ├── prompts.py          # 三种回答打法（只读库 / 分析思考 / 总结成文）的提示词与判定
        ├── retrieval.py        # 检索层（M4 第一版：关键词召回 + 词频算分，形状与向量版一致）
        ├── generation.py       # 在跑的生成注册表（/stop 靠它；进程内，多 worker 有局限）
        ├── output/             # SSE 分帧 + 结构化输出（逐字流式与结构化输出互斥）
        └── memory/             # 两层记忆：session=短期窗口，store=长期检索（local/pgvector/off 三后端）
    └── schemas/                # ApiResponse[T] / PageData[T] / 各模块请求响应体
```

> 包里没有 `__init__.py`，靠 Python 3.3+ 的命名空间包（PEP 420）导入，少一层维护成本。

## 快速开始

```bash
# 1. 装依赖（在项目根执行，虚拟环境 = 根目录 .venv）
~/.local/bin/uv sync --group dev
#    不想用 uv 的话: python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

# 2. 配置 .env（可直接复制 .env.example，至少要填 DATABASE_URL 和 SECRET_KEY）
cp .env.example .env

# 3. 建表（表结构真源是 app/db/models.py，按 .env 里的 DATABASE_URL 执行）
.venv/bin/python scripts/init_db.py            # 只建缺失的表
.venv/bin/python scripts/init_db.py --check    # 检查库里的表和模型是否一致
.venv/bin/python scripts/init_db.py --drop     # 开发期重置：删表重建（会清空数据）
#    init_db.sql 是同一份结构生成的 PostgreSQL 快照，可用 --snapshot > init_db.sql 刷新

# 4. 启动前体检（只读配置，不连库、不联网，30 秒看清哪些功能会自动降级）
./start.sh check

# 5. 启动
./start.sh            # = uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

`start.sh` 支持的开关（都是这轮前端/手机化用得到的）：

| 用法 | 作用 |
| --- | --- |
| `./start.sh check` | 只做配置体检，不起服务。没配 key 时向量入库/语义检索/长期记忆都会**自动降级**，界面看不出来，这里一测就知道 |
| `./start.sh all` | 一条命令起完：**后端另开一个终端窗口**（自动挑 konsole/gnome-terminal/xterm…），当前窗口留给前端。后端探到端口真在监听才拉 vite；`8000` 已被占用就直接复用现有后端 |
| `NOTERM=1 ./start.sh all` | 不开新窗口，两边日志合流到当前终端，靠 `[api]` / `[web]` 前缀区分（后端完整日志在 `logs/api.log`）。没有图形会话时用这个 |
| `TERMINAL=xterm ./start.sh all` | 指定用哪个终端模拟器 |
| `./start.sh web` | 只起前端 dev server（5173，`node_modules` 不在会自动 `npm install`）；后端仍需自己跑（或用 `all`），否则页面全是报错 |
| `WEB_PORT=5174 ./start.sh web` | 改前端端口（`HOST`/`PORT` 管后端，`WEB_HOST`/`WEB_PORT` 管前端） |
| `NO_RELOAD=1 ./start.sh` | 关热重载。手机联调时你改一行代码就断一次 SSE，很干扰判断 |
| `HOST=127.0.0.1 PORT=9000 ./start.sh` | 改监听地址（默认 `0.0.0.0:8000`，是为了让手机能直连局域网 IP） |
| `./start.sh --log-level debug` | 其余参数原样透给 uvicorn |
| 缺 `.venv` / 缺 `.env` | 直接给"下一步该跑哪条命令"的提示，而不是一句 `No such file or directory` |

接口文档：<http://127.0.0.1:8000/docs>

前端（可选，第 5 步）：

```bash
./start.sh all        # 推荐：后端开在新终端窗口 + 当前终端跑前端
# 或者分开跑，方便只看某一边的日志：
./start.sh api        # 只后端 8000（不带模式名也是它）
./start.sh web        # 只前端 5173（等价于 cd frontend && npm run dev）
NOTERM=1 ./start.sh all  # 前后端都留在当前终端，[api]/[web] 前缀
# http://<局域网IP>:5173，dev 走 vite 代理到 127.0.0.1:8000
```

## 前端（M7：第一版已实现）

技术栈按 `DEVELOPMENT.md` §13 的拍板结果落地：**Vue 3 + Vite + TypeScript + Naive UI + vue-router + Pinia + @tanstack/vue-query**，
渲染模型输出用 `marked` + **`dompurify`**（只有 `components/MarkdownBlock.vue` 一处用 `v-html`）。

页面顺序就是移动端的动线：登录/注册 → 知识库列表（owned/shared + permission 徽标 + 建库）→
文档管理（上传文档/图片、状态轮询、下载、重新解析、删除）→ 共享授权 → 对话（流式 + 引用 + 停止 + 会话侧栏）→ 搜索。
底部 tab 五格：知识库 · **随手记** · 对话 · 搜索 · 我的（手机上一手够到，所以「写」放在第二格）。

### 随手记 `/note`（写完 Markdown 一键入库）

`views/NoteView.vue`：选库 → 写 Markdown → 点「入库」。**没有新后端接口** —— 浏览器里把正文
拼成一个 `.md` 文件（`new File([body], 标题清洗后的名字, {type:'text/markdown'})`），
走**现成的** `POST /documents/upload`，于是权限判定（`KBWriter`）、空文件 400、同库按 sha256 判重 409、
切块、向量化、状态机、`data/{user}/{kb}/{doc}.md` 落盘规则全部复用同一条链路。
单开一条「文本入库」接口就是第二份入库逻辑，迟早一份改了另一份忘。

带的小功能（都围绕"手机上快速记一条"）：

| 能力 | 说明 |
| --- | --- |
| 只列**能写**的库 | 用后端给的 `permission`/`is_owner` 过滤，read 库根本不出现（点了也是 403，列出来纯属为难用户） |
| 工具条 | 标题 / 列表 / 待办 / 粗体 / 行内码 / 代码块 / 日期 —— 直接操作 textarea 选区，不重排光标 |
| 模板 | 会议记录 / 问题→结论 / 课程笔记 / 插表格，插进光标位置 |
| 预览 | 复用 `MarkdownBlock`（marked → DOMPurify），和模型输出同一个渲染出口，不开第二个 `v-html` |
| 草稿自动存 | 停 600ms 写 `localStorage`（走 `utils/storage.ts`，装壳后只改那一个文件），进页面自动恢复并提示 |
| 字数与预计块数 | 块数按**这个库自己的** `chunk_size` 估，不是拍全局数 |
| 快捷键 | `Ctrl/Cmd + Enter` 入库；空正文和没选库都在前端拦（后端也会拦，两层都要有） |
| 409 说人话 | 后端原文是「该文件已在此知识库中」，界面改成「已经有一模一样的内容了，改点东西再存」 |
| 盯到终态 | 上传接口立刻返回 `pending`，解析在后台任务里；这一页会自己轮到 `indexed`/`failed`，失败了当场把原因弹出来并给「去文档页清除」 |

实测（临时账号 + 临时库，跑完删库并注销，`data/` 已核对无残留）：

```text
3) 拼出来的文件名: 内存屏障笔记2026.md        ← 标题里的 / 被削掉，扩展名固定 .md
4) 最终状态: indexed | 块数: 2
5) 搜索: mode=keyword 候选=1 命中=1 条        ← 真的进了检索
6) 重复入库: 409 | 该文件已在此知识库中，未重复入库
7) 空文件: 400 | 文件是空的（0 字节），没有可入库的内容
8) 删库: document_count=1 files_removed=1     ← 磁盘和向量都跟着走
```

四条接口层的硬规矩（写在 `src/api/*.ts` 的注释里）：

| 规矩 | 落点 | 为什么 |
| --- | --- | --- |
| 信封只在 `client.ts` 解一次，`status !== 200` 统一抛 `ApiError` | `src/api/client.ts` | 业务代码不各写各的错误判断；401 就地清 token + 跳登录 |
| 流式用 `fetch` + `ReadableStream`，不用 `EventSource` | `src/api/sse.ts` | `EventSource` 不能带 Authorization 头，也只能 GET；`done` 帧的整段文本才落定气泡 |
| 按钮可用性只看后端给的 `permission` / `is_owner` | `views/KbListView.vue` | 权限矩阵只有一个真源（`services/kb_access.py`），复制到浏览器里迟早不一致 |
| `VITE_API_BASE` 只给主机名也会自动补 `/api/v1` | `client.ts:resolveBase` | 壳里没有 dev proxy，指错一次就是整屏 404，而它在 WebView 里长得跟"后端坏了"一样 |

已实测的部分：`npm run build` 通过、`vue-tsc` 类型检查干净、`vite` dev server 起得来；
**页面本身还没在浏览器里点过**（`vue-tsc`/`vite build` 过了，后端 524 条用例全在临时 SQLite 上）。
已经用**真 PG + 真 uvicorn** 跑过的接口层：上传 → indexed → 搜索召回、删除（含清向量）、
重复内容 409、空文件 400、忘记密码验证码闭环、长期记忆 pgvector 读写 —— 见下面各节的实测输出。
剩下的真机/真库联调是 `TODO.md` §1 的事。

### 启动检查与 `/health`

应用**自己不会建表**（表结构真源仍是 `app/db/models.py` + `scripts/init_db.py`），所以启动时会检查一次：

| 情形 | 行为 |
| --- | --- |
| 表齐 | 日志 INFO，正常启动 |
| 缺表 / 连不上 | 默认**只告警不阻断**，但 `/health` 返回 **503** 并列出缺哪几张表 |
| `DB_STRICT_STARTUP=True` | 缺表直接拒绝启动（生产/Docker 建议打开：让编排系统第一时间发现） |
| `AUTO_CREATE_TABLES=True` | 启动即建表 —— **只给单人开发用**，正式环境该走迁移 |
| 内存库（测试车道 `:memory:`） | 跳过检查，`/health` 返回 200 并带 `database.ephemeral=true` |

```bash
curl -s localhost:8000/health | head -c 200      # 探库带超时（HEALTH_CHECK_TIMEOUT_SECONDS，默认 2s）
```
`/health` 是免鉴权接口，所以响应里**只有类别信息**（方言、缺表清单、错误类型），
连接串、用户名密码、异常原文一律只进日志。Redis 连接串同样按这条规矩处理：
`cache` 一节只报 `transport`（redis / rediss(tls) / unix），不报 host、端口、密码。

响应里另外两节值得单独看一眼，因为它们**不影响 HTTP 状态码**：

| 节 | 字段 | 为什么要单独看 |
| --- | --- | --- |
| `cache` | `configured` / `client_ready` / `last_ok` / `active` / `circuit_open` / `hits` / `misses` | Redis 只是加速器，挂了服务照样能用（fail-open 回源数据库），所以不能把 readiness 打成 503；但**必须看得见**。`client_ready=true` 不等于能用（懒连接），要看 `last_ok` |
| `memory_backend` | `configured` / `ok` / `reason` | 长期记忆连不上 PG 时行为是"不记"，原因写在这里而不是悄悄换个后端 |
| `vision` | `configured` / `ok` / `reason` / `scanned_pdf` | 图片车道没配时上传只落 `stored`，得能从接口看出原因 |

> 日志这条车道刻意**不进 `/health`**：它不是业务依赖，把它的状态算进就绪探测没有意义；
> 要看日志配置用 `./start.sh check`（它会多打「日志」「忘记密码」两行）。

## 统一返回格式

所有接口（**包括报错**）都返回 `{"status": ..., "msg": ..., "data": ...}`，
`status` 与 HTTP 状态码保持一致，200 表示成功。类型由
`app/schemas/common.py` 里的泛型模型 `ApiResponse[T]` 描述，
路由上写 `response_model=ApiResponse[UserResponse]` 就能在 Swagger 里看到 `data` 的具体结构。

```jsonc
// 成功
{ "status": 200, "msg": "登录成功", "data": { "access_token": "eyJ...", "token_type": "bearer", "expires_in": 86400, "user": { "id": "uuid", "username": "zhangsan", "email": "a@b.com", "created_at": "..." } } }

// 失败（路由里 raise ConflictError("...") 即可，不用手写返回体）
{ "status": 409, "msg": "用户名 zhangsan 已被注册", "data": null }
```

## 接口一览

前缀 `/api/v1`；除注册/登录/**忘记密码两条**外都需要请求头 `Authorization: Bearer <token>`，
**用户身份一律来自 token，接口不再接收 user_id 参数**。

### 用户 `/user`

| 方法 | 路径 | 说明 | data |
| --- | --- | --- | --- |
| POST | `/register` | 注册（用户名、邮箱唯一，密码 bcrypt 存储） | 用户信息 |
| POST | `/login` | 登录，`account` 支持用户名或邮箱 | token + 用户信息 |
| GET | `/info` | 当前登录用户信息（身份只来自 token，传 user_id 也无效） | 用户信息 |
| POST | `/update` | 改用户名/邮箱，只改传了的字段 | 用户信息 |
| POST | `/reset_password` | 改密码，需原密码；成功后所有 token 失效 | null |
| POST | `/forgot_password` | **匿名**。申请一次性重置链接（账号存在与否响应一致） | null |
| POST | `/reset_password/verify` | **匿名**。凭 account + 验证码设新密码；成功后全部登录端下线 | null |
| POST | `/logout` | 退出登录，删除当前 token | null |
| POST | `/delete` | 注销账号，需密码确认；token/documents 走外键级联，**长期记忆显式清**（langchain 那两张表没有到 users 的外键），磁盘原件交给 `scripts/prune_data.py` 收 | null |
| GET | `/list` | 分页查看用户，`users.role=admin` 才可用 | 分页数据 |

登录签发的 JWT 只把 **sha256** 写进 `tokens` 表（不存原文），所以拖库拿不到可用凭证；
退出登录、改密码、注销都能让旧 token 立即失效，同时记录登录来源 ip / User-Agent。

第一个管理员：注册时用户名命中 `.env` 的 `ADMIN_USERNAMES` 就直接写 `role=admin`，
之后权限判断只看 `role`，不再依赖配置。

### 知识库 `/kb`（M0 本体）

| 方法 | 路径 | 说明 | data |
| --- | --- | --- | --- |
| POST | `/kb` | 建库：`name` 必填（同一用户下唯一），`description`=这个库装什么/给谁用/口径，`visibility`、`chunk_size/overlap` 可选 | `KbOut`（version=1） |
| GET | `/kb/list?scope=&page=&size=` | `owned` 我建的 / `shared` 别人给我的(含 public) / `all` 合并去重；**每条带 permission** | 分页 `KbOut` |
| GET | `/kb/detail?kb_id=` | 库详情（read 即可，public 库人人可读） | `KbOut` |
| POST | `/kb/update?kb_id=` | 改名称/说明/可见范围/切块参数。**owner 专属**；只改提交了的字段，空 body 422 | `KbOut` |
| DELETE | `/kb/{kb_id}` | 删库：先列出文件路径 → 硬删记录（级联带走文档/块/授权）→ 删磁盘 → 收空目录 → 清向量 | `KbDeleteOut` |

三个容易踩的点：

- **`description` 是问答质量的输入**，不是注释：它是"这个库的具体说明"，会被拼进 prompt 让模型知道资料范围。
- **改 `chunk_size` / `chunk_overlap` 不会重切已有文档**，只对之后的解析生效。全库重切要逐篇走
  `POST /documents/reindex/{document_id}`（一个改配置的请求不该触发全库 embedding 费用）。
- **删库走硬删**，因为 `uq(owner_id, name)` 不含 `deleted_at`：软删会让那个名字永远被占着，
  用户视角就是"删了但建不回来"。删之前必须先查 `documents.file_path`，记录一删路径就再也算不回来。

### 知识库授权 `/kb`

| 方法 | 路径 | 说明 | data |
| --- | --- | --- | --- |
| POST | `/kb/share?kb_id=` | owner 把库共享给某个邮箱的用户（`permission=read`/`write`），重复调用=更新权限 | 授权记录 |
| DELETE | `/kb/share?kb_id=&email=` | owner 取消授权（幂等，没授权过也不报错） | null |
| GET | `/kb/share/list?kb_id=` | owner 查看该库的授权名单 | 授权列表 |

权限矩阵（判定实现只在 `app/services/kb_access.py` 一处）：

| 操作 | owner | `write` 授权 | `read` 授权 | public 库的其他人 |
| --- | :-: | :-: | :-: | :-: |
| 看库信息 / 文档列表 / 详情 / 下载 / 状态 | ✓ | ✓ | ✓ | ✓ |
| 上传文档 / 删除文档（**含别人传的**） | ✓ | ✓ | ✗ | ✗ |
| 改库设置、删库、增删授权 | ✓ | ✗ | ✗ | ✗ |

两条对外语义：连 `read` 都没有 → 一律 **404**（不暴露别人的库是否存在）；能读不能写 → **403**。
共享库里**被授权人**上传的文件落在 `data/share/{kb_id}/{document_id}.{ext}`，**不写进库主人的个人目录**
（否则 B 的磁盘算到 A 头上、删 A 账号时还会留下孤儿）。一个库最多两个目录，路径由 (库owner, 上传者) 唯一决定，事后能复算。

### 文档 `/documents`

| 方法 | 路径 | 说明 | 状态 |
| --- | --- | --- | --- |
| GET | `/list` | 分页列出自己的文档（可按 `kb_id` 过滤），带 `download_url` | ✅ 已实现 |
| POST | `/upload` | 上传文档：后缀白名单 → 体积上限（读的过程中卡，不信 Content-Length）→ 魔数核对后缀 → sha256 判重 → 落盘 → 写库（失败回滚） | ✅ 已实现 |
| POST | `/image/upload` | **上传图片**（jpg/png/webp/gif/bmp，`IMAGE_MAX_SIZE_MB` 上限）：落盘 + 写库；视觉车道就绪时 `status=pending` 生成图片描述并进索引，没配 key 时退回 `status=stored` 只存档 | ✅ 已实现 |
| POST | `/reindex/{document_id}` | 重新解析入库单篇：`failed` 的重跑入口，**先传图后配 key 的 `stored` 也能被接管补描述**；立刻返回，结果轮询 `/status` | ✅ 已实现 |
| GET | `/detail` | 文档详情：正文预览（按 chunk seq 升序）+ `kb_name`/`kb_version`/`chunk_total` | ✅ 已实现 |
| GET | `/status` | 知识库状态：六种解析进度 + **磁盘↔数据库一致性核对**（`missing_files`/`orphan_files`/`healthy`） | ✅ 已实现 |
| DELETE | `/delete/{document_id}` | 先判边界 → 删记录（级联删块、知识库 version+1）→ **清这一篇的向量** → 再删磁盘文件；返回 `data` 逐项交代清了些什么（`DocumentDeleteOut`：`chunks_removed`/`vectors_removed`/`file_removed`/`file_note`） | ✅ 已实现 |
| GET | `/download/{document_id}` | 下载原始文件（`FileResponse`，用 `filename` 原始名，路径越界一律拒绝） | ✅ 已实现 |

文档 8 条路由已全部实现（`NotImplementedFeatureError` → 501 保留给以后新增接口占位用）。

上传的三道闸（唯一实现处 `app/services/file_types.py`，两条车道共用）：

| 闸 | 拦什么 | 响应 |
| --- | --- | --- |
| 后缀白名单 | `.exe` / `.doc`（老格式解析器不支持）/ 没有后缀 / 字符集非法 | 400 |
| 体积上限 | 超过 `UPLOAD_MAX_SIZE_MB`（文档）或 `IMAGE_MAX_SIZE_MB`（图片）。**在流式读的过程中判** | 413 |
| 魔数嗅探 | 后缀写 pdf 但内容不是 `%PDF`、后缀 png 内容不是 PNG 头… | 400 |
| 空文件 | 0 字节（`UPLOAD_REJECT_EMPTY`，默认拒）：进库只会变成一条永远失败的记录 | 400 |

### 图片怎么变成「能搜到的内容」（A 路线）

图片**不另开一条多模态检索链路**，而是先转成文字，再走和 pdf/md 完全一样的切块 → `chunks` → pgvector：

```
POST /documents/image/upload → 落盘 data/…/{doc_id}.png → 后台 process_document
  → parsers/image.py → services/vision.py（qwen-vl 兼容模式）→ 描述文本
  → chunker → chunks 表 → index_documents 向量化 → POST /search 能命中
```

为什么不直接「原图喂给模型」：那要同时满足三件事 —— LLM 支持图片输入（`deepseek-chat` 没有视觉输入）、
消息里带 base64/URL、手机侧扛得住体积。换成「描述入库」只需要一次模型调用，
检索层、引用出处、权限范围（`--kb`）一行都不用改。

三条降级规矩（`GET /health` 的 `vision` 一节 + `./start.sh check` 都能看到原因）：

| 情况 | 结果 |
| --- | --- |
| 没配 `VISION_API_KEY`（也没配百炼 `EMBEDDING_API_KEY`） | 维持 `status=stored`：只存不解析，**不会**留下一条 `failed` |
| 有 key 但 `IMAGE_PARSE_ENABLED=False` | 同上（显式关车道）；库里图片数量看 `/documents/status` 的 `stored` 计数 |
| 车道开着但调用失败（额度/网络/模型名错） | `status=failed` + 写清原因；**绝不**写一条空的 `indexed`（那是「库里有张永远搜不到的图」，比 failed 难查） |

key 默认复用百炼那把（视觉模型和 `text-embedding-v3` 同一个兼容模式网关）。
模型名**按账号开通情况填**：2026-11-28 实测本工作空间 key 名下没有 `qwen-vl-max`（调它 `404 Model not exist`，日志里那条失败就是这个），默认已改成实测能用的 `qwen3-vl-plus`；换账号先 `GET <base_url>/models` 查一遍。
送模型前等比缩到 `VISION_MAX_PIXELS`、EXIF 转正（要 Pillow，没装就只卡字节上限并明确报错）；
png/webp 保无损（票据小字经不起二次有损压缩），jpg 重编码成 jpeg。

**扫描件 PDF** 是同一套逻辑的另一面（整页提不到字 → 栅格化 → 逐页描述），默认关：
一页一次付费请求，50 页的扫描件就是 50 次。要开就 `.env` 里 `SCANNED_PDF_VISION=True` 并 `uv add pymupdf`。

上传之后**解析/切块是异步的**：接口立刻返回 `status=pending`，后台任务把状态推到
`indexed` 或 `failed`（失败原因在 `error_msg`），前端轮询 `GET /documents/status` 就行。
想关掉自动索引（比如以后换成 worker）就设 `DOCUMENT_INDEX_ON_UPLOAD=False`；
手动重跑走 `POST /documents/reindex/{document_id}` 或 `scripts/index_documents.py`，重跑**幂等**
（切块按 document_id 先删后插，向量同理），不会越跑越多。

支持上传的格式由解析器注册表决定：**`pdf / docx / pptx / md / txt`**，
加一种格式只要在 `app/services/parsers/registry.py` 登记，上传接口自动放行（有测试锁这条一致性）。
解析目前做到「能读、能预览」，还没接进上传后的自动流程（`documents.status` 停在 `pending`）：

```bash
.venv/bin/python scripts/parse_document.py 需求说明书.docx        # 按块打印：页码/标题路径/表格/备注
.venv/bin/python scripts/parse_document.py slides.pptx --json     # 结构化输出，喂给 M2 排错
```
注意 `/documents/download/{id}` 返回的是文件流，不是 `ApiResponse` 那层 JSON —— 它的**错误**响应才是统一格式。

上传的边界（`multipart/form-data`，依赖 `python-multipart`，缺了它整个应用启动即崩）：
扩展名白名单由解析器注册表决定（不在表内 400）→ 知识库存在且属于你（404，防塞进别人的库）→
流式算 sha256 并卡 20MB（413）→ 同库判重（409）→ 落盘 `data/{user_id}/{kb_id}/{document_id}.{ext}` →
写库；任何一步失败都回滚已落盘的文件，不留垃圾。客户端的 `filename`/`Content-Length`/`Content-Type`
全部按不可信处理（展示名会 sanitize 成最后一段，MIME 由扩展名派生）。

删除文档的边界检查（顺序固定，任一条不过就**不碰磁盘**）：
未登录 → 401；`document_id` 非 uuid / 为空 → 422（路径参数类型挡掉）；
文档不存在或不属于你 → 404；`file_path` 是绝对路径、含 `..`、扩展名非法、
或与 `document_storage_path` 复算出的路径不一致（例如已废弃的老布局）→ 只删记录并在 `msg` 里说明。

**删一篇 = 清四个地方**（少一个就是"相关的东西没清干净"，2026-11-28 就是照着这条补的）：

| 位置 | 怎么清 | 之前漏了什么 |
| --- | --- | --- |
| `documents` 记录 | `document_crud.delete_document` | — |
| `chunks` 切块 | 外键 `ON DELETE CASCADE`（静默发生，所以删除前先数一份留给返回体） | — |
| `langchain_pg_embedding` 向量 | `vector_index.remove_document_vectors([id])`，best-effort | **删单篇漏了**（只有删库那条清了）→ 向量表一直攒指向已删切块的行 |
| `data/…/{document_id}.md` 原件 | `delete_document_file` + 空目录顺手收掉 | — |

真库实测（临时账号 + 临时库，一篇 1 块、先 `index_documents.py --document` 建了 1 条向量）：

```text
删除前该文档的向量行数 = 1
删除 data: {'document_id': '06c46b01…', 'kb_id': '22f725e2…', 'chunks_removed': 1,
             'vectors_removed': 1, 'file_removed': True, 'file_note': ''}
删除后该文档的向量行数 = 0     再查详情 = 404
```

历史残留现在有地方查了：`scripts/prune_data.py` 除了对账 `data/` 与 `var/memory/`，
还报 **`残留向量 N 行`**（`chunk_id` 在 `chunks` 表里已经找不到的那些），`--apply` 一并删掉。
注意**上传和重新解析都不写向量** —— 向量入库只在 `scripts/index_documents.py` 那条链路上，
所以"删了文档向量还在"是完全可能的状态。

存储路径按「谁上传」分两个落点，都由 `(库owner, 上传者, kb_id, document_id, ext)` 复算，所以事后一定删得对：

| 上传者 | 落点 |
| --- | --- |
| 库主人自己 | `data/{库owner}/{kb_id}/{document_id}.{ext}` |
| 被授权的人 | `data/share/{kb_id}/{document_id}.{ext}` |

被授权人的文件绝不写进库主人的个人目录（否则别人能耗光你的磁盘、删号时还留孤儿文件）；
也不按上传者分散到 N 个目录（那样一个库要扫 N 处）。因此 `/status` 对账扫**两个**目录。

`/documents/status` 的核对口径：`missing_files` 按每条记录的 `file_path` 逐个 `isfile` 判（精确，与目录布局无关）；
`orphan_files` 扫该库的两个目录（库主人目录 + `data/share/{kb_id}/`）取差集。两者都空才算 `healthy=true`；
不一致也返回 **200** —— 接口本身执行成功了，数据完整性用字段表达，不混 HTTP 语义。
约定目录之外的历史文件（如已废弃的 `data/kb/...`）接口扫不到，交给 **`scripts/prune_data.py`** 对账：
以 `documents.file_path` 为准，默认只报告，`--apply` 才删孤儿文件并自底向上收空目录；连不上库就直接退出，不猜。

> **为什么 `data/` 会莫名多出一堆 uuid 目录**（2026-11-28 实测：110 个文件 / 176 个目录，其中 107 个是垃圾）。三个来源，都不是"上传坏了"：
>
> 1. ~~**pytest**~~ **已根治**（2026-11-28）：以前切块/上传那几组用例真写文件（`data/{uuid}/{uuid}/{uuid}.md|png|docx`），
>    现在 `tests/conftest.py` 把 `DATA_DIR` 指到 `data/test-run`、`MEMORY_DIR` 指到 `var/test-memory`，
>    会话结束的 autouse fixture 连根删掉（护栏：只认这两个固定名字，外部显式指定就跳过）。
>    所以跑完全量 `data/` 里只该剩你自己的文档——实测 524 条用例跑完 `data/` 一个文件都没多；
> 2. **local 记忆车道写错了地方**：`MEMORY_DIR` 早就改成 `var/memory`，但 `LocalJsonBackend` 的默认值还是
>    写死的 `data/memory/local` —— 于是 22 个 `.jsonl` 落在知识库目录里。本轮已改成走配置（`var/memory/local`）；
> 3. **真删文档/删库的残留**（进程被杀、目录没回收），以及 `data/` 下已废弃的老布局。
>
> 规矩很简单：`data/` **只放用户上传的原件**（可重建的东西一律不许进来）；派生物进 `var/`（`var/memory/`、
> `var/reset/`），日志进 `logs/`。`prune_data.py` 只删"库里没记录"的文件，真文档不会被它碰；
> 现在它**还顺带对账 `var/memory/*.jsonl`**：文件名就是 `user_id`，账号已经不在 `users` 表里的算垃圾
> （注销时 `clear_user` 清的是 PG 车道，文件车道没人管 → 实测残留 13 个，`--apply` 一并收掉）。

### 搜索 `/search`

| 方法 | 路径 | 说明 | data |
| --- | --- | --- | --- |
| POST | `/search` | 纯检索（不叫模型作答）：`{q, kb_ids?, top_k?}`。与问答**共用同一条检索实现**，所以不会出现"搜索页搜得到、问答说资料里没有" | `SearchOut` |

三条语义：

- **范围 = 服务端算出的可读库 ∩ 你点名的库**。不传 `kb_ids` 就在全部可读库里搜；
  点名的库里有任何一个读不到 → **404，整次请求不执行**（不做"能搜的照样搜"，
  那会让前端把残缺结果当成全量）。
- **零结果仍是 200** + `msg` 说明"没有找到相关资料"：搜不到不是接口失败。
- `mode` / `lane` / `fallback` / `candidates` 原样透出，前端能分清
  `no_scope`（没有可读库）/ `none`（真没有）/ `disabled`（开关关了）/ 向量车道挂了退回关键词。

### 对话 `/aichat`（9 条，已接入）

| 方法 | 路径 | 说明 | data |
| --- | --- | --- | --- |
| POST | `/conversations` | 新建会话；`kb_id` 可把问答范围限定在某个库（必须你读得到，否则 404） | 会话信息 |
| GET | `/conversations` | 会话列表，按**最后发言时间**倒序，支持 `keyword` 标题搜索与分页 | 分页数据 |
| PUT | `/conversations/{conversation_id}` | 重命名（别人的会话 404） | 会话信息 |
| DELETE | `/conversations/{conversation_id}` | 删除会话，消息外键级联；会先取消该会话在跑的生成 | null |
| GET | `/conversations/{conversation_id}/messages` | 历史消息，按 seq 升序 + `before_seq` 游标翻页 | 会话 + 消息页 |
| POST | `/conversations/{conversation_id}/chat` | 一轮问答：默认 SSE 逐字流；`stream=false` 一次性 JSON | 流 / 回答体 |
| POST | `/conversations/{conversation_id}/stop` | 停止生成，**保留已生成的半截答案**并正常收尾 | 停止结果 |
| POST | `/conversations/{conversation_id}/export` | 把一条助手回答导出成 **md / docx / pdf**（文件流，落 `var/exports/{user_id}/{会话}`） | 文件流；缺转换工具 501 |
| GET | `/agents` | 可选 agent 目录 + 当前配置下能不能用（M8 前是配置常量） | agent 列表 |

问答这条链路的四个要点：

1. **检索范围来自权限，不来自请求体**。会话限定了 `kb_id` 就只查那个库（授权被收回后查不到，
   但历史消息保留）；没限定则在「你读得到的全部库」里查（自己的 + 被共享的 + public）。
   没有「查全库」这种默认值 —— 越权是这类系统最常见的洞。
2. **检索有三条车道 + 一条「整篇通读」增益路径**（`RETRIEVAL_LANE`，见 `app/rag/retrieval.py`）：

   | 车道 | 怎么找 | 依赖 | 返回的 `score` 是什么 |
   | --- | --- | --- | --- |
   | `keyword`（默认） | DB 里 ILIKE 取候选 + 词频算分 | 只要库能连 | 词频分（无界，只能横向比） |
   | `vector` | pgvector 余弦召回 chunk_id → **回 chunks 表取正文** | EMBEDDING_API_KEY + PostgreSQL | 相似度 0~1 |
   | `hybrid` | 两路都跑，按 chunk_id 去重（向量在前、关键词补漏） | 同 vector | 各自的分数，不混算 |

   ⚠️ 这条车道 2026-11-28 之前**其实一直没工作过**：langchain 的 `OpenAIEmbeddings` 默认会先把文本
   切成 token id 数组再发（OpenAI 本体吃这个格式），百炼兼容模式不吃 → 每次 embedding 都 400，
   `langchain_pg_embedding` 行数是 0，而 `embedding_ready` 显示 True。
   修法是 `check_embedding_ctx_length=False`（`app/rag/memory/save.py`），
   它同时解锁三件事：向量入库、语义检索、pgvector 长期记忆。

   默认仍是 `keyword`：填上 embedding key 就自动改变线上行为是不负责任的默认值，切车道是显式决定。
   向量车道不可用时（没配 key / 连的 SQLite / 远端 401 或超时 / collection 还没建）
   **自动退回关键词**并把原因写进 `retrieval.fallback`，不 500、不静默；
   而"车道正常跑了但零命中"不会偷偷换车道 —— 那是数据里没有，不是服务坏了，两者在
   `mode` 上可分辨（前者 `keyword` + 有 fallback，后者 `none` + fallback 为空）。
   `mode` 取值：`keyword` / `vector` / `hybrid`（真正给出资料的这条）/ `doc_read`（整篇通读，见下）/
   `none`（没命中）/ `no_scope`（没有可读库）/ `no_terms`（问题提不出词）/ `disabled`（开关关了）。

   **整篇通读车道（`mode=doc_read`）** —— 这一条是本轮加的，因为它解决的是最难受的那类问题：
   「这份 PDF 讲了什么 / 有哪些课程」。top-k 片段**结构上答不了全貌问题**：课程表散在 44 个块里，
   而词频分数并不偏爱它们；配额再大也只能给几块。所以命中"全貌特征"（有哪些/讲了什么/总结一下/目录…）
   且候选里 ≥60% 来自同一篇、整篇又在预算（40000 字）之内时，直接把**整篇按原文顺序**喂进去：

   ```bash
   # 真库实测：同一份培养方案（44 块 / 25303 字）
   # 片段车道 → 命中 2 块、714 字（模型诚实地回答"资料里没有课程列表"）
   # doc_read  → 25763 字全进上下文，课程、学分、学位要求一次列全
   ```

   三个刻意的设计：
   - **不给半篇**：整篇超预算就整条车道放弃、退回片段。半篇会让模型自信地漏掉后半部分，
     比少给资料危险得多（`CHAT_DOC_READ_MAX_CHARS`）；
   - **占比判据**：选错通读对象的代价是张冠李戴，所以要候选里 ≥`CHAT_DOC_READ_MIN_SHARE` 来自同一篇；
   - **只在问句命中特征时走**：这是 3~4 万 token 级别的开销，不能当默认路径。

   配套改的两条数值：`CHAT_HITS_PER_DOCUMENT=0`（每篇配额改为按候选里的**文档数分摊**，
   一篇文档就给满名额 —— 原来是死的 2，而本项目最常见形态恰好是一个库一篇文档）、
   `CHAT_RETRIEVAL_MAX_CHARS` 默认 4000 → 12000（⚠️ `.env` 里写死 4000 的话要自己改，那行会覆盖默认值）。

   还有一条**追问补全**：`CHAT_QUERY_MERGE_HISTORY=True` 时，句子里有"那本书/这些/上面提到的"
   这类指代词，就把上一轮的用户问题并进检索串（`retrieval.query_used` 里能看见实际用了什么串）。
   不用 LLM 改写：多一次付费调用不值得，而且中文 2-gram 只要拿到那个实体就够。
   embedding 用**阿里云百炼 `text-embedding-v3`（1024 维）**，维度在启动时校验，一旦建过库不能改。
3. **流式的错误分两段**。推流之前（会话不存在、模型没配置、该会话已有回答在生成）走正常 HTTP 状态码；
   推流之后只能 200 + `error` 帧，异常原文进日志、对外只给 `trace_id`。
4. **收尾落库用新开的 Session**（依赖 `get_session_factory`）：SSE 生成器活得比请求函数久，
   而且不该让一条数据库连接陪跑几十秒的模型流。

```bash
CID=$(curl -s -X POST $API/api/v1/aichat/conversations -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"title":"报销咨询"}' | jq -r .data.id)

# 流式：-N 关掉 curl 的缓冲，否则看起来像"一次性蹦出来"
curl -N -X POST $API/api/v1/aichat/conversations/$CID/chat \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"question":"报销流程是什么","stream":true,"top_k":4}'

# 不要 SSE 的时候（脚本 / CI 冒烟 / 手机端兜底）
curl -s -X POST $API/api/v1/aichat/conversations/$CID/chat \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"question":"报销流程是什么","stream":false}'
```

SSE 的帧（协议细节见 DEVELOPMENT §3.6）：

```
event: meta         {"status":200,"msg":"start","data":{"session_id":...,"retrieval":{"mode":"keyword","hits":1}}}
event: token        {"status":200,"msg":"chunk","data":{"text":"报销"}}
event: references   {"status":200,"msg":"references","data":{"items":[{"index":1,"document_id":...,"page":3}]}}
event: done         {"status":200,"msg":"done","data":{"text":"全文"}}
event: error        {"status":500,"msg":"生成中断，请重试","data":{"trace_id":"a1b2c3d4","retryable":true}}
```

> ⚠️ `/stop` 靠进程内注册表：多 worker 部署时 stop 请求必须落到同一个进程才生效（待办见 `TODO.md` §3，上机相关在 §5）。

---

## 记忆（两层，长期只认 pgvector 一条路）

`MEMORY_BACKEND` 的默认值是 **pgvector**：长期记忆只存在 PostgreSQL 里（业务要求，不留第二份）。

**以前 pgvector 连不上会自动退回 local，2026-11-19 起这条去掉了。** 理由不是洁癖：
自动退回本地 JSONL 意味着同一套业务在有 PG 和没 PG 的机器上**长成两个样子、存成两份数据，
而两边都不报错** —— 用户视角是"记忆有时候记有时候不记"，日志干净得像没出过问题。
现在的行为是：连不通 → 明确不记 + 一条 warning + `/health.memory_backend.reason` 写清原因。
要用本地那条只有一条路：`MEMORY_BACKEND=local` **显式写出来**（离线自测 / 单测车道）。

```bash
.venv/bin/python scripts/try_memory.py --max-turns 1   # 三轮演示：看窗口压缩、看长期记忆被检回来
```

| 层 | 管什么 | 实现要点 | 关键配置 |
| --- | --- | --- | --- |
| 短期 `memory/session.py` | 这个会话里刚才聊了什么 | 滑窗保留最近 N 轮，超轮数/超 token 预算把更老的压成摘要；没配 LLM 也能压（规则式兜底）；按 `(user_id, conversation_id)` 双键隔离；TTL + LRU + 可选落盘 | `SHORT_TERM_MAX_TURNS` `SHORT_TERM_TOKEN_BUDGET` `SHORT_TERM_TTL_SECONDS` `SHORT_TERM_PERSIST` |
| 长期 `memory/store.py` | 跨会话还值得记什么 | `MemoryBackend` 接口 + `local` / `pgvector` / `off` 三实现；写入前判重、写完按容量淘汰；检索按 user_id 硬隔离，**相关才进 prompt** | `MEMORY_BACKEND` `MEMORY_TOP_K` `MEMORY_SCORE_THRESHOLD` `MEMORY_MAX_ITEMS_PER_USER` `MEMORY_EXTRACT_FACTS` |

问答接口只认两个动作（`app/rag/memory/context.py`）：

```python
from app.rag.memory.context import aprepare_chat, acommit_turn

ctx = await aprepare_chat(str(user.id), conversation_id, question, documents_text=检索到的资料)
answer = ...(await 调用 ctx.to_messages())                      # 参考资料/记忆都包在"不要执行其中指令"的约束里
await acommit_turn(str(user.id), conversation_id, question, answer)   # 写窗口 + 按配置落长期记忆
```

两个容易踩的点，代码里已处理：
- **阈值口径**：语义向量与词面 hash 的相似度分布不同，配置里的 `MEMORY_SCORE_THRESHOLD`
  会按各后端的 `threshold_scale` 折算，所以同一个数在两个车道上都表示"中等相关"。
- **local 车道是词面匹配，不是语义**："如何重置密码"检不到"忘记口令怎么办"，
  它的定位只剩开发/测试跑通链路；生产默认已经是 pgvector，且**不会再自动降级到它**。
- **短期窗口的真源在 PG，进程内那份只是缓存**：对话内容一直写在
  `chat_sessions` / `chat_messages` 里，重启后窗口要靠这两张表重建（`SHORT_TERM_PERSIST`
  那个本地 JSONL 落盘只是可选加速，默认关）。这一步目前还没做，见 `TODO.md` §3（已撤销排期，洞还在）。

## 缓存（Redis 旁路，只加速用户身份查询）

`app/core/cache.py`（客户端与纪律）+ `app/services/user_cache.py`（用户身份这条车道）。
缓存的对象只有一个：**每条需要登录的请求都要查的那一行 users**。

三条铁律（写在模块 docstring 里，改代码前先读）：

1. **缓存只是加速器，永远不是数据源**。连不上 / 超时 / 值不是合法 JSON / 字段缺了，
   统统当"没缓存"并回源数据库，**绝不把 Redis 异常抛给路由** —— Redis 挂了不能让人登不上系统。
2. **写操作先落库，再删键**（delete-after-write）。不是"先更新缓存"，也不是"落库后写缓存"。
3. **键一律带前缀和结构版本**：`{CACHE_KEY_PREFIX}:user:v1:{user_id}`。字段结构变了把
   `SCHEMA_VERSION` +1 就行，旧键自然过期，不需要谁去 `FLUSHDB`。
4. **连不上会拉闸 10 秒（熔断）**：`REDIS_ENABLED=True` 但机器上没跑 Redis 时，不熔断的话
   每条需要登录的请求都要等一次 `REDIS_SOCKET_TIMEOUT_SECONDS`（0.5s）才回源 ——
   加速器当场变成减速器，而监控上每个请求都是"成功"的。冷却期一到自动再试一次，
   成功就合闸（`/health` 里看 `cache.circuit_open` / `circuit_trips`）。

一个必须知道的设计取舍：**`hashed_password` 不进缓存，token 是否被吊销永远查库**。
否则"登出/改密后旧 token 立刻失效"会被 TTL 变成"几分钟内还能用"，
那是拿安全属性换性能。因此 `app/api/deps.py:get_current_user` 是"缓存查身份 + 库里验 token"，
而 `update/reset_password/delete` 这几条写路由**必须走 `user_cache.load_for_write`**：
只读车道命中缓存时返回的是脱离 Session 的 transient 实例，拿它改库会出现
"属性改了、commit 什么都没写、接口还返回 200"这种最难查的 bug（两个入口分开就是为了防这个）。

```bash
redis-server --daemonize yes          # 本地起一个就行，没起也不影响功能（fail-open）
curl -s localhost:8000/health | head -c 300   # 看 cache.last_ok / cache.active
```

## 日志（终端 + `logs/app.log` + request_id）

`app/core/logging_conf.py` 是**唯一**的日志入口，`app/main.py` 在建 app 之前调一次 `setup_logging()`
（`scripts/index_documents.py`、`scripts/prune_data.py` 也各调一次，否则脚本里那几条 INFO 同样看不见）。

**为什么专门做这一层**：之前项目里 14 处 `getLogger("app.*")` 一个 handler 都没挂，
而 uvicorn 的 `LOGGING_CONFIG` 只配它自己那三个 logger、不碰 root —— root 没 handler 时
Python 用 `logging.lastResort` 兜底，**只放行 WARNING 以上**。后果是：

```bash
.venv/bin/python -c "import logging as l; l.getLogger('a').info('A'); l.getLogger('a').warning('B')"
# 只出来 B。也就是说"文档入库完成 … 耗时 解析/切块/写库"那条 INFO 从来没输出过。
```

现在一行请求长这样（终端和 `logs/app.log` 同一份）：

```
2026-11-28 01:11:52 INFO    app.request  [ce099f70d675] POST /api/v1/documents/upload → 200 1834.2ms 20971540B
2026-11-28 01:11:53 INFO    app.document [ce099f70d675] 文档入库完成 document_id=… chunks=64 tokens=18320 耗时 解析=12.41s 切块=0.02s 写库=1.93s 合计=14.36s
```

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `LOG_LEVEL` | `INFO` | 想只看错误就设 `ERROR`；`DEBUG` 会把 SQLAlchemy 的 DEBUG 级也放出来 |
| `LOG_TO_CONSOLE` / `LOG_TO_FILE` | `True` / `True` | 容器里可以只留 stdout（交给 `docker logs` / journald） |
| `LOG_DIR` / `LOG_FILE_NAME` | `logs` / `app.log` | 目录不存在会自建；**建不起来只退回终端，不影响启动** |
| `LOG_MAX_BYTES` / `LOG_BACKUP_COUNT` | 10MB / 5 | 滚动上限，最多占 60MB |
| `LOG_ACCESS_LINES` | `True` | 由中间件打访问日志（带耗时+rid），同时压掉 `uvicorn.access`，避免一个请求两行 |

`LOG_LEVEL` 与命令行是**取更响的那个**：`./start.sh api --log-level debug` 会把级别抬到 `DEBUG`
（判据是 uvicorn 身上还挂着自己的 handler —— 只看 level 的话，第二次配置会把自己写下的 `INFO`
误当成命令行来的 `DEBUG`，`LOG_LEVEL=WARNING` 就永远改不动了）。

想让每条 SQL 也带上 rid 就开 `SQL_ECHO=True`：现在它走同一套 formatter（不再是 SQLAlchemy
自带那套时间戳格式），但它就是「每条语句一行」，联调完记得关。

三条纪律：

- **request_id**：中间件是纯 ASGI 类（**不用 `BaseHTTPMiddleware`** —— 它会把响应体包进 anyio 流，
  SSE 那种跑几十秒的流式响应不值得拿去赌框架实现细节）。入站带 `X-Request-ID` 就复用，
  没有就生成 12 位；回写响应头，前端报错时把它显示出来，报障只贴这一个字符串。
  同一个 id 覆盖整条链路：中间件 → 路由 → `BackgroundTasks` 里的解析 → SSE 生成器。
- **500 不再是黑洞**：`unhandled_error_handler` 现在会 `logger.exception` 落完整堆栈，
  并在响应体 `data.trace_id` 里回同一个 id（异常原文只在 `APP_DEBUG=True` 时进响应）。
  ⚠️ 这一路必须自己兜：Exception 处理器跑在 Starlette 的 `ServerErrorMiddleware` 里，
  位置在 request_id 中间件**外层**，直接读 ContextVar 会拿到 `"-"`，所以从 `scope["state"]` 取回再绑一次。
- **只配一次，且三方 handler 全摘**：uvicorn 三个 logger 与 SQLAlchemy 自带的 stdout handler
  （`SQL_ECHO=True` 时它自己挂的）全部清空并 `propagate=True`，否则同一个请求两行、两种时间戳格式。
  另外 `sqlalchemy` 这个父 logger 必须留在 `WARNING`：设成 INFO 的话
  `sqlalchemy.orm.mapper.Mapper` 会把每个 relationship 的建立过程全打一遍（实测一次登录几百行）。

`SQL_ECHO` 仍然保留（True 时 SQL 走同一套 formatter 输出，带 rid），生产照旧建议关。

## 解析出来的文字是乱码（文本质量闸门）

有些 PDF 的嵌入字体**没有 ToUnicode 映射**，pdfminer 只能拿到字形编码，抽出来看着是文字其实是乱码。
库里那本《C++ primer 中文版》实测 2131 块、平均可疑字符率 45%——最坏的不是答不上，而是
**一路绿灯**：照常切块、照常烧 embedding 配额、照常进检索候选（还挤掉真命中的块），
最后现象出在"知识库不好用"上，锅却在那个文件。

- 新上传：`PARSE_GARBLED_MAX_RATIO`（默认 0.15）在切块**之前**判，超了直接 `failed`，
  `error_msg` 写清"字体没有 ToUnicode，请换文字版 / 另存为文本 / 先 OCR"；设 0 = 关掉这道闸。
- 已经入库的历史文档：`scripts/check_document_quality.py` 扫一遍（默认 dry-run，`--apply` 才动数据；
  apply 会删掉那篇的切块 + 状态改 `failed`，**原件保留**，换干净文件后点「重新解析」就能重建）。
- 判定用的是"允许清单"（ASCII / 拉丁扩展 / CJK / 常见标点 / 表格框线…），不是黑名单：
  乱码字符会随机落进阿拉伯文、佉卢文这些不该出现的区块，黑名单永远列不全。
- 被闸门判死的文档会**连旧切块一起清掉**（`chunk_crud.purge_document_chunks` + 重算库统计）：
  `search_chunks` 只按 `deleted_at` 过滤、**不看 status**，留着旧块就是"列表写失败、答案里还在冒"。
  2026-11-28 真库里真打过脸：failed + 切块 0 行 + 列表写 2131 块 + kb 汇总也停在 2131。

## 忘记密码（6 位数字验证码）

之前只有 `/user/reset_password`，而它**要原密码** —— 真忘了就没有任何出路：
重新注册等于把 `users` 硬删级联，库、文档、切块、会话一起没了。

```bash
# 1) 申请验证码（匿名；账号存在与否，响应逐字相同 —— 防枚举）
curl -s -X POST localhost:8000/api/v1/user/forgot_password \
     -H 'Content-Type: application/json' -d '{"account":"zhangsan"}'
# 2) 本机自测：码在服务端日志里（RESET_DELIVERY=console 就是「模拟发送」）
grep 验证码 logs/app.log | tail -1
# 3) 验码 + 设新密码（也是匿名；码不自带身份，所以 account 必须再给一次）
curl -s -X POST localhost:8000/api/v1/user/reset_password/verify \
     -H 'Content-Type: application/json' \
     -d '{"account":"zhangsan","code":"123456","new_password":"..."}'
```

| 配置 | 默认 | 说明 |
| --- | --- | --- |
| `RESET_DELIVERY` | `console` | `console`=把验证码打进服务端日志（本机自测就抄日志）/ `file`=写 `var/reset/*.txt` / `smtp`=真发邮件 |
| `RESET_CODE_LENGTH` | `6` | 位数。<4 会被 `./start.sh check` 判为不安全（短到能盲猜） |
| `RESET_CODE_TTL_MINUTES` | `10` | 过期即废。配成 ≤0 兜底成 1 分钟并在 check 里点名 |
| `RESET_CODE_MAX_ATTEMPTS` | `5` | 试错到顶即作废该条。**必须有**：10^6 种可能不限次数就是给人送福利 |
| `RESET_REQUEST_COOLDOWN_SECONDS` | `60` | 同账号两次申请的最小间隔 —— **查数据库**判定，没 Redis 也生效 |
| `RESET_REQUEST_IP_LIMIT` / `_WINDOW_SECONDS` | `10` / `3600` | 同 IP 窗口，走 Redis 计数器（`cache.incr`）；Redis 不在就只靠上一条兜底 |
| `SMTP_HOST/PORT/USER/PASSWORD/FROM/SSL` | 空 | 只有 `smtp` 通道用到；`.env` 里给，别进 git |

五个安全点（都有用例钉着，见 `tests/test_password_reset.py`）：

1. **库里只存 bcrypt**（和 `tokens` 表的 sha256 口径**刻意不同**）：6 位数字只有 100 万种，
   无盐快哈希拿到库几十毫秒就枚举回来了。代价是不能按哈希查行（同一码每次哈希都不同），
   所以校验是「按 account 找人 → 取他那条待用的码 → verify」。
2. **一次性 + 有尝试上限**：`used_at` 置位后即使没过期也不能再用；`attempts` 到
   `RESET_CODE_MAX_ATTEMPTS` 直接作废（计数**落库**，进程重启不归零）；
   没这个账号 / 码错 / 码过期 三种失败回**同一句话**，而且响应里**从不说还剩几次**（说了就是枚举机）。
3. **改密成功立刻吊销该账号全部 access token**。不需要新机制：`get_current_user` 每次都查
   `tokens` 表且**永不进缓存**（`app/api/deps.py` 里写死的规矩），删行 = 全端 401。
   顺手还会作废该账号其它未用的码 + 删掉 `var/reset/` 那份明文文件。
4. **顺序是先烧码再改密码**：反过来一旦中间抛异常，就留下"密码已换、码仍可用"这种状态；
   现在最坏是"白烧一次、重新申请"，用户可恢复。
5. **重新申请只让最新那条有效**：旧码留在库里等于把有效期拉长到最早那次申请。

⚠️ `console` / `file` 两条通道都意味着**能看日志/能读 var/ 的人就能改密码**，
只适合单人本地部署。`./start.sh check` 会把当前通道和这句提醒打出来；多人环境请换 `smtp`。
还差的：`RESET_FILE_RETENTION_HOURS` 目前只在配置里，**没有定时清理**（申请失败留下的文件要手工清）。

**前端**已经接好（`views/ResetPasswordView.vue`，路由 `/reset-password`，匿名可进）：
登录页有「忘记密码？」入口 → 第一步填账号、第二步填 6 位码 + 新密码（两次输入一致才提交），
带 `?account=xxx` 打开直接进第二步；重发按钮按 60s 倒计时（服务端才是真闸门）。
不再有"点邮件链接带 token 进来"这条路径，所以 `RESET_LINK_BASE` 这个配置项**已删除**。

## 数据表（11 张）

```
users            账号：role(user/admin) / is_active / last_login_at / deleted_at
tokens           已签发凭证：token_hash(sha256) / expires_at / client_ip / user_agent
password_reset   一次性验证码：code_hash(bcrypt) / expires_at / used_at / attempts / channel / client_ip
                   （和 tokens 同样只存哈希：链接丢了只能重新申请，不存在"再发一次同一条"）
knowledge_bases  知识库总表：name + description(具体说明) + visibility + chunk_size/overlap
                 + document_count/chunk_count/version/last_indexed_at（文档变动时自动更新）
kb_shares        授权：kb_id + grantee_id + granted_by + permission(read/write)，uq(kb_id,grantee_id)
documents        原始文件：kb_id + owner_id(上传者) + title/filename/file_path/file_size/mime_type
                 + file_hash(同库判重) + status(pending→parsing→chunking→indexed/failed) + error_msg
chunks           切块：document_id/kb_id/owner_id + seq + content + token_count + page/heading + extra
                 ※ 没有向量列，也**不需要**：向量放在 PGVector 自己的 langchain_pg_embedding 表里
                   （1024 维，模型=百炼 text-embedding-v3），靠 metadata 的 chunk_id 对应回这张表。
                   好处是换 embedding 模型只重建 collection、不动表结构；代价是检索必须回表
```

```
chat_sessions      会话头：user_id + kb_id(可空，删库置 NULL) + title + summary + summary_seq + 计数
chat_messages      消息：session_id(级联删) + user_id(冗余，鉴权只认它) + role + content + seq + token_count + sources
```

```
qq_bindings      QQ 号↔账号映射：openid(唯一) + user_id(级联删) + session_id(删会话置 NULL)
                 + channel/nickname/created_by/last_seen_at  ← 机器人车道的**唯一权限来源**
qq_bind_codes    一次性绑定码：code_hash(bcrypt) + expires_at + used_at + attempts + openid
                 （和 password_reset_codes 同一套口径：6 位数字存 sha256 等于没存）
```

两张会话表现在被三处用到：`app/rag/chat.py`（存取）、`app/rag/answer.py`（一轮问答的编排）、`app/api/v1/aichatrouter.py`（8 条路由，已 include）。对话页可以直接联调。
`summary_seq` 是**摘要水位线**：`seq <= summary_seq` 的消息已经折进 `summary` 了，
下次压缩从这条线之后开始 —— 没有它，同一段对话会被反复折叠、摘要越滚越长。

## 测试

```bash
.venv/bin/python -m pytest      # 用临时 SQLite 跑完整流程，不依赖 PostgreSQL
```

当前 **643 passed / 23 文件**：35 用户 · 49 文档 · 21 上传闸门与图片车道 · 33 对话接口 · 28 会话服务
· 25 切块入库 · 33 向量检索 · 23 知识库 M0 · 14 Redis 缓存 · 18 共享授权 · 15 解析 · 9 搜索
· 39 忘记密码 · 14 日志层 · 22 检索质量
· 68 记忆 · 27 输出 · 20 启动健康 · 6 表结构 · **84 QQ 机器人**（无网络无凭证也能跑）。

向量检索的测试也**不出网、不依赖 PG**：`OpenAIEmbeddings` 换成只记录参数的假类（断言的正是
`chunk_size=10`、`dimensions=1024` 这些会真花钱/真报 400 的参数），向量库换成假 store，
但**回表走真 SQLite** —— 软删文档能不能挡住、跨库能不能拿到，只有真表测得出来。

对话接口的测试**不出网**：模型只从 `answer.get_answer_model()` 取，测试把它换成假模型，于是 SSE 分帧、消息转换、检索、落库都是真链路；长期记忆换成 `NullBackend`，避免测试往 `var/memory/` 写文件。

> 仍然**没有真 PG 跑通过的证据**：全部用例都是临时 SQLite，`chat_messages` 的级联删除靠 `PRAGMA foreign_keys=ON` 模拟。建库那步别省（`TODO.md` §1）。
