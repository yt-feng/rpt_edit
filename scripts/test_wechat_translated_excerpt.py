"""Exercise the source-only WeChat edition independently of the full translated PDF."""
import unittest

from build_portal_translated_reports import ARTICLE_STYLE_MAX_IMAGE_TOKENS, translated_excerpt
from wechat_editorial_output import attributed_excerpt


class TranslatedExcerptTests(unittest.TestCase):
    def test_long_summary_keeps_later_comparison_explanation_and_attached_limit(self):
        lead = "研究人员跟踪了同一批出口企业在旺季的交付记录。"
        background = [f"调查的第{i}轮访谈涵盖了不同地区的企业，并记录了发货安排和订单日期。" for i in range(35)]
        comparison = "在受访企业中，到港准时率从72.5%升至86.2%。"
        caveat = "但这一结果仅适用于持续参与调查的企业。"
        cause = "研究人员认为，差异可能源于船期调整，尚不能推断订单数量增加。"
        source = "\n\n".join(["# 调查", "## 执行摘要", lead, *background, "## 交付时间", comparison, caveat, cause])
        result = translated_excerpt(source, [], "交付时间")
        blocks = result.strip().split("\n\n")[1:]
        self.assertEqual(blocks[0], lead)
        self.assertEqual(blocks[-3:], [comparison, caveat, cause])
        self.assertLessEqual(sum(map(len, blocks)), 850)
        self.assertEqual([source.index(b) for b in blocks], sorted(source.index(b) for b in blocks))

    def test_filters_front_matter_directory_and_repeated_body_without_rewriting(self):
        finding = "北部地区的受访者报告了更短的等待时间。"
        reason = "可能的原因是当地增开了夜间班次。"
        source = "\n".join(["# 前言", "我们在此向参加访谈的同事和机构表示感谢。",
                            "## 目录", "区域交通服务的变化和发展方向..................... 23",
                            "## 通勤调查", "团队介绍…………………… 31", finding, finding.replace("地区", "地区 "),
                            reason, "## 参考文献", "其他研究发现，等候时间同比下降了80%。"])
        self.assertEqual(translated_excerpt(source, [], "交通调查"), f"# 交通调查\n\n{finding}\n\n{reason}\n")

    def test_short_report_retains_complete_quotes_and_decimals_and_only_allowed_charts(self):
        quote = "团队写道：“该指标预计为3.25%，前提是样本不变。”"
        explanation = "原样本包含两组企业。"
        source = f"# 报告\n\n[[PORTAL_IMAGE_999]]\n\n{quote}\n\n{explanation}未完成的末句"
        figures = [{"token": f"[[PORTAL_IMAGE_{i:03}]]"} for i in range(1, ARTICLE_STYLE_MAX_IMAGE_TOKENS + 2)]
        result = attributed_excerpt(translated_excerpt(source, figures, "调查"), "研究组")
        self.assertIn("**研究组原文译摘**　" + quote, result)
        self.assertIn(explanation, result)
        self.assertNotIn("未完成", result)
        self.assertNotIn("PORTAL_IMAGE_999", result)
        for item in figures[:ARTICLE_STYLE_MAX_IMAGE_TOKENS]:
            self.assertEqual(result.count(item["token"]), 1)
        self.assertNotIn(figures[-1]["token"], result)

    def test_long_single_paragraph_keeps_complete_sentences_only(self):
        sentences = [f"样本中的第{i}家企业在本周完成了第一批交付。" for i in range(55)]
        body = translated_excerpt("".join(sentences), [], "发货").split("\n\n", 1)[1].strip()
        self.assertLessEqual(len(body), 850)
        self.assertEqual(body, "".join(sentences)[:len(body)])
        self.assertTrue(body.endswith("。"))

    def test_missing_body_heading_after_contents_does_not_suppress_findings(self):
        finding = "在其他条件相同的情况下，海运时间比上季度缩短了两天。"
        source = "# 目录\n1. 陆运情况\n2. 海运情况……23\n\n" + finding
        self.assertEqual(translated_excerpt(source, [], "运输"), "# 运输\n\n" + finding + "\n")

    def test_no_sentence_punctuation_preserves_short_source_fallback(self):
        self.assertEqual(translated_excerpt("# 简报\n\n运量较上月回升\n\n| 月份 | 运量 |", [], "简报"),
                         "# 简报\n\n运量较上月回升\n")


if __name__ == "__main__":
    unittest.main()
