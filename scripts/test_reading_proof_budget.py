from decimal import Decimal
import unittest

from reading_proof_budget import estimate_input_tokens, plan_article, usage_cost_yuan


class BudgetTests(unittest.TestCase):
    def test_peak_at_capacity(self):
        for n, expected in ((45, 22555), (50, 17000), (60, 8666)):
            with self.subTest(n=n):
                q = plan_article(daily_capacity=n)
                self.assertEqual(q.max_input_tokens, expected)
                self.assertEqual(q.max_output_tokens, 7000)
                self.assertEqual((q.search_calls, q.fetch_calls), (1, 1))
                self.assertLessEqual(q.max_cost_yuan * n, 5)
                peak = usage_cost_yuan(dict(input_tokens=expected, output_tokens=7000), searches=1, fetches=1)
                self.assertEqual(q.max_cost_yuan, peak)
        self.assertEqual(plan_article().max_cost_yuan, Decimal("0.10"))

    def test_remaining_hard_limit_and_exhaustion(self):
        q = plan_article(completed_today=48, spent_today_yuan="9.85")
        self.assertEqual(q.max_cost_yuan, Decimal("0.075"))
        for opts in (dict(completed_today=50), dict(daily_capacity=0), dict(spent_today_yuan=10),
                     dict(daily_hard_yuan="10.01"), dict(daily_target_yuan="0.001"),
                     dict(completed_today=-1), dict(daily_target_yuan="NaN"),
                     dict(search_calls=2), dict(fetch_calls=2), dict(daily_capacity=100)):
            with self.subTest(opts=opts), self.assertRaises(ValueError):
                plan_article(**opts)

    def test_check_before_model_and_standalone_tools(self):
        q = plan_article()
        q.check_request(17000, search_calls=1, fetch_calls=1)
        for args in (dict(input_tokens=17001), dict(input_tokens=-1),
                     dict(input_tokens=1, fetch_calls=2), dict(input_tokens=1, search_calls=2)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                q.check_request(**args)
        no_tools = plan_article(search_calls=0, fetch_calls=0)
        self.assertEqual(no_tools.max_input_tokens, 22000)
        with self.assertRaises(ValueError):
            no_tools.check_request(1, search_calls=1)

    def test_messages_include_cjk_and_image_allowance(self):
        bound = estimate_input_tokens("S", "研报")
        self.assertGreaterEqual(bound, len("S研报".encode("utf-8")))
        self.assertGreaterEqual(estimate_input_tokens("S", "研报", image_count=3) - bound, 3 * 1024)

    def test_usage_forms_cache_and_off_peak(self):
        responses = dict(input_tokens=2000, output_tokens=1000,
                         input_tokens_details={"cached_tokens": 1500},
                         output_tokens_details={"reasoning_tokens": 1000})
        chat = dict(prompt_tokens=2000, completion_tokens=1000,
                    prompt_cache_hit_tokens=1500, prompt_cache_miss_tokens=500)
        for u in (responses, chat):
            self.assertEqual(usage_cost_yuan(u, searches=1, fetches=1), Decimal("0.01906"))
            self.assertEqual(usage_cost_yuan(u, searches=1, fetches=1, off_peak=True), Decimal("0.01453"))
        self.assertEqual(usage_cost_yuan(dict(prompt_tokens=2000, completion_tokens=1000)), Decimal("0.012"))

    def test_unknown_usage_is_never_priced_at_zero(self):
        for u in ({}, dict(input_tokens=True, output_tokens=0),
                  dict(input_tokens=20, output_tokens=5, input_tokens_details={"cached_tokens": 21}),
                  dict(prompt_tokens=20, completion_tokens=5, prompt_cache_hit_tokens=5, prompt_cache_miss_tokens=2)):
            with self.subTest(u=u), self.assertRaises(ValueError):
                usage_cost_yuan(u)


if __name__ == "__main__":
    unittest.main()
