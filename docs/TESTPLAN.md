# 真机验收计划（L2 集成 + L3 端到端）

> 与 `TODO.md` §1 的十个分组**一一对应**，编号 `TC-<组>-<序>`。
> `TODO.md §1` 是"照做的顺序"，本文件是"打勾的表"——测的时候填右边三列，别填左边。
> 判定只有三种：**通过** / **设计内**（行为符合约定，不是 bug）/ **BUG**（写清楚现象+日志尾巴）。

## 0. 前置（都已确认，不用重查）

```bash
sudo systemctl start postgresql@17-main        # PG 17，端口 5432
.venv/bin/python scripts/init_db.py --check    # 我们的 11 张表齐（含 qq_bindings / qq_bind_codes）
psql -U postgres -h 127.0.0.1 -d knowledge_base -c '\dt'
.venv/bin/python scripts/prune_data.py --apply # 先清测试遗留，否则 §1.3 的孤儿核对全是噪声
./start.sh check                               # 11 项全 OK 再往下
SQL_ECHO=False ./start.sh all                  # 关 SQL 回显（否则刷屏）；后端日志同时落 logs/app.log
```
环境事实：`pgvector 0.8.7` 已装在库内；LLM=DeepSeek、Embedding+Vision=百炼同一把 key；
`RETRIEVAL_LANE` 现在还是 `keyword`（§5 验收通过后才切）。

## 1.1 数据库与启动

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-DB-01 | `curl -s localhost:8000/health \| jq .data` | `status=ok`、`missing_tables=[]`；五节 `database/memory_backend/vision/cache/qq_bot` 都在 | | |
| TC-DB-02 | 读 `cache` 节 | `client_ready` 与 `last_ok` 分开看（前者=建了客户端，后者=真通过一次） | | |
| TC-DB-03 | `psql` 里 `DROP TABLE chunks;` 再打 `/health` | **503** + msg 指到 `scripts/init_db.py` | | |
| TC-DB-04 | 补表后 `DB_STRICT_STARTUP=True ./start.sh` | 缺表时**拒绝启动**（不是带着缺表起来）；验完改回 `False` | | |
| TC-DB-05 | 两个终端对同一库各触发一次改名/重索引 | `knowledge_bases.version` 递增两次，无丢更新（`FOR UPDATE` 只有真 PG 算数） | | |
| TC-DB-06 | 拿 SQLite 跑一遍全量再拿 PG 跑一遍 | 结论差异要写下来（本项目 100% 用例走 SQLite，这一步是唯一对照） | | |

## 1.2 文档链路

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-DOC-01 | 传真 md/txt | `pending→parsing→chunking→indexed`；`grep 耗时 logs/app.log` 把 解析/切块/写库/合计 四个数抄下来（日志层已实现，见 §1.11 TC-LOG-01） | | |
| TC-DOC-02 | 传文本型 PDF | indexed；`/documents/detail?document_id=…` 正文预览与页码对得上 | | |
| TC-DOC-03 | 传扫描件 PDF | `failed` + `error_msg` 含「没有从 PDF 中提取到文字」「SCANNED_PDF_VISION」 | | 设计内 |
| TC-DOC-04 | 传 docx / pptx | indexed；表格/幻灯的 page 语义合理 | | |
| TC-DOC-05 | >20MB 文件 | **413**（流式读的过程中判，不是读完才判） | | |
| TC-DOC-06 | 0 字节文件 | **400** | | |
| TC-DOC-07 | 改名的 .exe 冒充 .pdf | **400**（魔数嗅探） | | |
| TC-DOC-08 | 同库重复传同一文件 | **409**，且磁盘不留第二份 | | |
| TC-DOC-09 | `/documents/reindex/{id}` 点两次 | 幂等：chunks 不翻倍 | | |
| TC-DOC-09b | 把一篇已 indexed 的文档换成乱码内容再 reindex | `failed`；**chunks 表 0 行**、`documents.chunk_count/token_count` 归零、`kb.chunk_count` 重算；`/search` 搜不到它的内容（闸门若留着旧块，检索只看 deleted_at，失败文档还在喂答案） | | |
| TC-DOC-09c | 用只有 `read` 授权的账号点 reindex | **403**「没有写权限」，这是权限判定不是解析坏了 | | |
| TC-DOC-09d | 传一份乱码 PDF 让它变 `failed` | 文档页**当场弹窗**说清原因（`error_msg` 原文），按钮给「清除这条」和「再解析一次」两条出路；
库里**本来就有的**失败项进页面时只内联显示，不重复弹窗（否则每次进来都轰炸） | | |
| TC-DOC-09e | 点「清除」 | 后端 `data` 逐项交代：`chunks_removed`/`vectors_removed`/`file_removed`/`file_note`；
提示语是「已清除：记录已删 · 切块 N 个 · 向量 N 条 · 原件已删」；再去 `data/` 目录看那个文件确实没了 | | |
| TC-DOC-09f | 删完查向量 | `psql -c "select count(*) from langchain_pg_embedding e join langchain_pg_collection c on c.uuid=e.collection_id where c.name='kb_documents' and e.cmetadata->>'document_id'='<删掉的id>';"` = **0**
（以前删单篇不清向量，只有删库清） | | |
| TC-DOC-09g | 多份失败文档时点「全部清除」 | 只清 `status=failed` 的行，`indexed`/`pending` 一个都不碰；二次确认里列出标题；结束后给汇总数 | | |
| TC-DOC-10 | `/documents/list` 分页 + `kb_id` 过滤 + `/download/{id}` | 翻页正确；下回来的文件与原文件 `sha256` 相同 | | |

## 1.3 磁盘 ↔ 数据库对账

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-DISK-01 | `prune_data.py` dry-run | 孤儿只应该是测试遗留；**真文档不在孤儿列表**；漂移=0、缺失=0 | | |
| TC-DISK-02 | `--apply` | 孤儿删掉、空目录自底向上收掉；`find data -type f \| wc -l` 只剩真文档 | | |
| TC-DISK-03 | 删一篇文档 | 磁盘文件真的没了 | | |
| TC-DISK-04 | 删整个知识库 | `data/{owner}/{kb_id}/` 与 `data/share/{kb_id}/` 都收干净；向量也清了（`--check`/检索查不到） | | |
| TC-DISK-05 | 被授权人上传 | 文件落在 `data/share/{kb_id}/`，**没写进库主人目录** | | |
| TC-DISK-06 | 手工往 `data/` 塞一个野文件 → `/documents/status` | `orphan_files` 抓到它 | | |

## 1.4 视觉车道（本轮新实现，重点）

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-VIS-01 | 手机拍票据上传 | `pending → indexed`，无 401/超时 | | |
| TC-VIS-02 | 看 `/documents/detail` 的描述 | 金额、日期、标题**逐字转录**出来了（质量不行要记原文） | | |
| TC-VIS-03 | 上传 >4MB 原图 | 自动缩到 `VISION_MAX_PIXELS` 以内并成功；或给出可操作报错 | | |
| TC-VIS-04 | 透明通道 PNG | indexed（png 走无损，不转 JPEG） | | |
| TC-VIS-05 | 传 `.tiff` / `.heic` | **400**（图片白名单只有 6 种） | | |
| TC-VIS-06 | `POST /search` 用图里的数字搜 | 命中这张图的描述块 | | |
| TC-VIS-07 | 清掉两把 key 重启 → 传图 | 回到 `status=stored`（**不是 failed**），`/health.vision.reason` 说清原因 | | |
| TC-VIS-08 | key 填回来 → 对那张 stored 的点 reindex | 补上描述，不用删了重传 | | |
| TC-VIS-09 | 故意把 `VISION_MODEL` 填成账号没开通的名字（如 `qwen-vl-max`） | `error_msg` 里除了 404 还要写出「账号名下没有该模型 + 怎么查 /models + 换成 qwen3-vl-plus」，不能只甩一句 Model not exist | | |
| TC-VIS-09 | （可选）`uv add pymupdf` + `SCANNED_PDF_VISION=True` 重传扫描件 | 只描述前 5 页；meta 的 `pages_described` 看得见"没全看" | | |

## 1.5 检索与向量

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-RET-01 | `index_documents.py --check` | 报"车道可用" | | |
| TC-RET-02 | `--all` | 全部 indexed 文档进向量库，无批次超限 | | |
| TC-RET-03 | `--kb <id> --query 原话 --lane vector` | 有 0~1 相似度 + 出处（chunk 回表取正文，不是向量表里存的） | | |
| TC-RET-04 | 同问 `--lane hybrid` | 与 vector 的召回差别写一句 | | |
| TC-RET-05 | 改错 `EMBEDDING_API_KEY` 重启后提问 | **显式降级**到 keyword，meta 帧 `retrieval.fallback` 有值，前端显示"已退回" | | |
| TC-RET-06 | 问一个库里绝对没有的词 | 零命中 + **不换车道**（`fallback` 为空） | | |
| TC-RET-07 | A 库提问，B 库有更强的词 | 不越界召回；共享库只搜"我能读的" | | |
| TC-RET-08 | 通过后把 `RETRIEVAL_LANE=vector` 切过来复跑 TC-RET-03/06 | 前端 `sources[].score` 不做绝对阈值判断 | | |

## 1.6 对话与流式（本轮修了两个前端 bug，重点复验）

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-CHAT-01 | 新建对话 → 立刻提问 | 问题气泡**马上**出现，回答气泡出现"生成中" | | |
| TC-CHAT-02 | 全程不刷新 | token **逐字**往外蹦（不是最后整段贴出来） | | |
| TC-CHAT-03 | 同会话连点两次发送 | 第二条 **409**「已有一条正在生成」，且**界面看得见** | | |
| TC-CHAT-04 | 生成中点 `/stop` | 保留已生成的半截答案（不是"回答中断"） | | |
| TC-CHAT-05 | 回答结束刷新页面 | 问题+答案都在、顺序对、`sources` 角标在、首轮标题自动改了 | | |
| TC-CHAT-06 | 流式途中切走会话再回来 | 已知行为：那一路跑完才放开输入（TODO §4）——只记录手感 | | 设计内 |
| TC-CHAT-07 | 首轮不选知识库提问 | `retrieval_mode=no_scope` 且界面提示"没限定范围" | | |
| TC-CHAT-08 | 关掉 `stream` 走 JSON 分支（脚本/CI 用） | `answer` + `turn.appended=2` + `message_count` 递增 | | |

## 1.7 权限 / 共享 / 用户

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-AUTH-01 | `read` 授权的被授权人上传 | **403** | | |
| TC-AUTH-02 | `write` 授权上传 + reindex | 允许；文件落 `data/share/` | | |
| TC-AUTH-03 | 访问别人的文档/库/会话 | **404**（不是 403，不泄露"存在"） | | |
| TC-AUTH-04 | 撤销授权后再访问 | 立即失效（身份缓存不影响 kb 权限判定） | | |
| TC-AUTH-05 | 无 token / 坏 token / 过期 token | 401 且前端自动跳登录页 | | |
| TC-AUTH-06 | 注册重名 / 重邮箱；改资料；改密后用旧 token；注销 | 各行为符合预期（改密后 token 吊销走查库，不受缓存影响） | | |

## 1.8 两层记忆

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-MEM-01 | 聊完一轮后 `psql -c '\dt'` | 一共 **13 张**：我们的 11 张 + PGVector 自建的 `langchain_pg_collection` / `langchain_pg_embedding`；`select name from langchain_pg_collection;` 里出现 `kb_documents` 与 `long_term_memory`（⚠️ 它们是 **collection 名不是表名**，两类向量同住 `langchain_pg_embedding`，靠 `collection_id` 区分） | | |
| TC-MEM-02 | A 会话说过事实 → 新建 B 会话提问 | 带得上（相关才进 prompt） | | |
| TC-MEM-03 | 换账号问同样的话 | **检不到**别人的记忆 | | |
| TC-MEM-04 | 同一事实连说三次 | 判重生效，不多条 | | |
| TC-MEM-05 | 说超过 `MEMORY_MAX_ITEMS_PER_USER` 条 | 淘汰最旧，不无限涨 | | |
| TC-MEM-06 | 连聊 8 轮（`SHORT_TERM_MAX_TURNS=6`） | 老几轮压成摘要，"我第一个问题是什么"仍答得上 | | |
| TC-MEM-07 | `sudo systemctl stop postgresql@17-main` 后提问 | 明确"不记 + `/health` 给原因"；**`data/memory`（现 `var/memory`）不许新增 jsonl** | | |
| TC-MEM-08 | 攒几条记忆后 `POST /user/delete` 注销该账号 | `select count(*) from langchain_pg_embedding e join langchain_pg_collection c on c.uuid=e.collection_id where c.name='long_term_memory' and e.cmetadata->>'user_id'='<那个 id>';` = **0**。外键级联**管不到**这张表（langchain 建的，到 users 没有外键），靠路由显式清；清失败只 warning，注销仍 200 | | |

## 1.9 缓存与稳定性

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-CACHE-01 | 同一用户连打 20 次 `/user/me` | 第二次起走 Redis（`redis-cli info stats \| grep keyspace_` 看 hits 涨） | | |
| TC-CACHE-02 | 停 Redis 再打接口 | 业务照常（fail-open 回源）；日志一条 warning；`/health.cache` 变红但**不改状态码** | | |
| TC-CACHE-03 | Redis 起回来 | 熔断 ~10s 内半开自愈，不用重启进程 | | |
| TC-OPS-01 | 服务 Ctrl+C 再起，接着上一个会话提问 | 短期窗口丢了就记下来（TODO §3 已撤销排期，洞照旧） | | 已知洞 |
| TC-OPS-02 | 传大文件途中杀进程 | 不留半截文件、不留"记录有/文件没有"的脏数据 | | |

## 1.10 手机浏览器（M9 前置）

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-PHONE-01 | 手机同局域网开 `http://<电脑IP>:5173` | 能登录、建库、提问、看流式 | | |
| TC-PHONE-02 | 从**相册选图**上传 | 走 multipart 到后端，尺寸/格式闸门正确 | | |
| TC-PHONE-03 | 键盘弹起 | 输入框不被挡、列表滚到底（`visualViewport`） | | |
| TC-PHONE-04 | 切后台 30s 再回来 | 流断了能不能补看（对应断线续传，已撤销排期）——只记录现象 | | 已知洞 |
| TC-PHONE-05 | 清浏览器数据 | 掉登录但会话数据还在；记下手感（壳里 token 要换 Preferences） | | |

## 1.11 忘记密码与日志（本轮新实现）

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-PWD-01 | `POST /user/forgot_password` 传**存在**的用户名 | 200，msg=「如果该账号存在，重置链接已发出…」 | | |
| TC-PWD-02 | 同上传一个**不存在**的邮箱 | 响应**逐字相同**（防枚举），且表里不多一行 | | |
| TC-PWD-03 | `psql -c "select left(code_hash,4), expires_at, used_at, attempts from password_reset_codes;"` | 串以 `$2b$` 开头（bcrypt），看不到码原文；`attempts` 随错误次数涨 | | |
| TC-PWD-04 | 10 分钟内再申请同一账号 | **429**「申请太频繁，请 N 秒后再试」 | | |
| TC-PWD-05 | 拿到码 → `POST /user/reset_password/verify`（带 account+code+new_password） | 200；**旧 JWT 打 `/user/info` 立刻 401**；旧密码登录 401、新密码 200 | | |
| TC-PWD-06 | 同一条链接再 confirm 一次 | 400，同一句「重置链接无效或已过期」（一次性） | | |
| TC-PWD-07 | 把库里那条 `expires_at` 改到过去再 verify | 必失败，且文案与"没这个账号"逐字一致 |
| TC-PWD-07b | 连错 `RESET_CODE_MAX_ATTEMPTS`(默认 5) 次之后**再输正确的码** | 仍然 400 同一句话（码已被烧，必须重新申请）；`attempts` 落库不受重启影响 | | |
| TC-PWD-08 | `RESET_DELIVERY=file` | 码落 `var/reset/<hash>.txt`（权限 0600）；verify 成功后**文件被删掉** | | |
| TC-PWD-09 | `RESET_DELIVERY=smtp` 但不配 `SMTP_HOST` | 进程照常起；`./start.sh check` 该行变 `!!`；申请时码作废 + 日志 warning，对用户仍是同一句成功 | | |
| TC-PWD-10 | `REDIS_ENABLED=False` 时连发两次申请 | 第二次仍 429（冷却是**查库**判定的，不靠 Redis） | | |
| TC-PWD-11 | **前端**忘记密码全流程（已改成验证码版） | 登录页入口 → 填账号发码 → 从服务端终端/日志抄 6 位码 → 填码 + 新密码两次 → 成功提示 → 旧 token 打 `/user/info` 变 401 → 新密码能登录；重发按钮 60s 倒计时；`?account=` 直接进第二步 | | |
| TC-LOG-01 | 传一篇文档后 `grep 耗时 logs/app.log` | 能看到 `解析/切块/写库/合计` 四个数（**以前 INFO 全被 lastResort 丢掉**） | | |
| TC-LOG-02 | `curl -i localhost:8000/health` | 响应头有 `X-Request-ID`（12 位 hex）；终端/文件里有一条带耗时和 rid 的访问日志 | | |
| TC-LOG-03 | 传一个超大文件拿 413、再拿 409 | 每次响应 rid 不同；`grep <那个rid> logs/app.log` 能捞出这一次请求的全部日志行 | | |
| TC-LOG-04 | 造一次 500（例如临时把 `LLM_MODEL` 指到不存在的端点） | `logs/app.log` 有完整 `Traceback`，行首 rid 与响应体 `data.trace_id` 一致；`APP_DEBUG=False` 时对外只剩通用文案 | | |
| TC-LOG-05 | 把 `LOG_DIR` 指向一个只读位置再起 | 服务照常起，stderr 提示一次"文件日志不可用（只用终端输出）" | | |

## 1.12 检索质量（本轮新增的车道与闸门，重点）

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-QE-01 | 对那份 44 块的培养方案问「这份方案有哪些课程」 | 气泡上方那行小字显示 **整篇通读《计算机科学与技术专业人才培养方案（2025版）》 · 44 块 / 25xxx 字**（`describeRetrieval` 已加 doc_read 分支）；答案按学期/模块**列得出课程**；`grep 整篇通读车道 logs/app.log` 有一行 | | |
| TC-QE-02 | 问一件库里根本没有的事（「报销额度是多少」） | 片段车道、命中 0~2；答案必须明说「资料没覆盖」，**不许编** | | |
| TC-QE-03 | 传一份超 `CHAT_DOC_READ_MAX_CHARS` 的长文档再问全貌 | 不通读、退回片段；**绝不出现「半篇」**（半篇会骗人） | | |
| TC-QE-04 | 同一个库里放两篇文档，问「有哪些课程」 | 候选占比 <`CHAT_DOC_READ_MIN_SHARE` 时不通读（选错通读对象比少给资料危险） | | |
| TC-QE-05 | 只有一篇文档、`top_k=4` | `sources` 有 4 条（不再是死的每篇 2 条）；两篇并存时每篇 2 条 | | |
| TC-QE-06 | 连问两句：「C++ 那本书讲了什么」→「那它怎么限定名字空间」 | 第二次的 `retrieval.query_used` 里带上上一轮内容 | | |
| TC-QE-07 | 传一本字体无 ToUnicode 的乱码 PDF | 直接 `failed`，`error_msg` 提到 ToUnicode/文字版；`chunks` 表 0 行；**一次 embedding 都不发** | | 设计内 |
| TC-QE-08 | `scripts/check_document_quality.py` → 再 `--apply` | dry-run 只报告；apply 后那篇 status=failed、切块清零、**原件文件还在**、向量已清 | | |
| TC-QE-09 | 说一句个人事实后新开会话追问 | 长期记忆命中（pgvector 车道）；`long_term_memory` 表存在且有行 | | |

## 1.13 随手记（Markdown 一键入库，本轮新实现）

页面 `frontend/src/views/NoteView.vue`（路由 `/note`，底部 tab 第二格）。
**没有新后端接口**：正文在浏览器里拼成 `.md` 走 `POST /documents/upload`，所以下面每条同时是在验收上传链路。

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-NOTE-01 | 用只有 `read` 授权的账号打开 `/note` | 下拉里**看不到**那个库（不是置灰后点了报错）；一个能写的库都没有时给"去建一个"的引导 | | |
| TC-NOTE-02 | 选库 → 写一段带 `#`/列表/表格/代码块的正文 → 点入库 | 200；返回的 `title` 是填的标题，`filename` 是标题削掉 `/ \ : * ? " < > \|` 之后加 `.md`；状态 `pending→…→indexed`；**块数 > 0** | | |
| TC-NOTE-03 | 入库后马上去 `/search` 搜正文里的独特词 | 命中这条笔记（说明切块+回表真的通了，不是只落了个文件） | | |
| TC-NOTE-04 | 内容一字不改再点一次入库 | **409**，界面文案是「已经有一模一样的内容了，改点东西再存」，不是甩后端原文 | | |
| TC-NOTE-05 | 正文留空 / 只打空格 | 按钮点不动或前端拦住；就算绕过，后端也是 400「文件是空的」 | | |
| TC-NOTE-06 | 写半屏刷新页面 / 切走 tab 再回来 | 标题、正文、上次选的库都还在（草稿在 `localStorage`），并且提示"恢复了上次的草稿" | | |
| TC-NOTE-07 | 工具条：选一段文字点「粗体」/「列表」/「代码块」/「日期」 | 只包住选区，光标落在插入内容之后；没选东西时插入占位模板而不是把光标丢掉 | | |
| TC-NOTE-08 | 点「预览」 | 走 `MarkdownBlock`（marked → DOMPurify），表格/代码块渲染正常；正文里的原始 HTML **不执行** | | |
| TC-NOTE-09 | 手机键盘 | textarea 不被软键盘挡住（`env(safe-area-inset-bottom)` + tab 让位）；「入库」在首屏够得到 | | |
| TC-NOTE-10 | 入库成功后去文档页 | 这篇在列表里能预览/下载/重新解析/删除——和普通上传的文档**完全同等**（同一条链路的意义就在这） | | |

## 1.14 回答打法与导出（本轮新增，重点）

三种打法的提示词在 `app/rag/prompts.py`；导出在 `app/services/exporter.py` + `POST /aichat/conversations/{id}/export`。
判定口径只有一条：**打法要能在回答里看见效果**，不是看配置。

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-MODE-01 | 打法选「自动」，问「帮我总结一下这份方案」 | 回答上方那行显示 `总结成文`；正文是**成文结构**（要点概览 / 分项内容 / 结论与建议 / 缺口与待确认），不是聊天口吻；`grep 整篇通读车道 logs/app.log` 有「选篇依据 named/dominant」那行 | | |
| TC-MODE-02 | 同一句问法，但打法手动选「只读知识库」 | 回答里**不给建议、不延伸**，缺口一句"资料没覆盖"带过；气泡下方出现"按你选的打法"而不是"自动选的" | | |
| TC-MODE-03 | 打法「分析思考」，问一个库里只有一半答案的问题（如"这个专业就业怎么样"） | 必须出现**「需要外部资料」小节**，且写的是可执行的下一步（去哪个接口/哪本书/问谁），**不许**只回"资料里没有"，也不许把预训练知识当库里的东西引用 | | |
| TC-MODE-04 | 打法「自动」+ 问一句纯事实（"总学分多少"） | 判成 `只读知识库`（不该没事升级成分析）；`answer_mode_source` 是 `default` | | |
| TC-MODE-05 | 连问两句，中途改打法 | 第二句按新打法答；气泡上的打法标注跟着变；刷新页面后选择器还停在上次选的那个（存 localStorage） | | |
| TC-MODE-06 | 库里放两份内容相近的文档，打法「总结成文」问"总结一下" | 选篇要么是被点名的那篇（`named_documents` 非空），要么老实走片段并说明没通读；**绝不能通读 A 却引用 B** | | |
| TC-EXP-01 | 任一条助手回答 → 导出 → Markdown | 浏览器直接下到一个 `.md`；打开后标题、生成时间、正文、`## 参考资料`（含页码）齐全；**没有 `**` 这类未渲染的记号** | | |
| TC-EXP-02 | 导出 → Word（docx） | Word/LibreOffice 打得开；标题是真标题（大纲级别能用）、表格是真表格（不是竖线文本）、粗体不残留星号；中文不是豆腐块 | | |
| TC-EXP-03 | 导出 → PDF | 一次点击几秒内出文件（soffice 冷启动），内容与 docx 一致；`grep PDF 车道 logs/app.log` 有那条命令与耗时 | | |
| TC-EXP-04 | 把 `EXPORT_PDF_ENGINE=soffice` 同时把 soffice 藏掉（临时改 PATH）再导出 pdf | **501 + 明确说缺 LibreOffice/reportlab**，并给出替代方案；不许返回一个 0 字节或坏 pdf | | |
| TC-EXP-05 | 导出目录 | 文件在 `var/exports/{user_id}/{conversation_id}/`，**不在 `data/` 里**；`EXPORT_RETENTION_DAYS` 改 0 再跑一次导出，过期文件被清 | | |
| TC-EXP-06 | 用另一个账号（哪怕知道会话 id / 消息 id）调导出 | 404；不能拿到别人的回答内容（消息查询三重条件：message_id + session_id + user_id） | | |
| TC-EXP-07 | 对一个还没答过话的新会话点导出 | 404 + "这个会话还没有助手回答"，不是 500 | | |
| TC-EXP-08 | 导出时正文很长（一份总结上万字） | 正常出文件；超过 `EXPORT_MAX_CHARS` 时 501 并说清上限，而不是生成半个文档 | | |


## 1.15 QQ 机器人车道（本轮新增，重点）

设计说明在 `docs/QQBOT.md`：§5 列了**已用真凭证实测过的协议事实**与**仍未核实的两处**
（被动回复时效、断线事件是否补投）。
开工前先跑 `.venv/bin/python scripts/check_qq_token.py`（只验凭证与网关接入点、不建长连接），
它把「换不到票」和「连上但不回话」分开。后台要把消息接收方式选**长连接**。

这一节只验两件事：**通道接通了** + **权限没做穿**。判定口径不看配置，看行为。

| # | 操作 | 预期 | 实际 | 判定 |
| --- | --- | --- | --- | --- |
| TC-QQ-00 | 首次配置：`QQ_BOT_DISCOVERY=True` + 白名单留空 + 起长连接，然后私聊机器人任意一句 | 回一句含**你自己的 openid 全串**的话；把全串填进 `QQ_BOT_ADMIN_IDS` 后把开关关回 False 并重启 | | |
| TC-QQ-01 | `./start.sh check` | 有一行「QQ 机器人」：没启用、或**推荐的手动拉起**都算 OK（回归：这行曾把 `START_ON_BOOT=False` 判成 `!!`，照推荐配的人永远看到红色）；开着发现模式时带 `发现模式=开` 与关掉的提醒 | | |
| TC-QQ-02 | `curl -s localhost:8000/health \| .venv/bin/python -m json.tool` | `qq_bot` 一节 20 键齐（含 `discovery` / `ignored` / `was_connected`）；**整段响应里搜不到 app_secret / token** | | |
| TC-QQ-03 | 网页「我的 → QQ 机器人」点获取绑定码 | 出 6 位码 + 有效期倒计时 + 那句 `/bind xxx`；刷新页面后码不再显示（库里只有 bcrypt） | | |
| TC-QQ-04 | 把 `/bind 码` 发给机器人 | 回「绑定成功」；网页状态里出现这个号（openid **掩码**） | | |
| TC-QQ-05 | 用**别人**的登录态调 `DELETE /qqchat/bindings/{id}` | 404 且原绑定还在（否则绑定 id 就是枚举机） | | |
| TC-QQ-06 | 白名单外的号发一句话 | 回「不在允许提问的名单里」，且 `received=1 rejected=1`（日志里查不到任何检索记录） | | |
| TC-QQ-07 | 未绑定的号（但**在**白名单里）提问 | 单人自用形态应直接回答；日志有「来源=owner-fallback」 | | |
| TC-QQ-08 | 把 `QQ_BOT_REQUIRE_BINDING=True` 再问一次 | 只回「还没有绑定」，**绝不**回答内容（这条是越权底线） | | |
| TC-QQ-09 | 群里发一句没 @机器人 的闲聊 | **完全沉默**；`ignored=1` 而 `rejected` 不变（计入拒绝会把设计意图读成攻击） | | |
| TC-QQ-10 | 群里 @机器人 提问 | 正常回答，且正文里不含 `<@!数字>` 那串占位（`clean_question` 没剥 = 拿 openid 去检索） | | |
| TC-QQ-11 | 连问两轮：「报销流程是什么」→「那需要谁签字」 | 第二轮接得上上下文；`chat_sessions` 里这条车道**只有一条**会话（多轮追问答不上就是这里断的） | | |
| TC-QQ-12 | 管理员点「拉起长连接」 | 200 且 `/health` 的 `running=true`；`connected` 若仍 false，`reason` 必须说清卡在哪（intents 不一致 / token 取不到 / 未发布） | | |
| TC-QQ-13 | 同上但没配 `QQ_BOT_START_ON_BOOT` | **必须能启动**（回归：这个接口曾经被自己的配置挡死，永远返回失败） | | |
| TC-QQ-14 | 发一条图片消息 | 回一句人话（带 `[图片]` 说明当前读不了图），不许静默也不许把 JSON 当问题去检索 | | |
| TC-QQ-15 | 开着发现模式，先 `curl /health` 再 `GET /api/v1/qqchat/status` | 两处都返回 `discovery=true`，网页面板亮红标签 —— 这是"开着忘了"唯一的防线 | | |
| TC-QQ-16 | 连续发三次错绑定码（每次都不存在） | 第三次起回「尝试太频繁」；`select attempts from qq_bind_codes` 在涨（**本机没 Redis**，靠的就是这个上界 + 进程内窗口） | | |
| TC-QQ-17 | 重启服务后**第一件事**就 `curl /health` | 200 且 `data.qq_bot` 二十键齐 —— 这条测的是"没有测试夹具兜着"的冷启动（曾经直接 500） | | |
| TC-QQ-18 | 挂着服务观察 2 分钟，`curl -s localhost:8000/health | jq .data.qq_bot` | `connected` 始终 true，日志无「心跳连续…无回执」；空闲时 `ignored`/`rejected` 不涨 | | |

## 通过标准

- §1.1–§1.3 全绿才算"后端能上真库"；
- §1.4 全绿才算"图片能进检索"；§1.5 的 TC-RET-01~07 全绿才允许把 `RETRIEVAL_LANE` 切到 `vector`；
- §1.6 的 TC-CHAT-01/02/03 全绿才算"对话可用"（前端才考虑 commit 与打包）；
- §1.10 全绿才开 M9（Capacitor），顺序不能反；
- §1.11 里 TC-PWD-02/05/06 与 TC-LOG-01/04 是**安全与可运维**的底线，任一不过就别上线；
- §1.15 里 TC-QQ-00/02/06/08/09 是**机器人这条车道能不能用**的底线（闸门顺序错一条就是越权；
  意图位不对则是"连接绿了但不理人"）；
- §1.14 里 TC-MODE-01/03 与 TC-EXP-01/03/06 是**这轮功能能不能用**的底线（分析打法不写「需要外部资料」就等于没实现；导出越权是最贵的那种 bug）；
- §1.13 里 TC-NOTE-02/03 是**随手记能不能用**的底线（存进去却召不回来 = 只是把文本扔进一个文件）；
- §1.12 里 TC-QE-01/02/07 是**能不能用**的底线：全貌问题答不上、无资料时敢编、乱码文件还能入库，
  三条任一不过就等于知识库没上线（其余是手感与配额，可以调数值再复测）。

## 出问题时怎么记（照这个格式，别只写"不行"）

```text
TC-DOC-01  BUG
现象：status 一直停在 chunking
日志尾巴：grep <响应头 X-Request-ID> logs/app.log | tail -5   ← 一次请求的全部日志都带同一个 rid
接口/入参：POST /api/v1/documents/upload?kb_id=xxx，文件 3.2MB 的 a.pdf
判定依据：/documents/status 里 pending=0 chunking=1；DB 里该文档 status=chunking
```
