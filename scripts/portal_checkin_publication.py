"""Decide whether published locale UI and terms can be retained for this release."""
import argparse
from pathlib import Path
import re

LOCALES = ("ko", "ja", "ar")
RETIRED_UI = (b"/rewards", b"accountReward", b"focusRewards", b"refreshRewards", b"checked_in_today",
              b"daily-goal-button", b"account-rewards", b"reward_checkin", b"reward_claim", b'"checkin"',
              "签到".encode())
# Locale reuse and UI hotfixes keep translated app bundles. A release without
# the verified-session loader cannot gain it until the full builder runs.
LOADER_MARKERS = (
    b"/api/daily-checkin.js", b"initDailyCheckin(workerUrl);",
    b"verifiedAuthUser?.features?.daily_checkin === true", b"verifiedAuthToken === session.token",
)
REVISION = re.compile(rb'\bdata-policy-revision=["\'](\d{4}-\d{2}-\d{2})["\']')


def checkin_loader_current(app):
    return (all(marker in app for marker in LOADER_MARKERS)
            and not any(marker in app for marker in RETIRED_UI))


def revision(body):
    match = REVISION.search(body)
    return match[1] if match else None


def outdated(read, expected_terms, prefixes):
    expected = revision(expected_terms)
    if not expected:
        raise ValueError("Source Terms must identify its current policy revision")
    for prefix in prefixes:
        terms = read(prefix + "terms.html")
        if not terms or revision(terms) != expected or b"check-in" in terms.lower():
            return True
        if not checkin_loader_current(read(prefix + "assets/app.js") or b""):
            return True
        for name in ("assets/analytics.js", "assets/styles.css"):
            body = read(prefix + name)
            if not body or any(marker in body for marker in RETIRED_UI):
                return True
        if not prefix:
            activity = read("activity.html") or b""
            if any(marker in activity for marker in RETIRED_UI):
                return True
    return False


def active_locales_need_rebuild(client, bucket, prefix, files, expected_terms):
    from verify_prepared_static_slot import read_verified_candidate_body

    def read(relative):
        if relative not in files:
            return None
        return read_verified_candidate_body(client, bucket, prefix + relative, files[relative], maximum=16*1024*1024)
    return outdated(read, expected_terms, (locale + "/" for locale in LOCALES))


def verify_candidate(root, expected_terms):
    def read(relative):
        path = root / relative
        return path.read_bytes() if path.is_file() else None
    prefixes = [""]
    if (root / "data/i18n/manifest.json").is_file():
        prefixes.extend(locale + "/" for locale in LOCALES)
    if outdated(read, expected_terms, prefixes):
        raise ValueError("Candidate has an outdated check-in loader, legacy controls or outdated Terms; rebuild the catalog and locales")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--terms", required=True, type=Path)
    args = parser.parse_args()
    verify_candidate(args.root, args.terms.read_bytes())
