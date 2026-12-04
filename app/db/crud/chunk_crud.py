"""chunks 表的数据访问

只读写数据库、不抛 HTTP 异常（DEVELOPMENT §2）。切块的算法在 app/services/chunker.py，
这里只负责落库和取回。

**幂等是这里的重点**：documents.status 失败后会被重新索引，同一篇文档重复入库
必须得到同样的结果，所以入口只有 replace_*（先按 document_id 删干净再插），
没有"往后面追加"的口子 —— 留着追加口早晚有人写出翻倍的数据。
"""

from __future__ import annotations

import uuid as uuid_lib

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Chunk, Document
from app.db.rows import affected_rows

# 这些词是**文件扩展名**，不是文档的名字。拿来匹配 filename 的话，
# 「test.md 讲了什么」会同时命中库里每一篇 .md，「只点名了一篇」这条最强判据直接失效。
EXTENSION_WORDS = {
    "md", "txt", "pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "csv",
    "json", "xml", "html", "htm", "png", "jpg", "jpeg", "gif", "bmp", "webp", "zip", "log",
}


def _to_uuid(raw):
    if raw is None or isinstance(raw, uuid_lib.UUID):
        return raw
    try:
        return uuid_lib.UUID(str(raw))
    except (ValueError, TypeError):
        return None


async def replace_document_chunks(document, pieces, db: AsyncSession) -> tuple[int, int]:
    """按 document_id 全量替换切块，返回 (块数, token 总数)

    document 传 Document 对象（需要它的 kb_id/owner_id 冗余列），pieces 是 ChunkPiece 列表。
    删和插放在同一个事务里：中途失败不会留下"旧块没了新块也没进来"的空档。
    """
    doc_uuid = _to_uuid(document.id)
    await db.execute(delete(Chunk).where(Chunk.document_id == doc_uuid))

    total_tokens = 0
    for piece in pieces:
        content = (piece.content or "").strip()
        if not content:
            continue
        total_tokens += piece.token_count
        db.add(
            Chunk(
                document_id=doc_uuid,
                kb_id=_to_uuid(document.kb_id),
                owner_id=_to_uuid(document.owner_id),
                seq=piece.seq,
                content=content,
                token_count=piece.token_count,
                page=piece.page,
                heading=piece.heading,
                extra=dict(piece.extra or {}),
            )
        )
    await db.commit()
    return len(pieces), total_tokens


async def delete_document_chunks(document_id, db: AsyncSession) -> int:
    """只删块（向量库那边由 indexing 侧按同一 document_id 清理）"""
    pk = _to_uuid(document_id)
    if pk is None:
        return 0
    result = await db.execute(delete(Chunk).where(Chunk.document_id == pk))
    await db.commit()
    return affected_rows(result)


async def purge_document_chunks(document: Document, db: AsyncSession) -> int:
    """删掉这篇的全部切块，并把 documents 上的两个计数器**一起**归零，返回删了几个

    为什么要绑在一个函数里（2026-11-28 真库实测踩过）：清无效切块的脚本只删了行，
    结果 `documents.chunk_count` 还是 2131、`token_count` 365462、`kb.chunk_count` 也停在 2131，
    而 chunks 表里一行都没有 —— 列表页/`/status`/检索三处数字互相打脸，
    用户只能猜"到底是没索引上，还是索引了又丢了"。计数是切块行的派生物，
    动行就必须动计数，所以这个不变式收在这里，不给调用方忘掉的机会。
    """
    result = await db.execute(delete(Chunk).where(Chunk.document_id == document.id))
    document.chunk_count = 0
    document.token_count = 0
    await db.commit()
    await db.refresh(document)
    return affected_rows(result)


async def count_document_chunks(document_id, db: AsyncSession) -> int:
    pk = _to_uuid(document_id)
    if pk is None:
        return 0
    result = await db.execute(
        select(func.count()).select_from(Chunk).where(Chunk.document_id == pk)
    )
    return int(result.scalar_one())


async def list_document_chunks(document_id, db: AsyncSession, *, limit: int = 5000, offset: int = 0) -> list[Chunk]:
    pk = _to_uuid(document_id)
    if pk is None:
        return []
    result = await db.execute(
        select(Chunk).where(Chunk.document_id == pk).order_by(Chunk.seq).offset(offset).limit(limit)
    )
    return list(result.scalars().all())


async def document_text_size(document_id, db: AsyncSession) -> tuple[int, int]:
    """这篇文档有多少块、正文总字数（(chunks, chars)）。给"整篇通读"车道决定要不要走

    为什么单独查一次而不是把块全捞出来再 len()：一本 130 万字的书光是把正文读进内存
    就要几秒，而这个判断只为了决定走哪条路，必须比它要判断的东西便宜。
    """
    pk = _to_uuid(document_id)
    if pk is None:
        return 0, 0
    result = await db.execute(
        select(func.count(), func.coalesce(func.sum(func.length(Chunk.content)), 0)).where(
            Chunk.document_id == pk
        )
    )
    row = result.one()
    return int(row[0] or 0), int(row[1] or 0)


async def list_documents_of_kb(kb_id, db: AsyncSession) -> list[tuple]:
    """库内每篇文档的 (id, title, 块数, 字数)：让"通读车道"能挑出主导的那一篇"""
    pk = _to_uuid(kb_id)
    if pk is None:
        return []
    result = await db.execute(
        select(
            Document.id,
            Document.title,
            func.count(Chunk.id),
            func.coalesce(func.sum(func.length(Chunk.content)), 0),
        )
        .join(Chunk, Chunk.document_id == Document.id, isouter=True)
        .where(Document.kb_id == pk, Document.deleted_at.is_(None))
        .group_by(Document.id, Document.title)
    )
    return [(row[0], row[1], int(row[2] or 0), int(row[3] or 0)) for row in result.all()]


async def list_chunks_for_embedding(
    document_id, db: AsyncSession, *, only_without_vector: bool = False
) -> list[Chunk]:
    """给向量化任务取块（按 seq 顺序，保证同一文档多次跑的顺序一致）

    only_without_vector 先留着不实现：`chunks.embedding` 列还没定（维度一旦定了不能改），
    现在向量存在 PGVector 自己的表里，靠 metadata 的 chunk_id 对应回来。
    """
    if only_without_vector:
        raise NotImplementedError("chunks.embedding 列未启用；向量目前放在 PGVector 的表里")
    return await list_document_chunks(document_id, db)


async def search_chunks(kb_ids, terms, db: AsyncSession, *, candidate_limit: int = 80) -> list[dict]:
    """关键词检索候选块（M4 的第一版车道，形状与以后的向量版一致）

    三条不能省的地方：
      1. **kb_ids 必传且必须是 uuid 列表**：调用方（app/rag/retrieval.py）给的必须是
         「这个用户读得到的库」，越权过滤不能指望这里兜底，但空列表必须直接返回空 ——
         否则 `IN ()` 在部分驱动上会变成不带条件，等于全库检索；
      2. **JOIN documents 过滤 deleted_at**：文档是软删的，块要等真删才级联走，
         不 join 就会把已删文档的内容答给用户；
      3. **转义 LIKE 通配符**：用户问题里的 % 和 _ 不转义就变成"匹配任意"，
         既让检索结果失控又能拖垮查询（前缀 % 本来就走不了普通索引）。

    只选必要列、不返回 ORM 对象：异步路由里碰 chunk.document 会触发懒加载报
    MissingGreenlet，与其在 service 层小心避开，不如这里就不给关系对象。
    排序交给上层（按词频算分，SQL 里算不动），这里只保证"候选集有界"。
    """
    pks = [pk for pk in (_to_uuid(item) for item in (kb_ids or [])) if pk is not None]
    words = [str(term).strip() for term in (terms or []) if str(term).strip()]
    if not pks or not words:
        return []

    likes = []
    for word in words[:12]:  # 词数上限：中文分词会产出很多 2-gram，全 OR 出去 SQL 会大得没边
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        likes.append(Chunk.content.ilike(f"%{escaped}%", escape="\\"))

    result = await db.execute(
        select(
            Chunk.id,
            Chunk.kb_id,
            Chunk.document_id,
            Chunk.owner_id,
            Chunk.seq,
            Chunk.content,
            Chunk.page,
            Chunk.heading,
            Chunk.token_count,
            Document.title,
            Document.filename,
        )
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.kb_id.in_(pks),
            Document.deleted_at.is_(None),
            or_(*likes),
        )
        .limit(max(1, int(candidate_limit)))
    )
    hits: list[dict] = []
    for row in result.all():
        hits.append(
            {
                "chunk_id": row[0],
                "kb_id": row[1],
                "document_id": row[2],
                "owner_id": row[3],
                "seq": int(row[4] or 0),
                "content": row[5] or "",
                "page": row[6],
                "heading": row[7],
                "token_count": int(row[8] or 0),
                "document_title": row[9] or "",
                "document_filename": row[10] or "",
            }
        )
    return hits


async def list_chunks_by_ids(chunk_ids, kb_ids, db: AsyncSession) -> list[dict]:
    """向量车道回表取正文：给一批 chunk_id，拿回和 search_chunks **完全同形状**的字典

    为什么向量检索还要回这张表，而不是直接用 pgvector 里存的 page_content：
      1. **正文只有一个真源**。向量表里的文本是入库当时的快照，改标题、重新切块、
         清洗正文时两边迟早对不上；召回只需要向量给"哪些块最像"，内容以 chunks 为准。
      2. **权限必须以业务表为准**。向量 metadata 里的 kb_id 是写进去的，不能当授权依据；
         这里按 kb_id IN (用户读得到的库) 再过滤一遍，越权的那部分自然拿不到。
      3. **软删的文档必须在这里断掉**。删文档时向量清理可能失败（网络/权限），
         库里会留下脏向量；不 JOIN documents 滤 deleted_at 就会把已删文档答给用户。

    kb_ids 为空直接返回空列表 —— 和 search_chunks 一样，默认值永远是"查不到"。
    返回顺序不保证（交给上层按分数排），但每个入参 id 最多对应一行。
    """
    pks = [pk for pk in (_to_uuid(item) for item in (chunk_ids or [])) if pk is not None]
    scope = [kb for kb in (_to_uuid(item) for item in (kb_ids or [])) if kb is not None]
    if not pks or not scope:
        return []

    result = await db.execute(
        select(
            Chunk.id,
            Chunk.kb_id,
            Chunk.document_id,
            Chunk.owner_id,
            Chunk.seq,
            Chunk.content,
            Chunk.page,
            Chunk.heading,
            Chunk.token_count,
            Document.title,
            Document.filename,
        )
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.id.in_(pks),
            Chunk.kb_id.in_(scope),
            Document.deleted_at.is_(None),
        )
    )
    hits: list[dict] = []
    for row in result.all():
        hits.append(
            {
                "chunk_id": row[0],
                "kb_id": row[1],
                "document_id": row[2],
                "owner_id": row[3],
                "seq": int(row[4] or 0),
                "content": row[5] or "",
                "page": row[6],
                "heading": row[7],
                "token_count": int(row[8] or 0),
                "document_title": row[9] or "",
                "document_filename": row[10] or "",
            }
        )
    return hits


async def find_documents_by_terms(
    kb_ids, terms, db: AsyncSession, *, limit: int = 5, min_term_len: int = 2
) -> list[dict]:
    """按「标题/文件名」找出用户嘴里点名的那篇文档 -> [{document_id,title,filename,matched_term}]

    为什么必须有这一步（2026-11-30 真库实测）：`search_chunks` 只 ILIKE **正文**，
    可用户提问经常是照着文件名问的 —— 「我的 test 那个文件里面写什么了」，
    而 test.md 的正文是「喵喵喵」，一个检索词都不含。于是这篇文档压根进不了候选集，
    系统回「资料库里没有 test 这个文件」，可列表页明明显示它 status=indexed。
    按名字要东西是最基本的用法，不是锦上添花。

    规矩与 search_chunks 完全一致：kb_ids 为空 → 空、软删的文档不给、LIKE 通配符转义。
    排序按「命中的词有多长」：命中 `C++ Primer` 的比命中 `方案` 的可信得多。
    """
    pks = [pk for pk in (_to_uuid(item) for item in (kb_ids or [])) if pk is not None]
    words: list[str] = []
    for term in terms or []:
        token = str(term).strip().lower()
        if len(token) < int(min_term_len) or token in EXTENSION_WORDS or token in words:
            continue
        words.append(token)
    if not pks or not words:
        return []

    conditions = []
    for word in words[:12]:      # 与 search_chunks 同一个词数上限，别让 SQL 无限膨胀
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        conditions.append(Document.title.ilike(pattern, escape="\\"))
        conditions.append(Document.filename.ilike(pattern, escape="\\"))

    result = await db.execute(
        select(Document.id, Document.title, Document.filename)
        .where(Document.kb_id.in_(pks), Document.deleted_at.is_(None), or_(*conditions))
        .limit(max(1, int(limit)) * 4)    # 多取几条再自己按命中词长排：SQL 里排不动这个口径
    )
    scored: list[tuple[int, int, dict]] = []
    for position, row in enumerate(result.all()):
        title = str(row[1] or "")
        filename = str(row[2] or "")
        hay = f"{title} {filename}".lower()
        matched = max((word for word in words if word in hay), key=len, default="")
        if len(matched) < int(min_term_len):
            continue      # 只撞上了极短的噪声词，不算"点名"
        scored.append((
            len(matched),
            -position,
            {"document_id": row[0], "title": title, "filename": filename, "matched_term": matched},
        ))
    scored.sort(key=lambda item: (-item[0], -item[1]))
    if not scored:
        return []
    # 只留**最强**那一档：命中 "C++ Primer" 的算点名，顺带蹭上 "方案" 的不算。
    # 这一步决定"点名了一篇"能不能成为强判据 —— 留着弱命中就会变成"点名了五篇"，
    # 于是退回占比判据，用户明明说了文件名却还是读到旁边那本书。
    best = scored[0][0]
    return [item for length, _order, item in scored if length == best][: max(1, int(limit))]


async def list_chunks_by_document_ids(
    document_ids, kb_ids, db: AsyncSession, *, per_document: int = 3
) -> list[dict]:
    """取这几篇文档的块（每篇只取前 N 块），形状与 search_chunks 完全一致 + name_matched 标记

    为什么循环查而不是一条 `IN` 加窗口函数：要的是**每篇各取前 N 块**，
    一条 SQL 得写 `ROW_NUMBER() OVER (PARTITION BY document_id ORDER BY seq)`，
    PG/SQLite 两边都能跑但难读得多；点名的文档最多 5 篇，5 次带索引的 LIMIT 查询
    反而更便宜（`uq_chunk_document_seq` 正好是 (document_id, seq)）。

    每篇只要前几块：这一步是「用户点名了这篇，先把它端上来」，
    整篇读完是 retrieval 那条通读车道的事，别在这里把 130 万字的书倒进内存。
    """
    scope = [kb for kb in (_to_uuid(item) for item in (kb_ids or [])) if kb is not None]
    docs = [pk for pk in (_to_uuid(item) for item in (document_ids or [])) if pk is not None]
    if not scope or not docs:
        return []
    cap = max(1, int(per_document))

    hits: list[dict] = []
    for pk in docs:
        result = await db.execute(
            select(
                Chunk.id,
                Chunk.kb_id,
                Chunk.document_id,
                Chunk.owner_id,
                Chunk.seq,
                Chunk.content,
                Chunk.page,
                Chunk.heading,
                Chunk.token_count,
                Document.title,
                Document.filename,
            )
            .join(Document, Document.id == Chunk.document_id)
            .where(
                Chunk.document_id == pk,
                Chunk.kb_id.in_(scope),          # 范围仍然是"这个用户读得到的库"，不是文档主人是谁
                Document.deleted_at.is_(None),
            )
            .order_by(Chunk.seq)
            .limit(cap)
        )
        for row in result.all():
            hits.append(
                {
                    "chunk_id": row[0],
                    "kb_id": row[1],
                    "document_id": row[2],
                    "owner_id": row[3],
                    "seq": int(row[4] or 0),
                    "content": row[5] or "",
                    "page": row[6],
                    "heading": row[7],
                    "token_count": int(row[8] or 0),
                    "document_title": row[9] or "",
                    "document_filename": row[10] or "",
                    "name_matched": True,
                }
            )
    return hits


__all__ = [
    "count_document_chunks",
    "find_documents_by_terms",
    "list_chunks_by_document_ids",
    "list_chunks_by_ids",
    "search_chunks",
    "delete_document_chunks",
    "purge_document_chunks",
    "list_chunks_for_embedding",
    "list_document_chunks",
    "replace_document_chunks",
]
