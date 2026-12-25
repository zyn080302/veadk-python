"""The master incident-report format, shared by generation and delivery.

This is a deployment-owned output format, not a tool or a second agent loop.
It cannot certify factual quality or a completed investigation.
"""

from pathlib import Path

_ROOT = Path(__file__).parent / "skills" / "incident-report"
_SKILL = (_ROOT / "SKILL.md").read_text(encoding="utf-8")
_TEMPLATE = (_ROOT / "report-template.md").read_text(encoding="utf-8")
HEADINGS = tuple(line for line in _TEMPLATE.splitlines() if line.startswith("#"))


def enabled(agent) -> bool:
    return getattr(agent, "aiops_report_format", None) == "incident-report"


def requirements(agent) -> str:
    if not enabled(agent):
        return ""
    return "## Incident report requirements\n" + _SKILL + "\n" + _TEMPLATE


def prepare_report(callback_context, llm_request):
    """Append trusted format requirements after per-turn Studio instructions."""
    report = requirements(callback_context._invocation_context.agent)
    if not report:
        return None
    # Keep the SDK's instruction types intact; do not replace existing text or
    # serialize private context as user content.
    llm_request.append_instructions([report])
    return None


def format_complete(text: str) -> bool:
    headings = [line.strip() for line in text.splitlines() if line.startswith("#")]
    return headings == list(HEADINGS)


def normalize_title(text: str) -> str:
    """Keep a reviewed title suffix as text under the fixed report heading.

    Only normalize the first, known report heading. Leave all later content
    untouched; missing, reordered or additional sections still fail validation.
    """
    title, newline, body = text.partition("\n")
    for separator in ("：", ":"):
        prefix = HEADINGS[0] + separator
        if title.startswith(prefix) and (subtitle := title[len(prefix) :].strip()):
            return HEADINGS[0] + "\n\n" + subtitle + newline + body
    return text


def evidence_report(question: str, sources, omitted: bool) -> str:
    """Render attributed facts without another query, model call or inference."""
    excerpts = []
    for label, value in sources:
        # Quoting prevents source headings from becoming report sections.
        excerpts.append(
            f"**{label}**\n\n" + "\n".join("> " + line for line in value.splitlines())
        )
    gaps = "本轮资料尚不足以确认具体原因；失败、未查询或未提供的来源不能解释为无记录。"
    if omitted:
        gaps += " 部分来源仅展示节选，覆盖不完整。"
    return "\n\n".join(
        (
            HEADINGS[0],
            HEADINGS[1],
            "针对下述问题，已有信息及来源见证据部分，具体原因仍需核实。",
            HEADINGS[2],
            "**当前问题（用户提供）**\n\n"
            + "\n".join("> " + line for line in question.splitlines()),
            HEADINGS[3],
            "\n\n".join(excerpts) or "本轮没有可核验的来源内容。",
            HEADINGS[4],
            "围绕当前问题中的对象和时间范围，核对原始查询结果及其来源；优先补齐下列失败或缺失来源，再判断因果关系。任何修改操作均需另行授权与验证。",
            HEADINGS[5],
            gaps,
        )
    )
