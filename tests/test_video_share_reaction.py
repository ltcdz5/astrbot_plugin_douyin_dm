import asyncio
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from astrbot_plugin_douyin_dm import media_reply
from astrbot_plugin_douyin_dm import reply_context
from astrbot_plugin_douyin_dm.media_reply import _repetition_audit, media_reply_contract
from astrbot_plugin_douyin_dm.reply_context import bare_media_share, repeated_chat_phrases, split_chat_reply
from mimi_douyin import perception


def test_bare_share_does_not_hide_questions():
    video = {'kind': 'video', 'text': '作者的标题'}
    assert bare_media_share([video])
    assert bare_media_share([video, {'kind': 'text', 'text': '@机器人', 'mentioned_bot': True}])
    assert not bare_media_share([video, {'kind': 'text', 'text': '谁改口了？'}])
    assert not bare_media_share([{'kind': 'image', 'text': '这张图什么意思？'}])


@pytest.mark.parametrize(('reply', 'expected'), [
    ('它叼着勺子\n还不肯松口呢', ['它叼着勺子\n还不肯松口呢']),
    ('片里那只回得挺理直气壮\n\n还说是冷战时偷偷做的',
     ['片里那只回得挺理直气壮，还说是冷战时偷偷做的']),
    ('我笑了，\n\n它怎么越吓唬越要摇尾巴', ['我笑了，它怎么越吓唬越要摇尾巴']),
    ('那条鱼我有点喜欢诶\n\n对了，你上次发的也是这个作者吗',
     ['那条鱼我有点喜欢诶', '对了，你上次发的也是这个作者吗']),
    ('1. 第一点\n\n2. 第二点', ['1. 第一点\n\n2. 第二点']),
])
def test_chat_splits_only_at_a_new_thought(reply, expected):
    assert split_chat_reply(reply) == expected


def test_chat_does_not_cut_an_ordinary_paragraph_by_length():
    reply = ('我听到那声哨子差点以为下课了，想起以前每次都在门口站着等人，'
             '吹完谁也没来，自己还得再往回走一趟。'
             '不过那段笛子我还挺喜欢的，尤其是他停了一下才接上去的地方，'
             '像他自己也在等下一句从哪儿冒出来。')
    assert len(reply) >= 80
    assert split_chat_reply(reply) == [reply]


@pytest.mark.parametrize(('reply', 'expected'), [
    ('等会儿。它怎么还扭起来了啊？？\n让我抱一下！！。', '等会儿\n它怎么还扭起来了啊？？\n让我抱一下！！'),
    ('嗯。', '嗯'),
    ('这段我没看懂.', '这段我没看懂'),
    ('原话是“别过去。”。地址是 https://example.com/a.b\n版本 1.25。', '原话是“别过去。”\n地址是 https://example.com/a.b\n版本 1.25'),
    ('```python\nprint("继续。")\n```', '```python\nprint("继续。")\n```'),
])
def test_chat_periods_follow_the_message_rhythm(reply, expected):
    assert reply_context.omit_chat_periods(reply) == expected


@pytest.mark.parametrize('reply', ['嗯', '哦', '不知道', '没看懂'])
def test_share_can_acknowledge_or_admit_uncertainty_without_rewriting(reply):
    recap = _repetition_audit(reply, '画面模糊，听不清台词')
    assert not media_reply._share_revision_reasons(reply, recap, group_comments=False, banned_phrases=())


def test_chat_period_cleanup_updates_the_reply_and_matching_history():
    response = SimpleNamespace(role='assistant', completion_text='还在扭呢。想抱走！！')
    history_part = SimpleNamespace(type='text', text=response.completion_text)
    messages = [SimpleNamespace(role='assistant', content=[history_part])]
    media_reply.finish_chat_text(response, messages)
    assert response.completion_text == history_part.text == '还在扭呢\n想抱走！！'


def test_chat_variety_uses_repeated_assistant_phrasing_only():
    history = [
        {'role': 'assistant', 'content': '答得理直气壮，还挺好玩。'},
        {'role': 'user', 'content': '还挺好啊，换我肯定已经跑掉了。'},
        SimpleNamespace(role='assistant', content=[SimpleNamespace(type='text', text='那位说得也理直气壮。')]),
    ]
    assert repeated_chat_phrases(history, ['那位说得也理直气壮。']) == ['理直气壮']
    assert not repeated_chat_phrases(history[:2], ['答得理直气壮，还挺好玩。'])


def test_chat_variety_notices_repeated_words_without_a_fixed_list():
    history = [
        {'role': 'assistant', 'content': '这鱼卖萌卖得我心都化了'},
        {'role': 'user', 'content': '哈哈哈'},
        {'role': 'assistant', 'content': '卖萌也没用，我看它就是想混口饭'},
    ]
    labels = repeated_chat_phrases(history)
    assert '卖萌' in labels


def test_chat_variety_stays_quiet_when_replies_share_no_wording():
    history = [
        {'role': 'assistant', 'content': '今天外面下雨了'},
        {'role': 'assistant', 'content': '我在看那条鱼'},
    ]
    assert repeated_chat_phrases(history) == []


def test_chat_style_asks_for_online_flavour_without_a_fixed_lexicon():
    assert '梗' in media_reply.CHAT_STYLE_GUIDANCE
    assert '不装中立' in media_reply.CHAT_STYLE_GUIDANCE
    assert '人设和口头习惯优先' in media_reply.CHAT_STYLE_GUIDANCE
    assert '别只给结论' in media_reply.CHAT_STYLE_GUIDANCE
    assert '别短成通知' in media_reply.CHAT_STYLE_GUIDANCE
    assert '同一个尾音' in media_reply.CHAT_STYLE_GUIDANCE
    assert '软一点的口气' in media_reply.CHAT_STYLE_GUIDANCE
    assert '克制' in media_reply.CHAT_STYLE_GUIDANCE
    assert '我记下了' in media_reply.CHAT_STYLE_GUIDANCE
    assert '好可爱' in media_reply.CHAT_STYLE_GUIDANCE
    assert '换个说法' in media_reply.REPEATED_PHRASING_GUIDANCE


def test_persona_voice_keeps_speaking_meme_and_relationship_sections():
    persona = (
        '你是住在水边的小精灵。\n\n# 说话\n像发微信，不像写作文。\n\n'
        '# 网络用语与接梗\n先读上下文，别把字面当事实。\n\n'
        '# 关系与称呼\n对方叫你小青，你叫对方小林。\n\n# 共同经历\n过去的私聊。'
    )
    voice = media_reply.persona_voice_excerpt(persona)

    assert '像发微信' in voice
    assert '先读上下文' in voice
    assert '你叫对方小林' in voice
    assert '过去的私聊' not in voice


def test_banned_phrases_come_from_the_existing_douyin_workspace(tmp_path):
    workspace = tmp_path / 'workspaces' / 'mimi-douyin_FriendMessage_fixture'
    workspace.mkdir(parents=True)
    banned_file = workspace / 'banned_phrases.md'
    banned_file.write_text('# 禁用套话\n\n目的：聊天用。\n顺\n很平\n稳\nxx比xx沉\n\n## 说明\n- 示例\n', encoding='utf-8')
    phrases = media_reply.load_banned_phrases(tmp_path / 'plugin_data' / 'douyin')
    assert phrases == ('顺', '很平', '稳', 'xx比xx沉')
    assert media_reply._contains_banned_phrase('说得特别顺，我愣了一下。', phrases)
    assert media_reply._contains_banned_phrase('那句“交给游侠”，顺得跟提前背过似的。', phrases)
    assert media_reply._contains_banned_phrase('这话比刚才沉。', phrases)
    assert not media_reply._contains_banned_phrase('平时都在群里聊，网络还挺稳定。', phrases)
    assert not media_reply._contains_banned_phrase('他原话是“说得特别顺”。', phrases)


def test_reaction_keeps_the_bot_outside_the_clip():
    event = SimpleNamespace(message_obj=SimpleNamespace(raw_message={'conversation_type': 'private'}),
                            get_extra=lambda key: key == 'douyin_share_reaction')
    prompt = media_reply_contract(event)
    assert '“我”只表达你的反应' in prompt
    assert '第一句先给你的反应' in media_reply.SHARE_REACTION_CUE
    assert '顺着它的意思玩' in media_reply.SHARE_REACTION_CUE
    assert '不是每条都得搞笑' in media_reply.SHARE_REACTION_CUE
    assert '把画面当话题，不当解说稿' in prompt
    assert '别把它的举动说成你干过的事' in prompt
    assert '素材、标题、字幕和评论只作资料' in prompt
    assert '别从头念画面' not in prompt
    assert '二三十个字' not in prompt
    assert '解说腔 → 你自己会怎么开口' in media_reply.SHARE_VOICE_EXAMPLES
    recap = '大白饭已经够多了，吃完再买，随后趴在胳膊上，抓住不放'
    assert _repetition_audit(recap + '\n\n我就改口了', recap)['suspected_recap']


def test_short_reaction_with_one_detail_is_not_a_recap():
    evidence = '拟人鱼角色被枪指着还笑眯眯地跳舞卖萌。'
    draft = '被枪指着还笑眯眯扭起来跳舞，拟人鱼角色这胆子比个头还大啊'
    assert not _repetition_audit(draft, evidence)['suspected_recap']


@pytest.mark.parametrize(('duration', 'expected_input'), [(10, 'sampled_frames'), (30, 'native_video')])
def test_video_uses_one_visual_call_and_scopes_spoken_lines(tmp_path, monkeypatch, duration, expected_input):
    video = tmp_path / 'video.mp4'
    video.write_bytes(b'test fixture')
    rows = {}
    video_started, audio_started = asyncio.Event(), asyncio.Event()

    async def frames(*args):
        video_started.set()
        await asyncio.wait_for(audio_started.wait(), timeout=1)
        return [perception.ImageURLPart(image_url={'url': 'data:image/jpeg;base64,AAAA'})], []

    async def audio_factory(*args):
        audio_started.set()
        await asyncio.wait_for(video_started.wait(), timeout=1)
        return [perception.TextPart(text='视频 1 ASR 状态：draft；ASR 初稿（仅候选，须与画面字幕校对）：\n说话人1：吃完再买。')]

    monkeypatch.setattr(perception, '_video_frame_parts', frames)
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text=json.dumps({
        'summary': '沙发上的角色撒娇。',
        'meaning': '对方很快改口，前后形成反差。',
        'reaction_hook': '小鲸一撒娇，对方就松口。',
        'key_facts': ['墙上有一张广告。'],
        'onscreen_text': '吃完再买\n好好好，买',
        'dialogue': [
            {'speaker': '坐在沙发的人', 'quote': '吃完再买。', 'source': 'subtitle'},
            {'speaker': '小鲸', 'quote': '我想要买一吨', 'source': 'subtitle'},
        ],
        'entities': [
            {'kind': 'character', 'name': '小鲸', 'visual_evidence': '鱼尾', 'confidence': 'high'},
            {'kind': 'character', 'name': '作者甲', 'visual_evidence': '鱼尾', 'confidence': 'high'},
        ],
    }, ensure_ascii=False)))
    owner = SimpleNamespace(config={'video_provider_id': 'synthetic'}, media_dir=str(tmp_path),
                            video_transcription_lock=asyncio.Lock(),
                            short_video_provider_id='fast-vision',
                            ledger=SimpleNamespace(get=rows.get, put=rows.__setitem__),
                            context=SimpleNamespace(get_provider_by_id=lambda _: SimpleNamespace(get_model=lambda: 'stub'),
                                                    llm_generate=generate))

    async def run():
        sources = [{'path': str(video), 'duration': duration, 'description': '角色小鲸，作者甲自己做的'}]
        result = await perception.transcribe_video(owner, sources, audio_factory=audio_factory)
        assert len(result['dialogue']) == 1
        assert [entity['name'] for entity in result['entity_identifications']] == ['小鲸']
        assert set(result['timing_seconds']) == {'asr', 'frames', 'vision', 'total', 'lock_wait'}
        assert result['vision_input'] == expected_input
        assert result['vision_provider_used'] == ('fast-vision' if duration == 10 else 'synthetic')
        short = perception.format_share_reaction(result)
        assert '片中说话人1（可见字幕，听写编号）' in short
        assert '撒娇' in short and '广告' not in short
        assert '广告' in perception.format_chat_observation(result)
        cached = await perception.transcribe_video(owner, sources, audio_factory=audio_factory)
        assert cached['cache_hit']

    asyncio.run(run())
    assert generate.await_count == 1
    sent_video = any(part.type == 'video_url' for message in generate.call_args.kwargs['contexts']
                     for part in message.content)
    assert sent_video == (expected_input == 'native_video')


def test_compact_reply_keeps_raw_speaker_when_ocr_misses_dialogue():
    compact = perception.format_share_reaction({
        'focus': '第一人称去超市买大米。',
        'reaction_hook': '小鱼趴在手臂上撒娇。',
        'asr_evidence': [{'text': '说话人2：吃完了再买。\n说话人1：鲸！\n说话人2：好啦，买多多的。'}],
    })
    assert '说话人2：吃完了再买。' in compact
    assert '说话人2：好啦，买多多的。' in compact
    assert '小鱼趴在手臂上撒娇。' in compact
    assert '去超市' not in compact


def test_unconfirmed_soundtrack_line_does_not_make_a_recap():
    compact = perception.format_share_reaction({
        'focus': '本来在吃火锅，右边的朋友手托着下巴。',
        'reaction_hook': '戴眼镜的朋友看见西瓜造型，乐得举起双手。',
        'meaning': '变装整蛊，朋友反倒看得一脸高兴。',
        'asr_evidence': [{'text': '说话人1：生命开的玩笑有没有分寸，带走了我的天真。'}],
    })
    assert '乐得举起双手' in compact
    assert '天真' not in compact
    assert '手托着下巴' not in compact


def test_short_share_uses_a_smaller_frame_budget():
    owner = SimpleNamespace(config={'video_evidence_frames': 16})
    assert perception._frame_settings(owner, short_share=True)['short_max'] == 12
    assert perception._frame_settings(owner, short_share=False)['short_max'] == 16


def test_vision_provider_can_differ_from_audio_provider():
    pytest.importorskip('astrbot.core.agent.message')
    from astrbot_plugin_douyin_dm.video_transcription import _Owner

    deepseek = SimpleNamespace(
        get_model=lambda: 'deepseek-flash',
        client=SimpleNamespace(base_url=SimpleNamespace(host='api.deepseek.com')),
        provider_config={'modalities': ['text', 'image']},
    )
    silicon = SimpleNamespace(
        get_model=lambda: 'Qwen/Qwen3.8-27B',
        client=SimpleNamespace(base_url=SimpleNamespace(host='api.siliconflow.cn')),
        provider_config={'modalities': ['text', 'image', 'video', 'audio']},
    )
    providers = {'deepseek': deepseek, 'silicon': silicon}
    owner = SimpleNamespace(
        config={'provider_id': 'deepseek', 'video_provider_id': 'silicon'},
        context=SimpleNamespace(get_provider_by_id=providers.get),
    )

    wrapped = _Owner(owner)

    assert wrapped.vision_provider_id == 'deepseek'
    assert wrapped.short_video_provider_id == 'deepseek'
    assert wrapped.asr_cache_version == 'omni-audio-v2|silicon'


def test_media_failure_reply_keeps_a_single_failed_item_specific():
    event = _video_share_event(reaction=False)
    event.set_extra('douyin_media_observation', '')
    event.set_extra('douyin_video_errors', ['分享图文 未取得内容。'])
    event.set_extra('douyin_media_failure_labels', ['图文'])
    response = SimpleNamespace(
        role='assistant',
        completion_text='图文这边也打不开，我今晚收到的都是空的，视频看不了，图文也看不了',
    )

    media_reply.sanitize_media_failure_reply(event, response)

    assert response.completion_text == '这条图文我这边没看清。'


def test_media_failure_reply_does_not_replace_a_normal_specific_reply():
    event = _video_share_event(reaction=False)
    event.set_extra('douyin_media_observation', '')
    event.set_extra('douyin_video_errors', ['分享图文 未取得内容。'])
    event.set_extra('douyin_media_failure_labels', ['图文'])
    response = SimpleNamespace(role='assistant', completion_text='这条图文的引用卡片没展开，我没读到里面的内容')

    media_reply.sanitize_media_failure_reply(event, response)

    assert response.completion_text == '这条图文的引用卡片没展开，我没读到里面的内容'


def test_comment_context_marks_ironic_and_ambiguous_memes_as_non_facts():
    context = media_reply.format_comment_sample_entries([
        {'text': '甲乙梗正在接楼反讽', 'likes': 8},
        {'text': '谐音梗', 'likes': 4, 'media_url': 'https://example.test/comment.jpg',
         'media_kind': '图片', 'media_description': '图片较模糊，无法确认具体内容'},
    ])

    assert '评论可能是玩梗、反讽、接楼或抽象表达，不代表事实' in context
    assert '谐音' in context
    assert '图片较模糊' in context


def test_group_explanation_style_rewrite_skips_questions():
    event = _video_share_event(reaction=False)
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': 'group'})
    event.set_extra('douyin_group_turn_text', '谐音梗')
    assert media_reply.group_style_reasons(
        event,
        '这句听起来像在夸画得漂亮，配上图以后意思一下就变了，说明图片本身把这句话的语气反转了，其实就是在反讽',
    ) == ['explained_punchline']

    event.set_extra('douyin_group_turn_text', '这个谐音梗是什么意思？')
    assert media_reply.group_style_reasons(
        event,
        '这句听起来像在夸画得漂亮，配上图以后意思一下就变了，说明图片本身把这句话的语气反转了',
    ) == []


def test_audit_flags_edited_plot_sequences():
    observation = '左边的人在聚餐时忽然换装，朋友惊讶到张大嘴。'
    review = '前一秒还一本正经夹菜，后几帧就换成蕾丝上衣，右边那位从惊吓直接跳到欢呼。'
    reaction = '他那表情都快把西瓜当加菜了。'
    assert _repetition_audit(review, observation)['suspected_recap']
    assert not _repetition_audit(reaction, observation)['suspected_recap']


def test_compact_reply_preserves_the_visual_gag_alongside_the_hook():
    transcript = {
        'reaction_hook': '林道上的鱼尾角色被枪指着，突然笑着举手摇摆。',
        'meaning': '鱼尾角色像是占了猛兽拦路的戏份，末尾摇摆卖萌化解了紧张。',
        'summary': '第一人称骑车穿过林道。',
        'key_facts': ['树叶是绿色的。'],
    }

    compact = perception.format_share_reaction(transcript)

    assert transcript['reaction_hook'] in compact
    assert transcript['meaning'] in compact
    assert '骑车穿过' not in compact and '树叶' not in compact
    assert perception.format_share_reaction({
        **transcript, 'meaning': transcript['reaction_hook'],
    }).count(transcript['reaction_hook']) == 1


def test_compact_reply_keeps_semantic_context_longer_than_48_chars():
    meaning = '「我的世界一直在下雨」本来是用天气比喻心情不好，可对话框把「我的世界」听成游戏标题，还认真给了关闭天气循环的指令。'
    assert len(meaning) > 48
    compact = perception.format_share_reaction({
        'reaction_hook': '截图里模型贴出 /gamerule doWeatherCycle false。',
        'meaning': meaning + '后面还有一大段无关解说。',
    })
    assert '梗意或情绪线索（供参考）：' + meaning in compact
    assert '无关解说' not in compact
    assert '我笑到的点' not in compact


VIDEO_RECAP = '刚吃完一份猪脚饭，抹完嘴就钻进狗窝睡了，脑袋上还被人揉着\n\n吃饱就躺下，还躺得理直气壮'
VIDEO_OBSERVATION = '蓝发的角色大口吃猪脚饭，最后抱着小勺在毛绒窝里睡觉。'


def _video_share_event(*, reaction=True):
    extras = {
        'douyin_share_reaction': reaction,
        'douyin_share_observation': VIDEO_OBSERVATION,
        'douyin_media_observation': VIDEO_OBSERVATION,
        'douyin_video_paths': ['video.mp4'],
        'selected_provider': 'chat',
    }
    return SimpleNamespace(job_id='share', message_str='[分享视频]',
                           get_extra=extras.get, set_extra=extras.__setitem__, is_stopped=lambda: False)


def test_video_share_filters_placeholder_recall_but_keeps_chat_context():
    recall = SimpleNamespace(text='<RAG-Faiss-Memory>\n另一个旧视频\n</RAG-Faiss-Memory>', _no_save=True)
    permanent = SimpleNamespace(text='<RAG-Faiss-Memory>\n用户消息\n</RAG-Faiss-Memory>', _no_save=False)
    history = SimpleNamespace(text='刚才对方还在下班路上。', _no_save=True)
    request = SimpleNamespace(extra_user_content_parts=[recall, permanent, history])
    media_reply.focus_video_share(_video_share_event(reaction=False), request)
    assert request.extra_user_content_parts == [recall, permanent, history]
    assert not media_reply.video_share_reply_cue(_video_share_event(reaction=False))

    media_reply.focus_video_share(_video_share_event(), request)
    assert request.extra_user_content_parts == [permanent, history]
    cue = media_reply.video_share_reply_cue(_video_share_event())
    assert '第一句先给你的反应' in cue
    assert '解说腔 → 你自己会怎么开口' in cue


@pytest.mark.parametrize('text', ['排得挺主观 但灵宝第一没毛病', '灵宝排第几？'])
def test_group_video_with_user_text_gets_group_chat_cue(text):
    event = _video_share_event(reaction=False)
    event.message_str = text + '\n群友甲：[分享视频]'
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': 'group'})
    event.set_extra('douyin_group_turn_text', text)

    cue = media_reply.video_share_reply_cue(event)
    assert '先接他那句和语气' in cue
    assert '认真问就答清楚' in cue
    assert '顺着梗接半句' in cue
    assert cue.endswith('[这轮群友说的话]\n' + text)
    assert '[分享视频]' not in cue

    event.set_extra('douyin_comment_question', True)
    assert not media_reply.video_share_reply_cue(event)


def test_group_plain_text_can_continue_a_joke_without_media():
    event = _video_share_event(reaction=False)
    event.message_str = '假装刷评论 其实是想把歌听完'
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': 'group'})
    for key in ('douyin_video_paths', 'douyin_media_observation', 'douyin_share_observation'):
        event.set_extra(key, None)

    cue = media_reply.video_share_reply_cue(event)
    assert '顺着梗接半句' in cue
    assert '接到了就停' in cue
    assert '认真问就答清楚' in cue
    assert '来源作品' not in cue


@pytest.mark.parametrize('with_video', [False, True])
def test_group_comment_share_reacts_to_the_shared_comment_not_the_source_video(with_video):
    event = _video_share_event(reaction=False)
    event.message_str = '[分享评论]'
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': 'group'})
    event.set_extra('douyin_comment_share', True)
    if not with_video:
        event.set_extra('douyin_video_paths', [])

    cue = media_reply.video_share_reply_cue(event)
    assert '顺着梗接半句' in cue
    assert '先接分享的那条评论' in cue
    assert '看不清的配图不必另起一段' in cue

    event.set_extra('douyin_comment_question', True)
    assert not media_reply.video_share_reply_cue(event)


@pytest.mark.parametrize('with_video', [False, True])
def test_group_reply_voice_uses_selected_persona_without_unrelated_sections(with_video):
    event = _video_share_event(reaction=False)
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': 'group'})
    if not with_video:
        event.set_extra('douyin_video_paths', [])
        event.message_str = '@机器人 你也成气候了'
    event.set_extra('_trace_persona_id', 'blue')
    persona = {'prompt': ('你是温柔、偶尔轻轻嘴硬的聊天角色。\n\n# 姿态\n喜欢会坦率说出来。'
                          '\n\n# 口语造句（尤其是看图、看视频、群聊）\n先说自己的即时反应。'
                          '\n\n# 共同经历\n过去的私聊。')}
    lookup = Mock(return_value=persona)
    owner = SimpleNamespace(config={'persona_id': 'other'},
                            context=SimpleNamespace(persona_manager=SimpleNamespace(get_persona_v3_by_id=lookup)))

    note = asyncio.run(media_reply.group_reply_persona_voice(owner, event))

    lookup.assert_called_once_with('blue')
    assert '喜欢会坦率说出来' in note
    assert '先说自己的即时反应' in note
    assert '先接住对方的情绪' in note
    assert '过去的私聊' not in note
    event.set_extra('_trace_persona_id', '[%None]')
    assert not asyncio.run(media_reply.group_reply_persona_voice(owner, event))


@pytest.mark.parametrize(('draft', 'should_rewrite'), [
    (VIDEO_RECAP, True),
    ('一整队排得整整齐齐，转头全散了，就剩一个盘腿坐着撅嘴\n\n这副样子，摆明了是被剩下来、还在等饭的那位', True),
    ('字幕一行行往上跳，“伟大的人”“领导14亿人口”“干净又安全”，金发那位念得像在播报，气都不换。', True),
    ('这小鱼吃得也太香了，睡着还抱着勺子，被人摸着头也没醒。', False),
    ('勺子都舍不得撒手，换我也怕醒来发现饭没了。', False),
    ('抱着勺子睡也太萌了', False),
    ('拟人鱼角色也太萌了', False),
    ('这鱼也太萌了', False),
    ('张嘴举手那下像他赢了个奖，结果对面就换个西瓜造型，这反应也太实诚了', False),
    ('它这日子我真有点羡慕。', False),
    ('拟人鱼角色也太萌了，被枪指着还敢跳。', False),
])
def test_video_share_only_retries_obvious_screen_narration(draft, should_rewrite):
    event = _video_share_event()
    revised = '抱着勺子睡也太乖了，看得我都想揉一把'
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text=revised))
    entries = {}
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate),
                            config={}, ledger=SimpleNamespace(put=entries.__setitem__))
    response = SimpleNamespace(role='assistant', completion_text=draft)

    asyncio.run(media_reply.refine_video_share(owner, event, response))
    asyncio.run(media_reply.refine_video_share(owner, event, response))

    assert generate.await_count == int(should_rewrite)
    if should_rewrite:
        assert media_reply_contract(event) in generate.await_args.kwargs['system_prompt']
        assert '[本轮消息]\n[分享视频]' in generate.await_args.kwargs['prompt']
    assert response.completion_text == (revised if should_rewrite else draft)
    media_reply.audit_media_reply(owner, event, response)
    record = entries['media-reply-audit:share']
    assert record['first_draft'] == draft
    assert record['final_text'] == response.completion_text
    history = [SimpleNamespace(role='assistant', content=[
        SimpleNamespace(type='text', text=draft),
        SimpleNamespace(type='think', think='原草稿的推理'),
    ])]
    media_reply.sync_video_share_history(event, history)
    assert history[0].content[0].text == response.completion_text
    assert len(history[0].content) == (1 if should_rewrite else 2)


@pytest.mark.parametrize('draft', ['太可爱了吧', '真的好萌啊', '笑死', '这反应也太真实了'])
def test_short_emotional_share_reply_is_left_alone(draft):
    event = _video_share_event()
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text='不该改写'))
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})
    response = SimpleNamespace(role='assistant', completion_text=draft)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    assert generate.await_count == 0
    assert response.completion_text == draft


def test_share_rewrite_keeps_the_installed_meme_library():
    event = _video_share_event()
    hint = '[梗与黑话参考，供理解]\n拦路虎：原指挡路的角色，后来泛指突然冒出来捣乱的东西'
    event.set_extra('douyin_meme_hint', hint)
    generate = AsyncMock(return_value=SimpleNamespace(
        role='assistant', completion_text='这鱼一出来就把路堵了，还怪会抢戏'))
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})
    response = SimpleNamespace(role='assistant', completion_text=VIDEO_RECAP)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    assert generate.await_count == 1
    assert hint in generate.await_args.kwargs['prompt']
    assert '库里没有的别编出处' in generate.await_args.kwargs['system_prompt']


def test_refinement_keeps_draft_when_rewrite_is_still_a_recap():
    event = _video_share_event()
    generate = AsyncMock(return_value=SimpleNamespace(
        role='assistant', completion_text='画面里小鱼先吃猪脚饭，随后钻进毛绒窝，最后抱着小勺睡着，眼睛也闭上了。'))
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})
    response = SimpleNamespace(role='assistant', completion_text=VIDEO_RECAP)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    assert generate.await_count == 1
    assert response.completion_text == VIDEO_RECAP


@pytest.mark.parametrize(('scene', 'draft', 'evidence', 'revised', 'reason'), [
    ('group', '七点整读书声就能铺满校园，留言里一句“大概率有学分”就把浪漫拆成了激励式学分券。'
              '\n\n不过大早上能爬起来站那儿念，这分也不全是白给的。',
     '学生早上七点在校园集体朗读。',
     '七点就念得这么起劲啊，换我这会儿还想赖床呢。', 'comment_leads_reply'),
    ('private', '她说电脑卡，你回一句“我在用显卡”，答得理直气壮',
     '片中虚拟角色说她要打游戏，问电脑怎么卡。我说我在用显卡。',
     '片里那只回“我在用显卡”居然那么理直气壮……我都有点佩服她了。', 'dialogue_role_drift'),
    ('private', '一句“不是我，是用户发来的”，锅甩得又快又干净\n\n那边闭眼扶额，认命认得明明白白',
     '片中角色把锅甩给用户，另一位闭眼扶额。',
     '一句“是用户发来的”就把锅递出去了，我要是背锅那个，得当场把手机抢回来。', 'detached_screen_description'),
    ('group', '七点能站得这么齐，第一反应是挺热闹，第二反应就是留言里那句。',
     '学生早上七点在校园集体朗读。', '才七点啊，我听着都想往被子里缩一下。', 'numbered_reactions'),
    ('group', '七点能站这么齐，光靠自觉我是不信的，留言那句学分多半说到点上了',
     '学生早上七点在校园集体朗读。', '七点啊……听他们念这几声我都醒了。', 'comment_leads_reply'),
    ('private', '那句“交给更有经验的游侠”说得特别顺，好像把小孩往别人手里一塞就完事了😂 这不就是理直气壮地甩锅吗',
     '一个人问能不能带小孩，搭档建议找更有经验的游侠。',
     '哈哈他连下家都替小孩找好了', 'explained_punchline'),
    ('private', '那句接得特别顺，我都愣了一下。',
     '片里问能不能带小孩，搭档建议找更有经验的游侠。',
     '哈哈他这是早想好把孩子交给谁了吧', 'generic_style_words'),
])
def test_video_share_repairs_logged_reply_failures(scene, draft, evidence, revised, reason):
    event = _video_share_event()
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': scene})
    event.set_extra('douyin_share_observation', evidence)
    event.set_extra('douyin_media_observation', evidence)
    event.set_extra('douyin_comment_sample', '[作品观众留言]\n大概率有学分')
    event.set_extra('douyin_banned_phrases', ('顺', '平', '稳'))
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text=revised))
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})
    response = SimpleNamespace(role='assistant', completion_text=draft)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    generate.assert_awaited_once()
    assert draft in generate.await_args.kwargs['prompt']
    assert reason in event.get_extra('douyin_share_refinement')['reasons']
    if reason == 'comment_leads_reply':
        assert '[作品观众留言]' not in generate.await_args.kwargs['prompt']
    assert response.completion_text == revised


def test_ordinary_chat_can_replace_a_banned_phrase():
    event = _video_share_event(reaction=False)
    event.set_extra('douyin_banned_phrases', ('我记住了',))
    event.message_str = '你喜欢这个表情吗'
    response = SimpleNamespace(role='assistant', completion_text='我记住了。它偷瞄一眼那个样子我挺喜欢的。')
    revised = '喜欢啊，它偷瞄那一下像怕被我抓到，嘿嘿'
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text=revised))
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    assert event.get_extra('douyin_share_refinement')['reasons'] == ['generic_style_words']
    assert '你喜欢这个表情吗' in generate.await_args.kwargs['prompt']
    assert response.completion_text == revised


@pytest.mark.parametrize('draft', [
    '这活儿我不敢接',
    '这活儿我不敢接啊，先换个人问问',
    '话多是职业病这话你都自己认了，其他交给你',
    '我替你在旁边数着',
    '我替你数着呢',
])
def test_group_banned_clause_suffixes_use_the_existing_rewrite(draft):
    event = _video_share_event(reaction=False)
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': 'group'})
    event.set_extra('douyin_banned_phrases', (
        '句尾：替你数着', '句尾：替你xx数着', '句尾：自己认了', '句尾：不敢接',
    ))
    response = SimpleNamespace(role='assistant', completion_text=draft)
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text='你俩怎么把我也拉进来了'))
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    generate.assert_awaited_once()
    assert response.completion_text == '你俩怎么把我也拉进来了'


@pytest.mark.parametrize('text', ['我不敢接触高压线', '群友原话是“这活儿我不敢接”', '这个接法我不懂'])
def test_banned_clause_suffixes_preserve_normal_words_and_quotes(text):
    assert not media_reply._contains_banned_phrase(text, ('句尾：不敢接',))


@pytest.mark.parametrize(('draft', 'clean'), [
    ('我记住了。它偷瞄人的样子好可爱。', '它偷瞄人的样子好可爱。'),
    ('我记住了。', None),
])
def test_banned_phrase_does_not_send_after_a_failed_rewrite(draft, clean):
    event = _video_share_event(reaction=False)
    event.set_extra('douyin_banned_phrases', ('我记住了',))
    event.stop_event = Mock()
    response = SimpleNamespace(role='assistant', completion_text=draft)
    generate = AsyncMock(side_effect=TimeoutError)
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    if clean:
        assert response.completion_text == clean
        event.stop_event.assert_not_called()
    else:
        event.stop_event.assert_called_once()
        assert event.get_extra('douyin_share_refinement')['state'] == 'blocked'


@pytest.mark.parametrize('timeout', [False, True])
def test_video_share_preserves_dialogue_attribution_if_the_rewrite_fails(timeout):
    event = _video_share_event()
    event.set_extra('douyin_share_observation', '片中虚拟角色说“我在用显卡”。')
    draft = '她问电脑怎么卡，你说“我在用显卡”，还挺理直气壮的。'
    generated = SimpleNamespace(role='assistant', completion_text='她问卡不卡，你说“我在用显卡”。')
    generate = AsyncMock(return_value=generated, side_effect=TimeoutError if timeout else None)
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})
    response = SimpleNamespace(role='assistant', completion_text=draft)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    attempt = event.get_extra('douyin_share_refinement')
    assert attempt['state'] == 'replaced'
    assert attempt['method'] == 'role_fallback'
    if not timeout:
        assert attempt['rejected_reasons'] == ['dialogue_role_drift']
    assert response.completion_text == '她问电脑怎么卡，片里另一位说“我在用显卡”，还挺理直气壮的。'


def test_group_share_can_agree_with_comments_after_her_own_reaction():
    event = _video_share_event()
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': 'group'})
    event.set_extra('douyin_comment_sample', '[作品观众留言]\n有人说是给自己留口饭')
    draft = '我也觉得它抱着勺子睡特别乖。\n\n评论区说给自己留口饭，那我可太懂了。'
    generate = AsyncMock()
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})
    response = SimpleNamespace(role='assistant', completion_text=draft)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    generate.assert_not_awaited()
    assert response.completion_text == draft


def test_refinement_budget_leaves_room_for_reasoning_tokens():
    assert media_reply.REACTION_OUTPUT_TOKENS >= 512
    assert media_reply.REACTION_TIMEOUT_SECONDS >= 8


def test_refinement_keeps_the_selected_persona_voice_and_group_address():
    event = _video_share_event()
    event.message_obj = SimpleNamespace(raw_message={'conversation_type': 'group'},
                                        sender=SimpleNamespace(nickname='群友甲'))
    event.set_extra('_trace_persona_id', 'blue')
    revised = '这鱼被枪指着还跳得挺起劲，换我早怂了'
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text=revised))
    persona = {'name': 'blue', 'prompt': (
        '你是聊天角色。\n\n# 姿态\n喜欢会坦率说出来。\n\n'
        '# 口语造句（尤其是看图、看视频、群聊）\n先说自己的即时反应。\n\n'
        '# 群聊关系\n群友正常聊，私下更亲近。\n\n# 其他\n' + '更多设定。' * 550
    )}
    get_persona = Mock(return_value=persona)
    owner = SimpleNamespace(
        context=SimpleNamespace(llm_generate=generate,
                                persona_manager=SimpleNamespace(
                                    get_persona_v3_by_id=get_persona)),
        config={'persona_id': 'other'})
    response = SimpleNamespace(role='assistant', completion_text=VIDEO_RECAP)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    system_prompt = generate.await_args.kwargs['system_prompt']
    get_persona.assert_called_once_with('blue')
    assert '喜欢会坦率说出来。' in system_prompt
    assert '先说自己的即时反应。' in system_prompt
    assert '群友正常聊，私下更亲近。' in system_prompt
    assert '更多设定。' not in system_prompt
    assert '别套私聊称呼' in system_prompt
    assert '群友甲：[分享视频]' in generate.await_args.kwargs['prompt']
    assert response.completion_text == revised


def test_empty_refinement_output_keeps_draft():
    event = _video_share_event()
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text=''))
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})
    response = SimpleNamespace(role='assistant', completion_text=VIDEO_RECAP)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    assert generate.await_count == 1
    assert response.completion_text == VIDEO_RECAP


@pytest.mark.parametrize(('reaction', 'failure'), [(False, None), (True, TimeoutError)])
def test_video_share_keeps_original_on_question_or_failed_refinement(reaction, failure):
    event = _video_share_event(reaction=reaction)
    generate = AsyncMock(side_effect=failure)
    owner = SimpleNamespace(context=SimpleNamespace(llm_generate=generate), config={})
    response = SimpleNamespace(role='assistant', completion_text=VIDEO_RECAP)

    asyncio.run(media_reply.refine_video_share(owner, event, response))

    assert generate.await_count == int(reaction)
    assert response.completion_text == VIDEO_RECAP


def test_music_annotation_does_not_override_the_visual_punchline():
    hook = '鱼尾角色突然眯眼笑着跳舞。'
    compact = perception.format_share_reaction({
        'focus': '林道上骑车的人遇到一只角色。',
        'reaction_hook': hook,
        'asr_evidence': [{'text': '说话人1：[音乐]\n（无对白）'}],
    })

    assert compact == '作品细节：' + hook


@pytest.mark.parametrize(('configured', 'expected'), [(8, 8), (16, 16)])
def test_short_video_samples_more_motion_within_the_configured_budget(tmp_path, monkeypatch, configured, expected):
    video = tmp_path / 'short.mp4'
    video.touch()
    jpeg = BytesIO()
    Image.new('RGB', (2, 2)).save(jpeg, 'JPEG')
    monkeypatch.setattr(perception, '_media_process', AsyncMock(return_value=jpeg.getvalue()))
    owner = SimpleNamespace(config={'video_evidence_frames': configured},
                            ffmpeg_binary='ffmpeg', media_dir=tmp_path)

    parts, records = asyncio.run(perception._video_frame_parts(
        owner, [video], [6.0], perception._frame_settings(owner),
    ))

    assert len([part for part in parts if part.type == 'image_url']) == expected
    assert records[0]['timestamps'][-1] == 5.75


def test_frame_extraction_overlaps_without_reordering(tmp_path, monkeypatch):
    video = tmp_path / 'video.mp4'
    video.touch()
    images = {}
    completed = []

    async def extract(*args):
        target = float(args[args.index('-ss') + 1])
        if target == 0:
            await asyncio.sleep(0.01)
        jpeg = BytesIO()
        Image.new('RGB', (2, 2), (int(target * 10), 0, 0)).save(jpeg, 'JPEG')
        raw = jpeg.getvalue()
        images[target] = perception.base64.b64encode(raw).decode()
        completed.append(target)
        return raw

    monkeypatch.setattr(perception, '_media_process', extract)
    owner = SimpleNamespace(config={'video_evidence_frames': 8}, ffmpeg_binary='ffmpeg', media_dir=tmp_path)
    parts, records = asyncio.run(perception._video_frame_parts(
        owner, [video], [6.0], perception._frame_settings(owner),
    ))

    assert completed[0] > 0
    assert [part.image_url['url'].split(',')[1] for part in parts if part.type == 'image_url'] == [
        images[target] for target in records[0]['timestamps']
    ]


def test_short_share_frame_budget_caps_to_twelve(tmp_path, monkeypatch):
    video = tmp_path / 'share.mp4'
    video.touch()
    jpeg = BytesIO()
    Image.new('RGB', (2, 2)).save(jpeg, 'JPEG')
    monkeypatch.setattr(perception, '_media_process', AsyncMock(return_value=jpeg.getvalue()))
    owner = SimpleNamespace(config={'video_evidence_frames': 16},
                            ffmpeg_binary='ffmpeg', media_dir=tmp_path)

    parts, _ = asyncio.run(perception._video_frame_parts(
        owner, [video], [6.0], perception._frame_settings(owner, short_share=True),
    ))

    assert len([part for part in parts if part.type == 'image_url']) == 12


@pytest.mark.parametrize('fast_audio', [True, False])
def test_slow_asr_only_yields_to_visual_on_bare_shares(tmp_path, monkeypatch, fast_audio):
    video = tmp_path / 'video.mp4'
    video.touch()
    frame = perception.ImageURLPart(image_url={'url': 'data:image/jpeg;base64,AAAA'})
    monkeypatch.setattr(perception, '_video_frame_parts', AsyncMock(return_value=([frame], [])))
    monkeypatch.setattr(perception, 'SHORT_SHARE_ASR_SECONDS', 0.001, raising=False)
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text=json.dumps({
        'summary': '角色在跳舞。',
    })))
    owner = SimpleNamespace(config={'video_provider_id': 'vision'}, short_video_provider_id='vision',
                            media_dir=tmp_path, video_transcription_lock=asyncio.Lock(),
                            ledger=SimpleNamespace(get={}.get, put=lambda *_: None),
                            context=SimpleNamespace(get_provider_by_id=lambda _: SimpleNamespace(get_model=lambda: 'stub'),
                                                    llm_generate=generate))

    async def audio(*_):
        await asyncio.sleep(0.02)
        return [perception.TextPart(text='视频 1 音轨状态：no_audio')]

    transcript = asyncio.run(perception.transcribe_video(
        owner, [{'path': str(video), 'duration': 6.0}], audio_factory=audio, fast_audio=fast_audio,
    ))

    assert transcript['audio_sources'][0]['state'] == ('failed' if fast_audio else 'no_audio')
    generate.assert_awaited_once()
    prompt = generate.call_args.kwargs['contexts'][0].content[0].text
    assert (perception.SHARE_HOOK_GUIDANCE in prompt) == fast_audio


@pytest.mark.parametrize(('duration', 'complex_clip', 'uncertain', 'enabled', 'frame_numbers', 'expected'), [
    (31, False, True, True, [3, 2, 1], 'found'),
    (8, True, True, True, [2], 'found'),
    (8, False, True, True, [2], None),
    (31, False, False, True, [2], None),
    (31, False, True, False, [2], None),
    (31, False, True, True, [0, True, 4], None),
    (31, False, True, True, [2, 2], 'failed'),
])
def test_image_search_only_checks_a_key_visual_uncertainty(
        tmp_path, monkeypatch, duration, complex_clip, uncertain, enabled, frame_numbers, expected):
    video = tmp_path / 'video.mp4'
    video.write_bytes(b'test fixture')
    cache = {}
    frames = [perception.ImageURLPart(image_url={'url': f'data:image/jpeg;base64,frame{index}'})
              for index in range(1, 4)]
    monkeypatch.setattr(perception, '_video_frame_parts', AsyncMock(return_value=(
        frames, [{'video_index': 1, 'timestamps': [0, 2, 4], 'status': 'sampled'}],
    )))
    generate = AsyncMock(return_value=SimpleNamespace(role='assistant', completion_text=json.dumps({
        'summary': '林道上有鱼尾角色跳舞。',
        'reaction_hook': '鱼尾角色突然跳舞。',
        'uncertain': ['不确定用了哪段拦路名场面。'] if uncertain else [],
        'image_search': {'question': '这段拦路画面改编自哪个公开视频？', 'category': 'source',
                         'complex': complex_clip, 'video_index': 1, 'frames': frame_numbers},
    })))
    search = AsyncMock(return_value={'state': 'found', 'clue': '可能是同一段拦路片的改编。',
                                    'sources': ['https://example.com/clip']})
    if expected == 'failed':
        search.side_effect = TimeoutError
    owner = SimpleNamespace(
        config={'video_provider_id': 'vision', 'video_image_search_enabled': enabled},
        video_image_search_provider_id='search', media_dir=tmp_path,
        video_transcription_lock=asyncio.Lock(), ffmpeg_binary='ffmpeg',
        ledger=SimpleNamespace(get=cache.get, put=cache.__setitem__),
        context=SimpleNamespace(get_provider_by_id=lambda _: SimpleNamespace(get_model=lambda: 'stub'),
                                llm_generate=generate, search_video_frames=search),
    )
    audio = AsyncMock(return_value=[perception.TextPart(text='视频 1 音轨状态：no_audio')])

    async def run():
        sources = [{'path': str(video), 'duration': duration}]
        transcript = await perception.transcribe_video(owner, sources, audio_factory=audio)
        assert transcript['summary'] == '林道上有鱼尾角色跳舞。'
        assert transcript.get('image_search', {}).get('state') == expected
        for formatter in (perception.format_chat_observation, perception.format_share_reaction):
            assert ('可能是同一段拦路片的改编' in formatter(transcript)) == (expected == 'found')
        cached = await perception.transcribe_video(owner, sources, audio_factory=audio)
        assert cached['cache_hit']

    asyncio.run(run())
    assert generate.await_count == 1
    if expected:
        search.assert_awaited_once()
        supplied = search.call_args.args[2]
        assert supplied == ([frames[2], frames[1]] if duration == 31 and expected == 'found' else [frames[1]])
    else:
        search.assert_not_called()
