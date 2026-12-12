#!/usr/bin/env python3
"""启动前体检：把"现在这套配置到底能跑到哪一步"打印成一屏

    ./start.sh check
    .venv/bin/python scripts/preflight.py

刻意**只读配置、不连任何服务**：不连 PG、不 ping Redis、不调 embedding。
所以它能在断网环境和 CI 里跑，也不会因为"连不上"就报一堆假故障。
真实连通性看 `GET /health`（它才真的探库、列缺表）。

为什么要这个脚本：`./start.sh` 起来只告诉你 "Uvicorn running on ..."，
而向量入库、语义检索、长期记忆这三件事**没配 key 时是自动降级的**（应用照样跑），
现象是"功能好像有又好像没有"。体检一遍就知道到底缺哪一个。
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings  # noqa: E402
from app.db import models  # noqa: E402,F401  建表前必须导入，否则 metadata 里表不齐
from app.db.base import Base  # noqa: E402
from app.rag.retrieval import vector_lane_block_reason  # noqa: E402


def redact(url: str) -> str:
    """连接串只留 host:port/path —— 密码和用户名绝不进日志/终端（/health 同一条规矩）"""
    parts = urlsplit(url)
    if not parts.hostname:
        return url
    netloc = parts.hostname if not parts.port else f'{parts.hostname}:{parts.port}'
    return urlunsplit((parts.scheme, netloc, parts.path, '', ''))


def transport(url: str) -> str:
    text = str(url or '')
    for scheme in ('rediss', 'redis', 'unix', 'http', 'https'):
        if text.startswith(f'{scheme}://'):
            return scheme
    return 'unknown'


def display_width(text: str) -> int:
    """终端里中日韩字符占两列。用 len() 对齐会让中文行比英文行短一截（看着像排版坏了）"""
    return sum(2 if ord(char) > 0x2E80 else 1 for char in text)


def pad(text: str, width: int) -> str:
    return text + ' ' * max(0, width - display_width(text))


def build_checks() -> list[tuple[str, bool, str]]:
    vector_block = vector_lane_block_reason()
    memory_block = settings.memory_lane_block_reason

    # QQ 车道的判定刻意用 manual 那条口径，不用 lane_block_reason：
    # 后者把「QQ_BOT_START_ON_BOOT=False」也算成阻塞原因，而**不自动连才是本项目的推荐配置**
    # （填完凭证就自动上线 = 在没人盯着的时候挂着计费接口）。
    # 用 lane 的结果就是：照推荐配的人永远看到红色 !!，以为环境坏了。
    # 这和 /gateway/start 曾经被自己的配置挡死是同一个 bug 的两个面（见 config 注释）。
    if not settings.QQ_BOT_ENABLED:
        qq_ok, qq_verdict = True, '  → 未启用（可选通道，不影响其它功能）'
    elif settings.qq_bot_manual_block_reason:
        qq_ok, qq_verdict = False, f'  → {settings.qq_bot_manual_block_reason}'
    elif not settings.QQ_BOT_START_ON_BOOT:
        qq_ok, qq_verdict = True, (
            '  → 可以连，但要手动拉起（网页「我的 → QQ 机器人」或 POST /api/v1/qqchat/gateway/start）；'
            '想开机自连再设 QQ_BOT_START_ON_BOOT=True'
        )
    else:
        qq_ok, qq_verdict = True, '  → 启动时自动连接'

    # 端点与模型对不上是这类"多家 OpenAI 兼容协议"配置最容易犯的错：
    # 模型写 deepseek-chat、base 却指向 api.openai.com，请求发出去只会拿到 4xx，
    # 而对方的报错信息里不会提"你 base 配错了"半个字（本项目 .env 就中过一次）。
    model = (settings.LLM_MODEL or '').lower()
    base = (settings.LLM_BASE_URL or '').lower()
    suspect = ('deepseek' in model and 'deepseek' not in base) or ('gpt-' in model and 'deepseek' in base)

    return [
        ('数据库', True, f'{redact(settings.DATABASE_URL)}  pool={settings.DB_POOL_SIZE}+{settings.DB_MAX_OVERFLOW}'),
        ('表结构', True, f'{len(Base.metadata.tables)} 张表（真源 app/db/models.py；建表 scripts/init_db.py）'),
        (
            'LLM 问答',
            settings.llm_ready,
            f'{settings.LLM_MODEL} @ {redact(settings.LLM_BASE_URL)}'
            + ('' if settings.llm_ready and not suspect else '  → ' + '；'.join(
                part
                for part in (
                    '' if settings.llm_ready else '未配 key，问答会明确报 503',
                    f'⚠ 模型与端点看着不匹配（{settings.LLM_MODEL} 发往 {base}）' if suspect else '',
                )
                if part
            )),
        ),
        (
            'Embedding',
            settings.embedding_ready,
            f'{settings.EMBEDDING_MODEL} / {settings.EMBEDDING_DIMS} 维 / 单请求 {settings.EMBEDDING_BATCH_SIZE} 条'
            f' @ {redact(settings.EMBEDDING_BASE_URL)}'
            + ('' if settings.embedding_ready else '  → 未配 EMBEDDING_API_KEY'),
        ),
        (
            '视觉车道',
            settings.vision_ready,
            f'{settings.VISION_MODEL} @ {redact(settings.VISION_BASE_URL)}'
            + ('  ← key 复用 EMBEDDING_API_KEY' if not settings.VISION_API_KEY and settings.EMBEDDING_API_KEY else '')
            + ('' if settings.vision_ready else f'  → {settings.vision_lane_block_reason}'),
        ),
        (
            '向量车道',
            settings.vector_lane_ready,
            '可用（scripts/index_documents.py 能真跑）'
            if settings.vector_lane_ready
            else f'{vector_block}  → 入库会跳过、检索自动退回关键词',
        ),
        (
            '长期记忆',
            not memory_block,
            f'MEMORY_BACKEND={settings.MEMORY_BACKEND}' + (f'  → {memory_block}' if memory_block else '  → 可跑'),
        ),
        (
            '检索车道',
            True,
            f'RETRIEVAL_LANE={settings.RETRIEVAL_LANE}（默认 keyword，向量验收后再切）'
            f' min_score={settings.RETRIEVAL_MIN_SCORE}',
        ),
        (
            'Redis 缓存',
            settings.REDIS_ENABLED,
            (
                f'{transport(settings.REDIS_URL)}://… TTL={settings.USER_CACHE_TTL_SECONDS}s'
                if settings.REDIS_ENABLED
                else '已关闭（REDIS_ENABLED=False），鉴权每次都查库'
            ) + '  ← 连不上会自动熔断回源，不阻塞请求',
        ),
        (
            '上传限制',
            True,
            f'文档 {settings.UPLOAD_MAX_SIZE_MB}MB / 图片 {settings.IMAGE_MAX_SIZE_MB}MB'
            + ('，空文件拒收' if settings.UPLOAD_REJECT_EMPTY else '，空文件放行'),
        ),
        (
            '日志',
            bool(settings.LOG_TO_CONSOLE or settings.LOG_TO_FILE),
            f'level={settings.LOG_LEVEL} 终端={settings.LOG_TO_CONSOLE} '
            f'文件={settings.LOG_DIR}/{settings.LOG_FILE_NAME}'
            f'({max(settings.LOG_MAX_BYTES // (1024 * 1024), 1)}MB×{settings.LOG_BACKUP_COUNT}) '
            f'访问日志={settings.LOG_ACCESS_LINES}'
            + ('' if settings.LOG_TO_CONSOLE or settings.LOG_TO_FILE else '  → 两条输出都关了，等于没有日志'),
        ),
        (
            '忘记密码',
            not settings.reset_lane_block_reason,
            f'通道={settings.RESET_DELIVERY} 码={settings.RESET_CODE_LENGTH}位 '
            f'有效={settings.RESET_CODE_TTL_MINUTES}分钟 最多试={settings.RESET_CODE_MAX_ATTEMPTS}次 '
            f'冷却={settings.RESET_REQUEST_COOLDOWN_SECONDS}s IP限={settings.RESET_REQUEST_IP_LIMIT}次/'
            f'{settings.RESET_REQUEST_IP_WINDOW_SECONDS}s'
            + (f'  → {settings.reset_lane_block_reason}' if settings.reset_lane_block_reason else '')
            + (
                ''
                if settings.reset_lane_block_reason or not settings.reset_lane_warning
                else f'  ⚠ {settings.reset_lane_warning}'
            ),
        ),
        (
            '回答打法',
            True,
            f'自动判断={"开" if settings.ANSWER_MODE_AUTO else "关"} 默认={settings.ANSWER_MODE_DEFAULT} '
            f'上限 top_k={settings.ANSWER_TOP_K_CEILING}',
        ),
        (
            '导出车道',
            True,
            f'md/docx 常开；pdf 引擎={settings.EXPORT_PDF_ENGINE} '
            + ('（找得到 soffice）' if shutil.which('soffice') or shutil.which('libreoffice') else '（没有 soffice）')
            + f' 目录={settings.EXPORT_DIR} 保留={settings.EXPORT_RETENTION_DAYS}天',
        ),
        (
            '检索质量',
            True,
            f'top_k={settings.CHAT_RETRIEVAL_TOP_K} 预算={settings.CHAT_RETRIEVAL_MAX_CHARS}字 '
            f'每篇配额={"自动分摊" if not settings.CHAT_HITS_PER_DOCUMENT else settings.CHAT_HITS_PER_DOCUMENT} '
            f'通读={"开" if settings.CHAT_DOC_READ_ENABLED else "关"}/≤{settings.CHAT_DOC_READ_MAX_CHARS}字 '
            f'追问补全={"开" if settings.CHAT_QUERY_MERGE_HISTORY else "关"}'
            + ('  ⚠ 预算 4000 字这种老数值会把通读和长资料一起饿死，建议 ≥12000'
               if settings.CHAT_RETRIEVAL_MAX_CHARS < 8000 else '')
            + f'  上传即向量化={"开" if settings.DOCUMENT_VECTOR_INDEX_ON_UPLOAD else "关"}'
            + ("" if settings.DOCUMENT_VECTOR_INDEX_ON_UPLOAD
               else '（关着时 vector/hybrid 车道要靠 scripts/index_documents.py 建库，空库=新文件问不到）'),
        ),
        (
            '文本闸门',
            settings.PARSE_GARBLED_MAX_RATIO > 0,
            f'可疑字符率 >{settings.PARSE_GARBLED_MAX_RATIO:.0%} 判 failed'
            + ('  ← 0=关闭，乱码 PDF 会一路入库（历史数据用 scripts/check_document_quality.py 扫）'
               if settings.PARSE_GARBLED_MAX_RATIO <= 0 else '')
            + '；历史文档另跑 scripts/check_document_quality.py',
        ),
        (
            # 车道没启用时**不算问题**（ok=True）：QQ 机器人是可选通道，
            # 打红色 !! 会让人以为环境坏了，而真正该提醒的是"启用了却起不来"
            'QQ 机器人',
            qq_ok,
            f'ENABLED={settings.QQ_BOT_ENABLED} 开机自连={settings.QQ_BOT_START_ON_BOOT} '
            f'沙箱={settings.QQ_BOT_SANDBOX} intents={settings.QQ_BOT_INTENT} '
            f'白名单={len(settings.qq_bot_admin_ids)}个 必须绑定={settings.QQ_BOT_REQUIRE_BINDING} '
            f'限流={settings.QQ_BOT_RATE_LIMIT_PER_MINUTE}/分钟 答案上限={settings.QQ_BOT_MAX_ANSWER_CHARS}字'
            + (' 发现模式=开' if settings.qq_bot_discovery_active else '')
            + ('  ⚠ 发现模式记得关（拿到 openid 后填白名单再关掉）'
               if settings.qq_bot_discovery_active else '')
            + qq_verdict,
        ),
        (
            '启动策略',
            True,
            f'DEBUG={settings.DEBUG}（环境变量名是 APP_DEBUG）'
            f' STRICT={settings.DB_STRICT_STARTUP} AUTO_CREATE={settings.AUTO_CREATE_TABLES}',
        ),
    ]


def main() -> int:
    checks = build_checks()
    warn = sum(0 if ok else 1 for _, ok, _ in checks)

    for name, ok, detail in checks:
        print(f'{"OK" if ok else "!!"}  {pad(name, 16)} {detail}')

    print()
    if warn == 0:
        print('结论：配置齐全，可以直接起。能不能真连上 PG / pgvector 扩展装没装，看 GET /health。')
    else:
        print(f'结论：{warn} 项没配好。应用照样能起，但对应功能会**自动降级**（不报错、也不静默，原因写在 /health）。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
