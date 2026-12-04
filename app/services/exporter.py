"""把一条回答导出成 md / docx / pdf（总结打法产出的东西要能落成文件下载）

**目录规矩**：`EXPORT_DIR`（默认 `var/exports/{user_id}/{session_id}/`）。
为什么不在 data/：data/ 只装知识库**原件**（`process_document.py` 顶部那条硬规矩），
导出的回答是派生物 —— 随时能从 chat_messages 重生成，删了不心疼，混进 data/ 会让
「data/ 里到底是什么」这个问题重新变得要查代码才能回答。

三种格式怎么实现（尽量不加新依赖，本机实测）：
  md    —— 直接写，前面补一段元信息（标题/时间/打法/出处）。导出物必须能脱离系统读通。
  docx  —— python-docx（解析 .docx 时本来就装了它）。自带一个够用的 Markdown 子集渲染器：
           标题、有序/无序列表、表格、代码块、引用、粗体、行内代码、链接。
           为什么不 `markdown` → html → docx：那条链子要三个新依赖，
           而我们的正文格式种类是有限的，写清楚比装库更可控。
  pdf   —— 先出 docx，再交给 LibreOffice（`soffice --headless`）转；
           没有 LibreOffice 时退回 reportlab（如果装了）；两个都没有 → **明确报错**，
           绝不返回一个空文件冒充成功。中文靠系统里的 CJK 字体兜底（本机是 Noto CJK）。

并发提醒：soffice 冷启动要几秒且默认共用一个用户配置目录，两个请求同时转 PDF 会互相
踩锁 —— 所以每次都给它一个独立的 `-env:UserInstallation`。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
import uuid as uuid_lib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.config import settings

logger = logging.getLogger("app.services.export")

FORMATS: tuple[str, ...] = ("md", "docx", "pdf")
MEDIA_TYPES = {
    "md": "text/markdown; charset=utf-8",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pdf": "application/pdf",
}

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^\d+[.)]\s+(.*)$")
_QUOTE = re.compile(r"^>\s?(.*)$")
_RULE = re.compile(r"^-{3,}$|^\*{3,}$|^_{3,}$")
_TABLE_SEP = re.compile(r"^\|?[\s:|-]+\|[\s:|-]*$")
# 行内要认的四种：**粗体**、`代码`、*斜体*（含 _下划线式_）、[文字](链接)
# 注意链接那段的方括号必须转义，否则 Python 3.12+ 会报 FutureWarning（嵌套字符类）
_INLINE = re.compile(r"(\*\*[^*]+\*\*|`[^`]+`|\*[^*\n]+\*|_[^_\n]+_|\[[^\]]+\]\([^)]+\))")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')


class ExportError(Exception):
    """导出失败。对外只给一句人话（路由包成 501/500），细节进日志"""


@dataclass(slots=True)
class ExportResult:
    path: Path
    filename: str
    format: str
    bytes: int = 0
    engine: str = ""
    chars: int = 0
    cleaned: int = 0                      # 顺手清掉的过期导出文件数
    extras: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "filename": self.filename,
            "bytes": self.bytes,
            "chars": self.chars,
            "engine": self.engine,
            "path": str(self.path),
        }


# --------------------------------------------------------------------------
# 落盘位置 / 文件名 / 过期清理
# --------------------------------------------------------------------------


def export_root() -> Path:
    """导出根目录。**只削尾部斜杠**：绝对路径开头的 / 必须留着，
    否则 EXPORT_DIR=/tmp/xxx 会被削成相对的 tmp/xxx，文件悄悄写进仓库 ./tmp/ 底下
    （和 process_document.data_root 是同一条坑，那边已经为此写过注释）。
    """
    root = str(settings.EXPORT_DIR or "var/exports").strip().rstrip("/")
    return Path(root or "var/exports")


def export_dir_for(user_id: Any, session_id: Any) -> Path:
    """var/exports/{user_id}/{session_id} —— id 只来自数据库行，但仍旧消毒一次再拼路径

    不消毒的话一个带 `../` 的 id 就能把导出文件写到仓库外面去。这里 id 是 uuid 理论上
    不可能出现，但这条路径是**服务端替用户写文件**，不能赌上游永远干净。
    """
    def _safe(value: Any) -> str:
        text = str(value or "").strip()
        return text if re.fullmatch(r"[0-9a-fA-F-]{8,64}", text) else "anonymous"

    return export_root() / _safe(user_id) / _safe(session_id)


def slugify(title: str, *, fallback: str = "回答") -> str:
    """文件名：去掉路径分隔符和控制字符，压空格，限长

    长度卡在 80：中文文件名在 zip/邮件/Windows 下过长会被截断，而导出物真正的辨识信息
    是尾部那个时间戳。
    """
    text = _UNSAFE.sub("", str(title or "")).strip()
    text = re.sub(r"\s+", "_", text)
    return (text[:80].strip("._-")) or fallback


def stamp(now: float | None = None) -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.localtime(now if now is not None else time.time()))


def prune_exports(keep_minutes: int = 60) -> int:
    """按 EXPORT_RETENTION_DAYS 清掉过期导出文件，返回删了几个

    时机挂在"写新文件之前"而不是起个定时器：本地跑没人天天清磁盘，
    而导出是个低频动作，顺手一次 glob 就够（不递归搜索全库，按天目录直接跳过）。
    正在被下载的文件（同一分钟内）不会被删，所以留 keep_minutes 的缓冲。
    """
    days = int(settings.EXPORT_RETENTION_DAYS or 0)
    root = export_root()
    if days <= 0 or not root.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    buffer_seconds = max(0, int(keep_minutes)) * 60
    removed = 0
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        try:
            if path.stat().st_mtime > cutoff:
                continue
            if path.stat().st_mtime > time.time() - buffer_seconds:
                continue
            path.unlink()
            removed += 1
        except OSError:      # 别人的会话目录正在被写、权限问题：跳过就是正确行为
            continue
    # 空目录留着不影响正确性，但会让 var/exports 看起来像泄漏；删不掉就算了
    directories = (item for item in root.rglob("*") if item.is_dir())
    for directory in sorted(directories, key=lambda item: len(item.parts), reverse=True):
        try:
            next(directory.iterdir())
        except StopIteration:
            directory.rmdir()
        except OSError:
            continue
    return removed


# --------------------------------------------------------------------------
# Markdown 子集 → 块
# --------------------------------------------------------------------------


def parse_blocks(markdown: str) -> list[tuple[str, Any]]:
    """把正文切成 (kind, payload)，供 docx 渲染

    为什么要自己切而不装 markdown 库：我们要的不是"正确的 CommonMark"，
    而是"模型爱写的那十来种写法能变成能看的文档"。列表/表格/代码块/标题不丢，
    就算合格；解析不了的行**当普通段落原样写出**，绝不吞字。
    """
    lines = (markdown or "").replace("\r\n", "\n").split("\n")
    blocks: list[tuple[str, Any]] = []
    index = 0
    while index < len(lines):
        raw = lines[index]
        line = raw.strip()
        if not line:
            index += 1
            continue

        if line.startswith("```"):
            body: list[str] = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith("```"):
                body.append(lines[index])
                index += 1
            index += 1
            blocks.append(("code", "\n".join(body)))
            continue

        heading = _HEADING.match(line)
        if heading:
            blocks.append(("h", (len(heading.group(1)), heading.group(2).strip())))
            index += 1
            continue

        if _RULE.match(line):
            blocks.append(("hr", ""))
            index += 1
            continue

        # 表格：当前行像表格，下一行是 |---|---| 分隔行
        if line.count("|") >= 2 and index + 1 < len(lines) and _TABLE_SEP.match(lines[index + 1].strip()):
            header = _split_row(line)
            index += 2
            rows: list[list[str]] = []
            while index < len(lines) and lines[index].strip().count("|") >= 1:
                stripped = lines[index].strip()
                if stripped.startswith("|") or stripped.count("|") >= 2:
                    rows.append(_split_row(stripped))
                    index += 1
                    continue
                break
            blocks.append(("table", (header, rows)))
            continue

        bullet = _BULLET.match(line)
        if bullet:
            items = []
            while index < len(lines):
                match = _BULLET.match(lines[index].strip())
                if not match:
                    break
                items.append(match.group(1).strip())
                index += 1
            blocks.append(("ul", items))
            continue

        ordered = _ORDERED.match(line)
        if ordered:
            items = []
            while index < len(lines):
                match = _ORDERED.match(lines[index].strip())
                if not match:
                    break
                items.append(match.group(1).strip())
                index += 1
            blocks.append(("ol", items))
            continue

        quote = _QUOTE.match(line)
        if quote:
            parts = []
            while index < len(lines):
                match = _QUOTE.match(lines[index].strip())
                if not match:
                    break
                parts.append(match.group(1).strip())
                index += 1
            blocks.append(("quote", " ".join(parts)))
            continue

        # 普通段落：吃到空行为止
        parts = [line]
        index += 1
        while index < len(lines) and lines[index].strip() and not _HEADING.match(lines[index].strip()) \
                and not _BULLET.match(lines[index].strip()) and not _ORDERED.match(lines[index].strip()) \
                and not _QUOTE.match(lines[index].strip()) and not lines[index].strip().startswith("```"):
            parts.append(lines[index].strip())
            index += 1
        blocks.append(("p", " ".join(parts)))
    return blocks


def _split_row(line: str) -> list[str]:
    text = line.strip().strip("|")
    return [cell.strip() for cell in text.split("|")]


def render_markdown(
    text: str,
    *,
    title: str,
    answer_mode: str = "",
    sources: list[dict] | None = None,
    created_at: str = "",
    extra_lines: list[str] | None = None,
) -> str:
    """md 车道：元信息头 + 正文 + 出处清单（导出物要能脱离系统读通）"""
    head = [f"# {title or '知识库回答'}", ""]
    meta = [item for item in (created_at and f"- 生成时间：{created_at}",
                              answer_mode and f"- 回答打法：{answer_mode}",
                              *(extra_lines or [])) if item]
    if meta:
        head.extend(meta)
        head.append("")
    body = (text or "").strip()
    parts = ["\n".join(head), body]
    refs = _source_lines(sources)
    if refs:
        parts.append("\n".join(refs))
    return "\n\n".join(part for part in parts if part.strip()) + "\n"


def _source_lines(sources: list[dict] | None) -> list[str]:
    lines = ["## 参考资料"]
    for index, source in enumerate(sources or [], 1):
        title = str(source.get("title") or source.get("document_filename") or "文档")
        located = [f"[{index}]《{title}》"]
        if source.get("page"):
            located.append(f"第{source['page']}页")
        if source.get("heading"):
            located.append(str(source["heading"]))
        if source.get("matched_by") == "document_name":
            located.append("按文件名命中")
        lines.append("- " + " · ".join(located))
    return lines if len(lines) > 1 else []


# --------------------------------------------------------------------------
# docx
# --------------------------------------------------------------------------


def _set_cjk_font(document) -> None:
    """把默认字体设成"中文有字模"的组合

    不显式设 eastAsia 的话 python-docx 生成的 docx 只有 Calibri，中文能不能显示
    完全取决于打开方有没有做字体替换 —— LibreOffice 会替，Word 一般也会，
    但 PDF 车道上"豆腐块"就是这么来的，所以这里定死。
    """
    try:
        from docx.oxml.ns import qn
        from docx.shared import Pt

        style = document.styles["Normal"]
        style.font.name = "Calibri"
        style.font.size = Pt(11)
        style.element.rPr.rFonts.set(qn("w:eastAsia"), "SimSun")
    except Exception as exc:  # noqa: BLE001 —— 字体设置失败只是不好看，不该让导出失败
        logger.debug("docx 默认字体设置跳过：%s", exc)


def _add_inline(paragraph, text: str) -> None:
    """行内格式：**粗体** / `代码` / *斜体* / [文字](链接)

    模型爱写的就这几种。匹配不到的一律当普通文字写出，宁可不好看也不能丢内容。
    """
    for piece in _INLINE.split(text or ""):
        if not piece:
            continue
        if piece.startswith("**") and piece.endswith("**") and len(piece) > 4:
            run = paragraph.add_run(piece[2:-2])
            run.bold = True
            continue
        if piece.startswith("`") and piece.endswith("`") and len(piece) > 2:
            run = paragraph.add_run(piece[1:-1])
            run.font.name = "Consolas"
            continue
        if piece.startswith("[") and "]" in piece:
            match = _LINK.match(piece)
            if match:
                paragraph.add_run(f"{match.group(1)}（{match.group(2)}）")
                continue
        if len(piece) > 2 and piece[0] in "*_" and piece[-1] == piece[0]:
            run = paragraph.add_run(piece[1:-1])
            run.italic = True
            continue
        paragraph.add_run(piece)


def write_docx(markdown: str, path: Path, *, title: str, meta_lines: list[str] | None = None,
               sources: list[dict] | None = None) -> None:
    try:
        from docx import Document
        from docx.shared import Pt
    except ImportError as exc:  # pragma: no cover —— 解析 .docx 就靠它，缺了是环境问题
        raise ExportError("DOCX 车道未就绪：缺少 python-docx（pip install python-docx）") from exc

    document = Document()
    _set_cjk_font(document)
    document.add_heading(title or "知识库回答", level=1)
    for line in meta_lines or []:
        run = document.add_paragraph()
        _add_inline(run, line)
        run.runs[0].font.size = Pt(9) if run.runs else None
    for kind, payload in parse_blocks(markdown):
        if kind == "h":
            level, text = payload
            document.add_heading(_plain(text), level=min(6, max(1, level)))
        elif kind == "p":
            paragraph = document.add_paragraph()
            _add_inline(paragraph, payload)
        elif kind == "ul":
            for item in payload:
                paragraph = document.add_paragraph(style="List Bullet")
                _add_inline(paragraph, item)
        elif kind == "ol":
            for item in payload:
                paragraph = document.add_paragraph(style="List Number")
                _add_inline(paragraph, item)
        elif kind == "quote":
            paragraph = document.add_paragraph()
            _add_inline(paragraph, payload)
            paragraph.paragraph_format.left_indent = Pt(18)
        elif kind == "code":
            paragraph = document.add_paragraph()
            run = paragraph.add_run(payload)
            run.font.name = "Consolas"
            run.font.size = Pt(9)
        elif kind == "hr":
            document.add_paragraph("─" * 24)
        elif kind == "table":
            header, rows = payload
            _add_table(document, header, rows)
    refs = _source_lines(sources)
    if refs:
        document.add_heading("参考资料", level=2)
        for line in refs[1:]:
            paragraph = document.add_paragraph()
            _add_inline(paragraph, line.lstrip("- "))
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))


def _plain(text: str) -> str:
    """标题里不要留 markdown 记号（docx 的标题样式已经是粗体大字）"""
    cleaned = re.sub(r"\*\*|`", "", str(text or ""))
    return _LINK.sub(lambda m: f"{m.group(1)}（{m.group(2)}）", cleaned).strip()


def _add_table(document, header: list[str], rows: list[list[str]]) -> None:
    columns = len(header)
    if columns < 1:
        return
    table = document.add_table(rows=1, cols=columns)
    try:
        table.style = "Light Grid Accent 1"
    except Exception:  # noqa: BLE001 —— 模板里没有这个样式就用默认样式
        pass
    for cell, value in zip(table.rows[0].cells, header, strict=True):
        cell.text = _plain(value)
        for paragraph in cell.paragraphs:
            for run in paragraph.runs:
                run.bold = True
    for row in rows:
        cells = table.add_row().cells
        for cell, value in zip(cells, (row + [""] * columns)[:columns], strict=True):
            cell.text = _plain(value)


# --------------------------------------------------------------------------
# pdf
# --------------------------------------------------------------------------


def _find_soffice() -> str:
    for name in ("soffice", "libreoffice"):
        found = shutil.which(name)
        if found:
            return found
    return ""


def _pdf_via_soffice(docx_path: Path) -> Path:
    binary = _find_soffice()
    if not binary:
        raise ExportError("PDF 车道未就绪：这台机器上没有 LibreOffice（soffice）。"
                         "装上 libreoffice，或 pip install reportlab，或先导出 docx/md")
    profile = Path(os.environ.get("TMPDIR", "/tmp")) / f"kb_soffice_{uuid_lib.uuid4().hex[:8]}"
    command = [
        binary, "--headless", "--norestore", "--invisible",
        f"-env:UserInstallation={profile.as_uri()}",
        "--convert-to", "pdf", "--outdir", str(docx_path.parent), str(docx_path),
    ]
    logger.info("PDF 车道：soffice 转换中 %s（独立配置目录 %s）", docx_path.name, profile.name)
    try:
        done = subprocess.run(  # noqa: S603 —— 命令是自己拼的固定参数，没有用户输入
            command, capture_output=True, text=True,
            timeout=max(10, int(settings.EXPORT_PDF_TIMEOUT_SECONDS)), check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ExportError(f"PDF 转换超时（>{settings.EXPORT_PDF_TIMEOUT_SECONDS}s）") from exc
    finally:
        shutil.rmtree(profile, ignore_errors=True)

    pdf_path = docx_path.with_suffix(".pdf")
    if not pdf_path.is_file() or pdf_path.stat().st_size < 1024:
        detail = (done.stderr or done.stdout or "").strip().replace("\n", " ")[:200]
        raise ExportError(f"PDF 转换失败（soffice 退出码 {done.returncode}）：{detail or '没产出文件'}")
    return pdf_path


def _pdf_via_reportlab(markdown: str, path: Path, *, title: str) -> Path:
    """reportlab 车道（可选依赖）：用内置 CID 中文字体，不需要系统装字体

    放在 soffice 后面是因为排版质量差一截（表格要自己画），但它在容器里没有外部命令依赖。
    """
    try:
        # reportlab 是**可选**依赖（PDF 车道的第二选择，首选是 docx→soffice），本机没装是正常状态，
        # 所以只压掉「找不到模块源」这一条，其它错误照常报
        from reportlab.lib.pagesizes import A4  # pyright: ignore[reportMissingModuleSource]
        from reportlab.lib.styles import getSampleStyleSheet  # pyright: ignore[reportMissingModuleSource]
        from reportlab.pdfbase import pdfmetrics  # pyright: ignore[reportMissingModuleSource]
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont  # pyright: ignore[reportMissingModuleSource]
        from reportlab.platypus import (  # pyright: ignore[reportMissingModuleSource]
            Paragraph,
            SimpleDocTemplate,
            Spacer,
        )
    except ImportError as exc:
        raise ExportError("PDF 车道未就绪：这台机器既没有 LibreOffice 也没有 reportlab") from exc

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        font = "STSong-Light"
    except Exception:  # noqa: BLE001 —— 极少数构建不带 CJK 包
        font = "Helvetica"
    styles = getSampleStyleSheet()
    styles["Normal"].fontName = font
    # 必须标注成 list[Any]：不写的话首个元素把类型定成 list[Spacer]，
    # 下面每一处 append(Paragraph) 都成了类型错（reportlab 没装时也拿不到 Flowable 来精确标注）
    story: list[Any] = [Spacer(1, 6)]
    for kind, payload in parse_blocks(markdown):
        if kind == "h":
            level, text = payload
            story.append(Paragraph(_plain(text), styles["Heading" + str(min(3, max(1, level)))]))
        elif kind in ("p", "quote"):
            story.append(Paragraph(_plain(str(payload)), styles["Normal"]))
        elif kind in ("ul", "ol"):
            for item in payload:
                story.append(Paragraph("• " + _plain(item), styles["Normal"]))
        elif kind == "code":
            story.append(Paragraph(str(payload).replace("&", "&amp;").replace("<", "&lt;"), styles["Code"]))
        elif kind == "table":
            header, rows = payload
            story.append(Paragraph(" | ".join(_plain(cell) for cell in header), styles["Normal"]))
            for row in rows:
                story.append(Paragraph(" | ".join(_plain(cell) for cell in row), styles["Normal"]))
    document = SimpleDocTemplate(str(path), pagesize=A4, title=title)
    document.build(story)
    return path


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------


def export_answer(
    text: str,
    *,
    fmt: str = "md",
    title: str = "",
    user_id: Any = "",
    session_id: Any = "",
    sources: list[dict] | None = None,
    answer_mode: str = "",
    created_at: str = "",
) -> ExportResult:
    """把一段回答写成文件，返回路径与元信息

    同步函数：docx/soffice 都是阻塞活。路由里用 run_in_threadpool 调它，
    别在事件循环里直接跑 —— 转一次 PDF 三四秒，够把整条链路上所有人的请求卡住。
    """
    fmt = (fmt or "md").strip().lower()
    if fmt not in FORMATS:
        raise ExportError(f"不支持的导出格式：{fmt}（可选 {'/'.join(FORMATS)}）")
    body = (text or "").strip()
    if not body:
        raise ExportError("这条回答是空的，没什么可导出")
    limit = int(settings.EXPORT_MAX_CHARS or 0)
    if limit and len(body) > limit:
        raise ExportError(f"正文 {len(body)} 字超过导出上限 {limit} 字，请缩短后再导出")

    cleaned = prune_exports()
    directory = export_dir_for(user_id, session_id)
    name = slugify(title)
    stem = f"{name}-{stamp()}"
    out_path = directory / f"{stem}.{fmt}"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    created = render_markdown(
        body, title=title, answer_mode=answer_mode, sources=sources, created_at=created_at
    )
    engine = "markdown"
    if fmt == "md":
        out_path.write_text(created, encoding="utf-8")
    else:
        meta_lines = [line for line in (
            f"生成时间：{created_at}" if created_at else "",
            f"回答打法：{answer_mode}" if answer_mode else "",
        ) if line]
        if fmt == "docx":
            write_docx(body, out_path, title=title, meta_lines=meta_lines, sources=sources)
            engine = "python-docx"
        else:
            docx_path = directory / f"{stem}.docx"
            write_docx(body, docx_path, title=title, meta_lines=meta_lines, sources=sources)
            engine_choice = settings.EXPORT_PDF_ENGINE
            if engine_choice == "soffice" or (engine_choice == "auto" and _find_soffice()):
                out_path = _pdf_via_soffice(docx_path)
                engine = "docx→soffice"
            else:
                out_path = _pdf_via_reportlab(body, out_path, title=title)
                engine = "reportlab"
            docx_path.unlink(missing_ok=True)   # 中间产物，不留

    result = ExportResult(
        path=out_path,
        filename=out_path.name,
        format=fmt,
        bytes=out_path.stat().st_size,
        engine=engine,
        chars=len(body),
        cleaned=cleaned,
    )
    logger.info(
        "导出完成 %s 格式=%s 引擎=%s 大小=%dB 正文=%d字 出处=%d条 顺带清理过期文件=%d",
        result.filename, fmt, engine, result.bytes, result.chars, len(sources or []), cleaned,
    )
    return result


__all__ = [
    "FORMATS",
    "MEDIA_TYPES",
    "ExportError",
    "ExportResult",
    "export_answer",
    "export_dir_for",
    "parse_blocks",
    "prune_exports",
    "render_markdown",
    "slugify",
    "write_docx",
]
