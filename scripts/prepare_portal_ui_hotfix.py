#!/usr/bin/env python3
"""Prepare a UI-only inactive slot from an exact active release, without cutover.

The caller must hold portal-production-release throughout preparation and
cutover. Public catalogs and private English content retain their published bytes.
An older Worker catalog is projected onto the current publisher retirement policy.
Only reviewed UI assets, page asset versions, the Terms policy and its sitemap
dates, analytics fixes, bound locale descriptors and approved English previews change.
"""
from __future__ import annotations

from portal_report_visibility import filtered_runtime_inputs, retired_report_ids, retirement_floor
import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable

import publish_static_slot as publish
import portal_english_publication as english
from check_portal_app_budget import check_budget
from portal_extended_r2 import R2Store
from portal_english_ui import PUBLIC_ASSET_NAMES, account_session_key, bind_account_session, detail, homepage
from portal_locale_manifest import (
    FALLBACK_SHARD_DIRECTORY, MAX_LOCALE_MANIFEST_BYTES, locale_manifest_shard_descriptors,
    parse_locale_manifest, validate_translation_resolution,
)
from resume_portal_locale_candidate import live_state, read_pinned_manifest
from verify_prepared_static_slot import read_json_object, read_verified_candidate_body, static_tree_sha256
import verify_portal_locale_routes as locale_routes
import portal_terms_hotfix as terms
from portal_research_home import patch_home, restore_locale_home_metadata
from portal_home_landing import institution_slugs, patch_institution_footer
from portal_extended_locales import ORIGIN
from portal_locale_home_sitemap import LOCALE_HOMES, add_locale_homepages
from verify_portal_market_discovery import market_discovery_pins
from portal_checkin_publication import checkin_loader_current

ADDED_ASSETS = frozenset(('admin-report-refresh.js', 'admin-users.js', 'fxbaogao-search.js', 'member-reports.js',
                          'home-mode.js', 'guest-research-home.css', 'guest-research-home.js'))
ASSETS = ADDED_ASSETS | frozenset(('app.js', 'account-services.js', 'newsfeed-app.js', 'styles.css', 'analytics.js', 'course-full.js', 'site-feedback.js', 'report-discussion.js', 'english-commentary.js', 'site-runtime.js', 'charts.js', 'report-chat.js', 'report-research-export.js', 'download-invitation.js'))
MAX_ASSET_BYTES = 2 * 1024 * 1024
MAX_HTML_BYTES = 8 * 1024 * 1024
WORKERS = 8
CONTRIBUTOR_SCRIPT = b'<script defer src="/api/report-contributor-client.js?v=1"></script>'
REPORT_DETAIL_PAGE = re.compile(r'(?:(?:[a-z]{2,3}(?:-[A-Za-z]{2,4})?)/)?reports/[a-f0-9]{16,64}\.html')
REPORT_SHELL = re.compile(r'(?:(?:ko|ja|ar)/)?(?:doc|report)\.html')
ANALYTICS_ROOT_PAGES = frozenset(('developer-api.html', 'activity.html'))
ACTIVITY_OPTIONS_BEFORE = '''
            <option value="">全部事件</option>
            <option value="page_view">页面访问</option>
            <option value="search">搜索</option>
            <option value="report_chat">研究问答（服务端）</option>
            <option value="report_chat_interaction">研究问答（交互）</option>
            <option value="course_material_request">KC桌面学堂索取</option>
            <option value="report_open">打开报告</option>
            <option value="download_attempt">尝试下载</option>
            <option value="download_success">下载成功</option>
            <option value="download_error">下载失败</option>
            <option value="download_pending">等待报告</option>
            <option value="delivery_link_generate">生成发货链接</option>
            <option value="account_auth">账号操作</option>
            <option value="admin_user_update">用户权限操作</option>
            <option value="daily_file_download">每日文件下载</option>
          '''
ACTIVITY_OPTIONS_AFTER = ACTIVITY_OPTIONS_BEFORE.replace(
    '<option value="report_open">打开报告</option>',
    '<option value="report_open">打开报告</option>\n'
    '            <option value="report_text_view">查看报告文本</option>',
).replace(
    '<option value="account_auth">账号操作</option>',
    '<option value="account_auth">账号操作</option>\n'
    '            <option value="membership_request">会员与权限申请</option>\n'
    '            <option value="report_request">报告申请</option>\n'
    '            <option value="newsfeed_interaction">Newsfeed 交互</option>\n'
    '            <option value="newsfeed_topic_request">Newsfeed 话题申请</option>\n'
    '            <option value="journey_interaction">阅读与表单交互</option>\n'
    '            <option value="form_confirmation">表单邮件确认</option>',
)
ACTIVITY_OPTIONS_WITH_REWARDS = ACTIVITY_OPTIONS_AFTER.replace(
    '<option value="form_confirmation">表单邮件确认</option>',
    '<option value="form_confirmation">表单邮件确认</option>\n'
    '            <option value="reward_checkin">签到奖励</option>\n'
    '            <option value="reward_claim">领取奖励</option>',
)


def require(condition: Any, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def identity(value: dict[str, Any]) -> dict[str, str]:
    result = {key: value.get(key, '') for key in ('slot', 'release_id', 'tree_sha256')}
    publish.validate_slot(result['slot']); publish.validate_release(result['release_id'])
    require(publish.SHA256_PATTERN.fullmatch(result['tree_sha256']), 'Active tree identity is invalid')
    return result


def descriptor_with_body(descriptor: dict[str, Any], body: bytes) -> dict[str, Any]:
    return {**descriptor, 'size': len(body), 'sha256': hashlib.sha256(body).hexdigest()}


def metadata_matches(metadata: dict[str, Any], descriptor: dict[str, Any], release: str = '') -> bool:
    return (metadata.get('ContentLength') == descriptor['size']
            and (metadata.get('Metadata') or {}).get('sha256') == descriptor['sha256']
            and metadata.get('ContentType', '').lower() == descriptor['content_type'].lower()
            and metadata.get('CacheControl', '').lower() == descriptor['cache_control'].lower()
            and metadata.get('ContentEncoding', '') == descriptor.get('content_encoding', '')
            and (not release or (metadata.get('Metadata') or {}).get('release-id') == release))


def optional_head(client: Any, bucket: str, key: str) -> dict[str, Any] | None:
    try:
        return publish.head_object_with_retry(client, bucket, key)
    except Exception as error:
        if isinstance(error, KeyError) or publish.upload_error_code(error) in {'404', 'nosuchkey', 'notfound'}:
            return None
        raise


def source_head(client: Any, bucket: str, key: str, descriptor: dict[str, Any], release: str = '') -> dict[str, Any]:
    metadata = publish.head_object_with_retry(client, bucket, key)
    require(metadata_matches(metadata, descriptor, release), 'Pinned source object metadata differs')
    etag = metadata.get('ETag')
    require(isinstance(etag, str) and 0 < len(etag) <= 200 and not any(ord(c) < 32 for c in etag), 'Pinned source ETag is missing or invalid')
    require(0 <= descriptor['size'] <= 5 * 1024**3, 'Pinned object exceeds single-copy size bound')
    return metadata


def copy_verified(client: Any, bucket: str, source: str, target: str, descriptor: dict[str, Any], *, source_release: str = '', target_release: str = '', retry_sleep: Callable[[float], None] = time.sleep) -> str:
    current = optional_head(client, bucket, target)
    if current and metadata_matches(current, descriptor, target_release):
        # The destination already matches the pinned candidate descriptor.
        # Source validation is needed only when an object must be copied.
        return 'reused'
    if target_release:
        require(current is None, 'Immutable runtime object already exists with different metadata')
    source_metadata = source_head(client, bucket, source, descriptor, source_release)
    args = dict(Bucket=bucket, Key=target, CopySource={'Bucket': bucket, 'Key': source}, CopySourceIfMatch=source_metadata['ETag'], MetadataDirective='COPY')
    if target_release:
        args.update(publish.upload_extra_args(descriptor), MetadataDirective='REPLACE')
        args['Metadata']['release-id'] = target_release
    for attempt in range(len(publish.UPLOAD_RETRY_DELAYS_SECONDS) + 1):
        try:
            client.copy_object(**args)
            break
        except Exception as error:
            # Deterministic destination: verify an ambiguous response before
            # retrying the same conditional copy; never copy a changed source.
            current = optional_head(client, bucket, target)
            if current and metadata_matches(current, descriptor, target_release):
                return 'copied'
            if publish.upload_error_code(error) not in publish.RETRYABLE_HEAD_ERROR_CODES or attempt == len(publish.UPLOAD_RETRY_DELAYS_SECONDS):
                raise
            retry_sleep(publish.UPLOAD_RETRY_DELAYS_SECONDS[attempt])
    require(metadata_matches(publish.head_object_with_retry(client, bucket, target), descriptor, target_release), 'Copied object failed metadata readback')
    return 'copied'


def include_contributor_script(body: bytes) -> bytes:
    if CONTRIBUTOR_SCRIPT in body:
        require(body.count(CONTRIBUTOR_SCRIPT) == 1, 'Duplicate report contributor client')
        return body
    require(b'/api/report-contributor-client.js' not in body and body.count(b'</head>') == 1,
            'Unexpected report detail shell')
    return body.replace(b'</head>', CONTRIBUTOR_SCRIPT + b'</head>', 1)


def root_html_versions(body: bytes, files: dict[str, dict[str, Any]], *, locale: str = '', require_locale_app: bool = True) -> bytes:
    """Version approved scripts and stylesheets, preserving other HTML bytes."""
    source = body.decode('utf-8'); offsets = [0]
    for line in source.splitlines(keepends=True): offsets.append(offsets[-1] + len(line))
    replacements = []
    locale_apps = []
    attribute = re.compile(r"\s+([A-Za-z_:][-\w:.]*)(?:\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+)))?")
    class Scripts(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attr_name = 'src' if tag == 'script' else 'href' if tag == 'link' and 'stylesheet' in (dict(attrs).get('rel') or '').lower().split() else ''
            if not attr_name: return
            raw = self.get_starttag_text(); line, column = self.getpos(); start = offsets[line - 1] + column
            require(sum(name == attr_name for name, _ in attrs) <= 1, 'Ambiguous UI asset attributes')
            for match in attribute.finditer(raw):
                if match[1].lower() != attr_name: continue
                group = next((number for number in (2, 3, 4) if match[number] is not None), None)
                if group is None: continue
                value = match[group]
                path = re.fullmatch(r'(?:/|\./)?assets/([a-z0-9_.-]+\.(?:js|css))(?:\?v=[a-zA-Z0-9_.-]+)?', value)
                if locale:
                    names = r'(?:app|analytics)\.js' if tag == 'script' else r'styles\.css'
                    path = re.fullmatch(rf'(?:/{locale}/|(?:\./)?)assets/({names})(?:\?v=[a-zA-Z0-9_.-]+)?', value)
                    if path and path[1] == 'app.js':
                        locale_apps.append(value)
                if path and path[1] in ASSETS:
                    relative = (locale + '/' if locale else '') + 'assets/' + path[1]
                    replacement = value.split('?', 1)[0] + '?v=' + files[relative]['sha256'][:12]
                    replacements.append((start + match.start(group), start + match.end(group), replacement))
        handle_startendtag = handle_starttag
    parser = Scripts(convert_charrefs=False); parser.feed(source); parser.close()
    if locale and require_locale_app:
        require(len(locale_apps) == 1, 'Expected one localized homepage app reference')
    for start, end, replacement in reversed(replacements): source = source[:start] + replacement + source[end:]
    return source.encode('utf-8')


def root_html_analytics_patch(relative: str, body: bytes) -> bytes:
    """Apply only the two approved analytics edits to verified live HTML bytes."""
    if relative not in ANALYTICS_ROOT_PAGES:
        return body
    source = body.decode('utf-8'); offsets = [0]
    for line in source.splitlines(keepends=True): offsets.append(offsets[-1] + len(line))
    bodies = []; selects = []; active_select = None
    attribute = re.compile(r"\s+([A-Za-z_:][-\w:.]*)(?:\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+)))?")

    class Targets(HTMLParser):
        def position(self):
            line, column = self.getpos()
            return offsets[line - 1] + column

        def handle_starttag(self, tag, attrs):
            nonlocal active_select
            raw = self.get_starttag_text(); start = self.position()
            if tag == 'body': bodies.append((start, raw, attrs))
            if tag == 'select' and active_select is not None:
                raise RuntimeError('Unexpected nested analytics event select')
            if any(name == 'id' and value == 'analyticsHistoryType' for name, value in attrs):
                require(tag == 'select' and sum(name == 'id' for name, _ in attrs) == 1,
                        'Ambiguous analytics event select')
                active_select = start + len(raw)

        def handle_endtag(self, tag):
            nonlocal active_select
            if tag == 'select' and active_select is not None:
                selects.append((active_select, self.position()))
                active_select = None

        def handle_startendtag(self, tag, attrs):
            require(tag not in {'body', 'select'}, 'Unexpected self-closing analytics HTML target')

    parser = Targets(convert_charrefs=False); parser.feed(source); parser.close()
    expected_page = 'developer-api' if relative == 'developer-api.html' else 'activity'
    require(len(bodies) == 1, 'Expected one analytics page body')
    start, raw, attrs = bodies[0]
    require(sum(name == 'data-page' for name, _ in attrs) == 1 and dict(attrs).get('data-page') == expected_page,
            'Unexpected analytics page identity')
    if relative == 'developer-api.html':
        flags = [value for name, value in attrs if name == 'data-analytics-auto']
        require(len(flags) <= 1 and (not flags or flags == ['manual']), 'Unexpected analytics automatic pageview flag')
        if not flags: return body
        matches = [match for match in attribute.finditer(raw) if match[1].lower() == 'data-analytics-auto']
        require(len(matches) == 1, 'Ambiguous analytics automatic pageview flag')
        match = matches[0]
        require(next((match[index] for index in (2, 3, 4) if match[index] is not None), '') == 'manual',
                'Unexpected analytics automatic pageview encoding')
        return (source[:start + match.start()] + source[start + match.end():]).encode('utf-8')
    require(active_select is None and len(selects) == 1, 'Expected one complete analytics event select')
    start, end = selects[0]
    options = source[start:end]
    require(options in {ACTIVITY_OPTIONS_BEFORE, ACTIVITY_OPTIONS_WITH_REWARDS, ACTIVITY_OPTIONS_AFTER}, 'Unexpected analytics event options; live HTML retained')
    if options == ACTIVITY_OPTIONS_AFTER: return body
    return (source[:start] + ACTIVITY_OPTIONS_AFTER + source[end:]).encode('utf-8')


def retire_public_locale_search(app: bytes) -> bytes:
    """Remove the earlier public search registration from retained translated apps."""
    if b'runFxbaogaoSearch' not in app:
        return app
    registration = b'runRemoteSearchWithDeadline("fxbaogao", query, generation, runFxbaogaoSearch),'
    if not re.search(rb'^ +' + re.escape(registration) + rb'$', app, re.M) and b'f_report_search' in app:
        return app
    require(app.count(registration) == 1, 'Unrecognized localized search registration')
    # Only the old release had an unconditional registration. Its translated
    # strings vary by locale, but its declaration and control flow are fixed.
    retired, functions = re.subn(rb'^    async function runFxbaogaoSearch\(query, signal, generation\) \{\n'
                                 rb'(?:(?: {6}[^\n]*)?\n)*    \}\n\n(?=    async function runAuthoritySearch\()', b'', app, flags=re.M)
    lines = rb'^ +(?:let fxbaogao;|fxbaogao: [^\n]+,|if \(fxbaogao\) fxbaogao\.reset\(\);|searchResultCounts\.fxbaogao = 0;|' + re.escape(registration) + rb')\n'
    retired, registrations = re.subn(lines, b'', retired, flags=re.M)
    require(functions == 1 and registrations == 8 and b'fxbaogao' not in retired.lower(),
            'Unrecognized public locale search app; existing locale bytes retained')
    return retired


def patch_locale_asset_descriptors(client: Any, bucket: str, active: dict[str, str],
                                   old: dict[str, dict[str, Any]], files: dict[str, dict[str, Any]]) -> bytes | None:
    """Rebind only changed asset references; retain the original provenance encoding."""
    relative = 'data/i18n/manifest.json'
    if relative not in old:
        return None
    prefix = publish.slot_prefix(active['slot'])
    raw = read_verified_candidate_body(client, bucket, prefix + relative, old[relative], maximum=MAX_LOCALE_MANIFEST_BYTES)

    def matches(row: dict[str, Any], inventory: dict[str, dict[str, Any]]) -> bool:
        descriptor = inventory.get(row['path'])
        return bool(descriptor and type(row.get('byte_size')) is int
                    and row['byte_size'] == descriptor['size'] and row.get('sha256') == descriptor['sha256'])

    def checked(body: bytes, inventory: dict[str, dict[str, Any]]) -> dict[str, Any]:
        def shard(row: dict[str, Any]) -> bytes:
            require(matches(row, inventory), 'Locale source shard differs from pinned static manifest: ' + row['path'])
            return read_verified_candidate_body(client, bucket, prefix + row['path'], old[row['path']], maximum=MAX_LOCALE_MANIFEST_BYTES)
        manifest = parse_locale_manifest(body, shard_resolver=shard)
        validate_translation_resolution(manifest, locale_routes.LOCALES)
        declared_shards = {row['path'] for row in locale_manifest_shard_descriptors(manifest)}
        require(declared_shards == {path for path in inventory if path.startswith(FALLBACK_SHARD_DIRECTORY + '/')},
                'Locale source shard inventory differs from pinned manifest')
        for row in locale_routes.declared_checks(manifest) or []:
            require(matches(row, inventory), 'Locale route descriptor differs from pinned static manifest: ' + row['path'])
        return manifest

    # Validate the original graph before repairing any references. Never turn a
    # mismatched old descriptor into apparently verified candidate metadata.
    checked(raw, old)
    manifest = json.loads(raw.decode('utf-8'))
    changed_assets = {path for path, row in files.items() if (path.startswith('assets/') or re.fullmatch(r'(?:ko|ja|ar)/(?:assets/(?:(?:app|analytics|download-invitation)\.js|styles\.css)|[A-Za-z0-9_-]+\.html)', path))
                      and any(row[field] != old.get(path, {}).get(field) for field in ('size', 'sha256'))}
    changed = False

    def rebind(value: Any) -> None:
        nonlocal changed
        if isinstance(value, list):
            for item in value: rebind(item)
        elif isinstance(value, dict):
            path = value.get('path')
            if isinstance(path, str) and path in changed_assets:
                require(matches(value, old), 'Changed locale asset descriptor differs from pinned static manifest: ' + path)
                value.update(byte_size=files[path]['size'], sha256=files[path]['sha256'])
                changed = True
            for item in value.values(): rebind(item)

    rebind(manifest)
    if not changed:
        return None
    # Serialize the original representation, not the parser's expanded fallback
    # records. Shard paths, coverage, translations and locale routes stay exact.
    body = (json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n').encode('utf-8')
    checked(body, files)
    return body


def build_patch(client: Any, bucket: str, active: dict[str, str], manifest: dict[str, Any], source_root: Path, locale_assets: Path, store: R2Store, *, report_contributors: bool = False, research_home: bool = False) -> tuple[dict[str, bytes], dict[str, dict[str, Any]], dict[str, Any] | None]:
    old = manifest['files']; files = {path: dict(row) for path, row in old.items()}; bodies = {}
    require(ANALYTICS_ROOT_PAGES <= set(old), 'Required analytics root HTML is missing from the active release')
    for name in sorted(ASSETS):
        relative = 'assets/' + name
        require(relative in old or name in ADDED_ASSETS, 'UI hotfix cannot introduce an unapproved asset')
        root = locale_assets if name == 'english-commentary.js' else source_root / 'assets'
        path = root / name
        require(not root.is_symlink() and path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_ASSET_BYTES, 'Materialized UI asset is missing, linked or oversized')
        bodies[relative] = path.read_bytes()
        files[relative] = descriptor_with_body(old.get(relative) or publish.describe_file(path), bodies[relative])
    # The shared app has already been materialized for this deployment. Locale
    # assets arrive later and must use that exact account storage namespace.
    relative = 'assets/english-commentary.js'
    bodies[relative] = bind_account_session(bodies[relative], bodies['assets/app.js'])
    files[relative] = descriptor_with_body(old[relative], bodies[relative])
    # Bind lazy module URLs to the actual candidate, including retained assets.
    def lazy(match: re.Match[str]) -> str:
        relative = match[1].lstrip('/')
        require(relative in files, 'App references a missing lazy asset')
        return match[1] + '?v=' + files[relative]['sha256'][:12]
    app = re.sub(r'(/?assets/[a-z0-9_.-]+\.(?:js|css))\?v=[^\"\x27\s]+', lazy, bodies['assets/app.js'].decode('utf-8')).encode('utf-8')
    require(checkin_loader_current(app), 'Expected the verified-session check-in loader in the current application')
    bodies['assets/app.js'] = app; files['assets/app.js'] = descriptor_with_body(old['assets/app.js'], app)
    active_app = read_verified_candidate_body(client, bucket, publish.slot_prefix(active['slot']) + 'assets/app.js', old['assets/app.js'], maximum=MAX_ASSET_BYTES)
    budget = check_budget(app, active_app)
    print(json.dumps({'phase': 'ui_app_budget', **budget}, sort_keys=True), flush=True)
    require(budget['status'] == 'passed', 'Materialized app exceeds loading budget')
    terms_source = None
    revised_terms = set()
    def current_terms(relative, raw, locale=''):
        nonlocal terms_source
        if terms_source is None:
            path = source_root / 'terms.html'
            require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_HTML_BYTES, 'Materialized Terms are missing or oversized')
            terms_source = path.read_bytes()
        updated = terms.apply_terms(raw, terms_source, locale)
        if updated != raw:
            revised_terms.add(relative)
        return updated
    if research_home:
        home_path = source_root / 'index.html'
        require(home_path.is_file() and not home_path.is_symlink() and 0 < home_path.stat().st_size <= MAX_HTML_BYTES,
                'Materialized research homepage is missing or oversized')
        require('index.html' in old, 'Active homepage is missing')
        home_source = home_path.read_text(encoding='utf-8')
        require(account_session_key(bodies['assets/app.js'], 'AUTH_SESSION_KEY')
                == account_session_key(bodies['assets/home-mode.js'], 'SESSION'),
                'Research homepage and current account use different storage keys')
    research_root = None
    for relative in sorted(old):
        if '/' in relative or not relative.endswith('.html'):
            continue
        raw = read_verified_candidate_body(client, bucket, publish.slot_prefix(active['slot']) + relative, old[relative], maximum=MAX_HTML_BYTES)
        page = current_terms(relative, raw) if relative == "terms.html" else raw
        if research_home and relative == 'index.html':
            page = patch_home(page.decode('utf-8'), home_source).encode('utf-8')
            page = patch_institution_footer(page.decode('utf-8'), institution_slugs(old)).encode('utf-8')
        updated = root_html_versions(root_html_analytics_patch(relative, page), files)
        if relative == 'index.html':
            research_root = updated.decode('utf-8')
        if updated != raw:
            bodies[relative] = updated; files[relative] = descriptor_with_body(old[relative], updated)
    for locale in locale_routes.LOCALES:
        relative = f'{locale}/assets/app.js'
        if relative not in old:
            continue
        prefix = publish.slot_prefix(active['slot'])
        raw = read_verified_candidate_body(client, bucket, prefix + relative, old[relative], maximum=MAX_ASSET_BYTES)
        # Keep the translated loader intact. A legacy bundle must be rebuilt
        # from source rather than gaining account logic through a text patch.
        updated = retire_public_locale_search(raw)
        require(checkin_loader_current(updated), f'Rebuild the {locale} application with the full locale builder')
        # The post-download module is a shared, unlocalized file in full builds.
        # Copy the current module and version its link before hashing the localized app.
        invite_path = 'assets/download-invitation.js'
        invite_url = (b'/' + invite_path.encode() + b'?v=' + files[invite_path]['sha256'][:12].encode())
        updated = re.sub(rb'/assets/download-invitation\.js\?v=[A-Za-z0-9_-]+', invite_url, updated)
        # The locale builder copies these assets verbatim. Keep event types
        # and account styles aligned even when app.js is already up to date.
        versions_changed = updated != raw
        for shared in (invite_path, 'assets/analytics.js', 'assets/styles.css'):
            localized = f'{locale}/{shared}'
            if localized in old and old[localized]['sha256'] != files[shared]['sha256']:
                bodies[localized] = bodies[shared]
                files[localized] = descriptor_with_body(old[localized], bodies[localized])
                versions_changed = True
        if updated != raw:
            bodies[relative] = updated
            files[relative] = descriptor_with_body(old[relative], updated)
        # Report detail, login, and tool pages may be readers' first entry.
        for page in sorted(path for path in old if re.fullmatch(rf'{locale}/[A-Za-z0-9_-]+\.html', path)):
            is_terms = page == f'{locale}/terms.html'
            is_research_home = research_home and page == f'{locale}/index.html'
            if not (versions_changed or is_terms or is_research_home):
                continue
            raw_page = read_verified_candidate_body(client, bucket, prefix + page, old[page], maximum=MAX_HTML_BYTES)
            versioned = current_terms(page, raw_page, locale) if is_terms else raw_page
            if is_research_home:
                versioned = restore_locale_home_metadata(versioned.decode('utf-8'), locale).encode('utf-8')
            if versions_changed:
                versioned = root_html_versions(versioned, files, locale=locale, require_locale_app=page == f'{locale}/index.html')
            if versioned != raw_page:
                bodies[page] = versioned
                files[page] = descriptor_with_body(old[page], versioned)
    if report_contributors:
        for page in sorted(path for path in old if REPORT_SHELL.fullmatch(path)):
            body = bodies.get(page)
            if body is None:
                body = read_verified_candidate_body(client, bucket, publish.slot_prefix(active['slot']) + page,
                                                    old[page], maximum=MAX_HTML_BYTES)
            updated = include_contributor_script(body)
            if updated != body:
                bodies[page] = updated
                files[page] = descriptor_with_body(old[page], updated)
    for page in revised_terms:
        locale = page.split('/')[0] if '/' in page else ''
        names = [locale] if locale else ['pages', 'baidu', 'sogou']
        revision = terms.expected_match(terms.REV, terms_source.decode())[1].encode()
        for name in names:
            path = f'sitemap-{name}.xml'
            if path not in old:
                continue
            raw = read_verified_candidate_body(client, bucket, publish.slot_prefix(active['slot']) + path, old[path], maximum=MAX_HTML_BYTES)
            updated = terms.advance_sitemap(raw, page, revision)
            if updated != raw:
                bodies[path] = updated
                files[path] = descriptor_with_body(old[path], updated)
    pages_sitemap = 'sitemap-pages.xml'
    if research_home and pages_sitemap in old:
        prefix = publish.slot_prefix(active['slot'])
        homepages = {}
        for locale in LOCALE_HOMES:
            path = f'{locale}/index.html'
            if path in old and f'sitemap-extended-{locale}.xml' in old:
                homepages[locale] = read_verified_candidate_body(client, bucket, prefix + path, old[path], maximum=MAX_HTML_BYTES)
        if homepages:
            previous = bodies.get(pages_sitemap)
            if previous is None:
                previous = read_verified_candidate_body(client, bucket, prefix + pages_sitemap, old[pages_sitemap], maximum=MAX_HTML_BYTES)
            updated = add_locale_homepages(previous, homepages, origin=ORIGIN)
            if updated != previous:
                bodies[pages_sitemap] = updated
                files[pages_sitemap] = descriptor_with_body(old[pages_sitemap], updated)
    approved = english.read_active(store, active)
    if approved:
        ledger = english.read_ledger(store, approved['ledger_sha256'])
        hashes = {name: files['assets/' + name]['sha256'] for name in PUBLIC_ASSET_NAMES}
        previews = {'en/index.html': homepage(ledger['items'], approved=True, asset_hashes=hashes, research_root=research_root)}
        previews.update({f'en/blog/{row["id"]}.html': detail(row, approved=True, asset_hashes=hashes) for row in ledger['items']})
        assembly = {**approved, 'public_files': {key: dict(row) for key, row in approved['public_files'].items()}}
        for relative, raw in previews.items():
            require(relative in old, 'UI hotfix cannot introduce English pages')
            bodies[relative] = raw; files[relative] = descriptor_with_body(old[relative], raw)
            assembly['public_files'][relative] = {'sha256': files[relative]['sha256'], 'bytes': len(raw)}
        raw = english.stable_bytes(english.checked_assembly(assembly))
        bodies[english.ASSEMBLY] = raw; files[english.ASSEMBLY] = descriptor_with_body(old[english.ASSEMBLY], raw)
    locale_body = patch_locale_asset_descriptors(client, bucket, active, old, files)
    if locale_body is not None:
        relative = 'data/i18n/manifest.json'
        bodies[relative] = locale_body; files[relative] = descriptor_with_body(old[relative], locale_body)
    bodies = {key: body for key, body in bodies.items() if files[key] != old.get(key)}
    require(bool(bodies) or report_contributors, 'UI hotfix has no changes')
    return bodies, files, approved


def prepare(client: Any, bucket: str, *, active_state: dict[str, Any], release: str, source_root: Path, locale_assets: Path, assert_active: Callable[[], None], report_contributors: bool = False, research_home: bool = False) -> dict[str, Any]:
    active = identity(active_state); release = publish.validate_release(release)
    require(release != active['release_id'], 'UI hotfix requires a new release ID')
    assert_active()
    print('UI hotfix phase=validate_source', flush=True)
    original = read_pinned_manifest(client, bucket, active)
    store = R2Store(client, bucket, english.PREFIX)
    print('UI hotfix phase=build_ui_patch', flush=True)
    bodies, files, approved = build_patch(client, bucket, active, original, source_root, locale_assets, store,
                                           report_contributors=report_contributors, research_home=research_home)
    retained_homes = {}
    discovery_pins = {}
    if research_home:
        for locale in (*LOCALE_HOMES, 'bg'):
            path = f'{locale}/index.html'
            if path in original['files']:
                require(files[path] == original['files'][path], 'Unexpected catalog edit: ' + path)
                retained_homes[locale] = original['files'][path]['sha256']
        def read_home(path):
            if path in bodies:
                return bodies[path]
            return read_verified_candidate_body(client, bucket, publish.slot_prefix(active['slot']) + path,
                                                original['files'][path], maximum=MAX_HTML_BYTES)
        discovery_pins = market_discovery_pins(files, read_home, ORIGIN)
    slot = publish.target_slot(active['slot']); prefix = publish.slot_prefix(slot)
    runtime = publish.valid_runtime_manifest(read_json_object(client, bucket, publish.runtime_manifest_key(active['release_id'])), active['release_id'])
    require(runtime is not None, 'Active immutable runtime manifest is invalid')
    require(original.get('runtime_data') == {key: runtime[key] for key in ('schema_version', 'release_id', 'prefix', 'tree_sha256')}, 'Active runtime binding differs')
    require(set(runtime['files']) == {Path(path).name for path in publish.DEFAULT_RUNTIME_PATHS}, 'Active runtime inventory differs')
    for relative in publish.DEFAULT_RUNTIME_PATHS:
        row = runtime['files'][Path(relative).name]
        require(all(row.get('public_projection', row)[key] == original['files'][relative][key] for key in ('sha256', 'size')), 'Active runtime and static catalog bytes differ')
    new_runtime = {**runtime, 'release_id': release, 'prefix': publish.runtime_release_prefix(release)}
    def read_source_runtime(name):
        source = runtime['prefix'] + name
        row = runtime['files'][name]
        source_head(client, bucket, source, row, active['release_id'])
        return read_verified_candidate_body(client, bucket, source, row, maximum=row['size'])
    catalog_raw = read_source_runtime('catalog.json')
    blocked_report_ids = retirement_floor()
    if report_contributors:
        blocked_report_ids.update(retired_report_ids(json.loads(catalog_raw)))
    updates = filtered_runtime_inputs(catalog_raw, lambda: read_source_runtime('search_index.json'), blocked_report_ids)
    new_files = dict(runtime['files'])
    for name, content in updates.items():
        old = runtime['files'][name]
        projection = old.get('public_projection', old)
        new_files[name] = {**old, 'size': len(content), 'sha256': hashlib.sha256(content).hexdigest(),
                           'public_projection': {k: projection[k] for k in ('size', 'sha256')}}
    new_runtime.update(files=new_files, tree_sha256=publish.runtime_tree_sha256(new_files))
    committed_runtime = read_json_object(client, bucket, publish.runtime_manifest_key(release))
    require(committed_runtime is None or committed_runtime == new_runtime, 'Runtime release is already committed differently')
    runtime_keys = set(publish.list_objects(client, bucket, new_runtime['prefix']))
    expected_runtime_keys = {new_runtime['prefix'] + name for name in runtime['files']} | {publish.runtime_manifest_key(release)}
    require(runtime_keys <= expected_runtime_keys, 'New immutable runtime has unexpected objects')
    assert_active()
    require(read_pinned_manifest(client, bucket, active) == original, 'Source manifest changed during preparation')
    publish.put_json(client, bucket, publish.incomplete_key(slot), {'schema_version': 1, 'slot': slot, 'release_id': release, 'source_release': active['release_id']})
    target_objects = publish.list_objects(client, bucket, prefix)
    changed_paths = set(bodies)

    def transfer(relative: str):
        source = publish.slot_prefix(active['slot']) + relative
        target = prefix + relative
        descriptor = files[relative]
        body = bodies.get(relative)
        if (report_contributors and REPORT_DETAIL_PAGE.fullmatch(relative)
                and Path(relative).stem not in blocked_report_ids):
            # Process one verified historical HTML object per worker. A full
            # archive can be several GB and must never be buffered as one patch.
            raw = read_verified_candidate_body(client, bucket, source, descriptor, maximum=MAX_HTML_BYTES)
            updated = include_contributor_script(raw)
            if updated != raw:
                body = updated
                descriptor = descriptor_with_body(descriptor, body)
        if body is None:
            return copy_verified(client, bucket, source, target, descriptor), None
        if relative in original['files']:
            source_head(client, bucket, source, original['files'][relative])
        else:
            require(relative.removeprefix('assets/') in ADDED_ASSETS, 'Unexpected added UI asset')
        current = optional_head(client, bucket, target)
        if current and metadata_matches(current, descriptor):
            return 'reused', descriptor
        client.put_object(Bucket=bucket, Key=target, Body=body, **publish.upload_extra_args(descriptor))
        require(metadata_matches(publish.head_object_with_retry(client, bucket, target), descriptor),
                'Patched asset failed metadata readback')
        read_verified_candidate_body(client, bucket, target, descriptor, maximum=MAX_HTML_BYTES)
        return 'patched', descriptor

    workers = 24 if report_contributors else WORKERS
    progress = publish._PublishProgress('ui_hotfix_copy', files=len(files), workers=workers)
    outcomes = []
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(transfer, relative): relative for relative in sorted(files)}
        pending = set(futures)
        try:
            while pending:
                completed, pending = wait(pending, timeout=30, return_when=FIRST_COMPLETED)
                for future in completed:
                    outcome, descriptor = future.result()
                    outcomes.append(outcome)
                    if descriptor is not None:
                        relative = futures[future]
                        files[relative] = descriptor
                        changed_paths.add(relative)
                progress.update(len(outcomes))
        finally:
            for future in pending:
                future.cancel()
    progress.finish(files=len(outcomes))
    expected = {prefix + relative: row['size'] for relative, row in files.items()}
    publish.delete_keys(client, bucket, set(target_objects) - set(expected))
    require(publish.list_objects(client, bucket, prefix) == expected, 'Inactive slot inventory differs after verification')
    print('UI hotfix phase=clone_runtime', flush=True)
    for filename, row in runtime['files'].items():
        if filename in updates:
            target = new_runtime['prefix'] + filename
            changed = new_files[filename]
            current = optional_head(client, bucket, target)
            require(current is None or metadata_matches(current, changed, release),
                    'Immutable runtime object already exists with different metadata')
            if current is None:
                extra = publish.upload_extra_args(changed)
                extra['Metadata']['release-id'] = release
                client.put_object(Bucket=bucket, Key=target, Body=updates[filename], IfNoneMatch='*', **extra)
            require(metadata_matches(optional_head(client, bucket, target), changed, release),
                    'Filtered runtime object readback differs')
            continue
        copy_verified(client, bucket, runtime['prefix'] + filename, new_runtime['prefix'] + filename, row, source_release=active['release_id'], target_release=release)
    publish.put_json(client, bucket, publish.runtime_manifest_key(release), new_runtime, Metadata={'tree-sha256': new_runtime['tree_sha256'], 'release-id': release})
    require(read_json_object(client, bucket, publish.runtime_manifest_key(release)) == new_runtime, 'Runtime manifest readback differs')
    assert_active()
    require(read_pinned_manifest(client, bucket, active) == original, 'Source manifest changed before commit')
    print('UI hotfix phase=commit_manifest', flush=True)
    tree = static_tree_sha256(files)
    candidate = {'schema_version': 1, 'slot': slot, 'release_id': release, 'tree_sha256': tree,
                 'file_count': len(files), 'total_bytes': sum(row['size'] for row in files.values()), 'files': files,
                 'runtime_data': {key: new_runtime[key] for key in ('schema_version', 'release_id', 'prefix', 'tree_sha256')}}
    publish.put_json(client, bucket, publish.manifest_key(slot), candidate, Metadata={'tree-sha256': tree, 'release-id': release})
    require(read_json_object(client, bucket, publish.manifest_key(slot)) == candidate, 'Static manifest readback differs')
    publish.delete_keys(client, bucket, [publish.incomplete_key(slot)])
    candidate_identity = {'slot': slot, 'release_id': release, 'tree_sha256': tree}
    require(read_pinned_manifest(client, bucket, candidate_identity) == candidate, 'Committed candidate differs')
    if approved:
        english.bind_release(store, candidate_identity, active)
    assert_active()
    return {'schema_version': 1, **candidate_identity, 'static_slot': slot, 'static_prefix': prefix,
            'previous': {'schema_version': 1, **active}, 'changed_files': {relative: files[relative] for relative in sorted(changed_paths)},
            'file_count': len(files), 'copied_files': outcomes.count('copied'), 'reused_files': outcomes.count('reused'),
            'patched_files': outcomes.count('patched'), 'deleted_files': len(set(target_objects) - set(expected)),
            'runtime_tree_sha256': runtime['tree_sha256'], 'english_ledger_sha256': approved['ledger_sha256'] if approved else '',
            'research_home': research_home, 'retained_locale_home_hashes': retained_homes, 'market_discovery': discovery_pins,
            'content_changed': False, 'deployed': False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--report-contributors', action='store_true')
    parser.add_argument('--research-home', action='store_true')
    parser.add_argument('--active-state', required=True, type=Path)
    parser.add_argument('--live-origin', required=True)
    parser.add_argument('--release', required=True)
    parser.add_argument('--source-root', type=Path, default=Path('portal_suite/site_src'))
    parser.add_argument('--locale-assets', type=Path, default=Path('portal_suite/locale_assets'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--output-env', type=Path)
    args = parser.parse_args()
    expected = json.loads(args.active_state.read_text())
    active = identity(expected)
    def guard() -> None:
        require(identity(live_state(args.live_origin)) == active, 'Active release changed; hotfix preparation aborted')
    client, _ = publish.build_r2_client()
    receipt = prepare(client, publish.require_env('R2_BUCKET'), active_state=expected, release=args.release, source_root=args.source_root,
                      locale_assets=args.locale_assets, assert_active=guard, report_contributors=args.report_contributors,
                      research_home=args.research_home)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(receipt, sort_keys=True, indent=2) + '\n')
    if args.output_env:
        publish.append_github_values(str(args.output_env), {'STATIC_SLOT': receipt['slot'], 'STATIC_RELEASE': receipt['release_id'],
            'STATIC_TREE_SHA256': receipt['tree_sha256'], 'STATIC_PREFIX': receipt['static_prefix']})
    print(json.dumps({key: value for key, value in receipt.items() if key != 'changed_files'}, sort_keys=True))
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except Exception as error:
        # Provider exceptions can contain signed URLs or private R2 keys.
        print(json.dumps({'error': 'ui_hotfix_preparation_failed', 'error_class': type(error).__name__[:80]}), file=sys.stderr)
        raise SystemExit(1) from None
