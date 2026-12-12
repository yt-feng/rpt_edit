"""Bound the readable edition, retaining all original evidence outside the PDF."""
from __future__ import annotations

from copy import deepcopy
import re

MAX_MODULES = 10
MAX_PAGES = 70


def concise(value, limit):
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    ends = [m.end() for m in re.finditer(r"[。！？]|[.!?](?=\s+[A-Z0-9])", text) if 18 <= m.end() <= limit]
    if ends:
        return text[:ends[-1]]
    head = text[:limit].rstrip()
    if head[-1:].isascii() and " " in head and text[limit].isalnum():
        head = head.rsplit(" ", 1)[0]
    return head + "…"


def bound_roundups(bank, supporting, *, module_chars=6000, figures_per_module=4):
    """Editorial display budget only; never mutate source JSON or source refs."""
    bank, supporting = deepcopy(bank), deepcopy(supporting)
    modules = bank.get("sections", [])
    # Keep source groups visible while fitting one combined module budget.
    supporting = [item for item in supporting if item.get("themes")]
    capacity = max(1, MAX_MODULES - len(supporting))
    if len(modules) > capacity:
        retained = modules[:capacity - 1]
        merged = {"heading": "跨市场与行业研究", "thesis": "相关研究的主要信号与条件差异。",
                  "references": [], "bank_views": [], "consensus": [], "divergences": [],
                  "data_points": [], "figure_ids": [], "catalysts": []}
        for item in modules[capacity - 1:]:
            for key in ("references", "bank_views", "consensus", "divergences", "data_points", "figure_ids", "catalysts"):
                merged[key].extend(item.get(key) or [])
        merged["references"] = list(dict.fromkeys(merged["references"]))
        modules = retained + [merged]
        bank["sections"] = modules
    for module in modules:
        module["heading"] = concise(module.get("heading"), 60)
        module["thesis"] = concise(module.get("thesis"), 450)
        for key, count, chars in (("consensus", 4, 260), ("divergences", 3, 260),
                                  ("data_points", 5, 160), ("catalysts", 3, 180)):
            module[key] = [concise(item, chars) for item in (module.get(key) or [])[:count]]
        views = module.get("bank_views") or []
        # Institutions remain attributed; use less detail per institution on
        # busy days instead of silently dropping a report's source binding.
        view_budget = max(90, min(550, module_chars // max(len(views), 1)))
        # Let longer sentences use space left by short entries in this section.
        spare = max(0, module_chars - sum(min(view_budget, len(v.get("view") or "")) for v in views))
        # Start with full evidence. Reduce secondary detail only when a
        # measured PDF exceeded the publication ceiling on an earlier pass.
        detail_count = 3 if module_chars >= 4200 else 2 if module_chars >= 3000 else 1 if module_chars >= 2000 else 0
        for view in views:
            size = len(view.get("view") or "")
            allowance = min(550, view_budget + spare)
            spare -= max(0, min(allowance, size) - view_budget)
            view["bank"] = concise(view.get("bank"), 55)
            view["view"] = concise(view.get("view"), allowance)
            view["data_points"] = [concise(item, 280) for item in (view.get("data_points") or [])[:detail_count]]
            view["marginal_change"] = concise(view.get("marginal_change"), 140)
        module["figure_ids"] = list(dict.fromkeys(module.get("figure_ids") or []))[:figures_per_module]
    for group in supporting:
        themes = group.get("themes") or []
        # The group is one top-level module; preserve every theme's references.
        each = max(100, module_chars // max(len(themes), 1))
        for index, theme in enumerate(themes):
            theme["heading"] = concise(theme.get("heading"), 60)
            theme["thesis"] = concise(theme.get("thesis"), min(each, 400))
            theme["bullets"] = [concise(item, min(each // 2, 220)) for item in (theme.get("bullets") or [])[:3]]
            theme["figure_ids"] = (theme.get("figure_ids") or [])[:1] if index < 3 else []
    return bank, supporting
