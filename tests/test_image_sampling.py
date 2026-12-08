from io import BytesIO
from types import SimpleNamespace

from PIL import Image

from astrbot_plugin_douyin_dm.mimi_douyin import image_sampling, perception
from astrbot_plugin_douyin_dm.comment_share import _description_text, _image_data


def _animated_gif(frame_count=6):
    frames = [Image.new("RGB", (16, 16), (index * 30, 0, 0)) for index in range(frame_count)]
    output = BytesIO()
    frames[0].save(output, format="GIF", save_all=True, append_images=frames[1:], duration=40, loop=0)
    return output.getvalue()


def test_animated_image_samples_multiple_frames():
    frame, count, animated = image_sampling.sampled_image(_animated_gif(), max_frames=6)

    assert animated is True
    assert count == 6
    assert frame.size == (1024, 1536)


def test_static_image_stays_a_single_frame():
    source = BytesIO()
    Image.new("RGB", (16, 16), "white").save(source, format="PNG")

    frame, count, animated = image_sampling.sampled_image(source.getvalue(), max_frames=6)

    assert animated is False
    assert count == 1
    assert frame.size == (16, 16)


def test_comment_image_uses_the_same_animation_frames():
    data_url, count, animated = _image_data(_animated_gif())

    assert data_url.startswith("data:image/jpeg;base64,")
    assert count == 6
    assert animated is True


def test_animated_image_prompt_does_not_expose_frame_assembly():
    text = _description_text("聊天图片", animated=True)

    assert "连续动作" in text
    assert "拼图" not in text
    assert "帧" not in text


def test_frame_defaults_sample_twenty_video_frames():
    owner = SimpleNamespace(config={})

    assert perception._frame_settings(owner)['count'] == 20
    assert perception._frame_settings(owner)['short_max'] == 16
    assert perception._frame_settings(owner, short_share=True)['short_max'] == 12
