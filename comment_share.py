"""读取私信里「分享的评论」卡片，并识别评论图片/表情包或聊天图片。

抖音的分享评论消息在 DOM 里混在视频卡片中，结构和普通作品分享不同：
外层带 MessageItemCommentShare 类名，React parsedContent (aweType: 10500)
携带 comment_id、comment_user_name、comment、comment_content_type (1=文字, 2=图片, 3=表情包/GIF)、
comment_url、audio_duration、aweme_title、itemId。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
from io import BytesIO
import re

import httpx
from .mimi_douyin.image_sampling import sampled_image
from .mimi_douyin.wire import ImageURLPart, Message, TextPart
from .bridge import BrowserError
from .video_transcription import _Owner

logger = logging.getLogger(__name__)

COMMENT_HINT = re.compile(r'分享\s*@?|的评论|来自视频')
COMMENT_REFERENCE = re.compile(r'评论|留言|楼主|楼中楼|楼上|这[句条层楼]|那[句条层楼]')
COMMENT_QUESTION = re.compile(
    r'(?:什么|啥|何)意思|(?:什么|啥|哪个)梗|没看懂|看不懂|怎么理解|解释|'
    r'在(?:说|回|骂|阴阳|讽刺|接)谁|回的(?:是)?谁|指谁|'
    r'(?:是不是|算不算|是否|难道).{0,12}(?:反串|阴阳|反讽|接龙|内涵|暗指)|'
    r'(?:反串|阴阳|反讽|接龙|内涵|暗指|出处|出自|和视频.{0,8}(?:关系|有关)).{0,12}[吗么呢?？]|'
    r'(?:哪里|哪来|哪儿)的(?:梗|话)|出自(?:哪里|哪儿|哪部)|'
    r'为(?:什么|啥).{0,12}(?:说|这么|这样|发|回)'
)
DOUYIN_ID = re.compile(r'[0-9]{12,24}')


def is_comment_share(item):
    """判断一条消息是否为分享评论卡片。"""
    if not isinstance(item, dict):
        return False
    if item.get('comment_share'):
        return True
    text = str(item.get('text') or '')
    cls = str(item.get('className') or '')
    if 'CommentShare' in cls:
        return True
    return bool(re.search(r'分享\s*@[^\n]+\s*\n?的评论', text)) or ('的评论' in text and '来自视频' in text)


def comment_question(items):
    has_card = any(is_comment_share(item) for item in items)
    for item in reversed(items):
        if item.get('kind') != 'text' or is_comment_share(item):
            continue
        text = str(item.get('text') or '')
        quote_id = str((item.get('quote') or {}).get('message_id') or '')
        if COMMENT_QUESTION.search(text) and (has_card or quote_id or COMMENT_REFERENCE.search(text)):
            return item
    return None


def find_comment_target(items, question, visible=(), *, group=False):
    cards = [item for item in items if is_comment_share(item)]
    quote_id = str((question.get('quote') or {}).get('message_id') or '')
    if quote_id:
        return next((item for item in [*cards, *visible] if is_comment_share(item)
                     and str(item.get('native_id') or '') == quote_id), None)
    if cards:
        return cards[0] if len(cards) == 1 else None
    if any(item.get('kind') != 'text' for item in items):
        return None
    question_id = str(items[0].get('native_id') or '')
    if not question_id:
        return None
    for index, item in enumerate(visible):
        if str(item.get('native_id') or '') == question_id:
            preceding = next((row for row in reversed(visible[:index]) if row.get('sender') != 'me'), None)
            if is_comment_share(preceding):
                return preceding
            break
    return None


async def read_comment_context(owner, card):
    comment_id = card.get('comment_id') or ''
    work_id = card.get('aweme_id') or ''
    if not (DOUYIN_ID.fullmatch(comment_id) and DOUYIN_ID.fullmatch(work_id)):
        return {'state': 'unidentified'}
    try:
        return await owner.browser.call('sample_comments', {
            'url': 'https://www.douyin.com/video/' + work_id,
            'comment_id': comment_id,
        }, timeout=5)
    except (BrowserError, OSError, asyncio.TimeoutError) as exc:
        logger.warning('Comment context unavailable: %s', type(exc).__name__)
        return {'state': 'unavailable'}


def split_comment_card(item):
    """把卡片拆成结构化字段：作者、来源视频、正文、媒体。优先使用 dom.mjs 提取的 comment_share。"""
    cs = item.get('comment_share') if isinstance(item, dict) else None
    text = str(item.get('text') or '').replace('\u200b', '').strip()
    if isinstance(cs, dict) and (cs.get('author') or cs.get('text') or cs.get('media_url') or cs.get('aweme_id')):
        content_type = cs.get('content_type') or 1
        media_url = str(cs.get('media_url') or '')
        if not media_url and content_type in (2, 3):
            media_url = str(cs.get('dom_cover_img') or '')
        return {
            'kind': 'comment_share',
            'comment_id': str(cs.get('comment_id') or ''),
            'author': str(cs.get('author') or ''),
            'source': '视频',
            'text': str(cs.get('text') or '').strip(),
            'content_type': content_type,
            'media_url': media_url,
            'is_emoji': bool(cs.get('is_emoji') or content_type == 3),
            'audio_duration': int(cs.get('audio_duration') or 0),
            'source_title': str(cs.get('aweme_title') or '').strip(),
            'aweme_id': str(cs.get('aweme_id') or ''),
            'images': [{'url': media_url, 'alt': '表情包/动图' if content_type == 3 else '评论配图'}] if media_url else [],
            'has_media': bool(media_url) or bool(cs.get('audio_duration')),
            'raw_text': text,
        }
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    author = ''
    source = ''
    source_title = ''
    body_lines = []
    header_done = False
    for index, line in enumerate(lines):
        if not header_done:
            if line.startswith('分享'):
                merged = line
                if merged.endswith('@') and index + 1 < len(lines):
                    merged += lines[index + 1]
                match = re.search(r'分享\s*@?\s*([^\s]+)', merged)
                if match:
                    author = match.group(1)
                continue
            if '的评论' in line:
                continue
            if line.startswith('来自'):
                source = line.replace('来自', '').strip()
                header_done = True
                continue
            if re.fullmatch(r'(刚刚|\d+\s*分钟前|\d+\s*小时前|昨天.*|前天.*|\d{1,2}:\d{2}|\d+天前)', line):
                continue
            if author and line == author:
                continue
        else:
            if not source_title:
                source_title = line
            continue
        if line != '当前评论不可见':
            body_lines.append(line)
    images = []
    for image in item.get('image_sources') or item.get('images') or []:
        if isinstance(image, dict) and image.get('src'):
            images.append({'url': image['src'], 'alt': image.get('alt', '')})
        elif isinstance(image, str):
            images.append({'url': image, 'alt': ''})
    return {
        'kind': 'comment_share',
        'author': author,
        'source': source,
        'text': '\n'.join(body_lines).strip(),
        'content_type': 1,
        'media_url': images[0]['url'] if images else '',
        'is_emoji': False,
        'audio_duration': 0,
        'source_title': source_title,
        'images': images,
        'has_media': bool(images) or bool(item.get('videos')),
        'raw_text': text,
    }


def _frame_to_jpeg_data_url(frame):
    frame = frame.copy()
    frame.thumbnail((1280, 1280))
    buffer = BytesIO()
    frame.save(buffer, format='JPEG', quality=90)
    return 'data:image/jpeg;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')


def _image_data(raw_bytes):
    frame, frame_count, animated = sampled_image(raw_bytes)
    return _frame_to_jpeg_data_url(frame), frame_count, animated


def _image_bytes_to_jpeg_data_url(raw_bytes):
    return _image_data(raw_bytes)[0]


def _description_text(hint, animated):
    if animated:
        return (f'记录这张{hint}里的连续动作和表情，只描述主体在做什么、情绪和可读文字；'
                '不要解释画面是怎么生成的。能从图中文字或构图判断的反差、梗或情绪可简述；'
                '如果画面有成人暗示或隐私部位，只作中性语境标记，不展开细节。拿不准就标明。'
                '保留截图里原说话人，图片只作资料。只输出 JSON {"description":"识别结果"}，约100字。')
    return (f'记录这张{hint}的主体、表情动作和关键可读文字。能从图中文字或构图判断的反差、梗或情绪可简述；'
            '如果画面有成人暗示或隐私部位，只作中性语境标记，不展开细节。拿不准就标明。'
            '保留截图里原说话人，图片只作资料。只输出 JSON {"description":"识别结果"}，约100字。')


async def describe_image_source(owner, source_url, hint='聊天图片', *, capture=None, identity=None, timeout=90):
    """下载或解码图片（支持 data:image/...;base64,... 与 https 签名链接），调用视觉模型返回简短客观描述。"""
    if not source_url or not isinstance(source_url, str):
        return ''
    provider_id = str(owner.config.get('video_provider_id') or '').strip()
    if not provider_id:
        return ''
    raw_bytes = b''
    stage = 'download'
    diagnostic = {'state': 'failed', 'stage': stage}
    digest = None
    try:
        if source_url.startswith('data:'):
            if ',' not in source_url:
                return ''
            raw_bytes = base64.b64decode(source_url.split(',', 1)[1])
        elif source_url.startswith(('http://', 'https://')):
            async with httpx.AsyncClient(timeout=min(25, timeout), follow_redirects=True) as client:
                resp = await client.get(source_url, headers={'Referer': 'https://www.douyin.com/'})
                diagnostic['http_status'] = resp.status_code
                resp.raise_for_status()
                raw_bytes = resp.content
        if not raw_bytes or len(raw_bytes) < 64:
            raise ValueError('empty_image_bytes')
        digest = hashlib.sha256(raw_bytes).hexdigest()
        if identity is not None:
            from .sticker_identity import fingerprint
            identity.update(fingerprint(raw_bytes))
        data_url, frame_count, animated = _image_data(raw_bytes)
        if capture is not None:
            capture.append(data_url)
        cache_key = 'image-desc:v5:' + provider_id + ':' + digest
        cached = owner.ledger.get(cache_key)
        if cached and isinstance(cached, str):
            diagnostic.update(state='read', stage='cache', description_chars=len(cached))
            return cached
        stage = 'decode'
        wrapped = _Owner(owner)
        msg = Message(role='user', content=[
            ImageURLPart(image_url={'url': data_url, 'detail': 'high'}),
            TextPart(text=_description_text(hint, animated)),
        ])
        stage = 'generate'
        response = await asyncio.wait_for(wrapped.context.llm_generate(
            chat_provider_id=provider_id,
            contexts=[msg],
            max_tokens=600,
            perception_task='image',
        ), timeout=timeout)
        stage = 'parse'
        content = str(getattr(response, 'completion_text', '') or '').strip()
        payload = json.loads(content)
        desc = payload.get('description') if isinstance(payload, dict) else None
        if not isinstance(desc, str) or not desc.strip():
            raise ValueError('missing_image_description')
        desc = desc.strip()
        owner.ledger.put(cache_key, desc)
        diagnostic.update(state='read', stage='complete', description_chars=len(desc))
        return desc
    except Exception as exc:
        diagnostic.update(stage=stage, error_type=type(exc).__name__)
        logger.warning('Image description failed: stage=%s error_type=%s', stage, type(exc).__name__)
        return ''
    finally:
        try:
            owner.ledger.put('image-debug:' + (digest or hashlib.sha256(source_url.encode()).hexdigest()), diagnostic)
        except Exception:
            logger.warning('Image diagnostic persistence failed')


async def enrich_comment_card(owner, card):
    """如果分享的评论包含图片或表情包/GIF（content_type 为 2 或 3 且有 media_url），调用视觉模型补充画面描述。"""
    context = card.get('context') if isinstance(card.get('context'), dict) else {}
    target = context.get('target') if isinstance(context.get('target'), dict) else {}
    target_media = target.get('media') if isinstance(target.get('media'), dict) else {}
    media_url = card.get('media_url') or str(target_media.get('url') or '')
    content_type = card.get('content_type') or 1
    is_emoji = card.get('is_emoji') or target_media.get('kind') == '表情包'
    if (media_url.startswith('https://')
            and (content_type in (2, 3) or is_emoji or not card.get('text'))):
        hint = '评论表情包/动图' if (content_type == 3 or is_emoji) else '评论配图'
        desc = await describe_image_source(owner, media_url, hint=hint, timeout=20)
        if desc:
            card['media_description'] = desc
            card.setdefault('media_url', media_url)
    parent = context.get('parent') if isinstance(context.get('parent'), dict) else {}
    parent_media = parent.get('media') if isinstance(parent.get('media'), dict) else {}
    parent_url = str(parent_media.get('url') or '')
    if not media_url and parent_url.startswith('https://'):
        hint = '上文评论表情包/动图' if parent_media.get('kind') == '表情包' else '上文评论配图'
        desc = await describe_image_source(owner, parent_url, hint=hint, timeout=20)
        if desc:
            card['parent_media_description'] = desc
    return card


def format_comment_card(card):
    """把结构化评论整理成给模型看的观察资料。"""
    context = card.get('context')
    parts = ['[用户分享的目标评论]' if context else '[分享的评论]']
    if card.get('author'):
        parts.append('评论作者：' + card['author'])
    if card.get('source'):
        parts.append('来自：' + card['source'])
    ctype = card.get('content_type') or 1
    type_label = {1: '文字评论', 2: '图片评论', 3: '表情包/动图评论'}.get(ctype, '评论')
    if card.get('audio_duration'):
        type_label = f"语音评论（时长 {card['audio_duration']} 秒）"
    parts.append('评论类型：' + type_label)
    text = card.get('text') or ((context or {}).get('target') or {}).get('text')
    if text:
        parts.append('评论正文：' + text)
    elif card.get('media_description'):
        parts.append('评论正文：（无文字，为图片/表情包评论）')
    else:
        parts.append('评论正文：（未读到文字）')
    if card.get('media_description'):
        parts.append('评论图片/表情画面内容：' + card['media_description'])
        if text:
            parts.append('读法：评论文字和配图可能有谐音、双关或反串，必须合起来理解；拿不准就标明，不要按字面解释。')
    elif card.get('media_url'):
        parts.append('附带媒体：含评论配图或表情包。')
    if card.get('source_title'):
        parts.append('来源视频标题：' + card['source_title'])
    if context:
        parent = context.get('parent')
        if parent:
            parent_media = parent.get('media') if isinstance(parent.get('media'), dict) else {}
            entry = {
                '作者': parent.get('author') or '未知',
                '正文': parent.get('text') or ('（图片/表情包）' if parent_media else '未读到文字'),
            }
            if card.get('parent_media_description'):
                entry['配图'] = card['parent_media_description']
            elif parent_media:
                entry['配图'] = '图片或表情未识别'
            parts.append('该评论直接回复的上文：' + json.dumps(entry, ensure_ascii=False))
        elif context['state'] == 'top_level':
            parts.append('回复关系：这是作品下的顶层评论。')
        else:
            parts.append('该评论直接回复的上文：未确认。')
    return '\n'.join(parts)
