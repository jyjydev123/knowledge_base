"""data/ 目录对账与清理：DB 里有的原件一个都不能丢，DB 里没有的一律算孤儿

    .venv/bin/python scripts/prune_data.py             # 只报告，不删（默认，安全）
    .venv/bin/python scripts/prune_data.py --apply     # 真删孤儿文件 + 收空目录
    .venv/bin/python scripts/prune_data.py --quiet     # 只打结论，不列明细

为什么需要它：pytest 的上传用例走的是**真路径规则**（settings.DATA_DIR 默认 data/），
文件是真写到工作区的，而库是跑完就丢的临时 SQLite —— 所以每跑一次测试，
data/ 下就多一堆 data/{uuid}/{uuid}/{uuid}.md 孤儿（本机一次就 44 个）。
现在 DATA_DIR 可配，但测试还没接过去，所以先靠这个脚本对账收尾。

安全边界（跟 process_document 的规矩一致）：
  1. **只删文件，绝不 rmtree**；目录只在已经空了的时候 rmdir，一层层往上收；
  2. DB 里出现过的 file_path 全部保留，**软删的文档也算数**（软删是要能恢复的）；
  3. 配置里正在用的 MEMORY_DIR 子树直接跳过 —— 那是在用的数据，不是垃圾；
  4. 连不上数据库就直接退出，不猜、不删（宁可留垃圾，不能删掉原件）；
  5. 顺带报「路径漂移」：DB 记的 file_path 和按规则复算的不一致时只报告，
     因为这时候两边都可能对，删哪份都是赌。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select, text  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.logging_conf import setup_logging  # noqa: E402

# 脚本也要配日志：app.services.vector / app.services.document 那几条 INFO
# （耗时、批量进度、失败原因）在没有 handler 时是被静默丢掉的，见 docs/OPERATIONS.md
setup_logging()
from app.db import models  # noqa: F401,E402  确保文档模型注册
from app.db.models import Document, KnowledgeBase, User  # noqa: E402
from app.db.psql_config import AsyncSessionLocal  # noqa: E402
from app.db.rows import affected_rows  # noqa: E402
from app.services.process_document import data_root, document_storage_path  # noqa: E402


def _walk_files(root: Path, skip: Path) -> list[Path]:
    """列出 root 下的普通文件；不跟随符号链接，也不进 skip 子树"""
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath).resolve()
        if current == skip or skip in current.parents:
            dirnames[:] = []
            continue
        for name in filenames:
            found.append(Path(dirpath) / name)
    return found


def _dirs_emptied_by(root: Path, doomed: set[Path]) -> list[Path]:
    """删掉 doomed 之后**会变成空**的目录（自底向上，含本来就空的）

    dry-run 也要能预告这件事，否则你看着 68 个孤儿文件却不知道 --apply 之后会剩下一堆空壳目录。
    """
    doomed = {path.resolve() for path in doomed}
    emptied: list[Path] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        if current == root:
            continue
        if any(Path(dirpath, name).resolve() not in doomed for name in filenames):
            continue
        emptied.append(current)
    return emptied


def _prune_empty_dirs_once(root: Path, apply: bool) -> int:
    """单遍收空目录：只 rmdir，非空/失败就留着"""
    removed = 0
    for dirpath, dirnames, _files in sorted(os.walk(root, followlinks=False), key=lambda x: -len(x[0])):
        current = Path(dirpath)
        if current == root or dirnames:
            continue
        try:
            if apply:
                current.rmdir()
            removed += 1
        except OSError:
            pass
    return removed


def _prune_empty_dirs(root: Path, apply: bool) -> int:
    """反复收，一遍都收不掉为止

    只走一遍会剩下一串空壳：删掉叶子的同时它父目录在**那一遍的 os.walk 快照里**还是非空的，
    于是父目录被跳过（实测 --apply 只收掉 10 个，还剩 12 个空壳）。
    dry-run 同理要模拟"删完孤儿之后"的状态，所以循环本身对它也有意义。
    """
    total = 0
    while True:
        removed = _prune_empty_dirs_once(root, apply)
        total += removed
        if not removed:
            return total


# 向量表是 langchain 建的（不在 models 里），只能手写 SQL 对账。
# 只认带 chunk_id 的行：长期记忆住在同一张表里但没有 chunk_id，绝不能被这里误删。
_VECTOR_ORPHAN_SQL = """
select e.id, e.cmetadata ->> 'document_id' as document_id, e.cmetadata ->> 'chunk_id' as chunk_id
  from langchain_pg_embedding e
  join langchain_pg_collection c on c.uuid = e.collection_id
 where c.name = :collection
   and e.cmetadata ? 'chunk_id'
   and not exists (select 1 from chunks ch where ch.id::text = e.cmetadata ->> 'chunk_id')
 order by e.cmetadata ->> 'document_id'
 limit 200
"""


async def _delete_vector_rows(ids: list[str]) -> int:
    """--apply 才走到这里：删掉残留向量行，并在**同一个 loop 里**把连接关干净

    `await engine.dispose()` 不是洁癖 —— 少了这一行，asyncio.run 退出时 asyncpg 的连接
    会在已关闭的 loop 上被 GC，实测刷一整片 `Exception terminating connection` + traceback，
    看脚本输出的人还以为删失败了。
    """
    from app.db.psql_config import engine

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                text("delete from langchain_pg_embedding where id = any(:ids)::uuid"),
                {"ids": ids},
            )
            await db.commit()
            return affected_rows(result)
    finally:
        await engine.dispose()


# 记忆文件名就是 user_id（local 车道：{MEMORY_DIR}/local/{user_id}.jsonl）。
# 只认"长得像 uuid 的 .jsonl"，别的名字一律不碰 —— 删错比不删危险得多
_UUIDISH = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")


def _memory_orphans(memory_dir: Path, live_users: set[str]) -> tuple[list[Path], int]:
    """返回 (对应的账号已经不在了的记忆文件, 扫到的按-user_id-命名的文件数)

    为什么这条也要对账：注销账号时外键级联管不到 langchain 那两张表（靠路由显式清），
    而 local 车道是**文件**，谁都管不到它。历史上还叠加过"默认路径写死 data/memory"，
    于是 2026-11-28 实测 var/ 与 data/ 下躺着 13 个测试账号留下的 JSONL。
    测试车道的目录（名字以 test- 开头，见 tests/conftest.py）直接跳过：那归 pytest 自己收。
    """
    if not memory_dir.is_dir() or memory_dir.name.startswith("test-"):
        return [], 0
    seen = 0
    doomed: list[Path] = []
    for path in sorted(memory_dir.rglob("*.jsonl")):
        stem = path.stem
        if not _UUIDISH.match(stem):
            continue
        seen += 1
        if stem.replace("-", "") not in {uid.replace("-", "") for uid in live_users}:
            doomed.append(path)
    return doomed, seen


async def _db_state() -> tuple[set[Path], list[tuple[str, str]], set[str], list[tuple]]:
    """一次会话里把对账要用的四样都取回来：
    (DB 认可的路径, 路径漂移, 现存 user_id, 残留向量行)

    ⚠️ 必须同一个 `asyncio.run` 里读完：分两次跑事件循环时，asyncpg 的连接会在
    第二个 loop 里关不掉（实测刷一片 `Exception terminating connection` + traceback）。
    """
    live: set[Path] = set()
    drift: list[tuple[str, str]] = []
    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(
                    Document.id, Document.file_path, Document.owner_id,
                    Document.kb_id, KnowledgeBase.owner_id,
                )
                .select_from(Document)
                .join(KnowledgeBase, KnowledgeBase.id == Document.kb_id)
            )
        ).all()
        # 含软删用户：人还在就不算垃圾。放在 async with 里取——原来这行在 for 循环内部，
        # 于是"每处理一篇文档就重查一遍全表 users"，而且是在会话已经关掉之后
        users = (await db.execute(select(User.id))).all()
        # 向量残留单独一段：langchain 的表没装/没建时（纯 SQLite 或没跑过 embedding）不算失败。
        # 放在同一个会话里读——这个函数的规矩就是"四样数据一次 asyncio.run 取完"（见 docstring）
        try:
            vec_rows = (await db.execute(
                text(_VECTOR_ORPHAN_SQL), {"collection": settings.DOCUMENT_VECTOR_COLLECTION}
            )).all()
            vectors = [(row[0], row[1], row[2]) for row in vec_rows]
        except Exception as exc:  # noqa: BLE001  报告里写"跳过"，不影响 data/ 与记忆的对账
            print(f"! 向量对账跳过（读 langchain_pg_embedding 失败：{type(exc).__name__}）")
            vectors = []
    for doc_id, file_path, uploader_id, kb_id, kb_owner_id in rows:
        # 变量名不能叫 text —— 会把上面 import 的 sqlalchemy.text 遮蔽掉，
        # 于是下面那句 text(_VECTOR_ORPHAN_SQL) 变成"调用一个字符串"，
        # 异常被 except Exception 咽掉，症状是向量对账**永远静默跳过**（本次基于类型检查才发现）
        stored = str(file_path or "").strip()
        if not stored:
            continue
        live.add(Path(stored).resolve())
        ext = Path(stored).suffix.lstrip(".")
        try:
            expected = document_storage_path(kb_owner_id, uploader_id, kb_id, doc_id, ext)
        except ValueError:
            expected = ""  # 历史脏数据里的 id/扩展名不合规则，只按 file_path 认
        if expected and Path(expected).resolve() != Path(stored).resolve():
            drift.append((stored, expected))
    return live, drift, {str(row[0]) for row in users}, vectors


def main() -> int:
    parser = argparse.ArgumentParser(description="data/ 目录与数据库对账、清理孤儿文件")
    parser.add_argument("--apply", action="store_true", help="真的删（默认只报告）")
    parser.add_argument("--quiet", action="store_true", help="不列明细，只给结论")
    args = parser.parse_args()

    root = Path(data_root()).resolve()
    if not root.is_dir():
        print(f"{root} 不存在，没什么可对账的")
        return 0

    try:
        live, drift, live_users, vec_orphans = asyncio.run(_db_state())
    except Exception as exc:  # noqa: BLE001  连不上库就不许往下删
        print(f"x 连不上数据库（{type(exc).__name__}: {str(exc)[:160]}）", file=sys.stderr)
        print("  对账必须以 DB 为准，连不上就什么都不会删。先把 PG 起来再跑。", file=sys.stderr)
        return 1

    memory_dir = Path(str(settings.MEMORY_DIR)).resolve()
    files = _walk_files(root, memory_dir)
    orphans = [f for f in files if f not in live]
    gone = sorted(p for p in live if not p.is_file())

    # 记忆车道（var/memory 下的 local JSONL）：外键管不到文件，只能这样对账
    mem_orphans, mem_seen = _memory_orphans(memory_dir, live_users)

    print(f"根目录     {root}")
    print(f"DB 记录    {len(live)} 个 file_path（含软删的文档）")
    print(f"磁盘文件   {len(files)} 个" + (f"（已跳过记忆车道在用的 {memory_dir}）" if memory_dir.is_dir() else ""))
    print(f"孤儿文件   {len(orphans)} 个   ← DB 里没有对应记录")
    print(f"缺失文件   {len(gone)} 个   ← DB 说有、磁盘上没有（记录得留着，/status 会报）")
    print(f"路径漂移   {len(drift)} 个   ← DB 记的路径和规则复算的不一致")
    print(f"记忆文件   {mem_seen} 个（{memory_dir}）其中孤儿 {len(mem_orphans)} 个   ← 对应账号已不在 users 表")
    print(f"残留向量   {len(vec_orphans)} 行   ← 切块已不存在，向量还躺在 {settings.DOCUMENT_VECTOR_COLLECTION} 里")

    if not args.quiet:
        for path in orphans[:40]:
            print(f"  孤儿  {path.relative_to(root)}")
        if len(orphans) > 40:
            print(f"  ... 还有 {len(orphans) - 40} 个")
        for path in gone[:20]:
            print(f"  缺失  {path.relative_to(root) if root in path.parents else path}")
        for stored, expected in drift[:20]:
            print(f"  漂移  记录={stored}  复算={expected}")
        for path in mem_orphans[:20]:
            print(f"  孤儿记忆  {path}")
        for _vid, document_id, chunk_id in vec_orphans[:20]:
            print(f"  残留向量  document={str(document_id)[:8]} chunk={str(chunk_id)[:8]}")

    empty_after = _dirs_emptied_by(root, {path.resolve() for path in orphans} | set(mem_orphans))
    print(f"删完会变空  {len(empty_after)} 个目录  ← --apply 时会自底向上 rmdir（非空绝不强删）")
    if not args.quiet:
        for path in empty_after[:10]:
            print(f"  空壳  {path.relative_to(root)}")

    deleted = 0
    if args.apply:
        for path in orphans:
            try:
                path.unlink()
                deleted += 1
            except OSError as exc:
                print(f"  ! 删不掉 {path}: {exc}", file=sys.stderr)
    if args.apply:
        dirs_removed = _prune_empty_dirs(root, apply=True)
        mem_deleted = 0
        for path in mem_orphans:
            try:
                path.unlink()
                mem_deleted += 1
            except OSError as exc:
                print(f"  ! 删不掉记忆文件 {path}: {exc}", file=sys.stderr)
        mem_dirs = _prune_empty_dirs(memory_dir, apply=True) if memory_dir.is_dir() else 0
        if vec_orphans:
            deleted_vectors = asyncio.run(_delete_vector_rows([str(item[0]) for item in vec_orphans]))
            print(f"  已删残留向量 {deleted_vectors} 行（collection={settings.DOCUMENT_VECTOR_COLLECTION}）")
        print(f"已删孤儿文件 {deleted} 个，收掉空目录 {dirs_removed} 个"
              + (f"；记忆文件删 {mem_deleted} 个（空目录收 {mem_dirs} 个）" if mem_orphans else ""))
    else:
        extra = f"、{len(mem_orphans)} 个孤儿记忆文件" if mem_orphans else ""
        extra += f"、{len(vec_orphans)} 行残留向量" if vec_orphans else ""
        print(f"dry-run：可删 {len(orphans)} 个孤儿文件{extra}、可收 {len(empty_after)} 个空目录（= 上面那个数）。"
              f"确认无误后加 --apply")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
