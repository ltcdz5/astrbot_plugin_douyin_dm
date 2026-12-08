import re
import unicodedata


MEDIA_LABELS = {'video':'视频','note':'图文','image':'图片','images':'图片'}
_CHAT_CONTINUATION = re.compile(r'^(?:不过|但是|而且|然后|结果|所以|还(?:说|有|要|想|挺|得))')
_STRUCTURED_CHAT = re.compile(r'(?m)^[ \t]*(?:[#>]|[-*+][ \t]+|\d+[.、)][ \t]*)')
_CHAT_LITERAL = re.compile(r'`[^`\n]+`|“[^”]*”|「[^」]*」|『[^』]*』|"[^"\n]*"|https?://[^\s。！？<>]+')
_RECURRING_PHRASING = {
    '理直气壮': re.compile('理直气壮'),
    '还挺': re.compile('还(?:真)?挺'),
    '也太': re.compile('也太'),
    '这反应': re.compile('这(?:副样子|落差|反应)'),
    '换我': re.compile('换(?:成)?我'),
    '又…又…': re.compile(r'又[^，。！？、\n]{1,5}又[^，。！？、\n]{1,5}'),
}
_CJK_SEGMENT = re.compile(r'[^\u4e00-\u9fff]+')
_PLAIN_CHARS = set('的了是在有我你他她它们这那就都很也还要会能可以说个不没一上下出来去吗呢吧啊呀哈嘛哦嗯呗啦')


def _repeated_cjk_phrases(replies: list[str]) -> list[str]:
    if len(replies) < 2:
        return []
    counts: dict[str, int] = {}
    for reply in replies:
        seen: set[str] = set()
        for chunk in _CJK_SEGMENT.split(reply):
            for size in (3, 2):
                for index in range(len(chunk) - size + 1):
                    phrase = chunk[index:index + size]
                    if any(char in _PLAIN_CHARS for char in phrase):
                        continue
                    seen.add(phrase)
        for phrase in seen:
            counts[phrase] = counts.get(phrase, 0) + 1
    repeated = sorted((phrase for phrase, hits in counts.items() if hits >= 2),
                      key=lambda phrase: (-len(phrase), phrase))
    picked: list[str] = []
    for phrase in repeated:
        if any(phrase in kept for kept in picked):
            continue
        picked.append(phrase)
        if len(picked) == 3:
            break
    return picked


def omit_chat_periods(text: str) -> str:
    if '```' in text or _STRUCTURED_CHAT.search(text):
        return text

    def omit(match: re.Match) -> str:
        if match['literal']:
            return match[0]
        if match['break']:
            return '\n'
        return ''

    return re.sub(
        rf'(?P<literal>{_CHAT_LITERAL.pattern})'
        r'|(?P<break>。+[ \t]*(?=[^\s。！？!?…]))'
        r'|。+|(?<![.\s])\.(?=[ \t]*\r?$)',
        omit, text, flags=re.MULTILINE,
    )


def split_chat_reply(text: str) -> list[str]:
    if '```' in text or _STRUCTURED_CHAT.search(text):
        return [text]

    parts = []
    for paragraph in re.split(r'\r?\n[ \t]*\r?\n', text):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if parts and (parts[-1].endswith(('，', '、', '：', '；', ',', ':', ';'))
                      or (len(paragraph) <= 28 and _CHAT_CONTINUATION.match(paragraph))):
            joiner = '' if parts[-1][-1] in '，、：；,;:。！？!?…~～' else '，'
            parts[-1] += joiner + paragraph
        else:
            parts.append(paragraph)
    if len(parts) > 3:
        parts = [*parts[:2], '\n\n'.join(parts[2:])]
    if len(parts) > 1:
        return parts if len(set(parts)) == len(parts) else [text]
    return parts or [text]


def repeated_chat_phrases(history, confirmed_segments=()) -> list[str]:
    def field(item, name):
        return item.get(name) if isinstance(item, dict) else getattr(item, name, None)

    recent = [' '.join(' '.join(confirmed_segments).split())] if confirmed_segments else []
    for row in reversed(history[-16:]):
        if field(row, 'role') != 'assistant':
            continue
        content = field(row, 'content')
        if isinstance(content, list):
            content = ' '.join(str(field(part, 'text') or '') for part in content if field(part, 'type') == 'text')
        if isinstance(content, str) and content.strip():
            recent.append(' '.join(content[:320].split()))
    replies = list(dict.fromkeys(recent))[:4]
    matched = [label for label, pattern in _RECURRING_PHRASING.items()
               if sum(bool(pattern.search(reply)) for reply in replies) >= 2]
    generic = [phrase for phrase in _repeated_cjk_phrases(replies)
               if not any(phrase in label or label in phrase for label in matched)]
    return [*matched, *generic][:4]


def media_label(item):
    return '表情包' if item.get('is_emoji') else MEDIA_LABELS.get(item.get('kind'),'附件')


def media_origin(item, current):
    scope = '本轮' if current else '此前引用'
    sender = item.get('sender_name') or '对方'
    message_id = item.get('native_id') or item.get('key') or ''
    return f'[{scope} · {sender}分享的{media_label(item)} · 消息 {message_id}]'


def bare_media_share(items):
    attachments = [item for item in items if item.get('kind') in MEDIA_LABELS]
    if not attachments:
        return False
    for item in items:
        if item.get('kind') in MEDIA_LABELS:
            if item.get('kind') in ('image', 'images') and str(item.get('text') or '').strip():
                return False
            continue
        if item.get('kind') != 'text':
            return False
        text = str(item.get('text') or '').strip()
        if item.get('mentioned_bot'):
            text = re.sub(r'@[^\s]+(?:\s+|$)', '', text).strip()
        if text:
            return False
    return True


def unread_share_reply(items, *, has_evidence):
    if has_evidence or not bare_media_share(items):
        return None
    attachments = [item for item in items if item.get('kind') in MEDIA_LABELS]
    labels = {media_label(item) for item in attachments}
    label = next(iter(labels)) if len(labels) == 1 else '分享'
    return f'这条{label}我这边没看清。'


def explicit_search_query(text):
    text = re.sub(r'@[^\s]+(?:\s+|$)', '', text)
    text = re.sub(r'\[(?:分享视频|分享图文|图片|表情包|分享评论)\]', '', text)
    text = text.strip()
    if re.search(r'(?:不用|不必|别|不要|不需要|无需|禁止)\s*(?:再\s*)?(?:联网|上网|网上|搜索|搜一下|查一下)', text):
        return None
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    pattern = r'^(?:请|麻烦|能不能|可以|帮我|帮忙|蓝[,， ]*)*\s*(?:联网\s*(?:搜(?:索)?|查(?:询)?|核实)?|上网\s*(?:搜(?:索)?|查(?:询)?)|网上\s*(?:搜(?:索)?|查(?:询)?)|搜索(?:一下)?|搜一下|查一下)\s*(?:一下|下)?[\s，,：:]*'
    for index,line in enumerate(lines):
        match = re.match(pattern,line)
        if match:
            query = '\n'.join([line[match.end():],*lines[index+1:]]).strip(' ，,。?？')
            return re.sub(r'https?://\S+', '', query).strip()[:240]
    return None


def format_meme_hits(hits, budget=180):
    seen = set()
    lines = []
    for term,meaning in hits:
        key = unicodedata.normalize('NFKC',term).casefold().strip()
        value = re.sub(r'\s+',' ',meaning).strip()[:65]
        if not key or not value or key in seen:
            continue
        line = f'{term}：{value}'
        if len(line) > budget:
            break
        seen.add(key)
        lines.append(line)
        budget -= len(line)+1
    return '[梗与黑话参考，供理解]\n'+'\n'.join(lines) if lines else ''
