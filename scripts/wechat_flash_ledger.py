"""Reserve and settle the cost of each WeChat Flash request across hosted runners."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import random
import time
from uuid import uuid4

from private_workflow_handoff import build_r2_client, r2_bucket


SCALE = 1_000_000
LIMIT = 10 * SCALE


def micros(cost):
    value = Decimal(str(cost))
    if not value.is_finite() or value < 0:
        raise ValueError("Invalid Flash cost")
    return int((value * SCALE).to_integral_value(rounding=ROUND_CEILING))


def update(day, ticket, change):
    client, bucket = build_r2_client(), r2_bucket()
    key = "_workflow-state/wechat/flash-usage-v1/" + day + ".json"
    for attempt in range(12):
        try:
            obj = client.get_object(Bucket=bucket, Key=key)
            with obj["Body"] as stream:
                rows = json.load(stream)
            condition = {"IfMatch": obj["ETag"]}
        except Exception as exc:
            if getattr(exc, "response", {}).get("Error", {}).get("Code") not in {"NoSuchKey", "NotFound", "404"}:
                raise
            rows, condition = {}, {"IfNoneMatch": "*"}
        if not change(rows, ticket):
            return
        try:
            client.put_object(Bucket=bucket, Key=key, Body=json.dumps(rows, separators=(",", ":")).encode(),
                              ContentType="application/json", **condition)
            return
        except Exception as exc:
            response = getattr(exc, "response", {})
            if (response.get("ResponseMetadata", {}).get("HTTPStatusCode") not in {409, 412}
                    and response.get("Error", {}).get("Code") not in {"PreconditionFailed", "ConditionalRequestConflict"}):
                raise  # No paid call on unknown reservation outcome. Any committed reservation still counts.
            time.sleep(random.uniform(0.04, min(1.5, 0.1 * 2**attempt)))
    raise RuntimeError("WeChat daily budget reservation remained busy")


def reserve(key, max_cost, *, source_id=None):
    amount = micros(max_cost)
    if not 0 < amount <= SCALE // 10:
        raise ValueError("WeChat writing requires a per-article limit of at most 0.10 CNY")
    day = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    ticket = uuid4().hex
    ref = hashlib.sha256(str(source_id or key).encode()).hexdigest()

    def claim(rows, ident):
        if ident in rows:
            return False
        if sum(row["micros"] for row in rows.values()) + amount > LIMIT:
            raise RuntimeError("WeChat Flash daily budget of 10 CNY reached")
        rows[ident] = {"source": ref, "micros": amount, "settled": False}
        return True

    update(day, ticket, claim)
    return day, ticket


def settle(reservation, actual_cost):
    amount = micros(actual_cost)

    def finish(rows, ident):
        row = rows[ident]
        if row["settled"]:
            if row["micros"] != amount:
                raise ValueError("Conflicting WeChat cost receipt")
            return False
        row.update(micros=amount, settled=True)
        return True

    update(*reservation, finish)
