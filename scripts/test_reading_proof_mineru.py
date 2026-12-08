import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image, PngImagePlugin

import reading_proof_mineru as mineru


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class MinerUTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(tmp).resolve() / "report"
        self.root.mkdir()
        self.md = self.root / "source_mineru.md"
        self.md.write_text("正文")
        self.mapping = self.root / "source_image_map.json"

    def image(self, name, color="blue"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (140, 90), color).save(path)
        return path

    def bind(self, images):
        self.mapping.write_text(
            json.dumps(dict(version=1, source_sha256=sha(self.md), images=images))
        )

    def test_markdown_html_context_order_and_deduplication(self):
        a = self.image("mineru_raw/images/a b(1).png")
        b = self.image("c&d.jpg", "red")
        self.image("copy.png")
        source = (
            "头" * 300
            + '![需求](images/a%20b(1).png "title")'
            + "尾" * 300
            + "<IMG data-src='copy.png' ALT='库存' SRC='c&amp;d.jpg'>![](copy.png)"
        )
        self.md.write_text(source)
        text, rows = mineru.load(self.root)
        self.assertEqual(text, source)
        self.assertEqual([r["path"] for r in rows], [a, b])
        self.assertEqual(rows[0]["context"], "头" * 200 + "\n需求\n" + "尾" * 200)
        self.assertIn("库存", rows[1]["context"])

    def test_trusted_map_includes_unembedded_but_excludes_stale_assets(self):
        a, b = "assets/source_image_01.png", "assets/source_image_02.png"
        self.image(a)
        self.image(b, "green")
        self.image("assets/source_image_03.png", "red")
        self.md.write_text(
            "题\n![](images/b.png)\n说明\n![](assets/source_image_03.png)"
        )
        self.bind({"images/a.png": a, "images/b.png": b, "mineru_raw/images/b.png": b})
        _, rows = mineru.load(self.root)
        self.assertEqual([r["path"] for r in rows], [self.root / b, self.root / a])
        self.assertEqual(rows[1]["context"], "")
        self.md.write_text("different")
        with self.assertRaises(ValueError):
            mineru.load(self.root)

    def test_sidecar_caption_and_asset_hash(self):
        name = "assets/source_image_01.png"
        path = self.image(name)
        self.bind({"a.png": name})
        sidecar = dict(
            markdown_sha256=sha(self.md),
            assets=[dict(index=2, path=name, sha256=sha(path))],
            metadata=dict(records=[dict(index=2, content_captions=["Exhibit 2"])]),
        )
        (self.root / "source_figure_map.json").write_text(json.dumps(sidecar))
        self.assertEqual(
            mineru.load(self.root)[1], [dict(path=path, context="Exhibit 2")]
        )
        self.image(name, "red")
        with self.assertRaises(ValueError):
            mineru.load(self.root)

    def test_unsafe_or_ambiguous_references(self):
        outside = self.image("../secret.png")
        (self.root / "link.png").symlink_to(outside)
        self.md.write_text(
            f"![](link.png)![](%2e%2e/secret.png)![]({outside})![](https://x/secret.png)"
        )
        self.assertEqual(mineru.load(self.root)[1], [])
        self.bind({"a": "../secret.png"})
        with self.assertRaises(ValueError):
            mineru.load(self.root)
        self.mapping.unlink()
        self.md.write_text("![](a.png)")
        self.image("a.png")
        self.image("mineru_raw/a.png", "red")
        with self.assertRaises(ValueError):
            mineru.load(self.root)

    def test_non_chart_aliases_alt_and_code(self):
        images = {}
        for i, ref in enumerate(
            ("cover.png", "qr_code.png", "watermarked.jpg", "x.png", "unknown.png")
        ):
            target = f"assets/source_image_{i:02}.png"
            self.image(target, (100, i, 80))
            images[ref] = target
        self.md.write_text("![封面](x.png)")
        self.bind(images)
        with patch.object(
            mineru, "_has_code", side_effect=lambda p: p.name.endswith("04.png")
        ):
            self.assertEqual(mineru.load(self.root)[1], [])

    def test_export_keeps_original_png_bytes_and_full_jpeg_pixels(self):
        a = self.image("a.png")
        meta = PngImagePlugin.PngInfo()
        meta.add_text("note", "original")
        Image.new("RGBA", (210, 160)).save(a, pnginfo=meta)
        dest = self.root / "out.png"
        mineru.export_png(a, dest)
        self.assertEqual(sha(a), sha(dest))
        b = self.image("b.jpg")
        mineru.export_png(b, dest)
        with Image.open(dest) as actual, Image.open(b) as source:
            self.assertEqual(actual.format, "PNG")
            self.assertEqual(actual.size, source.size)
            self.assertEqual(actual.tobytes(), source.tobytes())


if __name__ == "__main__":
    unittest.main()
