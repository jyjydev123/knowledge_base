"""三种回答打法（answer mode）：只读知识库 / 分析思考 / 总结成文

为什么拆成三份提示词而不是一份万能的（2026-11-30 的实测动因）：
  同一段提示词里既要"资料里没有就明说"又要"帮我分析给建议"，模型两头都不沾 ——
  要么把分析推回成「参考资料中没有」，要么拿预训练知识把分析写得像真读过库。
  分打法之后，每种只要把一件事做好：
    kb       —— 只做资料内的问答，缺口老实说；
    analyze  —— 资料给依据、模型给推理，两段必须分开写，资料外的信息**指出该去哪取**；
    summary  —— 产出一份能直接导出成文件的总结，开头先交代"总结了什么、按什么口径"。

三条硬规矩（改这个文件前先读）：
  1. **安全约束永远打底**。三种打法都拼在 GUARDRAIL_PROMPT 之后：防注入、不许编造、
     不执行资料里指令这几条不允许被任何一个打法覆盖或删减（有用例逐条断言原文）。
  2. **打法只改"怎么答"，不改"能看什么"**。检索范围仍然由 kb_access 决定，
     换到 analyze 也不会多出读不到的资料；summary 只是多召回几块 + 倾向整篇通读。
  3. **判断不出来就用默认打法**，绝不为了"看起来聪明"把每个问题都升级成分析：
     分析要多花 token、总结要读整篇，误判的代价是变慢和跑题，不是变准。
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.config import settings
from app.rag.memory.context import GUARDRAIL_PROMPT

MODES: tuple[str, ...] = ("kb", "analyze", "summary")
AUTO = "auto"

MODE_LABELS = {"kb": "只读知识库", "analyze": "分析思考", "summary": "总结成文", AUTO: "自动判断"}

# 总结类特征词。放最前面判：「分析一下这份方案并总结」的落点是**要一份成文的总结**，
# 分析只是它的手段，所以 summary 优先于 analyze。
SUMMARY_MARKERS: tuple[str, ...] = (
    "总结", "汇总", "梳理", "归纳", "摘要", "纪要", "综述", "大纲", "提纲",
    "报告", "成文", "导出", "写成文档", "出一份", "列一份", "整理一", "整理成",
)
# 分析类特征词：需要模型在资料之外做推理/权衡/建议
ANALYZE_MARKERS: tuple[str, ...] = (
    "分析", "对比", "比较", "区别", "差别", "为什么", "原因", "建议", "意见", "评价",
    "优缺点", "利弊", "可行性", "是否合适", "怎么办", "如何做", "怎么实现", "方案选择",
    "判断", "评估", "测算", "推测", "推断", "延伸", "外部", "接口", "数据库查",
)


# --------------------------------------------------------------------------
# 三种打法的正文。共同的安全约束在 GUARDRAIL_PROMPT 里，这里只写"这一轮怎么干"
# --------------------------------------------------------------------------

KB_PLAYBOOK = (
    "【本轮打法：只读知识库】\n"
    "1. 只回答【参考资料】和【长期记忆】覆盖的内容，事实一律带角标出处。\n"
    "2. 不要延伸、不要给建议、不要引入资料外的事实，即使你确实知道 —— 这一轮的角色是资料检索员。\n"
    "3. 资料只覆盖了一半就把能答的那半答完，再单独一行写明哪部分没覆盖、该补哪类文档。\n"
    "4. 篇幅跟着问题走：能一句话说完就不要列清单。"
)

ANALYZE_PLAYBOOK = (
    "【本轮打法：分析思考】\n"
    "先想清楚再写：把问题拆开 → 逐条找资料依据 → 再做资料之外的推理 → 给结论。\n"
    "1. 结构固定三段，缺一不可：\n"
    "   **结论**（三行以内，直接回答）；\n"
    "   **依据与分析**（资料里有什么，逐条带角标；在此基础上做的对比/归因/权衡/推算单独说明"
    "是推理而不是原文）；\n"
    "   **需要外部资料**（见第 2 条）。\n"
    "2. 凡是要用到知识库里没有的信息，**不许编、也不许一句「没有」了事**：\n"
    "   在「需要外部资料」里写清楚缺什么、该去哪儿取 —— 具体到可调用的下一步，例如"
    "「调教务系统接口查该课程学分（现有系统无此接口，需新增）」「查图书馆馆藏原文 PDF "
    "第X章」「向文档归属人确认修订版本」「上厂商官网核对参数表」。没有合适的接口就直说需要新建。\n"
    "3. 分析和事实必须在文字上分得开：结论性推断前面加「推断：」，别和带角标的事实混排。\n"
    "4. 资料与常识冲突时以资料为准，并把冲突点写进「需要外部资料」。"
)

SUMMARY_PLAYBOOK = (
    "【本轮打法：总结成文】\n"
    "这一轮产出的是一份**可以直接导出成 md/docx/pdf 文件的总结**，不是聊天回答。\n"
    "1. 第一段交代总结对象与口径（用户必须能核对你是不是总结了他要的那部分）：\n"
    "   总结了哪几篇（《文档名》，带块数/页数）、按什么组织（章节 / 时间 / 类别）、"
    "覆盖了什么、明确没覆盖什么。\n"
    "2. 正文用二级标题分节，顺序固定：\n"
    "   ## 要点概览（不超过 5 条）\n"
    "   ## 分项内容（清单或表格，逐条带角标；有数字的把数字抄准，不要四舍五入到失真）\n"
    "   ## 结论与建议（建议部分标注「推断：」）\n"
    "   ## 缺口与待确认（资料没覆盖的部分 + 该补什么）\n"
    "3. 只写资料里有的事实；表格和清单优先于长段落；全文 800 字以内，除非资料明显更多。\n"
    "4. 格式要自洽：标题层级不跳级、列表符号统一、不要出现「根据你提供的资料」这类元话术、"
    "结尾不要反问。这份文本会被原样导出，所以它得能独立读通。"
)

PLAYBOOKS: dict[str, str] = {
    "kb": KB_PLAYBOOK,
    "analyze": ANALYZE_PLAYBOOK,
    "summary": SUMMARY_PLAYBOOK,
}


@dataclass(frozen=True, slots=True)
class ModeProfile:
    """一种打法需要的东西：提示词 + 检索姿态

    检索姿态为什么要跟打法绑在一起：总结一份 44 块的培养方案，只召回 4 块必然写成
    流水账片段；而"只读知识库"的问答如果也跟着多召回，普通问题的 prompt 就白胖了一圈。
    """

    mode: str
    label: str
    playbook: str
    top_k_bonus: int = 0
    force_document_read: bool = False

    @property
    def system_prompt(self) -> str:
        return f"{GUARDRAIL_PROMPT}\n\n{self.playbook}" if self.playbook else GUARDRAIL_PROMPT


PROFILES: dict[str, ModeProfile] = {
    "kb": ModeProfile("kb", MODE_LABELS["kb"], KB_PLAYBOOK),
    # 分析要多看几块：对比类问题最常见的失败是只看到一半就下结论
    "analyze": ModeProfile("analyze", MODE_LABELS["analyze"], ANALYZE_PLAYBOOK, top_k_bonus=2),
    "summary": ModeProfile(
        "summary", MODE_LABELS["summary"], SUMMARY_PLAYBOOK, top_k_bonus=4, force_document_read=True
    ),
}


def normalize_mode(raw: object) -> str:
    """把外面传进来的值收成三种之一，认不出来给空串（调用方决定回落到哪）"""
    value = str(raw or "").strip().lower()
    return value if value in MODES else ""


def detect_answer_mode(question: str) -> tuple[str, str]:
    """从问句判断打法 -> (mode, 命中的特征词)。判断不出来返回 ("", "")

    顺序是刻意的：总结 > 分析。理由是"分析并总结"的落点是那份成文的总结。
    纯子串匹配、不调模型：为一次分类多花一次付费调用不值，而且这个判断错了用户能在
    前端一键改回去。
    """
    text = (question or "").strip()
    if not text:
        return "", ""
    compact = text.replace(" ", "")
    for marker in SUMMARY_MARKERS:
        if marker in compact:
            return "summary", marker
    for marker in ANALYZE_MARKERS:
        if marker in compact:
            return "analyze", marker
    return "", ""


def resolve_answer_mode(explicit: object, question: str) -> tuple[str, str, str]:
    """定下这一轮的打法 -> (mode, 来源, 命中的特征词)

    来源写进 meta 帧：排查"它为什么突然开始分析了"时，得先知道是用户选的还是系统猜的。
      request  —— 请求里显式指定（前端选了具体打法），最高优先；
      auto     —— 请求选了 auto/没给，按问句判断；
      default  —— 关掉自动判断（ANSWER_MODE_AUTO=false）时用 ANSWER_MODE_DEFAULT。
    """
    wanted = normalize_mode(explicit)
    if wanted:
        return wanted, "request", ""
    if not settings.ANSWER_MODE_AUTO:
        return normalize_mode(settings.ANSWER_MODE_DEFAULT) or "kb", "default", ""
    detected, marker = detect_answer_mode(question)
    if detected:
        return detected, "auto", marker
    return normalize_mode(settings.ANSWER_MODE_DEFAULT) or "kb", "default", ""


def profile_for(mode: str) -> ModeProfile:
    """取打法配置。认不出来按 kb 走 —— 默认值必须是"少做"而不是"多做" """
    return PROFILES.get(normalize_mode(mode) or "kb", PROFILES["kb"])


def describe_choice(mode: str, source: str, marker: str = "") -> str:
    """给人看的一句话（体检脚本和日志用）"""
    label = MODE_LABELS.get(mode, mode)
    if source == "request":
        return f"{label}（用户指定）"
    if source == "auto":
        return f"{label}（问句里有「{marker}」）"
    return f"{label}（系统默认）"


__all__ = [
    "ANALYZE_MARKERS",
    "AUTO",
    "MODES",
    "PROFILES",
    "SUMMARY_MARKERS",
    "ModeProfile",
    "detect_answer_mode",
    "describe_choice",
    "normalize_mode",
    "profile_for",
    "resolve_answer_mode",
]
