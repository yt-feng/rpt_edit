"""CNY reservations for one non-thinking Flash completion per WeChat article.

Rates: https://api-docs.deepseek.com/zh-cn/quick_start/pricing/
Images: https://api-docs.deepseek.com/zh-cn/guides/vision/

For a shared daily limit the caller must count unique attempts, including reruns,
and reserve the quoted amount before dispatch. Concurrent workers need consistent
counts and reservations for the same Beijing day. This module holds no shared state.
"""
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

MILLION = 1_000_000
HIT, MISS, OUTPUT = Decimal("0.04"), Decimal("2"), Decimal("8")
TOOL = Decimal("0.005")
MAX_DAILY_YUAN = Decimal("10")
IMAGE_TOKENS = 1024


def _count(value, name):
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} must be a nonnegative integer")
    return value


def _yuan(value):
    try:
        value = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid CNY amount") from exc
    if not value.is_finite() or value < 0:
        raise ValueError("Invalid CNY amount")
    return value


def estimate_input_tokens(*text_parts: str, image_count: int = 0) -> int:
    """Conservative estimate for a single request with no conversation history.

    Pass all instructions and text, including research, figure captions and
    output schema. A UTF-8 byte per text token bounds byte-level tokenization.
    Reserve each image's documented maximum, plus 256 tokens for the request
    and 16 per part for message delimiters. Image payloads are counted as images.
    """
    count = _count(image_count, "image_count")
    return (sum(len(text.encode("utf-8")) for text in text_parts) + count * IMAGE_TOKENS
            + 256 + 16 * (len(text_parts) + count))


@dataclass(frozen=True)
class Quota:
    max_input_tokens: int
    max_output_tokens: int
    search_calls: int
    fetch_calls: int
    max_cost_yuan: Decimal

    def check_request(self, input_tokens: int, *, search_calls: int = 0, fetch_calls: int = 0) -> None:
        """Validate the total planned attempts before the first paid request."""
        for value, limit, name in ((input_tokens, self.max_input_tokens, "input tokens"),
                                   (search_calls, self.search_calls, "search calls"),
                                   (fetch_calls, self.fetch_calls, "fetch calls")):
            if _count(value, name) > limit:
                raise ValueError(f"Article budget exceeded: {name} {value} > {limit}")


def plan_article(*, daily_capacity: int = 50, daily_target_yuan="5", daily_hard_yuan="10",
                 search_calls: int = 1, fetch_calls: int = 1, max_output_tokens: int = 7000,
                 spent_today_yuan="0", completed_today: int = 0) -> Quota:
    """Quote one article, pricing all its input as uncached at peak.

    completed_today includes reserved attempts. spent_today_yuan includes their
    outstanding reservations and previously billed spend. The ordinary share
    stays fixed even after cheaper articles. Each remaining slot gets at most
    its share of the remaining hard limit.
    """
    slots = _count(daily_capacity, "daily_capacity") - _count(completed_today, "completed_today")
    if slots <= 0:
        raise ValueError("No daily article slots available")
    target = _yuan(daily_target_yuan)
    hard = _yuan(daily_hard_yuan)
    if hard > MAX_DAILY_YUAN or target > hard:
        raise ValueError("Require daily target <= daily hard limit <= 10 yuan")
    spent = _yuan(spent_today_yuan)
    allowance = min(target / daily_capacity, (hard - spent) / slots)
    if _count(search_calls, "search_calls") > 1 or _count(fetch_calls, "fetch_calls") > 1:
        raise ValueError("At most one search and one fetch per article")
    if not 1 <= _count(max_output_tokens, "max_output_tokens") <= 384_000:
        raise ValueError("Unsupported output token limit")
    reserved = TOOL * (search_calls + fetch_calls) + OUTPUT * max_output_tokens / MILLION
    if allowance <= reserved:
        raise ValueError("Daily budget cannot cover this output and search allowance")
    available_input = int((allowance - reserved) * MILLION / MISS)
    max_input = min(available_input, MILLION - max_output_tokens)
    if max_input < 1:
        raise ValueError("Insufficient input token allowance")
    return Quota(max_input, max_output_tokens, search_calls, fetch_calls,
                 reserved + MISS * max_input / MILLION)


def usage_cost_yuan(usage: Mapping, *, searches: int = 0, fetches: int = 0,
                    off_peak: bool = False) -> Decimal:
    """Price a Responses or Chat usage receipt and successful standalone tools.

    Missing cache breakdown is priced as uncached. Missing totals raise so
    callers can retain the reservation. Output includes any reasoning tokens.
    """
    if not isinstance(usage, Mapping):
        raise ValueError("Missing Flash usage")
    incoming = _count(usage.get("input_tokens", usage.get("prompt_tokens")), "input_tokens")
    outgoing = _count(usage.get("output_tokens", usage.get("completion_tokens")), "output_tokens")
    details = usage.get("input_tokens_details") or usage.get("prompt_tokens_details") or {}
    if not isinstance(details, Mapping):
        raise ValueError("Invalid input token breakdown")
    hit = details.get("cached_tokens", usage.get("prompt_cache_hit_tokens"))
    miss = usage.get("prompt_cache_miss_tokens")
    if miss is not None:
        miss = _count(miss, "miss_tokens")
        if miss > incoming or (hit is not None and _count(hit, "hit_tokens") + miss != incoming):
            raise ValueError("Inconsistent input token breakdown")
        hit = incoming - miss
    hit = _count(0 if hit is None else hit, "hit_tokens")
    if hit > incoming or type(off_peak) is not bool:
        raise ValueError("Invalid Flash usage or tariff")
    token_cost = (hit * HIT + (incoming - hit) * MISS + outgoing * OUTPUT) / MILLION
    tool_cost = TOOL * (_count(searches, "searches") + _count(fetches, "fetches"))
    return (token_cost / 2 if off_peak else token_cost) + tool_cost
