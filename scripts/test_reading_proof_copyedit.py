import json
from pathlib import Path
import tempfile
import unittest
from reading_proof_copyedit import apply_edits, sha, verify


class ProofCopyedits(unittest.TestCase):
    draft = "# 标题\n\n## 正文\n\n旧段落\n\n[[FIG1]]"

    def test_replay_exact_model_edits(self):
        edits = json.dumps({"edits": [{"id": 3, "text": "新段一\n\n新段二"}]})
        final = apply_edits(self.draft, edits)
        self.assertEqual(final, "# 标题\n\n## 正文\n\n新段一\n\n新段二\n\n[[FIG1]]")
        with tempfile.TemporaryDirectory() as t:
            p = Path(t)
            calls = []
            for stage, s in [("draft", self.draft), ("copyedit", edits)]:
                (p / (stage + ".txt")).write_text(s)
                calls.append(dict(stage=stage, sha256=sha(s)))
            (p / "calls.json").write_text(json.dumps(calls))
            (p / "decision.json").write_text(
                json.dumps(dict(copyedit=dict(status="applied"), sha256=sha(final)))
            )
            (p / "article.md").write_text(final)
            self.assertEqual(verify(p), final)
            (p / "article.md").write_text(final + "extra")
            with self.assertRaises(ValueError):
                verify(p)

    def test_refuse_moved_chart_and_conflicting_edits(self):
        for ids in [(4,), (3, 3), (0,), (99,)]:
            with self.assertRaises(ValueError):
                apply_edits(
                    self.draft,
                    json.dumps(dict(edits=[dict(id=i, text="changed") for i in ids])),
                )
