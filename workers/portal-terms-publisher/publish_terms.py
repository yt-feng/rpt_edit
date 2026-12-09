"""Publish updated legal pages and discovery files during an active archive rebuild."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import sys

import requests

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(HERE.parent / "publisher-privacy-gate" / "tools")]
from deploy_publisher_privacy_gate import ORIGIN_SERVICE, Stop, gate_settings, request, require, site_host
from portal_terms_hotfix import apply_terms

OWNER = "portal-legal-publication-v1"
REVISION = "2026-12-09"
LOCALES = {"": "en", "ko": "ko", "ja": "ja", "ar": "ar"}
TERM_PATHS = {f"/{loc + '/' if loc else ''}terms.html": loc for loc in LOCALES}
DISCOVERY_PATHS = ("/llms.txt", "/llms-full.txt")
HUB = "/reports/institutions/jefferies/"
SECURITY_HEADERS = (
    "Content-Security-Policy", "Content-Security-Policy-Report-Only",
    "Referrer-Policy", "X-Frame-Options", "X-Content-Type-Options",
    "Permissions-Policy", "Strict-Transport-Security",
)


def public_get(origin, path):
    # Fixed same-site paths only. Never send Cloudflare credentials to the site.
    with requests.get(origin + path, timeout=(8, 30), allow_redirects=False, stream=True) as response:
        require(response.status_code == 200, "A current public file is unavailable")
        chunks = []
        size = 0
        for chunk in response.iter_content(65536):
            size += len(chunk)
            require(size <= 2 * 1024 * 1024, "Public input exceeded its size limit")
            chunks.append(chunk)
        return b"".join(chunks), response.headers.copy()


def state(origin):
    doc = json.loads(public_get(origin, "/.well-known/edge-state")[0])
    release, tree = doc.get("release_id", ""), doc.get("tree_sha256", "")
    require(doc.get("schema_version") == 1 and re.fullmatch(r"[a-f0-9]{32}", release)
            and re.fullmatch(r"[a-f0-9]{64}", tree), "Invalid static release identity")
    return release, tree


def remove_retired_links(path, raw, origin):
    target = origin + HUB
    text = raw.decode()
    if path == "/llms.txt":
        cleaned = "".join(line for line in text.splitlines(keepends=True) if target not in line)
    else:
        sections = re.split(r"(?=^## )", text, flags=re.M)
        cleaned = "".join(section for section in sections if target not in section)
    require(cleaned.strip() and target not in cleaned, "Could not clean the retired publisher discovery link")
    return cleaned


def stage(origin):
    release, tree = state(origin)
    terms = (ROOT / "portal_suite" / "site_src" / "terms.html").read_bytes()
    paths = [*TERM_PATHS, *DISCOVERY_PATHS]
    with ThreadPoolExecutor(max_workers=4) as pool:
        inputs = list(pool.map(lambda path: public_get(origin, path), paths))
    files = {}
    for path, (body, previous_headers) in zip(paths, inputs, strict=True):
        headers = {name: previous_headers[name] for name in SECURITY_HEADERS if name in previous_headers}
        if path in TERM_PATHS:
            loc = TERM_PATHS[path]
            text = apply_terms(body, terms, loc).decode()
            require(f'data-policy-revision="{REVISION}"' in text
                    and all(f'id="{section}"' in text for section in
                            ("information-aggregation", "ai-analysis", "sources-and-access")),
                    "A public Terms page is missing its revised content")
            headers.update({"Content-Type": "text/html; charset=utf-8", "Content-Language": LOCALES[loc]})
        else:
            text = remove_retired_links(path, body, origin)
            headers["Content-Type"] = "text/plain; charset=utf-8"
        files[path] = {"text": text, "headers": headers}
    require((release, tree) == state(origin), "Current static release changed while preparing the pages")
    return {"release": release, "tree": tree, "files": files}


def service_name(host):
    return "svc-" + hashlib.sha256(f"{OWNER}/{host}".encode()).hexdigest()[:16]


def owns(settings, host):
    by_name = {binding["name"]: binding for binding in settings["bindings"]}
    return (by_name.get("POLICY_OWNER", {}).get("text") == OWNER
            and by_name.get("SITE_HOST", {}).get("text") == host
            and by_name.get("ORIGIN", {}).get("service") == ORIGIN_SERVICE)


def deploy(host, terms):
    account = os.environ["CLOUDFLARE_ACCOUNT_ID"]
    require(re.fullmatch(r"[a-f0-9]{32}", account), "Invalid account identifier")
    name = service_name(host)
    script = f"/accounts/{account}/workers/scripts/{name}"
    existing = gate_settings(account, name)
    require(existing is None or owns(existing, host), "The Terms Worker name is already in use")
    require(state("https://" + host) == (terms["release"], terms["tree"]), "The public release has already changed")
    template = (HERE / "index.mjs").read_text()
    marker = "/*__TERMS_PUBLICATION__*/ null"
    require(template.count(marker) == 1, "Unexpected Terms Worker source")
    source = template.replace(marker, json.dumps(terms, ensure_ascii=True))
    require(len(source) < 1000000, "The Terms publication package exceeded its size limit")
    metadata = {
        "main_module": "index.mjs",
        "compatibility_date": "2026-10-04",
        "bindings": [
            {"name": "SITE_HOST", "type": "plain_text", "text": host},
            {"name": "POLICY_OWNER", "type": "plain_text", "text": OWNER},
            {"name": "ORIGIN", "type": "service", "service": ORIGIN_SERVICE},
        ],
    }
    request("PUT", script, stage="terms_module_upload", files={
        "metadata": (None, json.dumps(metadata), "application/json"),
        "index.mjs": ("index.mjs", source, "application/javascript+module"),
    })
    request("POST", script + "/subdomain", stage="terms_previews_disable", json={"enabled": False, "previews_enabled": False})
    subdomain = request("GET", script + "/subdomain", stage="terms_previews_verify")
    settings = request("GET", script + "/settings", stage="terms_settings_verify")
    require(owns(settings, host) and subdomain.get("enabled") is False and subdomain.get("previews_enabled") is False,
            "Could not verify the Terms Worker settings")
    print(f"Terms Worker {name} is ready for the four Terms routes and the discovery route.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-origin", help="Prepare and validate the public files, without any Cloudflare change")
    args = parser.parse_args()
    try:
        host = site_host(args.check_origin or os.environ["PORTAL_SITE_URL"])
        terms = stage("https://" + host)
        print("Four Terms pages and two public discovery files verified.")
        if not args.check_origin:
            deploy(host, terms)
    except (Stop, ValueError, KeyError, requests.RequestException) as error:
        print(f"Terms publication could not finish ({type(error).__name__}).", file=sys.stderr)
        if isinstance(error, Stop):
            print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
