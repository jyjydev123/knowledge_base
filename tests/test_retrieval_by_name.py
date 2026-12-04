"""按文件名提问（2026-11-30 真库实测的 bug）

症状：随手记里写了一篇 test.md 传进知识库，status=indexed，列表页看得见，
但问「我的 test 那个文件里面写什么了」回答「看不到名为 test 的文件」。
根因不在模型也不在向量：关键词车道只 ILIKE **正文**，而 test.md 的正文是「喵喵喵」，
一个检索词都不含 —— 这篇文档连候选集都进不去。

所以这一组用例盯的是三件事：
  1. 标题/文件名必须能成为入口（find_documents_by_terms + 候选合并）；
  2. 点名了哪一篇，就读哪一篇，不能被旁边那本书的候选数顶掉（target_document）；
  3. 通读之后的引用必须指到那一篇，不能还挂着别的文档的片段。
"""

import shutil
import uuid
from datetime import UTC, datetime

import pytest

from app.core.config import settings
from app.db.crud import chunk_crud
from app.db.models import Chunk, DocStatus, Document
from app.rag import retrieval
from tests.test_document_index import DATA_DIR
from tests.test_schema_models import _add_doc, _add_kb, _add_user


def _u(value):
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def seed(run, *, docs, kb_id=None, user_id=None):
    """建 (用户,) + 若干「文档 + 它的块」。docs 是 [(filename, [正文...]), ...]"""

    async def _seed(session):
        owner = await _add_user(session, f"n{uuid.uuid4().hex[:8]}", f"{uuid.uuid4().hex[:8]}@example.com")
        base = await _add_kb(session, owner.id, name="点名检索库")
        made = {}
        for filename, contents in docs:
            doc = await _add_doc(session, base.id, owner.id, filename=filename)
            for index, content in enumerate(contents):
                session.add(
                    Chunk(
                        kb_id=_u(base.id),
                        document_id=_u(doc.id),
                        owner_id=_u(owner.id),
                        seq=index,
                        content=content,
                        page=index + 1,
                    )
                )
            await session.commit()
            await session.refresh(doc)
            made[filename] = str(doc.id)
        return str(owner.id), str(base.id), made

    return run(_seed)


def ask(run, question, kb_id, **kwargs):
    async def _go(db):
        return await retrieval.retrieve(question, kb_ids=[kb_id], db=db, lane="keyword", **kwargs)

    return run(_go)


# --------------------------------------------------------------------------
# 1. 纯函数：该读哪一篇
# --------------------------------------------------------------------------


def test_点名一篇时不再要求候选占比():
    rows = [{"document_id": "small", "chunk_id": "c1"}, {"document_id": "book", "chunk_id": "c2"}] * 20
    doc_id, reason = retrieval.target_document([{"document_id": "small"}], rows, min_share=0.6)
    assert (doc_id, reason) == ("small", "named")


def test_点名多篇时回到占比判据():
    rows = [{"document_id": "a", "chunk_id": "1"}, {"document_id": "b", "chunk_id": "2"}]
    named = [{"document_id": "a"}, {"document_id": "b"}]
    assert retrieval.target_document(named, rows, min_share=0.6) == ("", "share_too_low:0.50")


def test_没点名就用主导文档():
    rows = [{"document_id": "a", "chunk_id": "1"}] * 9 + [{"document_id": "b", "chunk_id": "2"}]
    doc_id, reason = retrieval.target_document([], rows, min_share=0.6)
    assert (doc_id, reason) == ("a", "dominant")


def test_合并点名块不重复同一个chunk():
    content_rows = [{"chunk_id": "1", "document_id": "a", "content": "甲"},
                    {"chunk_id": "2", "document_id": "a", "content": "乙"}]
    named_rows = [{"chunk_id": "2", "document_id": "a", "content": "乙", "name_matched": True},
                  {"chunk_id": "3", "document_id": "b", "content": "丙", "name_matched": True}]
    merged = retrieval.merge_named_rows(content_rows, named_rows)
    assert [row["chunk_id"] for row in merged] == ["1", "2", "3"]
    assert merged[1]["name_matched"] is True, "正文也命中的那块要保留点名标记"


def test_写什么这类问法算全貌问题():
    assert retrieval.wants_document_read("我的test那个文件里面写什么了")
    assert retrieval.wants_document_read("note.md 里都写了啥")
    assert retrieval.wants_document_read("这份文档的主要内容是什么")
    assert not retrieval.wants_document_read("差旅报销的额度是多少")


# --------------------------------------------------------------------------
# 2. crud：只按 kb 范围找、软删的不给
# --------------------------------------------------------------------------


def test_标题命中只在给定库里找(run):
    _owner, kb_id, ids = seed(run, docs=[("test.md", ["喵喵喵"])])

    async def _go(db):
        return await chunk_crud.find_documents_by_terms([kb_id], ["test"], db)

    found = run(_go)
    assert [str(item["document_id"]) == ids["test.md"] for item in found] == [True]
    assert found[0]["matched_term"] == "test"

    async def _other(db):
        return await chunk_crud.find_documents_by_terms([str(uuid.uuid4())], ["test"], db)

    assert run(_other) == [], "换个库查就是空 —— 范围是权限的载体"

    async def _empty(db):
        return await chunk_crud.find_documents_by_terms([], ["test"], db)

    assert run(_empty) == []


def test_软删的文档不因名字被端上来(run):
    _owner, kb_id, ids = seed(run, docs=[("ghost.md", ["不该出现"])])

    async def _delete(db):
        document = await db.get(Document, _u(ids["ghost.md"]))
        document.deleted_at = datetime.now(UTC)
        await db.commit()

    run(_delete)

    async def _go(db):
        return await chunk_crud.find_documents_by_terms([kb_id], ["ghost"], db)

    assert run(_go) == []


# --------------------------------------------------------------------------
# 3. 端到端：就是这条真库踩过的问句
# --------------------------------------------------------------------------


def test_按文件名提问能读出那篇正文里没这个词的文档(run):
    _owner, kb_id, ids = seed(run, docs=[("test.md", ["喵\n\n喵喵喵", "喵喵\n\n喵喵喵"])])

    found = ask(run, "我的test那个文件里面写什么了", kb_id)

    assert found.mode == "doc_read", found.as_dict()
    assert found.document_read["document_id"] == ids["test.md"]
    assert "喵" in found.text
    assert found.named_documents == ["test.md"]


def test_点名的时候不许读成旁边那本书(run):
    """改名前这条是失败的：候选数被那 40 块的书压着，通读读的是书，不是被点名的文件"""
    book = "课程安排表。" * 60
    _owner, kb_id, ids = seed(
        run,
        docs=[
            ("test.md", ["喵\n\n喵喵喵"]),
            ("培养方案.md", [book] * 20),
        ],
    )

    found = ask(run, "test.md 讲了什么", kb_id)

    assert found.mode == "doc_read"
    assert found.document_read["document_id"] == ids["test.md"]
    assert [item["document_id"] for item in found.sources] == [ids["test.md"]], "引用不能还指着那本书"


def test_细节问题也至少把被点名的文档端上来(run, monkeypatch):
    """预算不够通读（这里直接把通读关掉）时，引用里必须有那一篇，而不是「库里没有」"""
    monkeypatch.setattr(settings, "CHAT_DOC_READ_ENABLED", False)
    _owner, kb_id, ids = seed(run, docs=[("test.md", ["喵\n\n喵喵喵"]), ("别的.md", ["设备清单如下"])])

    found = ask(run, "test 那个文件里有什么东西", kb_id)

    assert found.sources, found.as_dict()
    assert any(item["document_id"] == ids["test.md"] for item in found.sources)
    named = [item for item in found.sources if item["document_id"] == ids["test.md"]]
    assert named[0].get("matched_by") == "document_name"


def test_两篇文件名都撞上时不硬选一篇(run):
    _owner, _kb_id, _ids = seed(
        run,
        docs=[("方案A.md", ["课程：软件工程。"]), ("方案B.md", ["课程：网络工程。"])],
    )

    found = ask(run, "方案都写了什么", _kb_id)

    assert found.mode == "keyword", "撞名时宁可走片段，选错通读对象比少给资料严重"


def test_一个字的问题不再算提不出检索词(run):
    _owner, kb_id, ids = seed(run, docs=[("test.md", ["喵\n\n喵喵喵"])])

    found = ask(run, "喵", kb_id)

    assert found.mode != "no_terms", found.as_dict()
    assert found.sources and found.sources[0]["document_id"] == ids["test.md"]


def test_检索词里带了词还是会去查文件名(run, monkeypatch):
    """正文能命中的常规问题不受影响：named 查到的块和正文命中的块是同一批，不重复列"""
    _owner, kb_id, _ids = seed(run, docs=[("报销制度.md", ["员工报销流程：先填单子，再走财务审批。"])])

    monkeypatch.setattr(settings, "CHAT_DOC_READ_ENABLED", False)
    found = ask(run, "员工报销流程是什么", kb_id)

    assert found.mode == "keyword"
    assert len(found.sources) == len({item["chunk_id"] for item in found.sources})
    assert found.text.count("报销流程") >= 1


def test_通读那一篇时引用改成整篇那一条(run):
    _owner, kb_id, ids = seed(run, docs=[("test.md", ["第一段", "第二段", "第三段"])])

    found = ask(run, "test 这篇讲了什么", kb_id)

    assert found.mode == "doc_read"
    assert len(found.sources) == 1
    source = found.sources[0]
    assert source["document_id"] == ids["test.md"]
    assert "整篇" in source["heading"] and source["matched_by"] == "document_name"


# --------------------------------------------------------------------------
# 4. 另一半真凶：向量库是空的
#    真库里 kb_documents 这个 collection 一条向量都没有 —— 解析入库这条链路从来不烧
#    embedding，全靠手动跑 scripts/index_documents.py。于是把车道切成 vector/hybrid
#    之后，"刚传的文件问不到"又出现一次，而 status 一路是 indexed。
#    这里测的是"开关打开后上传链路会顺手把向量建上"，默认关着（不悄悄花钱）。
# --------------------------------------------------------------------------


@pytest.fixture()
def index_dir():
    shutil.rmtree(DATA_DIR, ignore_errors=True)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    yield DATA_DIR
    shutil.rmtree(DATA_DIR, ignore_errors=True)


def _stub_vector_index(monkeypatch, result):
    from app.services import vector_index

    calls: list[str] = []

    async def fake_index(document_id, **kwargs):
        calls.append(str(document_id))
        return dict(result)

    monkeypatch.setattr(vector_index, "index_document", fake_index)
    return calls


def test_开关打开时上传链路顺手建向量(run, index_dir, monkeypatch):
    from app.services import process_document as pd
    from tests.test_document_index import make_document

    calls = _stub_vector_index(
        monkeypatch, {"ok": True, "indexed": 2, "removed": 0, "reason": None}
    )
    _user, _kb, document = make_document(run, index_dir)
    monkeypatch.setattr(settings, "DOCUMENT_VECTOR_INDEX_ON_UPLOAD", True)

    result = run(lambda db: pd.process_document(document.id, session=db))

    assert result["ok"] is True and result["vectors"] == 2
    assert calls == [str(document.id)]


def test_开关关着时一次embedding都不调用(run, index_dir, monkeypatch):
    from app.services import process_document as pd
    from tests.test_document_index import make_document

    calls = _stub_vector_index(
        monkeypatch, {"ok": True, "indexed": 9, "removed": 0, "reason": None}
    )
    _user, _kb, document = make_document(run, index_dir)
    monkeypatch.setattr(settings, "DOCUMENT_VECTOR_INDEX_ON_UPLOAD", False)

    result = run(lambda db: pd.process_document(document.id, session=db))

    assert calls == [] and result["vectors"] == 0
    assert result["chunks"] >= 1, "关着不影响切块入库，关键词车道照常能答"


def test_向量化失败不把文档判成失败(run, index_dir, monkeypatch):
    """embedding 欠费/超时不能让上传变成失败：切块已经在库里，关键词车道还活着"""
    from app.services import process_document as pd
    from tests.test_document_index import make_document

    _stub_vector_index(
        monkeypatch,
        {"ok": False, "indexed": 0, "removed": 0, "reason": "向量检索失败：AuthenticationError"},
    )
    _user, _kb, document = make_document(run, index_dir)
    monkeypatch.setattr(settings, "DOCUMENT_VECTOR_INDEX_ON_UPLOAD", True)

    result = run(lambda db: pd.process_document(document.id, session=db))

    assert result["ok"] is True and result["status"] == DocStatus.INDEXED
    assert result["vectors"] == 0
