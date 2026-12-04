"""问答的检索层：两条车道 + 一条混合车道，返回形状完全一致

  keyword 车道 = DB 里 ILIKE 取候选 + 词频算分（不联网、不依赖 pgvector，永远可用）
  vector  车道 = pgvector 语义召回 chunk_id → **回 chunks 表取正文**
  hybrid  车道 = 两路都跑，按 chunk_id 去重合并（向量在前，关键词补漏）

车道选择见 settings.RETRIEVAL_LANE（默认 keyword）。为什么默认还是关键词：
  填上 embedding key 就自动改变线上问答行为是不负责任的默认值；切车道必须是显式决定。
  但向量化入库（app/services/vector_index.py）已经按**阿里云百炼 text-embedding-v3 / 1024 维**
  接通，维度在 config 里启动时校验（一旦建过 collection 就不能改）。

降级是**显式**的，这是本文件最容易写坏的地方：
  向量车道不可用（没配 key / 连的是 SQLite / 远端 401 或超时 / collection 还没建）时，
  自动退回关键词车道，并把原因原样放进 RetrievedContext.fallback、mode 如实标成 keyword。
  不 500、不静默：前端 meta 事件里看得到为什么这次是关键词。
  反过来，向量车道**正常跑了但没命中**不算故障，mode 直接是 none —— 不偷偷换车道，
  否则你永远分不清"资料库里确实没有"和"embedding 挂了"。

三条硬规矩：
  1. **必须有范围**。kb_ids 由调用方给出，且必须是「这个用户读得到的库」
     （app/services/kb_access.accessible_kb_ids 或会话自己限定的那个库）。
     这里不接受"kb_ids 为空=全库检索"这种默认：越权是这类系统最常见的洞，
     默认值必须是"查不到"而不是"全给你"。
  2. **进 prompt 的资料长度有上限**（CHAT_RETRIEVAL_MAX_CHARS）。一个 8k 字的块
     会把短期窗口整个吃掉，模型后面真正的问题反而看不见。
  3. **每块都带出处**（document_id / chunk_id / page / heading），
     前端的引用角标和"点回原文"全靠它；出处对不上的检索结果等于没有出处。
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.crud import chunk_crud

logger = logging.getLogger("app.rag.retrieval")

# 英文/数字词：>=2 个字符才有意义（"a"、"I" 这种单字母命中率高得没边，纯噪声）
_ASCII_TERM = re.compile(r"[A-Za-z0-9_]{2,}")
# 中日韩连续段：没有分词器，所以按「整段 + 2-gram」造候选词
_CJK_RUN = re.compile(r"[一-鿿㐀-䶿]+")

MAX_QUERY_TERMS = 12          # 送给 SQL 的词数（与 chunk_crud.search_chunks 的上限一致）
HITS_PER_DOCUMENT = 2         # 每篇文档的**下限**配额（实际值见 per_document_cap）
NAME_MATCH_TERMS = 6          # 拿几个词去匹配标题/文件名（extract_terms 已按词长排过序）
NAMED_DOC_CHUNK_LIMIT = 3     # 被点名的文档先给前几块；整篇是通读车道的事


def count_documents(rows: list[dict]) -> int:
    """候选里涉及几篇文档（至少算 1，免得后面除法）"""
    keys = {str(hit.get("document_id") or "") for hit in rows}
    keys.discard("")
    keys.discard("None")
    return max(1, len(keys))


def per_document_cap(top_k: int, documents: int = 1) -> int:
    """同一篇文档最多贡献几块 —— 按"候选里到底有几篇文档"分摊，而不是拍一个死数

    以前这里是个死的 2，而且 2 在本项目最常见的形态下恰好是错的：一个库、一篇文档、
    top_k=4 → 永远只有 2 块进 prompt，而那两块按词频排在最前面的通常是标题页和第一段。
    反过来，库里躺着一本书 + 一份方案时，不做限流就会被书霸占全部引用。
    所以正确形状是**分摊**：只有一篇就给它全部名额，篇数越多每篇越少，下限 2 块保底。

        top_k=4：1 篇 → 4；2 篇 → 2；4 篇 → 2（下限）
    """
    configured = int(settings.CHAT_HITS_PER_DOCUMENT or 0)
    if configured > 0:
        return configured
    share = -(-int(top_k) // max(1, int(documents)))      # 向上取整
    return max(HITS_PER_DOCUMENT, share)
SCORE_REPEAT_CAP = 5          # 同一个词出现 5 次以上不再加分，防止长块靠体量刷分
VECTOR_CANDIDATE_MULTIPLIER = 2   # 向量多召回几倍候选：每篇限流 + 回表掉行之后还够凑满 top_k
LANCES = ("keyword", "vector", "hybrid")


@dataclass(slots=True)
class RetrievedContext:
    """一次检索的结果。text 进 prompt，sources 给前端"""

    text: str = ""
    sources: list[dict] = field(default_factory=list)
    mode: str = "none"          # 实际生效的车道：keyword/vector/hybrid/none
                                # 或者前置拦截：disabled / no_scope / no_terms
    lane: str = "keyword"       # 本次**请求**的车道（配置里那个），mode 是"真正起作用的那个"
    terms: list[str] = field(default_factory=list)
    candidate_total: int = 0    # DB/向量库里命中的候选块数（截断前）
    fallback: str = ""          # 非空 = 向量车道不可用已退回关键词，这里带原因；空 = 没降级
    document_read: dict[str, Any] | None = None   # 非空 = 这轮走的是"整篇通读"，这里说读了哪一篇
    named_documents: list[str] = field(default_factory=list)  # 这轮按标题/文件名点名命中了哪几篇
    query_used: str = ""        # 实际拿去检索的串（追问时会被上一轮问题补全），排查召回脱靶用

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "lane": self.lane,
            "terms": list(self.terms),
            "candidates": self.candidate_total,
            "hits": len(self.sources),
            "chars": len(self.text),
            "fallback": self.fallback,
            "document_read": self.document_read,
            "named_documents": list(self.named_documents),
            "query_used": self.query_used[:200],
        }


def extract_terms(question: str, *, max_terms: int = MAX_QUERY_TERMS) -> list[str]:
    """从问题里造检索词（纯函数，可单测）

    中文按 2-gram 展开是有意的：没有分词器时，"报销流程怎么走" 整串 ILIKE 几乎必然 0 命中，
    而 "报销"/"销流"/"流程" 能命中。噪声词（2-gram 里的"销流"）不致命——
    它只影响候选集大小，真正的取舍在 score 里按命中数与词长决定。
    """
    text = (question or "").strip()
    if not text:
        return []

    terms: list[str] = []
    seen: set[str] = set()

    def _push(word: str) -> None:
        token = word.strip().lower()
        if len(token) >= 2 and token not in seen and len(terms) < max_terms:
            seen.add(token)
            terms.append(token)

    for match in _ASCII_TERM.findall(text):
        _push(match)

    for run in _CJK_RUN.findall(text):
        if len(run) <= 4:
            _push(run)
            continue
        _push(run[:6])  # 长串的开头往往就是主题词
        for index in range(len(run) - 1):
            _push(run[index:index + 2])
            if len(terms) >= max_terms:
                break

    # 词长的排在前面：SQL 里只取前 MAX_QUERY_TERMS 个，长的更有信息量
    terms.sort(key=lambda item: (-len(item), item))
    if terms:
        return terms

    # 一个词都没剩下 = 整句话只有一个字（"喵"）。测小文件时这种问法最多，
    # 按老规矩丢掉就变成 mode=no_terms → 回「资料库里没有」，可库里明明有那个字。
    # 只在**没有任何其他词**时才放宽到单字：单字 ILIKE 命中率极高，平时绝不能混进来当噪声。
    return [char for char in text if _CJK_RUN.match(char)][:2]


def score_content(
    content: str,
    terms: list[str],
    *,
    heading: str = "",
    title: str = "",
    filename: str = "",
) -> float:
    """词频算分：命中次数 × 词长权重，标题/小标题命中额外加权

    为什么不用真余弦：那是 embedding 的活。这里要的是"资料里有没有这几个字"，
    一个便宜、确定、能单测的启发式比半吊子的 TF-IDF 更好维护。
    """
    body = (content or "").lower()
    # 文件名也要算进 meta：用户照着文件名提问时，title 可能是"test"而 filename 是"test.md"，
    # 只看 title 的话「按文件名命中」的块会因为算不出分而被 rank_hits 丢掉。
    meta = f"{heading or ''} {title or ''} {filename or ''}".lower()
    score = 0.0
    for term in terms:
        hits = body.count(term)
        if hits:
            score += (1.0 + len(term)) * min(hits, SCORE_REPEAT_CAP)
        if term in meta:
            score += 2.0 * (1.0 + len(term))
    return score


def rank_hits(hits: list[dict], terms: list[str], *, top_k: int) -> list[dict]:
    """排序 + 每篇文档限流 + 截断（纯函数）"""
    scored = []
    for index, hit in enumerate(hits):
        value = score_content(
            hit.get("content") or "",
            terms,
            heading=hit.get("heading") or "",
            title=hit.get("document_title") or "",
            filename=hit.get("document_filename") or "",
        )
        scored.append((value, index, hit))  # index 兜底：同分时保持 DB 返回顺序，结果可复现
    scored.sort(key=lambda item: (-item[0], item[1]))

    cap = per_document_cap(top_k, count_documents(hits))
    picked: list[dict] = []
    per_document: dict[str, int] = {}
    for value, _index, hit in scored:
        if value <= 0:
            continue  # 一个词都没命中（只有标题命中过之类）就别进 prompt
        doc_key = str(hit.get("document_id"))
        if per_document.get(doc_key, 0) >= cap:
            continue
        per_document[doc_key] = per_document.get(doc_key, 0) + 1
        enriched = dict(hit)
        enriched["score"] = round(value, 3)
        picked.append(enriched)
        if len(picked) >= top_k:
            break
    return picked


def format_references(picked: list[dict], *, max_chars: int, snippet_chars: int) -> tuple[str, list[dict]]:
    """拼【参考资料】正文 + 引用列表。超预算从后面往前丢，但至少留一块

    至少要留一块是有意为之：全丢了 mode 还是 keyword 却什么资料都没有，
    模型会直接回答"资料里找不到"，用户以为检索坏了。
    """
    blocks: list[str] = []
    sources: list[dict] = []
    used = 0

    for index, hit in enumerate(picked, 1):
        content = str(hit.get("content") or "").strip()
        snippet = content[:snippet_chars]
        if len(content) > snippet_chars:
            snippet += "…"
        located = [f"[{index}]《{hit.get('document_title') or hit.get('document_filename') or '文档'}》"]
        if hit.get("page"):
            located.append(f"第{hit['page']}页")
        if hit.get("heading"):
            located.append(str(hit["heading"]))
        if hit.get("name_matched"):
            # 写给模型看：这块是靠**文件名**进来的，正文里可能一个检索词都没有，
            # 所以"资料里没有你问的那个词"不等于"这篇文档不存在"。
            located.append("按文件名命中")
        block = " · ".join(located) + "\n" + snippet

        if blocks and used + len(block) > max_chars:
            break  # 预算用完：后面更好的块没有了，但至少前面的还在
        blocks.append(block)
        used += len(block)
        sources.append(
            {
                "index": index,
                "document_id": str(hit.get("document_id")),
                "chunk_id": str(hit.get("chunk_id")),
                "kb_id": str(hit.get("kb_id")),
                "chunk_seq": int(hit.get("seq") or 0),
                "page": hit.get("page"),
                "heading": hit.get("heading"),
                "title": hit.get("document_title") or hit.get("document_filename") or "",
                "score": hit.get("score", 0),
                "lane": hit.get("lane") or "",   # keyword / vector / both：出处之外再带一个"怎么找到的"
                # 这块是靠正文命中还是靠文件名点名进来的（前端引用角标旁边会显示）
                "matched_by": "document_name" if hit.get("name_matched") else "content",
                "snippet": snippet,
            }
        )
    return "\n\n".join(blocks), sources


# "全貌类"问题的特征串。命中才考虑整篇通读 —— 通读一篇文档是 3 万 token 级别的开销，
# 不能因为"这个问题我拿不准"就默认走它；同时这些词也刻意**不**要求分词（子串命中即可）。
DOC_READ_MARKERS = (
    "有哪些", "都有哪", "有什么", "讲了什么", "说了什么", "写了什么", "包含哪些", "包括哪些",
    "总结一下", "概括", "全文", "整篇", "整个", "全篇", "目录", "章节", "清单", "列出",
    "都有哪些", "介绍一下", "整体", "主要内容", "讲了啥", "说了啥",
    # 2026-11-30 真库实测漏掉的一批：「我的 test 那个文件里面写什么了」当时判 False，
    # 于是只给 4 个片段而不是那篇几百字的小文件全文 —— 「写/内容」类问法必须算全貌。
    "写什么", "写了啥", "写啥", "写的内容", "什么内容", "内容是什么", "内容是啥", "有什么内容",
)


def wants_document_read(question: str) -> bool:
    """是不是"整篇讲了什么/有哪些"这类全貌问题（纯子串匹配，不用模型判：那要多花一次付费调用）"""
    text = (question or "").replace(" ", "")
    return any(marker in text for marker in DOC_READ_MARKERS)


def dominant_document(rows: list[dict]) -> tuple[str, int, float]:
    """候选里出现最多的那篇文档 -> (document_id, 它的候选数, 占比)

    为什么用候选而不是最终 picked 来算占比：picked 已经被"每篇配额"截过一轮，
    用它算出来的占比天然是 1.0，等于没有判据。
    """
    counts: dict[str, int] = {}
    for hit in rows:
        key = str(hit.get("document_id") or "")
        if not key or key == "None":
            continue
        counts[key] = counts.get(key, 0) + 1
    if not counts:
        return "", 0, 0.0
    total = sum(counts.values())
    doc_id = max(counts.items(), key=lambda item: (item[1], item[0]))[0]
    return doc_id, counts[doc_id], counts[doc_id] / total


def target_document(named: list[dict], candidates: list[dict], *, min_share: float) -> tuple[str, str]:
    """这轮该整篇读哪一篇 -> (document_id, 原因)。返回空串 = 不该通读，老实走片段

    三条判据，按可信度从高到低：
      1. 只点名了一篇 —— 「test 那个文件写了什么」是最强的意图信号，
         **不再要求候选占比**（小文件只有两块，占比永远算不过旁边那本书）；
      2. 点名了好几篇（标题都撞上同一个词）—— 意图不明确，只在这几篇里按候选数分摊，
         够独大才读，否则宁可回去走片段；
      3. 一篇都没点名 —— 原来的主导文档判据（占比 >= min_share）。

    原因字符串原样进日志：线上最常问的是「为什么没读全文」，
    没有这一句就只能靠读代码猜是哪一条闸门拦的。
    """
    named_ids: list[str] = []
    for item in named or []:
        key = str(item.get("document_id") or "")
        if key and key != "None" and key not in named_ids:
            named_ids.append(key)

    if len(named_ids) == 1:
        return named_ids[0], "named"

    pool = candidates
    label = "dominant"
    if len(named_ids) > 1:
        pool = [hit for hit in candidates if str(hit.get("document_id") or "") in set(named_ids)]
        label = "named_dominant"

    doc_id, _hits, share = dominant_document(pool)
    if doc_id and share >= float(min_share):
        return doc_id, label
    return "", ("no_candidates" if not doc_id else f"share_too_low:{share:.2f}")


def merge_named_rows(keyword_rows: list[dict], named_rows: list[dict]) -> list[dict]:
    """把"按文件名点名"的块并进正文候选：同一个块只留一份，并且补上 name_matched 标记

    不去重的话同一个 chunk_id 会在【参考资料】里出现两遍，前端角标 [1][2] 指同一段文字，
    看上去就像检索坏了。
    """
    named_ids = {str(row.get("chunk_id")) for row in named_rows}
    merged = [dict(hit, name_matched=True) if str(hit.get("chunk_id")) in named_ids else hit
            for hit in keyword_rows]
    have = {str(hit.get("chunk_id")) for hit in merged}
    return merged + [row for row in named_rows if str(row.get("chunk_id")) not in have]


def prioritise_named_hits(merged: list[dict], named_rows: list[dict], *, top_k: int) -> list[dict]:
    """用户点名的那几块排在最前（vector/hybrid 车道专用）

    为什么向量车道也要管这件事：向量库里没有这篇文档的向量（还没跑过 index_documents.py）
    的时候，语义车道会老老实实返回空，于是"我刚传的文件"又一次变成"资料库里没有"。
    点名是**确定性**信号，不该被一次 embedding 的结果否掉。
    """
    if not named_rows:
        return merged[: int(top_k)]
    picked: list[dict] = []
    seen: set[str] = set()
    for hit in list(named_rows) + list(merged):
        key = str(hit.get("chunk_id"))
        if key in seen:
            continue
        seen.add(key)
        copied = dict(hit)
        copied.setdefault("name_matched", bool(hit.get("name_matched")))
        picked.append(copied)
        if len(picked) >= int(top_k):
            break
    return picked


def whole_document_source(rows: list[dict], document_id: str, info: dict[str, Any]) -> dict:
    """整篇通读时给前端的**唯一**一条出处

    为什么通读了就要把片段引用换掉：模型这轮拿到的是整篇正文，而引用列表还写着"
    命中的那 4 块"，前端于是显示"引了 4 段"—— 两边说的根本不是一件事，
    用户按角标点回原文还会被带到和答案无关的页。
    """
    mine = [hit for hit in rows if str(hit.get("document_id")) == str(document_id)]
    first = mine[0] if mine else {}
    title = str(info.get("title") or first.get("document_title") or first.get("document_filename") or "文档")
    return {
        "index": 1,
        "document_id": str(document_id),
        "chunk_id": str(first.get("chunk_id") or ""),
        "kb_id": str(first.get("kb_id") or ""),
        "chunk_seq": int(first.get("seq") or 0),
        "page": first.get("page"),
        "heading": f"整篇 {info.get('chunks')} 块 / {info.get('chars')} 字",
        "title": title,
        "score": round(max([float(hit.get("score") or 0) for hit in mine], default=0.0), 3),
        "lane": str(first.get("lane") or "keyword"),
        "matched_by": "document_name" if first.get("name_matched") else "document_read",
        "snippet": f"本轮通读了整篇《{title}》（不是片段），回答依据的是全文顺序。",
    }


def document_title_of(rows: list[dict], document_id: str) -> str:
    for hit in rows:
        if str(hit.get("document_id") or "") == document_id:
            return str(hit.get("document_title") or hit.get("document_filename") or "")
    return ""


async def read_document(
    document_id,
    db: AsyncSession,
    *,
    title: str = "",
    max_chars: int | None = None,
    max_chunks: int | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """把整篇文档按原文顺序拼成"可读全文"，给全貌类问题用（None = 不该通读，照常走片段）

    三个"不该通读"的条件，全都是**先便宜地判断、再决定要不要读**：
      1. 整篇字数超过 CHAT_DOC_READ_MAX_CHARS —— 一本 130 万字的书塞不进一次请求；
      2. 块数超过 CHAT_DOC_READ_MAX_CHUNKS —— 切得过碎通常意味着切块质量本身有问题；
      3. 拼到中途发现预算不够 —— 直接放弃，**不给半篇**。
      半篇比不给更危险：模型会把它当成全篇来回答"有哪些章节"，然后自信地漏掉后半部分。
    """
    # 参数给了就用给的（测试和调参都要能把预算真的压小），只有非正数才当"关掉这条路"
    limit_chars = int(max_chars) if max_chars is not None else int(settings.CHAT_DOC_READ_MAX_CHARS)
    limit_chunks = int(max_chunks) if max_chunks is not None else int(settings.CHAT_DOC_READ_MAX_CHUNKS)
    if limit_chars <= 0 or limit_chunks <= 0:
        return None

    chunk_count, total_chars = await chunk_crud.document_text_size(document_id, db)
    if not chunk_count or chunk_count > limit_chunks or total_chars > limit_chars:
        return None

    rows = await chunk_crud.list_document_chunks(document_id, db, limit=limit_chunks)
    parts: list[str] = []
    used = 0
    for row in rows:
        body = str(row.content or "").strip()
        if not body:
            continue
        block = f"[第{row.page}页] {body}" if row.page else body
        if parts and used + len(block) > limit_chars:
            return None  # 中途不够：宁可回去走片段
        parts.append(block)
        used += len(block)
    if not parts:
        return None

    header = (
        f"【整篇资料·已通读】《{title or '文档'}》"
        f"（{chunk_count} 块 / {total_chars} 字，按原文顺序完整提供，不是片段；引用时写「第N页」）"
    )
    info = {"document_id": str(document_id), "title": title, "chunks": chunk_count, "chars": used}
    return header + "\n\n" + "\n\n".join(parts), info


def vector_lane_block_reason() -> str:
    """向量车道现在**不能**跑的原因；空串表示可以跑

    单独抽出来是为了两处复用（线上检索 + CLI --check）口径一致，
    也方便测试里断言"没配 key 时的降级原因写得人话"。
    """
    if settings.DATABASE_URL.startswith("sqlite"):
        # 先报这个：换 key 也救不了连错库，测试车道里那些"没配 key"的用例就是被这条挡住的
        return "当前 DATABASE_URL 是 SQLite，pgvector 车道需要 PostgreSQL"
    if not settings.embedding_ready:
        return "未配置 EMBEDDING_API_KEY（embedding 走阿里云百炼，填 key 即可，端点已有默认值）"
    return ""


def vector_filter(kb_ids: list[Any]) -> dict[str, Any]:
    """构造 pgvector 的 metadata 过滤条件

    **只按 kb_id 过滤，绝不按 user_id 过滤** —— 这条最容易写错而且错了不报异常：
    metadata 里的 user_id 是「文档的 owner，也就是库主人」（见 vector_index.chunk_metadata），
    而提问者可能是被分享的人。按当前用户 id 过滤的后果是"共享库/public 库里的文档
    列得出来、搜得到标题，但永远检索不到内容"，比越权更难查。
    越权的正确拦法有两层：调用方给的 kb_ids 必须是 accessible_kb_ids 的结果，
    以及命中后回表时再按 kb_ids 校验一次（chunk_crud.list_chunks_by_ids 里做了）。
    """
    return {"kb_id": {"$in": [str(item) for item in kb_ids]}}


async def search_vectors(
    question: str,
    kb_ids: list[Any],
    db: AsyncSession,
    *,
    limit: int | None = None,
) -> tuple[list[dict], str]:
    """语义召回：pgvector 出 chunk_id + 相似度 → 回 chunks 表取正文

    返回 (hits, 降级原因)。**原因非空时 hits 必为空**，调用方据此退回关键词车道。
    不抛异常：向量车道挂在问答主链路上，embedding 欠费/超时不该让整个对话 500。

    为什么要回表而不是直接用向量库里的 page_content：正文只有一个真源，
    且软删的文档、重新切块的旧向量必须以业务表为准（细节写在 chunk_crud 的注释里）。
    返回的 hits 按相似度降序，带 vector_score / 与 search_chunks 同形状的字段。
    """
    reason = vector_lane_block_reason()
    if reason:
        return [], reason

    want = max(int(limit if limit is not None else settings.CHAT_RETRIEVAL_TOP_K * VECTOR_CANDIDATE_MULTIPLIER), 1)
    try:
        from app.rag.memory.save import get_document_vectorstore

        store = await asyncio.to_thread(get_document_vectorstore)
    except Exception as exc:  # noqa: BLE001 —— 三方库建表/连库的意外失败不能带崩问答
        logger.warning("向量库初始化失败，退回关键词车道: %s", str(exc)[:200])
        return [], f"向量库初始化失败：{type(exc).__name__}: {str(exc)[:160]}"

    try:
        pairs = await asyncio.to_thread(
            store.similarity_search_with_relevance_scores,
            question,
            k=want,
            filter=vector_filter(kb_ids),
        )
    except Exception as exc:  # noqa: BLE001 —— 欠费 401、批量超限 400、超时都从这里退
        logger.warning("向量检索失败，退回关键词车道: %s", str(exc)[:200])
        return [], f"向量检索失败：{type(exc).__name__}: {str(exc)[:160]}"

    scored: dict[str, float] = {}
    minimum = float(settings.RETRIEVAL_MIN_SCORE or 0.0)
    for document, score in pairs or []:
        meta = document.metadata or {}
        chunk_id = str(meta.get("chunk_id") or document.id or "").strip()
        if not chunk_id:
            continue
        value = float(score) if score is not None else 0.0
        if minimum > 0.0 and value < minimum:
            continue
        scored[chunk_id] = max(scored.get(chunk_id, 0.0), value)

    if not scored:
        return [], ""

    rows = await chunk_crud.list_chunks_by_ids(list(scored.keys()), kb_ids, db)
    hits: list[dict] = [dict(row) for row in rows]
    for hit in hits:
        hit["vector_score"] = round(scored.get(str(hit.get("chunk_id")), 0.0), 4)
    # 回表回来的顺序是数据库给的（SQLite 这里甚至按主键字符串排），所以**必须自己按分数排**。
    # 忘了这一步的症状是"最相关的参考资料排在最后被预算丢掉"，很难查。
    hits.sort(key=lambda item: (-float(item.get("vector_score") or 0.0), str(item.get("chunk_id"))))
    # 回表少掉的行是**好事**：块被删了、文档软删了、或者那条向量不属于这批 kb。
    # 脏向量不该出现在 prompt 里，这里静默丢掉就行（清理由 vector_index 按 document_id 负责）。
    return hits, ""


def rank_vector_hits(hits: list[dict], *, top_k: int) -> list[dict]:
    """按相似度排序 + 每篇文档限流（与关键词车道的规矩一致）

    同分时按 document_id + seq 排：让结果可复现，不然同一个问题两次跑给出不同引用，
    前端角标会跳。score 字段统一成 0~1 的相似度（COSINE  relevance 已由 langchain 归一）。
    """
    ordered = sorted(
        hits,
        key=lambda item: (
            -float(item.get("vector_score") or 0.0),
            str(item.get("document_id")),
            int(item.get("seq") or 0),
        ),
    )
    cap = per_document_cap(top_k, count_documents(hits))
    picked: list[dict] = []
    per_document: dict[str, int] = {}
    for hit in ordered:
        doc_key = str(hit.get("document_id"))
        if per_document.get(doc_key, 0) >= cap:
            continue
        per_document[doc_key] = per_document.get(doc_key, 0) + 1
        enriched = dict(hit)
        enriched["score"] = round(float(hit.get("vector_score") or 0.0), 4)
        enriched["lane"] = "vector"
        picked.append(enriched)
        if len(picked) >= top_k:
            break
    return picked


def merge_lane_hits(vector_picked: list[dict], keyword_picked: list[dict], *, top_k: int) -> list[dict]:
    """合并两路结果：按 chunk_id 去重（向量在前）、两路都命中的标 both、重新限流

    为什么不加权求和成一个分数：关键词分是词频（无界）、向量分是余弦（0~1），
    两个不同量纲的东西相加出来的分数没法解释，调权重成了玄学。
    "向量优先 + 关键词补漏"是能被说清楚的策略，也更便宜（少一次 embedding 调用就少一次风险）。
    """
    merged: dict[str, dict] = {}
    order: list[str] = []
    for lane, rows in (("vector", vector_picked), ("keyword", keyword_picked)):
        for hit in rows:
            key = str(hit.get("chunk_id"))
            if not key or key == "None":
                continue
            if key not in merged:
                enriched = dict(hit)
                enriched["lane"] = lane
                merged[key] = enriched
                order.append(key)
            elif merged[key].get("lane") != lane:
                merged[key]["lane"] = "both"

    cap = per_document_cap(top_k, count_documents(vector_picked + keyword_picked))
    picked: list[dict] = []
    per_document: dict[str, int] = {}
    for key in order:
        hit = merged[key]
        doc_key = str(hit.get("document_id"))
        if per_document.get(doc_key, 0) >= cap:
            continue
        per_document[doc_key] = per_document.get(doc_key, 0) + 1
        picked.append(hit)
        if len(picked) >= top_k:
            break
    return picked


def effective_mode(picked: list[dict]) -> str:
    """从真正进 prompt 的块反推车道 —— mode 说的是"资料是哪来的"，不是"配置写了什么" """
    if not picked:
        return "none"
    lanes = {str(hit.get("lane") or "") for hit in picked}
    if lanes == {"vector"}:
        return "vector"
    if lanes == {"keyword"}:
        return "keyword"
    return "hybrid"


async def retrieve(
    question: str,
    *,
    kb_ids: list[Any] | None,
    db: AsyncSession,
    top_k: int | None = None,
    lane: str | None = None,
    history_query: str = "",
    force_document_read: bool = False,
) -> RetrievedContext:
    """按可读库范围检索参考资料，走哪条车道由 settings.RETRIEVAL_LANE（或参数 lane）决定。

    `history_query` 是上一轮的用户问题（由 app/rag/answer.py 判断该不该给）。
    为什么不是"把整段历史都塞进检索串"：检索串越长，2-gram 词越多，SQL 里 OR 出去的
    候选越宽，最后是按词频算分把噪声顶上来 —— 只补**上一轮那一句**就够解决指代，
    再多就是拿精度换虚假的召回。

    返回永远是 RetrievedContext（可能是空的 text + mode 说明为什么空），**不抛异常**：
    检索没命中是常态，不该让一次问答失败；embedding 挂了是降级（fallback 字段），
    真出问题是 DB 挂了，那由上层的事务处理。
    """
    limit = settings.CHAT_RETRIEVAL_TOP_K if top_k is None else int(top_k)
    # None 和空白都要丢：kb_ids 来自请求/会话配置，混进空串是常态，
    # 留着空串会让"范围其实为空"变成"带着空条件去查向量库"。
    scope = [item for item in (kb_ids or []) if item is not None and str(item).strip()]
    wanted = (lane or settings.RETRIEVAL_LANE)
    wanted = wanted if wanted in LANCES else "keyword"

    if not settings.CHAT_RETRIEVAL_ENABLED:
        return RetrievedContext(mode="disabled", lane=wanted)
    if not scope:
        # 没有范围就是没有资料。"全库检索"这个默认值永远不该存在
        return RetrievedContext(mode="no_scope", lane=wanted)

    # 追问里没实体（"那本 C++ 书讲了什么"）时，把上一轮的问题并进检索串。
    # 向量车道同样用合并后的串：一次 embedding 调用，问的就是"这轮真正想问的事"。
    search_text = question
    if history_query and history_query.strip():
        search_text = f"{history_query.strip()} {question.strip()}".strip()
    terms = extract_terms(search_text)
    fallback = ""

    vector_rows: list[dict] = []
    if wanted in ("vector", "hybrid"):
        vector_rows, fallback = await search_vectors(search_text, scope, db, limit=limit * VECTOR_CANDIDATE_MULTIPLIER)

    # 关键词车道什么时候跑：配置要它 / 混合车道（本来就两路都跑）/ 向量车道坏了要救场
    need_keyword = wanted in ("keyword", "hybrid") or bool(fallback)
    keyword_rows: list[dict] = []
    if need_keyword:
        if not terms:
            if wanted == "keyword":
                return RetrievedContext(mode="no_terms", lane=wanted, terms=terms, fallback=fallback)
        else:
            keyword_rows = await chunk_crud.search_chunks(scope, terms, db, candidate_limit=max(limit * 10, 40))

    # 用户是照着文件名提问的那种：正文里一个检索词都没有，光靠 ILIKE 正文永远找不到这篇
    named_docs: list[dict] = []
    named_rows: list[dict] = []
    if terms:
        named_docs = await chunk_crud.find_documents_by_terms(scope, terms[:NAME_MATCH_TERMS], db)
        if named_docs:
            named_raw = await chunk_crud.list_chunks_by_document_ids(
                [item["document_id"] for item in named_docs],
                scope,
                db,
                per_document=NAMED_DOC_CHUNK_LIMIT,
            )
            named_rows = [dict(row, lane="keyword") for row in named_raw]
            keyword_rows = merge_named_rows(keyword_rows, named_rows)

    if wanted == "keyword":
        picked = [dict(hit, lane="keyword") for hit in rank_hits(keyword_rows, terms, top_k=limit)]
    else:
        vector_picked = rank_vector_hits(vector_rows, top_k=limit)
        keyword_picked = rank_hits(keyword_rows, terms, top_k=limit) if keyword_rows else []
        merged = (
            vector_picked
            if wanted == "vector" and not fallback
            else merge_lane_hits(vector_picked, keyword_picked, top_k=limit)
        )
        # 点名的块排在最前：向量库还没建（或这条压根召不回）时，"我新传的文件"不能又变成"没有资料"
        picked = prioritise_named_hits(merged, named_rows, top_k=limit)

    text, sources = format_references(
        picked,
        max_chars=settings.CHAT_RETRIEVAL_MAX_CHARS,
        snippet_chars=settings.CHAT_SNIPPET_CHARS,
    )

    # 全貌类问题：条件都满足就换成"整篇通读"。任何一个条件不满足都保持片段结果 ——
    # 这条车道是**增益路径**，不是新默认，宁可不读也不能读错文档。
    document_read: dict[str, Any] | None = None
    candidates = vector_rows + keyword_rows
    # force_document_read 来自回答打法（summary）：要成文就得看全篇，
    # 不能因为用户那句里没写"总结/全文"这类特征词就只给 4 个片段。
    if (
        settings.CHAT_DOC_READ_ENABLED
        and candidates
        and (force_document_read or wants_document_read(search_text))
    ):
        doc_id, reason = target_document(
            named_docs, candidates, min_share=float(settings.CHAT_DOC_READ_MIN_SHARE)
        )
        if doc_id:
            outcome = await read_document(doc_id, db, title=document_title_of(candidates, doc_id))
            if outcome is not None:
                text, document_read = outcome
                sources = [whole_document_source(candidates, doc_id, document_read)]
                logger.info(
                    "整篇通读车道 document_id=%s 块数=%s 字数=%s（选篇依据 %s）",
                    document_read["document_id"], document_read["chunks"], document_read["chars"], reason,
                )
            else:
                logger.info("想整篇通读 document_id=%s 但预算不够（%s 字/%s 块的上限），退回片段",
                            doc_id, settings.CHAT_DOC_READ_MAX_CHARS, settings.CHAT_DOC_READ_MAX_CHUNKS)
        else:
            logger.info("没有整篇通读：%s", reason)

    mode = "doc_read" if document_read else (effective_mode(picked) if text else "none")
    return RetrievedContext(
        text=text,
        sources=sources,
        mode=mode,
        lane=wanted,
        terms=terms,
        candidate_total=len(vector_rows) + len(keyword_rows),
        fallback=fallback,
        document_read=document_read,
        named_documents=[str(item.get("title") or item.get("filename") or "") for item in named_docs],
        query_used=search_text,
    )


__all__ = [
    "RetrievedContext",
    "effective_mode",
    "extract_terms",
    "format_references",
    "merge_lane_hits",
    "rank_hits",
    "rank_vector_hits",
    "retrieve",
    "score_content",
    "search_vectors",
    "merge_named_rows",
    "prioritise_named_hits",
    "target_document",
    "whole_document_source",
    "vector_filter",
    "vector_lane_block_reason",
]
