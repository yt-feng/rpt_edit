"""Apply and replay a single set of paragraph edits returned by DeepSeek."""

import hashlib
import json
from pathlib import Path
import re


def paragraphs(source):
    return [line.strip() for line in source.splitlines() if line.strip()]


def apply_edits(source, response):
    clean = response.strip()
    if clean.startswith("```json") and clean.endswith("```"):
        clean = clean[7:-3].strip()
    edits = json.loads(clean)["edits"]
    lines = paragraphs(source)
    if not isinstance(edits, list) or len(edits) > 18:
        raise ValueError("Invalid copyedit count")
    changes = {}
    for item in edits:
        index, replacement = item["id"], item["text"]
        if (
            type(index) != int
            or not 1 <= index <= len(lines)
            or index in changes
            or not isinstance(replacement, str)
        ):
            raise ValueError("Invalid copyedit id or text")
        line = lines[index - 1]
        if line.startswith("[[FIG") or "[[" in replacement or "]]" in replacement:
            raise ValueError("Figure placement must survive the copyedit")
        if line.startswith("#"):
            if (
                "\n" in replacement
                or line.split(" ", 1)[0] != replacement.split(" ", 1)[0]
                or not replacement.partition(" ")[2].strip()
            ):
                raise ValueError("Invalid replacement heading")
        elif any(v.lstrip().startswith(("#", "```")) for v in replacement.splitlines()):
            raise ValueError("Unexpected heading in paragraph edit")
        changes[index] = replacement.strip()
    if not edits:
        return source
    return "\n\n".join(
        v for i, line in enumerate(lines, 1) if (v := changes.get(i, line))
    )


def sha(source):
    return hashlib.sha256(source.encode()).hexdigest()


def verify(root):
    responses = {v["stage"]: v for v in json.loads((root / "calls.json").read_text())}

    def model_text(stage):
        s = (root / (stage + ".txt")).read_text()
        if stage not in responses or sha(s) != responses[stage]["sha256"]:
            raise ValueError("Saved response differs from model receipt")
        return s

    draft = model_text("draft")
    decision = json.loads((root / "decision.json").read_text())
    if decision.get("format") in {
        "flash-json-v1",
        "flash-json-v2",
        "flash-markdown-v1",
    }:
        from reading_flash_format import from_markdown, to_markdown

        if decision["format"] == "flash-json-v1":
            draft = to_markdown(draft, decision["figure_count"])
        else:
            selection = json.loads((root / "selection.json").read_text())
            captions = [item["context"] for item in selection]
            if len(captions) != decision["figure_count"]:
                raise ValueError(
                    "Selected source figure count differs from the receipt"
                )
            if decision["format"] == "flash-markdown-v1":
                draft = from_markdown(draft, captions)
            else:
                result = to_markdown(draft, len(captions), captions=captions)
                if sha(result) != decision["sha256"]:
                    # Earlier v2 proofs allowed nearly tied matches to stack.
                    result = to_markdown(
                        draft, len(captions), captions=captions, separate_figures=False
                    )
                draft = result
    elif decision["copyedit"]["status"] == "applied":
        draft = apply_edits(draft, model_text("copyedit"))
    if draft != (root / "article.md").read_text() or sha(draft) != decision["sha256"]:
        raise ValueError("Cannot reproduce final copy from cloud responses")
    return draft


if __name__ == "__main__":
    verify(Path("review"))
    print("Verified model provenance")
