#!/usr/bin/env python3
"""Prepare Buffer expiry reminders using only a Shanghai calendar date."""

from __future__ import annotations

import os
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo


SHANGHAI = ZoneInfo("Asia/Shanghai")
EXPIRY_VARIABLE = "BUFFER_API_KEY_EXPIRES_AT"


def check_expiry(value: str, *, now: datetime) -> dict[str, str]:
    today = now.astimezone(SHANGHAI).date()
    value = value.strip()
    try:
        expiry = date.fromisoformat(value)
        if expiry.isoformat() != value:
            raise ValueError("expected YYYY-MM-DD")
    except ValueError:
        # Never echo a malformed variable into email, logs or GitHub outputs.
        return {
            "stage": "expiry_unknown",
            "should_alert": "true",
            "severity": "warning",
            "dedupe_key": "buffer-api-key:expiry_unknown",
            "subject": "[Portal Operations] 请核对 Buffer API 密钥到期日",
            "text": f"无法确定 Buffer API 密钥的到期日。请在 GitHub Actions Variables 中将 {EXPIRY_VARIABLE} 设为北京时间日期（YYYY-MM-DD）。",
        }

    days = (expiry - today).days
    if days > 14:
        return {"stage": "healthy", "should_alert": "false", "expiry": value, "days": str(days)}
    if days <= 0:
        stage = "expiry_reached"
        status = "预计今天到期" if days == 0 else "已过预计到期日"
    else:
        stage = "expiring_3d" if days <= 3 else "expiring_14d"
        status = f"预计还有 {days} 天到期"
    return {
        "stage": stage,
        "should_alert": "true",
        "expiry": value,
        "days": str(days),
        "severity": "warning" if stage == "expiring_14d" else "critical",
        "dedupe_key": f"buffer-api-key:{value}:{stage}",
        "subject": f"[Portal Operations] Buffer API 密钥{status}",
        "text": (
            f"用于微信文章海外分发的 Buffer API 密钥预计于北京时间 {value} 到期。"
            "请在 Buffer 生成新密钥，在 GitHub 仓库的 Settings → Secrets and variables → Actions 中"
            f"更新 Secret BUFFER_API_KEY，并将 Variable {EXPIRY_VARIABLE} 更新为新的到期日（YYYY-MM-DD）。"
        ),
    }


def monitor(env, now):
    if env.get("BUFFER_PROFILE") != "auxiliary":
        return check_expiry(env.get(EXPIRY_VARIABLE, ""), now=now)
    result = check_expiry(env.get("BUFFER_AUX_API_KEY_EXPIRES_AT", ""), now=now)
    if result["should_alert"] == "true":
        result["dedupe_key"] = "aux-" + result["dedupe_key"]
        result["subject"] += " (auxiliary)"
        result["text"] = result["text"].replace("BUFFER_API_KEY", "BUFFER_AUX_API_KEY")
    return result


def hosted_review(env, now, *, notify=False):
    # Expose only stage and gate to the runner. Recreate private alert data inside
    # the authorized notification step, without passing it via job outputs.
    result = monitor({
        "BUFFER_PROFILE": env["REVIEW_PROFILE"],
        EXPIRY_VARIABLE: env.get("PRIMARY_DATE", ""),
        "BUFFER_AUX_API_KEY_EXPIRES_AT": env.get("SECONDARY_DATE", ""),
    }, now)
    if not notify:
        for field in ("stage", "should_alert"):
            print(f"{field}={result[field]}")
        return
    if result["should_alert"] != "true":
        return
    from send_portal_ops_alert import DEFAULT_WORKER_BASE_URL, send_alert
    send_alert(worker_base_url=env.get("PORTAL_WORKER_URL", DEFAULT_WORKER_BASE_URL),
               signing_key=env.get("OPS_ALERT_SIGNING_KEY", "").strip(),
               subject=result["subject"], text=result["text"],
               dedupe_key=result["dedupe_key"], dedupe_hours=168, severity=result["severity"])
    print("Notification processed.")


if __name__ == "__main__":
    try:
        hosted_review(os.environ, datetime.now(SHANGHAI), notify=sys.argv[1:] == ["--notify"])
    except Exception as error:
        raise SystemExit(f"Review failed ({type(error).__name__})") from None
