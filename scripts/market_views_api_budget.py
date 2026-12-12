"""One shared Beijing-day budget for the two hosted Market Views writers.

Use integer millionths of a yuan. Price all input as a cache miss, even when
settling. Flash text rates: https://api-docs.deepseek.com/zh-cn/quick_start/pricing/
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import random
import threading
import time
from uuid import uuid4

import requests

from deepseek_http import _completion_error, _main_thread_deadline
from deepseek_usage import record_attempt
from private_workflow_handoff import build_r2_client, r2_bucket
from wechat_flash_budget import estimate_input_tokens, usage_cost_yuan


DAILY_LIMIT = 1_900_000
INPUT_RATE, OUTPUT_RATE = 2, 8
MODEL = "deepseek-flash"
ENDPOINT = "https://api.deepseek.com/chat/completions"
# The 261211 OCR run already spent more than the daily allowance on Dec 12
# (Shanghai). An empty new ledger must not grant another allowance that day.
CLOSED_THROUGH = "2026-12-12"
_account_paused = threading.Event()


class MarketBudgetUnavailable(RuntimeError):
    """The caller must use its offline path instead of making a paid attempt."""

    # The synthesis cache may remove pending markers for pre-dispatch denials.
    definite_rejection = True


def _beijing_day() -> str:
    return datetime.now(timezone(timedelta(hours=8))).date().isoformat()


def _prepare(payload: dict) -> tuple[dict, int]:
    """Only send a single bounded, non-thinking text completion."""
    messages = payload.get("messages")
    maximum = payload.get("max_tokens")
    if (set(payload) - {"messages", "model", "thinking", "max_tokens", "temperature", "response_format"}
            or not isinstance(messages, list) or not messages
            or type(maximum) is not int or maximum <= 0
            or payload.get("response_format", {"type": "text"}) not in ({"type": "text"}, {"type": "json_object"})):
        raise MarketBudgetUnavailable("Market Views requires a bounded text request")
    parts = []
    for message in messages:
        if (not isinstance(message, dict) or set(message) != {"role", "content"}
                or message["role"] not in ("user", "system") or not isinstance(message["content"], str)):
            raise MarketBudgetUnavailable("Market Views requires plain text messages")
        parts.append(message["content"])
    amount = INPUT_RATE * estimate_input_tokens(*parts) + OUTPUT_RATE * maximum
    return {**payload, "model": MODEL, "thinking": {"type": "disabled"}}, amount


def _read(client, bucket, key, day):
    try:
        obj = client.get_object(Bucket=bucket, Key=key)
    except Exception as exc:
        if getattr(exc, "response", {}).get("Error", {}).get("Code") not in {"NoSuchKey", "404", "NotFound"}:
            raise
        return {"day": day, "settled": 0, "pending": {}}, {"IfNoneMatch": "*"}
    with obj["Body"] as stream:
        ledger = json.load(stream)
    if (not obj.get("ETag") or not isinstance(ledger, dict)
            or set(ledger) != {"day", "settled", "pending"} or ledger["day"] != day
            or type(ledger["settled"]) is not int or ledger["settled"] < 0
            or not isinstance(ledger["pending"], dict)
            or any(type(value) is not int or value <= 0 for value in ledger["pending"].values())):
        raise MarketBudgetUnavailable("Invalid Market Views budget ledger")
    return ledger, {"IfMatch": obj["ETag"]}


def _summary(day: str, status: str, ledger: dict | None = None) -> None:
    text = f"Market Views · {day} UTC+8 · {status}"
    if ledger is not None:
        cost = ledger["settled"] / 1_000_000
        held = sum(ledger["pending"].values()) / 1_000_000
        text += (f" · daily conservative estimate (peak, no discounts) ¥{cost:.6f}"
                 f" + reserved ¥{held:.6f} / ¥{DAILY_LIMIT / 1_000_000:.2f}")
    try:
        print(text, flush=True)
        if path := os.getenv("GITHUB_STEP_SUMMARY"):
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(f"- {text}\n")
    except OSError:
        pass  # A logging failure cannot turn a paid response into a retry.


def _ledger_key(day: str) -> str:
    return f"_workflow-state/market-views/deepseek-flash-v1/{day}.json"


def _update(client, bucket, day, ticket, amount, *, settle=False):
    """A failed/ambiguous conditional write never authorizes a POST."""
    key = _ledger_key(day)
    for attempt in range(10):
        ledger, condition = _read(client, bucket, key, day)
        pending = ledger["pending"]
        if settle:
            if amount > pending.pop(ticket):
                # Unexpected metering must close this day to new requests.
                ledger["settled"] = max(DAILY_LIMIT, ledger["settled"] + amount)
            else:
                ledger["settled"] += amount
        else:
            if ticket in pending or ledger["settled"] + sum(pending.values()) + amount > DAILY_LIMIT:
                if not day.startswith("acceptance-"):
                    _summary(day, "budget exhausted", ledger)
                raise MarketBudgetUnavailable("Market Views daily allowance unavailable")
            pending[ticket] = amount
        try:
            client.put_object(Bucket=bucket, Key=key, Body=json.dumps(ledger).encode(),
                              ContentType="application/json", CacheControl="private, no-store", **condition)
            return ledger
        except Exception as exc:
            response = getattr(exc, "response", {})
            if (response.get("ResponseMetadata", {}).get("HTTPStatusCode") not in {409, 412}
                    and response.get("Error", {}).get("Code") not in {"ConditionalRequestConflict", "PreconditionFailed"}):
                raise
            time.sleep(random.uniform(0.02, min(1, 0.05 * 2**attempt)))
    raise MarketBudgetUnavailable("Market Views daily ledger busy")


def check_ledger_storage() -> None:
    """Exercise the actual conditional-write path under a unique, non-date key."""
    client, bucket = build_r2_client(), r2_bucket()
    day = "acceptance-" + uuid4().hex
    key = _ledger_key(day)
    try:
        _update(client, bucket, day, "first", DAILY_LIMIT)
        _, stale = _read(client, bucket, key, day)
        try:
            _update(client, bucket, day, "second", 1)
        except MarketBudgetUnavailable as exc:
            if str(exc) != "Market Views daily allowance unavailable":
                raise
        else:
            raise RuntimeError("Expected the shared limit to reject a second reservation")
        _update(client, bucket, day, "first", 2, settle=True)
        try:
            client.put_object(Bucket=bucket, Key=key, Body=b"{}", **stale)
        except Exception as exc:
            if getattr(exc, "response", {}).get("ResponseMetadata", {}).get("HTTPStatusCode") != 412:
                raise
        else:
            raise RuntimeError("Ledger accepted a stale writer")
        result, _ = _read(client, bucket, key, day)
        if result != {"day": day, "settled": 2, "pending": {}}:
            raise RuntimeError("Ledger readback differs from settlement")
    finally:
        client.delete_object(Bucket=bucket, Key=key)
    print("Verified isolated R2 reservation, limit rejection, settlement and stale-write rejection. No model calls.")


def _receipt(response):
    """Ambiguous or missing usage consumes the entire original reservation."""
    if response is None or response.status_code != 200:
        return None
    usage = response.json().get("usage")
    if not isinstance(usage, dict):
        return None
    prompt, output = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if (type(prompt) is not int or prompt <= 0 or type(output) is not int or output <= 0
            or usage.get("total_tokens", prompt + output) != prompt + output):
        return None
    amount = prompt * INPUT_RATE + output * OUTPUT_RATE
    estimate = f"request ceiling ¥{amount / 1_000_000:.6f}"
    if "prompt_cache_hit_tokens" in usage or "prompt_cache_miss_tokens" in usage:
        peak = usage_cost_yuan(usage)
        estimate = f"request incl. cache · off-peak ¥{peak / 2:.6f} / peak ¥{peak:.6f}"
    return amount, estimate


def _account_error(response, error) -> bool:
    terminal = {"insufficient_balance", "authentication_failed"}
    if response.status_code in {401, 402, 403} or (error and error.category in terminal):
        return True
    # Some envelopes send the normalized category itself as the error code.
    if error is None and response.status_code == 200:
        return False
    try:
        detail = response.json().get("error")
    except (ValueError, AttributeError):
        return False
    if isinstance(detail, dict):
        return any(str(detail.get(field, "")).lower() in terminal for field in ("code", "type"))
    return str(detail).lower() in terminal


def budgeted_completion(*, payload: dict, timeout: int, label: str, usage_operation: str) -> requests.Response:
    """Reserve on the dispatch day and settle against that exact key, even after midnight."""
    if _account_paused.is_set():
        raise MarketBudgetUnavailable("Market Views account paused for this process")
    day = _beijing_day()
    if day <= CLOSED_THROUGH:
        _summary(day, "prior usage already above limit")
        raise MarketBudgetUnavailable("Market Views daily budget closed for prior usage")
    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not api_key:
        raise MarketBudgetUnavailable("Market Views API key unavailable")
    body, quote = _prepare(payload)
    ticket = uuid4().hex
    try:
        client, bucket = build_r2_client(), r2_bucket()
        reserved = _update(client, bucket, day, ticket, quote)
    except MarketBudgetUnavailable:
        raise
    except Exception:
        # The S3 client has already performed its transport retries. Subsequent
        # sections should not each wait on the same unreachable ledger.
        _account_paused.set()
        _summary(day, "reservation unavailable")
        raise MarketBudgetUnavailable("Market Views reservation unavailable") from None
    if _beijing_day() != day or _account_paused.is_set():
        # R2 contention may have taken us past midnight. Never spend a previous
        # day's authorization on a new day. Leave the old reservation in place.
        _summary(day, "day changed or account paused before submission", reserved)
        raise MarketBudgetUnavailable("Market Views authorization expired")
    response = error = None
    started = time.monotonic()
    try:
        with _main_thread_deadline(timeout):
            response = requests.post(ENDPOINT, headers={"Authorization": f"Bearer {api_key}"},
                                     json=body, timeout=timeout, allow_redirects=False)
        error = _completion_error(response)
        if _account_error(response, error):
            _account_paused.set()
        if error:
            raise error
        return response
    finally:
        record_attempt(request_id=ticket, operation=usage_operation, model=MODEL, attempt=1,
                       retry_attempt=1, model_switches=0, key_index=1, thinking_mode="disabled",
                       elapsed_ms=int((time.monotonic() - started) * 1000), response=response,
                       transport_error=response is None, response_error=error.category if error else None)
        try:
            receipt = _receipt(response) if error is None else None
            if receipt is None:
                _summary(day, "unconfirmed usage, reservation retained", reserved)
            else:
                amount, estimate = receipt
                ledger = _update(client, bucket, day, ticket, amount, settle=True)
                _summary(day, estimate, ledger)
        except Exception:
            # The pre-charge remains effective even if the receipt write is lost.
            _summary(day, "settlement unconfirmed", reserved)
