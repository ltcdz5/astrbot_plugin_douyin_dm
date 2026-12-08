"""Fingerprint stickers so the bot can tell whether two images are the same."""
from __future__ import annotations

import hashlib
import time
from io import BytesIO
from typing import Any

from PIL import Image, ImageOps

SENT_KEY = 'sticker-sent:'
SAME_MAX_DISTANCE = 6
CLOSE_MAX_DISTANCE = 12


def fingerprint(raw: bytes) -> dict[str, str]:
    if not raw or len(raw) < 64:
        return {}
    result = {'sha256': hashlib.sha256(raw).hexdigest()}
    try:
        with Image.open(BytesIO(raw)) as opened:
            if getattr(opened, 'is_animated', False):
                opened.seek(0)
            frame = ImageOps.exif_transpose(opened).convert('L').resize((9, 8))
            pixels = list(frame.getdata())
    except Exception:
        return result
    bits = 0
    for row in range(8):
        for column in range(8):
            left = pixels[row * 9 + column]
            right = pixels[row * 9 + column + 1]
            bits = (bits << 1) | int(left > right)
    result['dhash'] = f'{bits:016x}'
    return result


def distance(first: str, second: str) -> int:
    try:
        return bin(int(first, 16) ^ int(second, 16)).count('1')
    except (TypeError, ValueError):
        return 64


def remember_sent(ledger: Any, peer_key: str, print_out: dict[str, str],
                  label: str = '', limit: int = 8) -> None:
    if not print_out.get('sha256') and not print_out.get('dhash'):
        return
    rows = [row for row in (ledger.get(SENT_KEY + peer_key) or []) if isinstance(row, dict)]
    rows = rows[-limit + 1:]
    rows.append({'at': time.time(), 'label': label[:40], **print_out})
    ledger.put(SENT_KEY + peer_key, rows)


def _minutes(seconds: float) -> str:
    if seconds < 90:
        return '刚才'
    if seconds < 3600:
        return f'{max(1, round(seconds / 60))} 分钟前'
    return f'{max(1, round(seconds / 3600))} 小时前'


def compare_with_sent(ledger: Any, peer_key: str, print_out: dict[str, str],
                      max_age: float = 6 * 3600) -> str:
    if not print_out:
        return ''
    rows = [row for row in (ledger.get(SENT_KEY + peer_key) or []) if isinstance(row, dict)]
    closest: tuple[int, dict[str, Any]] | None = None
    for row in reversed(rows):
        age = time.time() - float(row.get('at') or 0)
        if age > max_age:
            continue
        label = str(row.get('label') or '那张表情')
        if row.get('sha256') and row['sha256'] == print_out.get('sha256'):
            return f'对方这张和你在{_minutes(age)}发的「{label}」是同一张表情。'
        if row.get('dhash') and print_out.get('dhash'):
            gap = distance(row['dhash'], print_out['dhash'])
            if gap <= SAME_MAX_DISTANCE:
                return f'对方这张和你在{_minutes(age)}发的「{label}」是同一张表情。'
            if gap <= CLOSE_MAX_DISTANCE and (closest is None or gap < closest[0]):
                closest = (gap, row)
    if closest:
        age = time.time() - float(closest[1].get('at') or 0)
        label = str(closest[1].get('label') or '那张表情')
        return f'对方这张很像你在{_minutes(age)}发的「{label}」，可能是同一套里的另一张。'
    return ''
