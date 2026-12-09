"""Regression tests for wording that changed the meaning of WeChat excerpts."""
import unittest

import sensitive_content_guard as guard


class WechatReaderWordingTests(unittest.TestCase):
    def test_short_section_headings_need_no_company_suffix(self):
        article = "# 德意志银行：年度锂业会议要点\n\n## 会议概况\n### 核心要点\n#### 库存\n##### 供需\n###### 价格"
        for strict in (True, False):
            cleaned, _ = guard.sanitize_wechat_stock_language(article, strict_wording=strict)
            self.assertEqual(article, cleaned)

    def test_reprocessing_padded_labels_preserves_real_company_headings(self):
        article = "# 德银：公司情况更新\n## 会议概况：公司情况更新\n### 核心要点：公司情况更新\n## 英伟达：公司情况更新"
        cleaned, _ = guard.sanitize_wechat_stock_language(article)
        self.assertEqual("# 德银：公司情况更新\n## 会议概况\n### 核心要点\n## 英伟达：公司情况更新", cleaned)
        self.assertEqual(cleaned, guard.sanitize_wechat_stock_language(cleaned)[0])

    def test_h1_and_filtered_heading_fallbacks_are_unchanged(self):
        cleaned, _ = guard.sanitize_wechat_stock_language("# 德银\n## 维持买入评级\n## 目标价100美元")
        self.assertEqual("# 德银：公司情况更新\n## 公司情况更新\n## 公司情况更新", cleaned)
        self.assertFalse(guard.contains_wechat_stock_forbidden_language(cleaned))

    def test_investor_confidence_keeps_its_market_meaning_in_both_passes(self):
        source = "投资者信心回升，投资者的信心仍受库存影响。读者信心调查另列。"
        expected = "市场信心回升，市场信心仍受库存影响。读者信心调查另列。"
        local, _ = guard.apply_local_guard(source)
        self.assertEqual(expected, local)
        for text in (source, local):
            cleaned, _ = guard.sanitize_wechat_stock_language(text)
            self.assertEqual(expected, cleaned)
            self.assertFalse(guard.contains_wechat_strict_forbidden_language(cleaned))


if __name__ == "__main__":
    unittest.main()
