import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

import pytest

from astrbot.core.message.components import Plain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot_plugin_douyin_dm.bridge import DouyinEvent, DouyinPlatform
from astrbot_plugin_douyin_dm.mimi_douyin.errors import BrowserError


LONG_CONTEXT = "前面那段其实是说他以为这趟会和平常一样，走到半路才发现车站已经搬走了，地图也还没更新。"
LONG_REACTION = "然后他就在群里问有没有人碰到过，结果大家都在新站等他，他一个人提前半小时去了旧站。"


@pytest.mark.parametrize(
    ("scene", "text", "expected", "model_reply", "diary"),
    [
        ("private", "先说结论。\n\n然后补个理由。\n\n最后接一句。", ["先说结论。", "然后补个理由。", "最后接一句。"], True, False),
        ("group", "笑死，它一撒娇就改口了。", ["笑死，它一撒娇就改口了。"], True, False),
        ("group", "结果我也信了\n转头才发现它又在演", ["结果我也信了", "转头才发现它又在演"], True, False),
        ("private", "问候\n\n提醒", ["问候\n\n提醒"], False, False),
        ("private", "今天去看鱼了。\n\n本来以为会下雨。", ["今天去看鱼了。\n\n本来以为会下雨。"], True, True),
        ("private", "```text\n第一行\n第二行\n```", ["```text\n第一行\n第二行\n```"], True, False),
        ("group", "1. 橘子\n2. 西瓜", ["1. 橘子\n2. 西瓜"], True, False),
        ("private", "第一段\n\n第二段\n\n第三段\n\n第四段", ["第一段", "第二段", "第三段\n\n第四段"], True, False),
        ("group", "哼\n哼\n哼", ["哼\n哼\n哼"], True, False),
        ("private", LONG_CONTEXT + LONG_REACTION, [LONG_CONTEXT, LONG_REACTION], True, False),
    ],
)
def test_chat_bubbles_follow_reply_breaks(scene, text, expected, model_reply, diary):
    async def run():
        owner = SimpleNamespace(
            config={}, context=SimpleNamespace(get_event_queue=asyncio.Queue), send_text=AsyncMock()
        )
        owner.platform = DouyinPlatform(owner)
        peer = {"key": "peer", "name": "朋友", "conversation_type": scene}
        event = DouyinEvent(owner, "job", [{"key": "msg", "kind": "text", "sender_id": "friend"}], [], [], peer=peer)
        event.get_result = lambda: SimpleNamespace(is_model_result=lambda: model_reply)
        if diary:
            event.set_extra("douyin_manual_diary_date", "2026-11-20")
        with patch.object(AstrMessageEvent, "send", new=AsyncMock()):
            await event.send(SimpleNamespace(chain=[Plain(text)]))
        assert owner.send_text.await_args_list == [call("job", part, "peer") for part in expected]

    asyncio.run(run())


def test_chat_bubbles_stop_after_unconfirmed_send():
    async def run():
        owner = SimpleNamespace(
            config={}, context=SimpleNamespace(get_event_queue=asyncio.Queue),
            send_text=AsyncMock(side_effect=[None, BrowserError("unconfirmed")]),
        )
        owner.platform = DouyinPlatform(owner)
        peer = {"key": "peer", "name": "朋友", "conversation_type": "private"}
        event = DouyinEvent(owner, "job", [{"key": "msg", "kind": "text"}], [], [], peer=peer)
        event.get_result = lambda: SimpleNamespace(is_model_result=lambda: True)
        with patch.object(AstrMessageEvent, "send", new=AsyncMock()):
            with pytest.raises(BrowserError, match="unconfirmed"):
                await event.send(SimpleNamespace(chain=[Plain("第一段\n\n第二段\n\n第三段")]))
        assert owner.send_text.await_args_list == [call("job", "第一段", "peer"), call("job", "第二段", "peer")]

    asyncio.run(run())
