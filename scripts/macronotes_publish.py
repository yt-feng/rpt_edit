"""Stage one verified episode for the next Beijing morning. Publish the index last."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path

if __package__:
    from .macronotes_feed import build_feed
else:
    from macronotes_feed import build_feed

BJ = timezone(timedelta(hours=8))
FIRST = date(2026, 12, 14)
PREFIX = 'public-podcasts/macronotes/'
COVER = Path(__file__).resolve().parents[1] / 'workers/macronotes/cover.jpg'


def release_at(day):
    return int(datetime.combine(day, time(8, 30), BJ).timestamp())


class Store:
    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket

    def get(self, key):
        try:
            obj = self.client.get_object(Bucket=self.bucket, Key=PREFIX + key)
        except self.client.exceptions.NoSuchKey:
            return None
        with obj['Body'] as stream:
            data = stream.read()
        if len(data) != obj['ContentLength']:
            raise RuntimeError(f'Incomplete object {key}')
        return data, obj.get('Metadata', {}), obj['ETag']

    def put(self, key, data, mime, old, release=None):
        meta = {} if release is None else {'release': str(release)}
        if old and old[:2] == (data, meta):
            return
        if old and release is not None:
            raise RuntimeError('Existing audio must match the bytes and release time')
        condition = {'IfMatch': old[2]} if old else {'IfNoneMatch': '*'}
        self.client.put_object(Bucket=self.bucket, Key=PREFIX + key, Body=data,
                               ContentType=mime, Metadata=meta, **condition)
        saved = self.get(key)
        if not saved or saved[:2] != (data, meta):
            raise RuntimeError(f'Readback mismatch for {key}')


def stage(store, fetch, now, owner='', refresh_only=False):
    today = now.astimezone(BJ).date()
    catalog = store.get('catalog.json')
    previous = store.get('feed.xml')
    if not catalog and previous:
        raise RuntimeError('Missing catalog. Preserve the current feed.')
    rows = json.loads(catalog[0]) if catalog else []
    if not isinstance(rows, list) or (catalog and not rows):
        raise ValueError('Invalid catalog')
    build_feed(rows, owner)
    for row in rows:
        if row['release'] != release_at(datetime.strptime(row['day'], '%Y%m%d').date()):
            raise ValueError('Invalid release time')
    # A manual refresh can repair a partially written index without publishing another item.
    target = today + timedelta(days=1)
    pending = []
    if not refresh_only and target >= FIRST:
        # Recover yesterday's missing run before 08:30, without backdating a late episode.
        if today >= FIRST and now.timestamp() < release_at(today):
            pending.append(today)
        pending.append(target)
    for slot in pending or [None]:
        if slot is not None and not any(r["day"] == slot.strftime("%Y%m%d") for r in rows):
            day = slot.strftime('%Y%m%d')
            source = slot - timedelta(days=1)
            key = 'a8918547fe6d864ed06bf001' if slot == FIRST else ''
            row, audio = fetch(source, key)
            if key and row['source_key'] != key:
                raise ValueError('Unexpected first episode')
            if row['size'] != len(audio) or hashlib.sha256(audio).hexdigest() != row['sha256']:
                raise ValueError('Incorrect audio digest')
            record = dict(row, day=day, release=release_at(slot))
            rows.append(record)
            build_feed(rows, owner)
            path = f"episodes/{day}-{record['sha256']}.mp3"
            store.put(path, audio, 'audio/mpeg', store.get(path), record['release'])
        if not rows:
            raise RuntimeError('Missing initial episode')
        xml = build_feed(rows, owner)
        data = json.dumps(rows, ensure_ascii=False, sort_keys=True).encode()
        store.put('cover.jpg', COVER.read_bytes(), 'image/jpeg', store.get('cover.jpg'))
        store.put('catalog.json', data, 'application/json', catalog)
        store.put('feed.xml', xml, 'application/rss+xml; charset=utf-8', previous)
        catalog = store.get("catalog.json")
        previous = store.get("feed.xml")
        if not catalog or catalog[0] != data or not previous or previous[0] != xml:
            raise RuntimeError("Unexpected catalog or feed after write")
    print(f"Verified {len(rows)} episode(s) in storage through {max(r['day'] for r in rows)} at 08:30 Asia/Shanghai.")


if __name__ == '__main__':
    from macronotes_verified import fetch_verified
    from publish_static_slot import build_r2_client

    client, _ = build_r2_client()
    stage(Store(client, os.environ['R2_BUCKET']),
          lambda d, k: fetch_verified(os.environ['GITHUB_REPOSITORY'], d, k),
          datetime.now(BJ), os.getenv('MACRONOTES_OWNER_EMAIL', ''),
          os.getenv('REFRESH_ONLY') == 'true')
