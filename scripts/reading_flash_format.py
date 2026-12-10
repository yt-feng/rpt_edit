"""Render a single structured Flash response using only its proposed figure placements."""

import json
import re


def _text(value, field):
    if not isinstance(value, str):
        raise ValueError(f"{field} must contain text")
    if "[[" in value or "]]" in value:
        raise ValueError(f"{field} must not contain figure markers")
    return value.strip()


def _heading(value, field):
    line = _text(value, field)
    if len(line.splitlines()) != 1:
        raise ValueError(f"{field} must be a single nonempty heading")
    # A model sometimes repeats the Markdown heading prefix or emphasizes it.
    line = re.sub(r"^(?:#{1,6}\s*)+", "", line.replace("**", "")).strip()
    if not line:
        raise ValueError(f"{field} has an empty heading")
    return line


def _paragraphs(values, field):
    if not isinstance(values, list):
        raise ValueError(f"{field} must be a list of paragraphs")
    lines = []
    for value in values:
        for line in _text(value, field).splitlines():
            line = line.strip()
            if line:
                # Roles come from the JSON structure, never from accidental
                # Markdown heading prefixes inside a paragraph.
                line = re.sub(r"^(?:#{1,6}\s+)+", "", line)
                lines.append(line)
    return lines


def to_markdown(response, figure_count):
    if type(figure_count) is not int or not 0 <= figure_count <= 5:
        raise ValueError("figure_count must be an integer from zero to five")
    if not isinstance(response, str):
        raise ValueError("Flash response must contain JSON text")
    raw = response.strip().removeprefix("\ufeff").strip()
    fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", raw, re.I | re.S)
    article = json.loads(fence[1] if fence else raw)
    if not isinstance(article, dict):
        raise ValueError("Flash response must be a JSON object")
    lines = ["# " + _heading(article.get("title"), "title")]
    lines.extend(_paragraphs(article.get("opening"), "opening"))

    sections = article.get("sections")
    if not isinstance(sections, list) or len(sections) < 3:
        raise ValueError("sections must contain at least three sections")
    placements = article.get("figure_sections")
    if not isinstance(placements, list) or len(placements) != figure_count:
        raise ValueError(
            "figure_sections must assign each supplied figure to one section"
        )
    figures = [[] for _ in sections]
    for number, section in enumerate(placements, 1):
        if type(section) is not int or not 1 <= section <= len(sections):
            raise ValueError(
                f"figure_sections entry {number} is outside the section range"
            )
        figures[section - 1].append(number)

    for section_number, (section, images) in enumerate(zip(sections, figures), 1):
        if not isinstance(section, dict):
            raise ValueError(f"Section {section_number} must be an object")
        lines.append(
            "## "
            + _heading(section.get("heading"), f"Section {section_number} heading")
        )
        paragraphs = _paragraphs(
            section.get("paragraphs"), f"Section {section_number} paragraphs"
        )
        if not paragraphs:
            raise ValueError(f"Section {section_number} must contain a paragraph")
        for i, paragraph in enumerate(paragraphs):
            lines.append(paragraph)
            # Place subsequent figures after subsequent paragraphs when possible.
            # A one-paragraph section can still describe several supplied figures.
            if i < len(images):
                after = images[i:] if i == len(paragraphs) - 1 else images[i : i + 1]
                lines.extend(f"[[FIG{number}]]" for number in after)
    return "\n\n".join(lines)
