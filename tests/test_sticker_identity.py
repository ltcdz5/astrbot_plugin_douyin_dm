from io import BytesIO

from PIL import Image, ImageDraw

from astrbot_plugin_douyin_dm import sticker_identity


def png(shift=0, pixel=0):
    image = Image.new('RGB', (64, 64), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((8 + shift, 8, 40 + shift, 40), fill='black')
    buffer = BytesIO()
    image.save(buffer, format='PNG')
    return buffer.getvalue()


def test_identical_bytes_are_the_same_sticker():
    raw = png()
    first = sticker_identity.fingerprint(raw)
    second = sticker_identity.fingerprint(raw)
    assert first['sha256'] == second['sha256']
    assert sticker_identity.distance(first['dhash'], second['dhash']) == 0


def test_recompressed_copy_stays_close_enough_to_match():
    first = sticker_identity.fingerprint(png())
    second = sticker_identity.fingerprint(png())
    assert sticker_identity.distance(first['dhash'], second['dhash']) <= sticker_identity.SAME_MAX_DISTANCE


def test_different_pictures_are_not_claimed_as_the_same():
    first = sticker_identity.fingerprint(png(0))
    second = sticker_identity.fingerprint(png(24))
    assert sticker_identity.distance(first['dhash'], second['dhash']) > sticker_identity.SAME_MAX_DISTANCE


def test_sent_sticker_is_remembered_and_recognised_later():
    rows = {}
    ledger = type('Ledger', (), {
        'get': lambda self, key: rows.get(key),
        'put': lambda self, key, value: rows.__setitem__(key, value),
    })()
    print_out = sticker_identity.fingerprint(png())
    sticker_identity.remember_sent(ledger, 'friend', print_out, '小丑')
    note = sticker_identity.compare_with_sent(ledger, 'friend', print_out)
    assert '同一张表情' in note and '小丑' in note


def test_unfamiliar_sticker_gets_no_identity_note():
    rows = {}
    ledger = type('Ledger', (), {
        'get': lambda self, key: rows.get(key),
        'put': lambda self, key, value: rows.__setitem__(key, value),
    })()
    sticker_identity.remember_sent(ledger, 'friend', sticker_identity.fingerprint(png(0)), '小丑')
    note = sticker_identity.compare_with_sent(ledger, 'friend', sticker_identity.fingerprint(png(24)))
    assert note == ''
