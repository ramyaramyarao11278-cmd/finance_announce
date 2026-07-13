"""Lightweight announcement cleaning / classification helpers (cninfo Phase 1)."""

from __future__ import annotations

import re
from typing import Optional, Sequence

# Source type codes observed on periodic reports (||-joined with board codes).
TYPE_CODE_MAP: dict[str, tuple[str, str]] = {
    "010301": ("ANNUAL_REPORT", "年度报告"),
    "010303": ("SEMI_ANNUAL_REPORT", "半年度报告"),
    "010305": ("Q1_REPORT", "第一季度报告"),
    "010307": ("Q3_REPORT", "第三季度报告"),
}

DEFAULT_CORRECTION_KEYWORDS = ("更正", "修订")
DEFAULT_EXCLUDE_KEYWORDS = ("摘要", "英文", "取消", "已取消")

_PERIOD_RE = re.compile(
    r"(?P<year>20\d{2})\s*年?"
    r"(?P<kind>年度|半年度|中期|第一季度|一季度|第三季度|三季度|第1季度|第3季度)?"
)


def is_correction_title(
    title: str,
    keywords: Sequence[str] = DEFAULT_CORRECTION_KEYWORDS,
) -> bool:
    t = title or ""
    return any(k in t for k in keywords)


def should_keep_title(
    title: str,
    *,
    include_keywords: Sequence[str] | None = None,
    exclude_keywords: Sequence[str] | None = DEFAULT_EXCLUDE_KEYWORDS,
) -> bool:
    t = title or ""
    if exclude_keywords and any(k in t for k in exclude_keywords):
        return False
    if include_keywords:
        return any(k in t for k in include_keywords)
    return True


def pick_primary_type_code(source_type_code: Optional[str]) -> Optional[str]:
    """From '||'-joined codes, pick the first known periodic-report code."""
    if not source_type_code:
        return None
    parts = [p.strip() for p in source_type_code.split("||") if p.strip()]
    for p in parts:
        if p in TYPE_CODE_MAP:
            return p
    return parts[0] if parts else None


def map_type_code(source_type_code: Optional[str]) -> tuple[str, str, Optional[str]]:
    """
    Return (internal_code, name_zh, primary_source_type_code).

    Unmapped → UNCLASSIFIED (does not block pipeline).
    """
    primary = pick_primary_type_code(source_type_code)
    if primary and primary in TYPE_CODE_MAP:
        code, name = TYPE_CODE_MAP[primary]
        return code, name, primary
    return "UNCLASSIFIED", "未分类", primary


def guess_report_period(title: str, publish_year: Optional[int] = None) -> Optional[str]:
    """
    Best-effort report_period from title, e.g. 2024-12-31 / 2025-06-30 / 2026-03-31.
    """
    t = title or ""
    m = _PERIOD_RE.search(t)
    if not m:
        return None
    year = int(m.group("year"))
    kind = m.group("kind") or ""
    if "半" in kind or "中期" in kind:
        return f"{year}-06-30"
    if "一" in kind or "1" in kind:
        return f"{year}-03-31"
    if "三" in kind or "3" in kind:
        return f"{year}-09-30"
    if "年度" in kind or ("年" in t and "季度" not in t and "半" not in t):
        return f"{year}-12-31"
    if publish_year:
        return f"{year}-12-31"
    return f"{year}-12-31"


def strip_correction_noise(title: str) -> str:
    """Normalize title for soft linking of corrections to originals."""
    t = title or ""
    for k in ("更正公告", "更正的公告", "的更正", "更正", "修订公告", "修订"):
        t = t.replace(k, "")
    return re.sub(r"\s+", "", t)
