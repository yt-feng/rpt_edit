"""Validate the public domain feeds locally. Only --upload-r2 publishes the result."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import time

import requests
from publicsuffixlist import PublicSuffixList

from r2_transport import install_r2_retry_handler, read_r2_bytes

KEY = "_account/disposable-domains/v1/domains.txt"
MAX_BYTES = 4 * 1024 * 1024
MIN_DOMAINS = 12_000
REQUIRED = {"mailinator.com", "temp-mail.org", "yopmail.com"}
FEEDS = {
    "FakeFilter": ("https://raw.githubusercontent.com/7c/fakefilter/main/txt/data.txt", 3_500, REQUIRED),
    "CC0": ("https://raw.githubusercontent.com/disposable-email-domains/disposable-email-domains/"
            "main/disposable_email_blocklist.conf", 10_000, REQUIRED | {"10minutemail.com", "mail.tm"}),
}
PROTECTED_PATH = Path(__file__).resolve().parents[1] / "workers/portal-suite-worker/src/signup-protected-domains.json"
PROTECTED = set(json.loads(PROTECTED_PATH.read_text(encoding="utf-8")))
# The CC0 feed already lists this regular email subdomain. Reject any new conflicts.
KNOWN_CONFLICTS = {"agent.qq.com"}
INSTITUTION_SUFFIXES = (".edu", ".ac.uk", ".edu.cn", ".edu.hk", ".gov", ".gov.uk", ".gov.cn")
DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,63}|xn--[a-z0-9-]{1,58}[a-z0-9])")


def download(url: str) -> bytes:
    for attempt in range(3):
        try:
            with requests.get(url, stream=True, timeout=(10, 30), allow_redirects=False,
                              headers={"Accept-Encoding": "identity"}) as response:
                response.raise_for_status()
                if response.status_code != 200:
                    raise ValueError("Unexpected feed status")
                data = bytearray()
                for chunk in response.iter_content(65536):
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ValueError("Oversized feed")
                length = int(response.headers.get("Content-Length", len(data)))
                if not response.headers.get("Content-Encoding") and length != len(data):
                    raise requests.RequestException("Incomplete feed")
                return bytes(data)
        except requests.RequestException:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def build_snapshot() -> bytes:
    domains = set()
    for name, (url, minimum, required) in FEEDS.items():
        lines = download(url).decode("utf-8").splitlines()
        if name == "FakeFilter":
            lines = [d for d in lines if d and not d.startswith("#")]
        if any(len(d) > 253 or not DOMAIN.fullmatch(d) for d in lines):
            raise ValueError(f"{name}: malformed domain")
        entries = set(lines)
        if len(entries) < minimum or not required <= entries:
            raise ValueError(f"{name}: incomplete feed")
        domains.update(entries)

    # The bundled PSL includes shared private suffixes such as ddns.net.
    psl = PublicSuffixList(only_icann=False, accept_unknown=False)
    result = []
    for domain in sorted(domains):
        if domain in KNOWN_CONFLICTS or domain.endswith(INSTITUTION_SUFFIXES) or not psl.privatesuffix(domain):
            continue
        labels = domain.split(".")
        if any(".".join(labels[i:]) in PROTECTED for i in range(len(labels) - 1)):
            raise ValueError("New conflict with a protected email provider")
        result.append(domain)
    data = ("\n".join(result) + "\n").encode("ascii")
    if len(result) < MIN_DOMAINS or len(data) > MAX_BYTES:
        raise ValueError("Unexpected snapshot size")
    return data


def publish(client, bucket: str, snapshot: bytes) -> str:
    def read() -> bytes:
        return read_r2_bytes(client, bucket, KEY, maximum=MAX_BYTES, require_content_length=True)

    def put(data: bytes) -> None:
        client.put_object(Bucket=bucket, Key=KEY, Body=data, ContentType="text/plain; charset=us-ascii",
                          CacheControl="no-store", ContentMD5=base64.b64encode(hashlib.md5(data).digest()).decode())

    try:
        previous = read()
    except client.exceptions.NoSuchKey:
        previous = None
    if previous == snapshot:
        return "unchanged"
    if previous and snapshot.count(b"\n") < previous.count(b"\n") * 0.9:
        raise ValueError("Unexpected drop in domain count")
    # One atomic PUT after both sources validate. Never clear the live key first.
    put(snapshot)
    try:
        if read() != snapshot:
            raise ValueError("R2 readback mismatch")
    except Exception:
        if previous:
            put(previous)
        raise
    return "verified"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--upload-r2", action="store_true")
    mode.add_argument("--write-fallback", action="store_true", help="Refresh the local bundled Worker snapshot")
    args = parser.parse_args()
    snapshot = build_snapshot()
    status = "validated"
    if args.write_fallback:
        path = PROTECTED_PATH.with_name("disposable-domain-fallback.json")
        path.write_text(json.dumps(snapshot.decode("ascii").splitlines(), indent=2) + "\n", encoding="utf-8")
        status = "bundled"
    if args.upload_r2:
        import boto3
        from botocore.config import Config

        client = boto3.client(
            "s3", endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"], aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            region_name="auto", config=Config(connect_timeout=10, read_timeout=30,
                                             request_checksum_calculation="when_required",
                                             retries={"mode": "standard", "total_max_attempts": 3}),
        )
        status = publish(install_r2_retry_handler(client), os.environ["R2_BUCKET"], snapshot)
    print(json.dumps({"status": status, "domains": snapshot.count(b"\n"), "bytes": len(snapshot)}))


if __name__ == "__main__":
    main()
