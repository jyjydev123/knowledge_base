# TODO —— 真机验收 → Docker → 前端优化 → 接钉钉

> **不再排新功能**。能做的只剩四类：**§1 真机验收（当前唯一阻塞）**、§6 部署前（只剩 Docker，
> 另两件 2026-11-28 已实现）、§4 前端优化（不含新功能）、§8 接钉钉。§2（M0）已完成直接删；
> **§3 / §5 / §7 只留标题不删** —— 代码注释与 `docs/` 里有二十多处 `TODO §N` 引用要落地，标题没了那些就指空。
> ⚠️ "撤销排期"不等于"问题解决了"，那些洞还在，只是不再规划。

已完成并测过的不列在这里：41 条端点（含 **QQ 机器人车道 5 条**，见 §8.7）、切块入库、向量化、检索三车道、两层记忆、SSE 与结构化输出、
Redis 旁路缓存、健康检查、**视觉车道（图片→描述）**、磁盘对账脚本、启动体检、前端第一版，
本轮补的三件事也不列了：**统一日志层**（`logs/app.log` + request_id）、**忘记密码**
（一次性重置令牌 + 前端重置页）、**检索质量**（整篇通读车道 / 每篇配额分摊 / 追问补全检索串 /
乱码闸门 / 修 `check_embedding_ctx_length` 让向量车道第一次真的在跑）
—— **643 passed / 23 个测试文件**，细节与踩坑见 `README.md` 与 `DEVELOPMENT.md` §12。

---

## 1. 真机验收（**现在就是做这件事**）

✅ 日志层已经补上了（§6.3 完成）：`logs/app.log` 会滚，`logger.info` 真能落，
每条日志与响应头都带同一个 `X-Request-ID`。所以 §1.2 那三个耗时数现在**抄得到**，
本轮又加了 **§1.12（检索质量：通读车道 / 每篇配额 / 追问补全 / 乱码闸门 / 向量车道修好）**
与 **§1.13（随手记：Markdown 一键入库）**，和 §1.11 一起在真机这一遍打勾。

逐条打勾的表在 **[docs/TESTPLAN.md](docs/TESTPLAN.md)**（`TC-*` 编号，操作/预期/实际/判定四列）。
本节只留顺序和前置，别在两个文件里各抄一遍。

```bash
sudo systemctl start postgresql@17-main        # 已确认：PG17 起着、\dt 有 13 张（我们的 11 张 + langchain 自建 2 张）、vector 0.8.7 在库内
psql -U postgres -h 127.0.0.1 -d knowledge_base -c '\dt'  # 13 张：我们的 11 张 + langchain 自建 2 张
.venv/bin/python scripts/prune_data.py --apply # 先清测试遗留，否则 §1.3 的孤儿核对全是噪声
./start.sh check                               # 18 项配置体检，全 OK 再往下
SQL_ECHO=False ./start.sh all                  # 关 SQL 回显（否则刷屏）；后端日志同时进 logs/app.log
# 浏览器 http://<本机局域网IP>:5173
```

十个组（每组 5–10 条，展开在 TESTPLAN 对应小节）：

| 组 | 验什么 | 一句话判据 |
| --- | --- | --- |
| 1.1 | 数据库与启动 | `/health` 四节读一遍；故意缺表必须 503；`FOR UPDATE` 并发不丢 version |
| 1.2 | 文档链路 | 状态机走完；日志三个耗时数记下来（**先修 §6.3，否则没这行**）；闸门四条 413/400/400/409；**TC-DOC-09b 计数一致**（判死之后切块行、两处计数、kb 汇总一起归零）；TC-DOC-09c 只有 read 授权点 reindex 是 403；**TC-DOC-09d~09g 失败要弹窗说原因 + 「清除」四处一起清干净（含向量）** |
| 1.3 | 磁盘↔库对账 | prune 的孤儿只该是测试垃圾；删文档/删库两处目录都收干净 |
| 1.4 | **视觉车道**（本轮新实现） | 手机拍的图 → indexed，金额日期**逐字转录**出来；没 key 时是 `stored` 不是 `failed`；模型名填错时 `error_msg` 要给出查 `/models` 的办法（TC-VIS-09，本账号名下没有 `qwen-vl-max`） |
| 1.5 | 检索与向量 | `--all` 真跑一次；降级要在 meta 帧 `retrieval.fallback` 可见；全绿才切 `RETRIEVAL_LANE` |
| 1.6 | **对话与流式**（本轮修了两个前端 bug） | 新建即发即见气泡、逐字往外蹦、409/503 看得见 |
| 1.7 | 权限与共享 | `read` 上传 403；越权一律 404 不泄露"存在" |
| 1.8 | 两层记忆 | `long_term_memory` 是 **collection 名不是表名**（TC-MEM-01）；注销账号必须清掉记忆行（TC-MEM-08）；停 PG 必须"不记 + 给原因"，不许偷偷退本地文件 |
| 1.9 | 缓存与稳定性 | 停 Redis 业务照常；熔断 ~10s 自愈 |
| 1.10 | 手机浏览器 | M9 前置，顺序不能反 |
| 1.11 | **忘记密码与日志**（本轮新实现） | 前端重置页一路点得通；存在/不存在的响应逐字相同；旧 JWT 立刻 401；`grep 耗时 logs/app.log` 有四个数；500 的 rid == `data.trace_id` |
| 1.12 | **检索质量**（本轮新实现） | 全貌问题走 `doc_read`（界面那行小字要显示「整篇通读《篇名》· N 块 / M 字」）；无资料时不许编、能答一半先答一半；乱码 PDF 入库前被拦；每篇配额按文档数分摊；追问能补全检索串；向量车道第一次真的在跑 |
| 1.13 | **随手记入库**（本轮新实现） | 选库只列能写的；入库后走到 `indexed` 并立刻能被搜索/问答召回；同内容再点是 409 且文案说人话；刷新不丢草稿 |

§1 全绿之后 → 建议把 `RETRIEVAL_LANE` 切到 `vector`（前提 TC-RET-01~07 全绿）再复跑一遍 §1.5/§1.6。

## 3. 后端尾巴 —— 撤销排期（标题保留给引用）

原 6 条（SSE 断线续传、重启后短期窗口从 `chat_messages` 重建、启动捡 `parsing/chunking`、`/stop` 多 worker、
登录失败锁定与限流、`data/` 清理脚本）：清理脚本已做（`scripts/prune_data.py`），其余五条撤销。
**行为不变，洞照旧**：断线只能刷新补看、重启后短期窗口是空的、`/stop` 只在单 worker 有效。
**测试隔离已做**（2026-11-28 补上，之前是撤销状态）：`tests/conftest.py` 把
`DATA_DIR=data/test-run`、`MEMORY_DIR=var/test-memory`，会话结束的 autouse fixture 连根删掉
（护栏：只认这两个固定名字，外部显式指定就跳过）。所以**跑全量不再往 `data/` 里丢孤儿**；
改这条要动的地方是 `tests/test_document_api.py` 的三个共用 helper（`canonical_file_path` /
`share_file_path` / `uploaded_files`）+ `test_document_index.py` 的 `DATA_DIR` 常量，
它们一律改成现取 `data_root()`/`share_root()`，**别再写死 "data"**（写死就是 30 条失败）。

## 4. 前端优化（保留）

`TODO §4` 原本第一、二条已做完（前端已实现 + 新建对话的两个 bug 已修，见 §1.6 与 DEVELOPMENT §12）。
剩下这五条是"能用但不够好"，值得继续做，不含新功能：

- [ ] **类型层换成生成物**：`.venv/bin/python scripts/export_openapi.py --types` 出 `schema.d.ts`，
      `client.ts` 改 `openapi-fetch`。现在 `src/api/types.ts` 是手写的 —— 后端改字段前端**不会**编译报错，
      只会运行时读到 `undefined`（当前最大的类型债）
- [ ] **上传进度**：`fetch` 拿不到进度事件，大文件（20MB 上限）只有 loading 态 → 换 XHR 或分片
- [ ] **历史翻页**：一次拉 100 条，长会话要用 `before_seq` 游标做"加载更早"
- [x] ~~**解析失败要说清并给出口**~~ —— 2026-11-28 已做（前端 + 后端各一半）：
      前端 `DocumentsView.vue` 失败行**内联显示原因**（手机上 hover tooltip 点不出来）、
      刚变成 `failed` 的**主动弹窗**给「清除这条 / 再解析一次」两条出路（库里原有的失败项不轰炸），
      顶部「N 篇解析失败」汇总 + 「全部清除」；后端 `DELETE /documents/delete/{id}` 补上**清向量**
      （以前只有删库清）并返回 `DocumentDeleteOut` 逐项交代清了记录/切块/向量/原件。
      真库实测：删一篇 1 块 1 向量的文档 → `vectors_removed=1`、删后该文档向量 0 行、原件文件没了。
      `scripts/prune_data.py` 现在还会报**残留向量**并可 `--apply` 清。
- [ ] **图片预览**：详情页现在只能下载，不显示图本体（`URL.createObjectURL` 那套）
- [ ] **流式途中切走会话**：那一路请求会跑完才放开输入框（`streaming` 占位），改成切走即 abort 或标出"在跑"
- [x] ~~**忘记密码的前端**~~ —— 2026-11-28 已做：`views/ResetPasswordView.vue`（两步，带
      `?token=` 打开直接进第二步）+ 路由 `/reset-password`（public + 不显示底部 tab）+
      `endpoints.ts` 的 `forgotPassword` / `confirmReset`。`vue-tsc` 与 `npm run build` 均通过，
      **但还没和真后端点过一次**（见 §1.11 TC-PWD-11）
- [x] ~~**随手记入库**~~ —— 2026-11-28 已做（用户点名要的小功能）：`views/NoteView.vue` +
      路由 `/note` + 底部 tab 第二格。正文拼成 `.md` 走**现成的** `/documents/upload`，
      **没有新后端接口**（否则就是第二份入库逻辑）。工具条/模板/预览/草稿自动存/预计块数都做进去了。
      后端链路已用临时账号真库实测（indexed → 搜索命中 → 重复 409 → 空文件 400 → 删库收文件），
      **页面本身还没在浏览器点过** → §1.13。
- [ ] 手机浏览器实测本身是**验收**不是优化 → 见 §1.10

## 5. ~~M8 Agent 工具 / M9 上机~~ —— 撤销排期（标题保留给引用）

`app/rag/tools.py`、`chat_sessions.agent` 列、Capacitor 四座桥（文件/返回键/Preferences/通知）、
HTTPS 与反代参数、**refresh token** —— 全部撤销。手机化这条路暂时停在 §1.10（浏览器实测）。

---

## 6. 部署前：只剩 **Docker** 没做

### 6.1 忘记密码 —— ✅ 已完成（2026-11-28，待 §1.11 真机验收）

两条匿名接口 `POST /user/forgot_password`、`POST /user/reset_password/verify` +
新表 `password_reset_codes`（`app/services/password_reset.py` / `app/db/crud/reset_crud.py`）。
**2026-11-28 从「长令牌 + 邮件链接」改成「6 位数字验证码」**（用户要求，本机自测更顺）：
改动不只是格式——短码 10^6 种，**存 sha256 等于没存**，所以换成 bcrypt（代价：不能按哈希查行，
改成「按 account 找人 → 取那条待用的码 → verify」），并新增 `attempts` 上限防在线爆破。
39 条用例（`tests/test_password_reset.py`）钉住：防枚举（三种失败逐字相同、且从不说还剩几次）、
只存 bcrypt、一次性 + 过期即废、**次数用完连正确的码也不能用**、重新申请只认最新那条、
同账号冷却查库判定（没 Redis 也生效）、改密后全端下线、`var/reset/` 明文 0600 且用完即删。
顺带删掉了 `RESET_LINK_BASE` 配置（没有链接了）与真库里的旧表 `password_reset_tokens`。
前端也接好了（`views/ResetPasswordView.vue` + 路由 `/reset-password` + 登录页入口），
真机要验的是那条链接能不能一路走通 → §1.11 TC-PWD-11（前端页面已做完，只缺点一遍）。运维提醒一句：`RESET_DELIVERY` 默认 `console`
= 链接打进服务端日志，多人环境必须换 `smtp`。

### 6.2 Docker（部署前唯一还没动的活）

- **现状**：草案在 `docs/DEPLOYMENT.md` §5.C；实际跑起来全靠 `start.sh` + 本机 PG17 + `.venv`。
  要新增的是 `Dockerfile` + `docker-compose.yml` + **`.dockerignore`（现在没有**，漏了会把
  `.env`/`data/`/`.venv/` 烤进镜像）。
- **结构**：`db` = `pgvector/pgvector:pg17`、`redis` = `redis:7-alpine`、`api` = 两段构建
  （`node:20` 出 `frontend/dist` → uv + python slim 按 `uv.lock` 装依赖；`requirements.txt`
  只是给不熟 uv 的人看的）、`web` = nginx 托管 dist 并反代 `/api`。
- **五个会在容器里重新踩一遍的坑**（都是已经定过的结论）：
  1. api 必须 `--workers 1`：generation registry 和短期窗口都在进程内（§3）；
  2. `depends_on` **不等就绪** → `condition: service_healthy` + db/redis 各自 healthcheck，
     否则首次起来就是 503 循环；api 的 healthcheck 直接打 `/health`（状态码语义当初就为它写）；
  3. 建库分工：db 的 `docker-entrypoint-initdb.d` **只放** `CREATE EXTENSION vector;`，
     建表另跑 `docker compose run --rm api python scripts/init_db.py`
     （`scripts/init_db.sql` 是**快照**，别当迁移文件），并设 `DB_STRICT_STARTUP=True`；
  4. **vite 代理在容器里不存在**：nginx 要自己反代 `/api`，SSE 必须 `proxy_buffering off`
     （DEPLOYMENT §6 那两个参数）；`VITE_API_BASE` 留空走同源、或构建期 `--build-arg` 传，
     忘记密码已改成验证码车道（无链接、无 `RESET_LINK_BASE`），容器里只需保证 `smtp_ready`，
     否则把码打进容器日志等于没人收得到；
  5. 卷：`./data` `./var` `./logs` 必须挂出来（原件没挂 = 重建容器文档全没；
     `var/reset/` 里那是明文令牌，**不要**挂到共享目录），`DATA_DIR`/`VAR_DIR` 写绝对路径。
- **不做**：k8s / helm、镜像仓库推送、CI。
- **验收**：`docker compose up -d --build` → `curl 127.0.0.1:8000/health` 200 →
  手机浏览器走宿主机 IP 完成 上传→indexed→流式问答 → `restart api` 后文档还在 →
  `down` + `up -d` 后 `/health` 仍 200（数据在卷上）→ `logs/app.log` 在宿主机能看到（滚动生效）。

### 6.3 日志处理 —— ✅ 已完成（2026-11-28，待 §1.11 真机验收）

`app/core/logging_conf.py` 的 `setup_logging()` 已接进 `app/main.py`（在建 app 之前）
以及 `scripts/index_documents.py`、`scripts/prune_data.py`：

- 终端 + `logs/app.log`（`RotatingFileHandler`，10MB × 5 份），目录只读时**只退回终端**不影响启动；
- 纯 ASGI 中间件发/复用 `X-Request-ID`，并打一条带耗时的访问日志（`uvicorn.access` 压掉，不留两行）；
- 500 那一路补了 `logger.exception`（原来连 traceback 都不落）+ 响应体 `data.trace_id`；
- uvicorn 三个 logger 与 SQLAlchemy 自带的 stdout handler 全部摘掉交给 root（同一行只打一遍），
  父 logger `sqlalchemy` 留 `WARNING`（设成 INFO 会把 ORM 内部几百行倒出来）；
- 配置：`LOG_LEVEL` / `LOG_TO_CONSOLE` / `LOG_TO_FILE` / `LOG_DIR` / `LOG_FILE_NAME` /
  `LOG_MAX_BYTES` / `LOG_BACKUP_COUNT` / `LOG_ACCESS_LINES`，全部进 `.env.example`。

14 条用例见 `tests/test_logging_conf.py`（第一条就是"`logger.info` 必须真能落地"——
这正是本轮之前的症状）。**没排期的可选项**：JSON 结构化输出、按天轮转、`logs/web.log`。

### 6.4 仍然不做（一句话）

alembic（加表走 `init_db.py`、改列手工 DDL，见 DEPLOYMENT §8；本轮把 `password_reset_tokens`
换成 `password_reset_codes` 就是这么干的：建新表 + `drop` 旧表（旧表只有 1 条待用令牌，
而那条链接随 `/reset_password/confirm` 一起下线了），没写一行迁移）、软删冷静期、审计日志、CI、登录失败锁定
（重置这条车道的限流已经现成：`cache.incr` + 查库冷却，将来登录限流直接复用）。
`scripts/init_db.py --drop` **没有交互确认**这条也不改，敲之前自己确认连的是哪个库。

---

## 7. 表结构（标题保留给引用）

§6.1 要的 `password_reset_codes` **已建**（模型在 `app/db/models.py`，真库也建好了，旧表已删）；
除此之外**不再规划任何表结构变更**：
`chat_sessions.agent` 不加（§5）、`chunks` 不再加列（当初 `embedding` 就是这么定的）。
**§7.5** `DEVELOPMENT.md` §7.5 引用的"图片多模态直答（B 路线）"不做 —— 要等多模态 LLM 便宜到能替掉
现在的"图片→描述→同一条切块链路"（A 路线）为止。

---

## 8.7 QQ 机器人（**已实现，待真机**）

代码与测试都在（`tests/test_qq_bot.py` 84 条，无网络无凭证也能跑），
缺的只有**平台侧的一次配置 + 一次真机**。设计与排障顺序写在 `docs/QQBOT.md`。

| 要做的事 | 命令 / 位置 |
| --- | --- |
| 拿 appid / secret | QQ 开放平台 → 你的机器人 → 开发管理 |
| 先验凭证 | `.venv/bin/python scripts/check_qq_token.py`（只换票 + 取 wss 地址，不建长连接） |
| 填进 `.env` | `QQ_BOT_APP_ID` / `QQ_BOT_APP_SECRET` / `QQ_BOT_ENABLED=True`（17 个键已在文件里，空值待填） |
| **拿到自己的 openid** | 首次是死锁：白名单要 openid，而 openid 只有连上后才有 → 临时 `QQ_BOT_DISCOVERY=True` + 白名单留空，起连接后随便发一句，机器人会把**你自己的** openid 回给你；填进 `QQ_BOT_ADMIN_IDS` 后**立刻把这个开关关回 False**（见 `docs/QQBOT.md` §4b） |
| intents 对齐 | 后台勾选必须等于 `QQ_BOT_INTENT`（默认 33554432 = 群@）。不一致的症状是**连接绿的不回话** |
| 建两张新表 | ✅ 已做（2026-12-08 实测 `init_db.py --check` 11 张齐、原有数据未动） |
| 拉起长连接 | 网页「我的 → QQ 机器人 → 长连接」，或
  `curl -X POST localhost:8000/api/v1/qqchat/gateway/start -H "Authorization: Bearer <管理员token>"`。
  **没有 `./start.sh qq` 这个模式**（刻意不加：另起一个进程连网关 = 两条连接收同一份消息，
  同一条提问被答两遍、烧两份钱；常驻请打开 `QQ_BOT_START_ON_BOOT=True`，见 `docs/DEPLOYMENT.md` §B） |
| 真机验收 | `docs/TESTPLAN.md` **§1.15**（TC-QQ-00~17） |

✅ 2026-12-12 已用真凭证实测：接入点 `wss://api.sgroup.qq.com/websocket`、op 码序列、
心跳单位（平台给 41250 = 毫秒）、READY 字段（只有 session_id/shard/user/version，
**没有 application**）、连接稳定 115 秒 —— 表在 `docs/QQBOT.md` §5。
⚠️ 仍没依据的两处：**被动回复的时效与配额**、**断线期间事件是否补投**（我们一律重新
IDENTIFY）。连不上先按 §5/§7 对，别改业务代码。

---

## 8. 接入钉钉（本文件唯一保留的新功能）

把知识库变成钉钉里能问的东西。三种玩法按投入从小到大，**先只做第 1 种**：

### 8.1 群机器人问答（先做这个）

- 走**钉钉 Stream 模式**（`dingtalk-stream` SDK 反向长连接），**不要**做 HTTP 回调：
  本项目现在没有 HTTPS 也没有公网（§5 撤销了），Stream 模式刚好绕开这一整层前置
- 群里 `@机器人 问题` → 调**已有的** `POST /api/v1/aichat/conversations/{id}/chat` 的 `stream=false` 分支
  （钉钉侧没有 SSE，这条分支本来就为脚本/CI 留着）→ 回答 + `sources` 转 markdown
- **铁律：以发消息的人的身份检索。** unionId 先换成内部 `user_id`，再走 `get_current_user` 那套依赖注入
  与 `kb_access` 判定。绝不允许"机器人借用库主人身份"读全部库 —— 这是这条功能唯一会把权限做穿的地方
- 未绑定 / 无权限的库：回一句明确提示（"你还没绑定账号"/"这个问题在我的可读范围里没找到资料"），
  **不许静默不回**，也不许把别人的库名泄露出来

### 8.2 任务通知（第二步）

解析完成/失败、重索引完成、长答案完成 → 工作通知或群消息。后端已有 `document_crud.update_status`
这个收敛点，挂一个回调即可，别在路由里散着写。顺带可以当 §6.1 的送达通道。

### 8.3 免登 / 扫码登录（可选，最后做）

企业应用 SSO：unionId ↔ `users.id` 绑定后免账号密码。手机端体验最好的一条，但要企业应用凭证，依赖前两步跑顺。

### 8.4 落地要点

- 新目录 `app/integrations/dingtalk/`：`client.py`（access_token，走已有的 `core/cache.py` + Redis）
  / `stream.py`（回调订阅）/ `binding.py`（unionId↔user）。**不要**塞进 `app/rag/`
- 新表 `dingtalk_bindings(user_id, union_id, corp_id, created_at)`：唯一必需的表结构变更。
  unionId **不当** user_id 用，只做映射；`user_id` 外键指向 users，级联删除
- 并发与限流：同一会话同时只一路生成 → 复用已有的 generation registry（409 那条）；
  消息频率用 `core/cache.py` 加计数器，别引新依赖
- 配置：`DINGTALK_ENABLED` / `DINGTALK_CLIENT_ID` / `DINGTALK_CLIENT_SECRET` / `DINGTALK_ROBOT_CODE`
  / `DINGTALK_ALLOWED_CONVERSATIONS`（群白名单，默认空=全拒）/ `DINGTALK_DEFAULT_KB_ID`（可选）
  / `DINGTALK_ANSWER_TOP_K`。key 只进 `.env`
- 车道不可用（未启用/没凭证/token 取不到）时的降级口径与视觉车道一致：**明确报错 + `/health` 给原因**，
  不静默返回空答案；`/health` 加一节 `dingtalk`，`./start.sh check` 加一行

### 8.5 明确不做

通讯录与部门同步、审批流/待办、钉钉文档抓附件入库、AI 助理平台、多租户、消息卡片交互回写。

### 8.6 验收

群里 @机器人 问一句资料里有的内容 → 30 秒内收到带来源的 markdown；问一句只有第三方账号能看的库 →
答不上且不泄露库名；`DINGTALK_ENABLED=False` 时服务照常起、`/health.dingtalk.reason` 说清原因。

---

**执行顺序**：§1 从上往下打完（含新加的 §1.11 / §1.12）→ §6.2 Docker → §4 挑值得的做 → §8 接钉钉。

⚠️ 真机这一遍之前先做两件一次性的事（本轮已经在开发机上做过，但你的数据要自己确认一遍）：
`.venv/bin/python scripts/check_document_quality.py`（历史乱码文档，dry-run 看一眼再 `--apply`）、
`.venv/bin/python scripts/index_documents.py --all`（向量入库——修 `check_embedding_ctx_length`
之前**一条都没成功写入过**，`langchain_pg_embedding` 是 0 行）。之后才谈切 `RETRIEVAL_LANE`。
每完成一个里程碑：`.venv/bin/python -m pytest -o addopts="" -q` 全绿 + 更新本文件 + 一次 commit。
