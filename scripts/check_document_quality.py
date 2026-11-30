#!/usr/bin/env python3
"""扫一遍已入库文档的文本质量，把"抽出来是乱码"的那几篇挑出来

    .venv/bin/python scripts/check_document_quality.py             # 只看，不动数据
    .venv/bin/python scripts/check_document_quality.py --apply     # 标 failed + 清掉无效切块
    .venv/bin/python scripts/check_document_quality.py --document <id> --apply

为什么需要它（不只是为了新上传）：乱码闸门是 2026-11-28 才加的，**之前入库的文档没人查过**。
库里那本《C++ primer 中文版》2131 块、平均可疑字符率 53.7%，它一边占着检索候选（把真命中的块
挤出去），一边随时等着被 embedding 一遍白烧配额。不主动扫一遍，这批历史数据会一直坑人。

--apply 做三件事，顺序是反不了的：
  1. 删掉这篇文档的切块（检索立刻干净了，这是目的）；
  2. 清这篇的向量（如果入过库；失败只警告，向量本来就是可重建的派生物）；
  3. 状态改成 failed + 写清 error_msg（原件**不动**，换文字版后点「重新解析」就能重建）。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.core.logging_conf import setup_logging  # noqa: E402
from app.db import models  # noqa: F401,E402
from app.db.crud import chunk_crud, document_crud  # noqa: E402
from app.db.models import DocStatus, Document  # noqa: E402
from app.db.psql_config import AsyncSessionLocal  # noqa: E402
from app.services import text_metrics, vector_index  # noqa: E402

setup_logging()


def _ratio_for(text: str, threshold: float) -> float:
    return text_metrics.garbled_ratio(text)


async def scan(threshold: float, document_id: str | None) -> list[dict]:
    async with AsyncSessionLocal() as db:
        stmt = select(Document).where(Document.deleted_at.is_(None), Document.status == DocStatus.INDEXED)
        if document_id:
            stmt = stmt.where(Document.id == document_id)
        docs = list((await db.execute(stmt.order_by(Document.created_at))).scalars().all())

        report: list[dict] = []
        for doc in docs:
            chunks, chars = await chunk_crud.document_text_size(doc.id, db)
            rows = (await db.execute(
                select(models.Chunk.content).where(models.Chunk.document_id == doc.id).limit(120)
            )).scalars().all()
            ratio = _ratio_for("\n".join(rows), threshold)
            report.append(
                {
                    "document_id": str(doc.id),
                    "title": doc.title,
                    "chunks": chunks,
                    "chars": chars,
                    "ratio": ratio,
                    "bad": ratio > threshold,
                }
            )
    return report


async def apply_fix(items: list[dict]) -> None:
    for item in items:
        if not item["bad"]:
            continue
        async with AsyncSessionLocal() as db:
            doc = await db.get(Document, item["document_id"])
            if doc is None:
                continue
            message = (
                f"切块文本里约 {item['ratio']:.0%} 是异常字符（PDF 嵌入字体缺 ToUnicode 映射，"
                "抽出来是字形编码不是正文）。已清掉无效切块，原件保留：换文字版后点「重新解析」即可。"
            )
            # purge 而不是 delete：连 documents.chunk_count / token_count 一起归零，
            # 否则会出现"状态 failed、切块 0 行、列表却写着 2131 块"（2026-11-28 真库实测）
            removed = await chunk_crud.purge_document_chunks(doc, db)
            await document_crud.update_status(doc, DocStatus.FAILED, db, error_msg=message[:500])
            try:
                await vector_index.remove_document_vectors([doc.id])
            except Exception as exc:  # noqa: BLE001 —— 向量是派生物，清不掉不该挡住主流程
                print(f"  ! 向量清理失败（不影响结果）：{type(exc).__name__}: {str(exc)[:120]}")
            await document_crud.refresh_kb_stats(doc.kb_id, db)   # kb 的汇总数也得跟着改
            print(f"  已处理 {doc.title}：删切块 {removed} 个、计数归零、库统计重算，状态 → failed")


async def main() -> int:
    parser = argparse.ArgumentParser(description="扫描已入库文档的文本质量")
    parser.add_argument("--apply", action="store_true", help="标 failed 并清掉无效切块（默认只报告）")
    parser.add_argument("--document", help="只看/只处理这一篇")
    parser.add_argument("--threshold", type=float, default=None, help="可疑字符率阈值，默认取配置")
    args = parser.parse_args()

    threshold = args.threshold if args.threshold is not None else float(settings.PARSE_GARBLED_MAX_RATIO or 0.15)
    items = await scan(threshold, args.document)
    if not items:
        print("没有处于 indexed 状态的文档（或指定的那篇不在）。")
        return 0

    print(f"阈值 可疑字符率 > {threshold:.0%}，共检查 {len(items)} 篇：\n")
    for item in items:
        flag = "⚠ 乱码" if item["bad"] else "  ok  "
        print(
            f"{flag} {item['title'][:36]:38} 块数={item['chunks']:5} 字数={item['chars']:8} 可疑率={item['ratio']:.1%}"
        )

    bad = [item for item in items if item["bad"]]
    print()
    if not bad:
        print("结论：没有需要处理的文档。")
        return 0
    if not args.apply:
        print(
            f"结论：{len(bad)} 篇该处理。**没动任何数据**，确认后加 --apply"
            "（删切块 + 状态改 failed，原件保留，可重新解析）。"
        )
        return 0
    await apply_fix(bad)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
