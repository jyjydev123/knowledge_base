# QQ 机器人车道（WebSocket 长连接）

一句话：**在 QQ 里私聊机器人，用它自己的身份查知识库**。

```
QQ 客户端 ── 平台网关(wss) ── app/integrations/qq/gateway.py   只管传输
                                    ↓ Event/Context（复用 qqpybot）
                              bridge.py   闸门顺序 + 每条消息各开一个 Session
                                    ↓
                        binding.py  白名单资格 / 绑定码 / openid→user_id
                                    ↓
                        services/qq_bot.py  一轮问答（复用 app/rag/answer.py）
                                    ↓
网页 ── HTTP ── api/v1/qqchatrouter.py  拿码 / 看状态 / 解绑 / 开关长连接
```

## 1. 为什么是长连接而不是 webhook

`qqpybot` 这个 SDK **只有 webhook**（`bot.py` 里没有任何 websocket 代码），
而 webhook 要求 QQ 服务器能主动访问你的公网 HTTPS 地址 —— 本项目没有公网也没有证书
（TODO §5 已撤销内网穿透）。长连接是本机**往外**连平台，公网、证书、端口、穿透一次全不需要。
代价：网关那一层（握手/心跳/重连/去重）得自己写，就是 `gateway.py`。
这一层已经用真凭证跑通过一次（见 §5 的实测表），但**没有对着官方文档逐字段核过**。

复用了 SDK 里被验证过的部分，没有重造：
`QQClient.access_token()`（换票与提前刷新）、`Event` / `Context`（事件信封与四类会话的回复分支）、
`catalog.json` 里的 `gateway_get`（GET /gateway 的域名与路径由官方目录给，不靠记忆硬编）。

## 2. 两道闸，各管各的（这条最容易做错）

| 闸 | 数据在哪 | 回答的问题 | 关掉会怎样 |
| --- | --- | --- | --- |
| 白名单 | `QQ_BOT_ADMIN_IDS` | **谁有资格**提问 | 谁加了机器人都能问，白烧 token |
| 身份 | `qq_bindings` 表 | **以谁的账号**检索 | 所有人共享库主人的权限 = 资料泄漏 |

只有第一道，机器人还是在用管理员身份回答；只有第二道，陌生人会拿自己的空账号
反复问「为什么没资料」。**两道都要**。

身份解析只有两级（`binding.identity_of()`）：

1. `qq_bindings` 里有这个 openid → 用绑定指向的账号；
2. 没有绑定 → 回落到车主账号（`QQ_BOT_OWNER_USERNAME`，留空取 `ADMIN_USERNAMES` 第一个），
   前提是 `QQ_BOT_REQUIRE_BINDING=False` **且这个号在白名单里**。

> ⚠️ **回落的安全后果**：车主身份 = 白名单里那个人能读你**全部**知识库（含被共享进来的库）。
> 单人自用没问题；要给不熟悉的人用，就把 `QQ_BOT_REQUIRE_BINDING=True`，让他绑到自己的账号。

**绑定还在但账号被禁用/注销 → 直接拒绝，绝不回落车主。** 这条是权限单调性：
账号没了之后能读的东西只能变少，不能变多。

回落发生时（`QQ_BOT_REQUIRE_BINDING=False` 且这个号在白名单里）会**自动登记一条
`created_by=whitelist` 的绑定行**（`binding.ensure_fallback_binding()`）。
不是为了记录，是为了有个地方存 `session_id`：没有那一行，每来一条消息就新开一条会话，
短期记忆的窗口永远是空的 —— 用户看到的症状就是「多轮追问完全接不上」。
这层自动登记不放大任何权限（闸门仍然是白名单，且本来就是同一个人），
而 `QQ_BOT_REQUIRE_BINDING=True` 时这段代码走不到（必须用绑定码）。

## 3. 会话为什么固定一条

`qq_bindings.session_id` 指向一条 `chat_sessions`，这条车道的所有消息都进那一条。
每消息新建会话的话，短期记忆的滑动窗口与摘要水位线**永远是空的**，
「那第二点呢」这类追问必然答不上 —— 这正是真机上「上下文很怪」的根因。
会话被删时 FK 是 `SET NULL`（绑定行不跟着没），下一轮自动新开并写回。

## 4. 绑定码：为什么不让用户填 openid

普通用户看不到自己的 openid（它不在 QQ 界面上，只在机器人日志里）。
所以反过来：网页点「获取绑定码」→ 用户把 6 位数字发给机器人 → 绑上。
零认知成本，而且**天然证明操作网页的人和发消息的人是同一个人**（这正是要验的东西）。

存储口径抄「忘记密码」：6 位数字只有 10^6 种可能，**存 sha256 等于没存**，必须 bcrypt。
三层防护，缺一层都还能被爆破：

- 码本身 `attempts` 上限（`RESET_CODE_MAX_ATTEMPTS`，到顶即作废）；
- 每个 openid 每分钟尝试上限：有 Redis 走 `cache.incr`，**没 Redis 走进程内窗口**
  （本机没装 Redis 是这个项目的常态，不是故障；直接 fail-open 等于敞开爆破）；
- 对外只有「绑定码不正确或已过期」一句话，分不清码不存在还是码错了（防枚举）。

抢绑**先到先得**：openid 已绑别的账号时后来的码即使正确也拒绝，换绑必须由原账号在网页解绑。
同一账号重复兑换算幂等成功（换手机会走到这条）。

## 4b. 第一次怎么拿到自己的 openid（发现模式）

死锁长这样：白名单要填 openid → openid 只在消息进来后才出现在事件体里 →
消息进不来是因为白名单是空的（`start()` 直接拒绝）。日志那一路也不行：
掩码后的串抄不进配置。

解法是 `QQ_BOT_DISCOVERY=True`：

```bash
# 1) .env：QQ_BOT_ENABLED=True、QQ_BOT_DISCOVERY=True、APP_ID/SECRET 填上、ADMIN_IDS 先留空
# 2) 起服务后拉起长连接（网页「我的 → QQ 机器人」那两个按钮，或）
curl -X POST localhost:8000/api/v1/qqchat/gateway/start -H "Authorization: Bearer <管理员token>"

# 3) 从 QQ 给机器人发任意一句话 → 它会回你一句"你的 openid 是 <全串>"
# 4) 复制进 QQ_BOT_ADMIN_IDS，把 QQ_BOT_DISCOVERY 关回 False，重启
```

安全边界（三条都有回归用例）：

* 只回**发送者自己**的 openid —— 一条事件里本来就只有他本人，横向看不到别人的；
* 白名单那道闸照旧，发现模式下**照样不回答知识库内容**（回完 openid 立刻 return）；
* `received` / `rejected` 照旧计数，`/health`、`/qqchat/status`、网页面板三处都显示
  `discovery=true`，就是防"开着忘了"。

已在白名单里的人不必再开这个开关：发 `/whoami` 就能看自己的 openid。

## 5. 协议事实：哪些已实测、哪些仍未核实

2026-12-12 用**真凭证**连了一次平台（`scripts/check_qq_token.py` + 一次 115 秒的短连接），
把原来"按同类网关推测"的几处坐实了：

| 项 | 结论 | 证据 |
| --- | --- | --- |
| 接入点 | `wss://api.sgroup.qq.com/websocket`（正式环境） | `GET /gateway` 真返回 |
| 换票 | `https://bots.qq.com/app/getAppAccessToken` 可用，token 长度 79 | `scripts/check_qq_token.py` |
| op 码 | HELLO=10 / IDENTIFY=2 / 心跳=1 / DISPATCH=0，与实现一致 | 握手走到 READY |
| 心跳单位 | **毫秒**：平台给 `41250` → 解析成 `41.25s`；连接稳定 115 秒无掉线、无"无回执"告警 | 实测打印 |
| READY 的 `d` | 只有 `session_id` / `shard` / `user` / `version` —— **没有 `application`** | 实测打印，据此改了 `_ready_identity()` |
| `user.username` | 拿得到机器人名字（实测 `知识库喵`） | 同上 |

**仍未核实的两处**（本机当时没 DNS，抓不到官方文档，也没人替我背书）：

1. **被动回复的时效与配额**：`msg_id` + `msg_type=0` 能在多久之内回几条，我不知道。
   所以 `QQ_BOT_MAX_ANSWER_CHARS` 默认先自己截断（超配额是**整条发不出去**，不是发短的）。
2. **断线期间事件是否补投 / op 6 RESUME 的可用性**：我们一律重新 IDENTIFY。
   若不补投，掉线那几秒的消息就是静默丢失 —— 真机遇到"我发了但它没答"时先查这里
   （见 §10）。

`IDENTIFY` 的 `d` 结构（`token="QQBot <token>"` + `intents` + `shard:[0,1]` + `properties`）
能握手成功说明平台接受了，但不代表字段齐全 —— 只能算"跑通了"，不算"核实了"。

## 6. 意图位（intents）怎么填

`QQ_BOT_INTENT` 默认 `33554432`（= 1<<25，群与频道里 @机器人 的消息）。
**必须和开放平台后台勾选的一致**，不一致的症状特别迷惑：

> 连接是绿的（READY 收到了）、`/health` 里 `connected=true`，但机器人一条都不回 ——
> 因为平台压根没往这条连接上推消息事件。

所以 `/health` 与 `/qqchat/status` 都带 `intents`，`/ping` 会把「收到几条」直接告诉你。
**已实测推翻**：`intents=33554432`（1<<25）在真机上就能收到 `C2C_MESSAGE_CREATE`（2026-12-12，私聊的 `/bind` 确实推了进来），不需要另找“私聊位”。改了记得同步，**不要指望代码猜**。

## 7. 真机排障顺序（照着走，别乱改代码）

| 症状 | 先看 | 大概率原因 |
| --- | --- | --- |
| 起不来 / 立刻断 | `logs/app.log` 有没有「取不到 token」 | `app_id` / `app_secret` 错，或应用未上线 |
| 连上就断，反复重连 | 日志里的 op 码与 `reason` | intents 与后台勾选不一致 |
| 一直停在「已启动未就绪」 | `status` 里 `connected=false` + `last_error` | IDENTIFY 被拒：机器人未发布 / 沙箱与生产域名用反 |
| READY 有、消息不收 | `/ping` 的「收到 0 条」 | 意图位不对，或消息不是 @机器人 |
| 回答了但 QQ 里看不到 | `last_reply_error` | 被动回复超时效/超配额；`msg_id` 没带上 |
| 回「不在允许提问的名单里」 | `QQ_BOT_ADMIN_IDS` | 白名单没填，或填的是 QQ 号而不是 openid |
| **填了 `QQ_BOT_ADMIN_IDS` 但 `allowed_openids=0`** | `curl -s localhost:8000/health \| jq .data.qq_bot` 的 `reason` | **`.env` 只在进程启动时读一次**，而 `--reload-include .env` 有个前提：**必须装 watchfiles**。没装时 uvicorn 落到 `StatReload`，它只 watch `*.py`，并且只打一行 warning 就照常启动（`uvicorn/supervisors/statreload.py:25`），于是那行参数等于没写。watchfiles 已写进 `pyproject.toml` 的 dev 组与 `requirements-dev.txt`，`start.sh` 启动前会检查并明确提示；配置真的过期时 `/health` 的 `reason` 会点名是哪个键，重启即生效 |
| 回「还没有绑定」 | 网页「我的 → QQ 机器人」 | 绑定码过期（默认 15 分钟），重新点一次 |
| 不知道自己的 openid 填不进白名单 | `QQ_BOT_DISCOVERY=True` 再发一句话 | 这是首次配置的死锁，拿到后**记得关掉** |
| 解绑了还能问 | `binding.unbind()` 返回的来源 | 白名单自动登记 / 号还在 `QQ_BOT_ADMIN_IDS`，两种都不是 bug |

机器人不回话是最难自查的故障形态，所以 `/health` 的 `qq_bot.reason` 会把卡点写成一句话。

## 8. 接口与前端入口

| 方法 | 路径 | 权限 | 用途 |
| --- | --- | --- | --- |
| POST | `/api/v1/qqchat/bind-code` | 登录 | 签发 6 位绑定码（**只返回这一次**） |
| GET | `/api/v1/qqchat/status` | 登录 | 车道状态 + 我的绑定列表 |
| DELETE | `/api/v1/qqchat/bindings/{id}` | 登录 | 解绑（按 `(id, user_id)` 双条件，别人的 404） |
| POST | `/api/v1/qqchat/gateway/start` | 管理员 | 手动拉起长连接（只影响当前进程） |
| POST | `/api/v1/qqchat/gateway/stop` | 管理员 | 紧急关停（幂等，没在跑也返回 200） |

前端入口在「我的」页（`ProfileView.vue`）：获取绑定码 / 刷新状态 / 解绑 /
**起停长连接（仅管理员，按 `auth.user.role` 隐藏）**。面板还会显示 `received/answered/rejected/ignored`
四个计数，以及发现模式开着时一条红色告警（防"开着忘了"）。
机器人回的那句话（`binding.UNBOUND_HINT`）指向的就是这里 —— 两边措辞要一起改，别只改一侧。

**没有入站 HTTP 接口**：消息从 WebSocket 来，所以这套接口里没有 `/callback`。

## 9. 这轮修掉的十个真问题（回归用例都在 `tests/test_qq_bot.py`）

1. **`/gateway/start` 永远不可能成功**：`bridge.start()` 读的是 `qq_bot_lane_block_reason`，
   而它把「`QQ_BOT_START_ON_BOOT=False`」也算成阻塞原因 → 手动接口被自己的配置挡死。
   现在拆成 `qq_bot_manual_block_reason`（开机自连只回答「要不要自动跑」，不是「能不能跑」）。
2. **群里机器人对每句话都插嘴**：`extract_command()` 对任意文本都返回首词，
   于是「帮助」二字开头的闲聊被当成命令、闸门形同虚设。现在闸门只认带 `/` 前缀的写法。
   另外纯闲聊计入新的 `ignored` 而不是 `rejected` —— 否则排障时把设计意图读成攻击。
3. **`/qqchat/status` 在 SQLite 上直接 500**：`status_of()` 拿 naive 的 `now` 比 tz-aware 的列。
   SQLite 读回来是 naive、PG 是 aware，两种都有用户（本机跑 PG、测试跑 SQLite），
   所以统一走 `reset_crud._as_utc()`。
4. **白名单回落时上下文全丢**：`resolve_session()` 只能把会话记在 `qq_bindings.session_id`，
   而回落形态没有绑定行 → 每条消息新开一条会话。已修（见 §2 的自动登记）。
5. **`/gateway/stop` 会 KeyError**：路由读 `snap["was_connected"]` 而 snapshot 里没这个键
   （"没定义的键被 pydantic 静默丢掉"那个坑的另一面）。现在 stop 前先把旧状态抓下来。
6. **绑定码能被在线爆破**：错误码那条路径从不给 `attempts` 计数，而尝试限流只在有 Redis 时生效 ——
   本机没装 Redis 是这个项目的常态，于是 6 位数字（10^6）只剩 bcrypt 的速度在挡。
   现在每条参与比对的码各 +1（不依赖 Redis 的上界），并给 Redis 缺席时补了**进程内**尝试窗口
   （直接 `return False` 等于把这道闸删掉）。
7. **拿不到 openid 就配不了白名单（死锁）**：见 §4b 的 `QQ_BOT_DISCOVERY`。
8. **`/health` 冷启动直接 500**：`snapshot()` 读 `was_connected`，而这个键只补进了
   `reset_state()` 没补进模块级的 `_state` 字面量 —— 新进程第一次探活就 KeyError。
   **当时全量测试是绿的**，因为 autouse 夹具会先调 `reset_state()` 把缺的键塞回去 ——
   夹具掩盖了"新进程"这个真实形态。教训：**给进程级状态加字段，初值只准有一处。**
   现在初值只有一份（`_INITIAL_STATE`），并加了"没跑夹具的进程"这条回归。
   `/health` 是免鉴权探活接口，它 500 意味着编排会摘掉一台 HTTP 完全正常的实例。
9. **bcrypt 把事件循环卡死（我这一轮自己引入的）**：签发和比对都是同步 CPU 活，
   实测一次 ~180ms。候选码上限 32 条 → 一次兑换最多 **5.7 秒不动**，而心跳就发不出去了；
   判死逻辑写的正是「连续 2.5 个周期没 ACK 就主动重连」。
   症状会是"有人试绑定时机器人忽然掉线"，最难联想到哈希。
   现在 `get_password_hash` / `verify_password` 一律 `asyncio.to_thread`，
   两条回归用例量的是**循环有没有在跳**（不是断言结果对不对）。
10. **解绑说谎**：白名单自动登记那行删了下轮会重建；码绑的那行删了、号若仍在白名单，
   照样以车主身份读到全部库。现在 `binding.unbind()` 返回**来源**而不是 bool，
   接口 msg 与机器人回话都按来源换措辞（并多回一个 `still_allowed`）。

## 10. 已知没做的（不是 bug）

- **不做 RESUME**（不发 op 6）：重连一律重新 IDENTIFY。
  ⚠️ **断线期间的事件会不会补投，我没有核实过**（§5 那几处同源）。若不补投，
  掉线那几秒的消息就是**静默丢失**。真机第一次遇到"我发了但它没答"时先查这里：
  日志顺序应是「长连接已关闭」→「重新 IDENTIFY」，中间那条消息如果压根没出现，
  就是丢了。要补的是 op 6 RESUME + 保存 `session_id`/`seq`（代码里这两个值已经在维护）。
- **不做富媒体出站**：只发纯文本。图片/卡片要另开富媒体接口，等真需要再说。
- **图片入站只留 `[图片]` 标记**：视觉车道（`SCANNED_PDF_VISION`）只在解析文档时用，没接到机器人上。
- **`QQ_BOT_PORT` 是预留位**：以后要 webhook 模式才用得上，当前代码不读它。
- **`QQ_BOT_DISCOVERY` 只用于首次配置**：设计上就不打算常开，所以没有任何"只回给某个人"的
  细化选项（要细分就该直接用白名单）。
- **解绑不撤回白名单资格**：`DELETE /qqchat/bindings/{id}` 只删映射行。要真把一个人关出去，
  动的是 `.env` 的 `QQ_BOT_ADMIN_IDS` —— 接口与机器人的回话都会把这件事说清楚。
- **webhook 签名验签没挂**：`qqpybot.WebhookSigner` 在，但没端点用它。走长连接就不需要。
- **`/health` 的 `qq_bot` 有 20 个键**，正常路径与两条降级路径（导入失败 / snapshot 抛错）
  **键集完全一致**（有回归用例钉住）。少一个键比少一节更麻烦：状态码是 200，
  而前端按 `.data.qq_bot.uptime_seconds` 取值会拿到 undefined。
