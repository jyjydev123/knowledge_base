"""文档落盘 / 路径约定 / 删除 / 解析入库编排

路径约定是本项目的硬规矩，唯一来源是 document_storage_path()（根目录 = settings.DATA_DIR）：
    库主人上传      → data/{kb.owner_id}/{kb_id}/{document_id}.{ext}
    被授权人上传    → data/share/{kb_id}/{document_id}.{ext}

data/ 里**只有这两类原件**：切块、向量、长期记忆都不落在磁盘上（切块在 PG 的 chunks 表，
向量在 pgvector，local 记忆车道的 jsonl 在 var/memory/）。所以"切块的中间产物"没有目录要腾。
落盘、删除、列目录、边界校验、解析入库都必须复算同一条规则，复算不一致就只删记录不碰磁盘。

process_document() 是 M2 的编排入口：解析 → 切块 → 写 chunks → 推进 status。
它放在 service 层，不碰 HTTP：失败只返回结构化结果 + 把 documents.status 写成 failed，
由调用方（BackgroundTasks / 未来的 worker）决定要不要提示用户。
"""

import asyncio
import logging
import os
import re
import shutil
import time
import uuid as uuid_lib
from pathlib import Path as FsPath

from fastapi import UploadFile

from app.core.config import settings

logger = logging.getLogger("app.services.document")

# 路径规则的根来自配置（settings.DATA_DIR），不是模块常量：测试要把整棵树指到临时目录，
# 常量在 import 那一刻就定死了，monkeypatch 也来不及。
SHARE_SUBDIR = "share"


def data_root() -> str:
    """知识库原件的根目录，默认 data/。去掉首尾斜杠，免得拼出 // 这种脏路径"""
    # 只削尾部斜杠：绝对路径开头的 / 必须留着，否则 DATA_DIR=/tmp/xxx 会被削成相对的
    # tmp/xxx，文件悄悄落到项目根 ./tmp/ 底下（测试隔离时最容易被这行坑）
    root = str(getattr(settings, "DATA_DIR", "data") or "data").strip().rstrip("/")
    return root or "data"


def share_root() -> str:
    """被授权人上传的文件根目录：data/share/"""
    return f"{data_root()}/{SHARE_SUBDIR}"

# 拼路径前必须先过这两条：uuid 段 + 纯字母数字扩展名
# （就算 user_id/kb_id 来自数据库或 token，也不能赌它一定干净 —— 这是唯一一道防目录穿越的闸）
SAFE_UUID_SEGMENT = re.compile(r"^[0-9a-fA-F]{1}(?:-?[0-9a-fA-F]){7,63}$")
SAFE_EXT = re.compile(r"^[A-Za-z0-9]{1,10}$")

# 单段耗时超过这个秒数就在日志里点名（几十页 PDF 解析几秒是正常的，别误报成故障）
SLOW_STAGE_SECONDS = 3.0


def _segment(value, name: str) -> str:
    """校验并**规范化**成带连字符的 uuid 字符串

    规范化这步不是洁癖：同一个 uuid 允许写成有连字符/无连字符/大小写混三种样子，
    不统一的话同一个库会散成好几个目录，对账永远对不上。
    """
    text = str(value)
    compact = text.replace("-", "")
    if not SAFE_UUID_SEGMENT.match(compact):
        raise ValueError(f"{name} 不是合法 uuid，拒绝拼路径: {text!r}")
    return str(uuid_lib.UUID(compact))


def _extension(ext: str) -> str:
    text = str(ext).lower()
    if not SAFE_EXT.match(text):
        raise ValueError(f"扩展名不合法，拒绝拼路径: {ext!r}")
    return text


def kb_own_dir(user_id, kb_id) -> str:
    """库主人自己上传的文件目录：data/{user_id}/{kb_id}"""
    return f"{data_root()}/{_segment(user_id, 'user_id')}/{_segment(kb_id, 'kb_id')}"


def kb_share_dir(kb_id) -> str:
    """被授权人上传的文件目录：data/share/{kb_id}"""
    return f"{share_root()}/{_segment(kb_id, 'kb_id')}"


def document_storage_path(kb_owner_id, uploader_id, kb_id, document_id, ext: str) -> str:
    """唯一的存储路径规则（两个分支都由参数完全可复算，所以事后能算出该删哪份文件）

        库主人自己传： data/{kb_owner_id}/{kb_id}/{document_id}.{ext}
        被授权的人传： data/share/{kb_id}/{document_id}.{ext}

    为什么这么分：
      - 被授权人的文件绝不写进库主人的个人目录（否则 B 的磁盘配额被 A 吃掉，
        删 A 账号时那些文件还会留在 B 目录里变成孤儿）；
      - 也不放 data/{uploader}/ —— 那会让一个库的文件散到 N 个用户目录里，
        对账/备份/删库要遍历一堆地方；
      - 所以上传者目录只装「自己的库」，共享协作一律进 data/share/，
        一个库最多两个目录，路径由 (库owner, 上传者) 决定，可复算。
    """
    if str(kb_owner_id) == str(uploader_id):
        return f"{kb_own_dir(kb_owner_id, kb_id)}/{_segment(document_id, 'document_id')}.{_extension(ext)}"
    return f"{kb_share_dir(kb_id)}/{_segment(document_id, 'document_id')}.{_extension(ext)}"


def kb_storage_dirs(kb_owner_id, kb_id) -> list[str]:
    """某个知识库可能用到的全部目录（对账时两处都要看）"""
    return [kb_own_dir(kb_owner_id, kb_id), kb_share_dir(kb_id)]


def new_document_file_path(
    file: UploadFile, kb_owner_id: str, uploader_id: str, kb_id: str, document_id: str, ext: str
) -> str:
    """把上传的文件落盘，返回相对路径

    - 先建目录：每个库第一次上传时目录还不存在；
    - copyfileobj 流式拷贝，不把整个文件读进内存；
    - 写失败就删掉半截文件再抛 OSError，由调用方决定怎么回滚（service 层不碰 HTTP）。
    """
    file_path = document_storage_path(kb_owner_id, uploader_id, kb_id, document_id, ext)
    os.makedirs(os.path.dirname(file_path), exist_ok=True)

    try:
        with open(file_path, "wb") as target:
            shutil.copyfileobj(file.file, target)
    except OSError:
        try:
            os.remove(file_path)
        except OSError:
            pass
        raise

    return file_path


def delete_document_file(
    kb_owner_id: str, uploader_id: str, kb_id: str, documents_id: str, documents_format: str
) -> bool:
    """删除磁盘文件：删掉返回 True，文件本来就不在返回 False（不抛异常）

    uploader_id 传 documents.owner_id（上传者），这样能精确复算出当初落盘的位置。
    """
    file_path = document_storage_path(kb_owner_id, uploader_id, kb_id, documents_id, documents_format)
    if os.path.exists(file_path):
        os.remove(file_path)
        return True
    return False


def search_document_files(kb_owner_id, kb_id) -> list[str]:
    """列出该库两个可能目录里的文件名（合并去重）

    目录不存在返回空列表而不是抛 FileNotFoundError —— 否则 /status 对新建空库直接 500。
    """
    names: set[str] = set()
    for directory in kb_storage_dirs(kb_owner_id, kb_id):
        if not os.path.isdir(directory):
            continue
        for name in os.listdir(directory):
            if os.path.isfile(os.path.join(directory, name)):
                names.add(name)
    return sorted(names)


def missing_file_paths(file_paths: list[str]) -> list[str]:
    """库里记录说文件应该存在，实际不在 —— 按每条记录的 file_path 精确判，最可靠"""
    return [path for path in file_paths if not os.path.isfile(path)]


def remove_kb_directories_if_empty(kb_owner_id, kb_id) -> bool:
    """把空出来的库目录收掉（两个目录都清；只剩空目录才删，绝不 rmtree）"""
    removed = False
    for directory in kb_storage_dirs(kb_owner_id, kb_id):
        try:
            if os.path.isdir(directory) and not os.listdir(directory):
                os.rmdir(directory)
                removed = True
        except OSError:
            continue
    return removed


# ======================= 解析 → 切块 → 入库（M2 编排） =======================


class DocumentProcessError(Exception):
    """编排里的可预期失败（文件没了、路径不合法、文档不存在）"""


def _safe_document_path(file_path: str) -> str:
    """把库里的 file_path 变成可打开的绝对路径，并确认它没有跑出 data/

    file_path 这一列最早来源于客户端提交的文件名，虽然现在写入前已经 sanitize 过，
    但读的时候再兜一道才划算：`../../etc/passwd` 存进这一列的话，解析任务会去读系统文件。
    """
    raw = str(file_path or "").strip()
    if not raw:
        raise DocumentProcessError("文档没有存储路径")
    resolved = FsPath(raw).resolve()
    root = FsPath(data_root()).resolve()
    if root not in resolved.parents and resolved != root:
        raise DocumentProcessError(f"文档路径越出 {data_root()}/ 目录，拒绝读取: {raw}")
    if not resolved.is_file():
        raise DocumentProcessError(f"文件不存在: {raw}")
    return str(resolved)


async def _fail_and_drop_chunks(document, message: str, db, chunk_crud, document_crud) -> int:
    """"内容本身不可用"这类失败的统一出口：标 failed + 把旧切块和计数器一起清掉

    为什么必须清切块（2026-11-28 实测的洞）：`chunk_crud.search_chunks` 只按
    `Document.deleted_at` 过滤，**不看 status** —— 一篇已经 indexed 过的文档被重新解析、
    这次被乱码闸门/空正文判死，如果留着旧切块，它就还在给知识库喂答案，
    而列表上写着"失败"。用户看到的就是"明明失败了的文档还在答案里冒出来"。

    反过来，**解析抛异常那条路不清**（见调用处注释）：那次可能只是 pypdf 抽风或文件被占用，
    原件还是那份原件，一次失败不该顺手毁掉已经可用的索引。

    清完还要 `refresh_kb_stats`：kb 上的 document_count/chunk_count 是文档计数的汇总，
    不跟着动就会留下"库显示 2131 块、切块表 0 行"这种互相打脸的数字。
    """
    # 与 process_document 内部保持一致：模块级不引 models
    from app.db.models import DocStatus

    dropped = await chunk_crud.purge_document_chunks(document, db)
    await document_crud.update_status(document, DocStatus.FAILED, db, error_msg=message[:500])
    await document_crud.refresh_kb_stats(document.kb_id, db)
    if dropped:
        logger.warning(
            "文档判死同时清掉旧切块 document_id=%s 删除=%d（检索只看 deleted_at，留着会继续喂答案）",
            document.id, dropped,
        )
    return dropped


async def process_document(document_id, *, session=None, force: bool = True) -> dict:
    """解析并入库一篇文档，返回 {"ok", "status", "chunks", "tokens", "reason"}

    幂等：切块走 chunk_crud.replace_document_chunks（先删后插），重跑不会翻倍。
    状态流转：pending/parsing → chunking → indexed，任一步失败 → failed + error_msg。
    force=False 时跳过已经 indexed 的文档（给"批量重建索引"脚本用，省一次全文解析）。

    session 传 None 就自己开一个 —— BackgroundTasks 里请求级 Session 已经关闭了，
    绝不能复用请求那个，否则任务里拿到的是已归还到池子的连接。

    异常边界（有意为之）：**只有自己开 Session 时才兜住异常**。
    调用方显式传 session 说明它在事务里，异常该往上抛让它自己决定回滚；
    后台任务那条路必须吞掉并返回结果，否则一次索引失败会被前端读成"上传失败"。
    """
    from app.db.crud import chunk_crud, document_crud, kb_crud
    from app.db.models import DocStatus
    from app.rag.memory.base import MemoryError  # noqa: F401  预留：向量化阶段会复用记忆层的错误类型
    from app.services import text_metrics
    from app.services.chunker import chunk_parsed_document
    from app.services.parsers import registry
    from app.services.parsers.base import DocumentParseError

    async def _run(db) -> dict:
        document = await document_crud.get_document_any(document_id, db)  # noqa: F841
        if document is None:
            return {"ok": False, "status": "missing", "chunks": 0, "tokens": 0, "reason": "document_not_found"}
        if document.status == DocStatus.INDEXED and not force:
            return {"ok": True, "status": document.status, "chunks": document.chunk_count,
                    "tokens": document.token_count, "reason": "already_indexed"}

        await document_crud.update_status(document, DocStatus.PARSING, db)
        try:
            path = _safe_document_path(document.file_path)
        except DocumentProcessError as exc:
            await document_crud.update_status(document, DocStatus.FAILED, db, error_msg=str(exc)[:500])
            return {"ok": False, "status": DocStatus.FAILED, "chunks": 0, "tokens": 0, "reason": str(exc)}

        t_start = time.perf_counter()
        try:
            parsed = await asyncio.to_thread(registry.parse_file, path)
        except DocumentParseError as exc:
            message = f"解析失败：{exc}"
            await document_crud.update_status(document, DocStatus.FAILED, db, error_msg=message[:500])
            return {"ok": False, "status": DocStatus.FAILED, "chunks": 0, "tokens": 0, "reason": message}
        except Exception as exc:  # noqa: BLE001 —— 三方库的意外异常也必须落到 failed，不能把任务崩掉
            logger.exception("解析文档异常 document_id=%s", document_id)
            message = f"解析异常：{type(exc).__name__}"
            await document_crud.update_status(document, DocStatus.FAILED, db, error_msg=message[:500])
            return {"ok": False, "status": DocStatus.FAILED, "chunks": 0, "tokens": 0, "reason": message}

        if parsed.is_empty():
            message = "没有可提取的正文（可能是扫描件，需要 OCR）"
            dropped = await _fail_and_drop_chunks(document, message, db, chunk_crud, document_crud)
            return {"ok": False, "status": DocStatus.FAILED, "chunks": 0, "tokens": 0,
                    "reason": message, "dropped_chunks": dropped}

        # 乱码闸门：字体映射坏了的 PDF 会"解析成功"但内容全是字形编码，
        # 一路切块、入库、烧 embedding，最后表现成"知识库答不上"——锅看着像在检索这边。
        # 所以在这就判掉，并且把该做什么写进 error_msg（换文字版 / 导出文本 / OCR）。
        threshold = float(settings.PARSE_GARBLED_MAX_RATIO or 0)
        if threshold > 0:
            ratio = text_metrics.garbled_ratio(parsed.plain_text)
            if ratio > threshold:
                message = (
                    f"提取到的文字里约 {ratio:.0%} 是异常字符：这份 PDF 的嵌入字体没有 ToUnicode 映射，"
                    "抽出来的是字形编码而不是正文（不是扫描件，是编码问题）。"
                    "请改用文字版 PDF、从 Word/网页另存为文本，或先做 OCR 再上传。"
                )
                logger.warning(
                    "乱码闸门拦下 document_id=%s 可疑字符率=%.1f%%（阈值 %.0f%%）",
                    document_id, ratio * 100, threshold * 100,
                )
                dropped = await _fail_and_drop_chunks(document, message, db, chunk_crud, document_crud)
                return {"ok": False, "status": DocStatus.FAILED, "chunks": 0, "tokens": 0,
                        "reason": message, "dropped_chunks": dropped}

        t_parse = time.perf_counter() - t_start
        t_chunked = time.perf_counter()
        kb = await kb_crud.get_kb(document.kb_id, db)
        # 切块丢线程池：它是纯 CPU 的字符串活，占着事件循环的话整条链路的请求都跟着卡
        # （pypdf 那步更明显 —— 纯 Python 抽文字，GIL 一直在它手里）
        pieces = await asyncio.to_thread(
            chunk_parsed_document,
            parsed,
            chunk_size=getattr(kb, "chunk_size", None),
            chunk_overlap=getattr(kb, "chunk_overlap", None),
        )
        t_chunk = time.perf_counter() - t_chunked

        await document_crud.update_status(document, DocStatus.CHUNKING, db)
        t_wrote = time.perf_counter()
        chunk_count, token_count = await chunk_crud.replace_document_chunks(document, pieces, db)
        await document_crud.set_chunk_stats(document, chunk_count, token_count, db)
        await document_crud.update_status(document, DocStatus.INDEXED, db, error_msg=None)
        # 库上的汇总数（document_count/chunk_count/version）跟着重算：以前只有建库、删文档
        # 那两个动作会刷新，索引成功却不动 —— 于是详情页写着 2131 块而切块表只有 44 行。
        # 和 _fail_and_drop_chunks 用同一个出口，两边数字才可能一致。
        await document_crud.refresh_kb_stats(document.kb_id, db)
        t_db = time.perf_counter() - t_wrote
        logger.info(
            "文档入库完成 document_id=%s chunks=%d tokens=%d 耗时 解析=%.2fs 切块=%.2fs 写库=%.2fs 合计=%.2fs",
            document_id, chunk_count, token_count, t_parse, t_chunk, t_db, time.perf_counter() - t_start,
        )
        # 慢在哪一段直接说结论，省得下次再去猜（注意：embedding 不在这条链路里，见 index_documents.py）
        slowest = max((("解析", t_parse), ("切块", t_chunk), ("写库", t_db)), key=lambda item: item[1])
        if slowest[1] > SLOW_STAGE_SECONDS:
            logger.warning(
                "索引偏慢 document_id=%s 大头是%s %.2fs（解析是 CPU 活、写库是往返次数；SQL_ECHO=True 还会再拖一层）",
                document_id, slowest[0], slowest[1],
            )
        # 向量化。默认**不在这条链路里烧 embedding**（花钱的活必须显式打开），
        # 关着的时候向量库靠 scripts/index_documents.py 手动建。
        # 但无论开不开都要留一行日志：空向量库在 vector/hybrid 车道上表现为"新文件问不到"，
        # 排查的人第一反应总会怀疑检索层，其实缺的是这一步。
        vectors = 0
        if chunk_count:
            if settings.DOCUMENT_VECTOR_INDEX_ON_UPLOAD:
                from app.services import vector_index

                t_vector = time.perf_counter()
                vector_out = await vector_index.index_document(document.id, session=db)
                vectors = int(vector_out.get("indexed") or 0)
                if vector_out.get("ok"):
                    logger.info(
                        "文档向量化完成 document_id=%s 条数=%d 清理旧向量=%d 耗时=%.2fs",
                        document_id, vectors, int(vector_out.get("removed") or 0),
                        time.perf_counter() - t_vector,
                    )
                else:
                    # 失败不改 status：切块已经在库里，关键词车道照常能答
                    logger.warning(
                        "文档向量化没做成 document_id=%s（切块已入库，关键词车道不受影响）：%s",
                        document_id, vector_out.get("reason"),
                    )
            else:
                logger.info(
                    "跳过向量化 document_id=%s：DOCUMENT_VECTOR_INDEX_ON_UPLOAD=关，"
                    "要用 vector/hybrid 车道先跑 scripts/index_documents.py --document %s",
                    document_id, document_id,
                )
        return {"ok": True, "status": DocStatus.INDEXED, "chunks": chunk_count, "tokens": token_count,
                "vectors": vectors, "reason": None}

    if session is not None:
        return await _run(session)

    from app.db.psql_config import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        try:
            return await _run(db)
        except Exception as exc:  # noqa: BLE001
            # 索引是上传之后的事。这里抛出去，前端看到的就是一次"上传失败"，
            # 而实际上文件已经落盘、记录已经入库 —— 那才是真的误导。
            logger.exception("文档索引任务失败 document_id=%s", document_id)
            return {"ok": False, "status": "error", "chunks": 0, "tokens": 0,
                    "reason": f"{type(exc).__name__}: {str(exc)[:200]}"}
