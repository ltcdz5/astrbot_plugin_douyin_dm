"""Offline regressions for pause, failed initialization and media attribution."""
import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[2]))
from astrbot_plugin_douyin_dm import main
from astrbot_plugin_douyin_dm.bridge import BrowserError, Ledger
from astrbot_plugin_douyin_dm.conversation_switching import ConversationSwitching
from astrbot_plugin_douyin_dm.group_conversation import GroupConversation
from astrbot_plugin_douyin_dm.pending_messages import PendingMessages


def item(key,kind='text'):
    return dict(key=key,native_id=key,fingerprint=key,sender='peer',sender_id='member',
        sender_name='Member',text=key,kind=kind,links=[])


def shared_comment():
    return dict(item('card','video'), comment_share={
        'comment_id':'1234567890123456789','aweme_id':'9876543210987654321',
        'text':'演员换了','author':'乙',
    })


def test_ledger_marks_restart_interruption_reason():
    with tempfile.TemporaryDirectory() as directory:
        path = str(Path(directory) / 'jobs.db')
        ledger = Ledger(path)
        ledger.job('queued-job', 'queued', {'stage': 'perception'})
        ledger.job('sending-job', 'sending', {'stage': 'send'})
        ledger.close()

        reopened = Ledger(path)
        queued = json.loads(reopened.db.execute(
            'SELECT details FROM jobs WHERE id=?', ('queued-job',)
        ).fetchone()[0])
        sending = json.loads(reopened.db.execute(
            'SELECT details FROM jobs WHERE id=?', ('sending-job',)
        ).fetchone()[0])
        states = dict(reopened.db.execute('SELECT id,state FROM jobs'))
        reopened.close()

    assert states == {'queued-job': 'interrupted', 'sending-job': 'unknown'}
    assert queued['interrupt_reason'] == 'service_restart'
    assert sending['send_state_reason'] == 'service_restart_after_send_started'


class Event:
    def __init__(self,owner,job_id,items,paths,errors,*,peer,**kwargs):
        self.job_id=job_id;self.peer_key=peer['key'];self.paths=paths
        self.done=asyncio.get_running_loop().create_future();self.extra={}
        self.set_extra('douyin_media_observation',kwargs.get('video_text',''))
        self.unified_msg_origin='mimi-douyin:FriendMessage:'+peer['key']
    def set_extra(self,key,value):self.extra[key]=value
    def get_extra(self,key,default=None):return self.extra.get(key,default)
    def stop_event(self):self.extra['stopped']=True
    def is_stopped(self):return self.extra.get('stopped',False)


class ProcessingRegressions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.owner=o=object.__new__(main.MimiDouyinDM)
        o.config={'auto_reply_enabled':True,'remember_videos':False};o.closed=False
        o.status=Mock(return_value={});o._save_config=Mock();o.current_event=None
        o.action_lock=asyncio.Lock();o.job_lock=asyncio.Lock();o.ledger=Ledger(':memory:')
        o.inbox=PendingMessages(o.ledger);o.last_activity=0
        self.peer=peer=dict(key='peer',name='Peer',conversation_type='private',conversation_id='cid')
        o.binding={'peer':peer}
        self.snapshot=dict(ready=True,direction_proven=True,peer=peer,items=[])
        o.browser=NS(call=AsyncMock(return_value=self.snapshot))
        o._check_peer=Mock();o._check_profile=Mock();o._check_whitelist=Mock()
        o.switching=ConversationSwitching(o);o.group_conversation=GroupConversation(o)
        o.platform=NS(status=None,commit_event=Mock(side_effect=lambda event:event.done.set_result('finished')))
        self.manager=NS(get_curr_conversation_id=AsyncMock(return_value='existing'),new_conversation=AsyncMock())
        o.context=NS(conversation_manager=self.manager)
        self.event_patch=patch.object(main,'DouyinEvent',Event);self.event_patch.start()

    async def asyncTearDown(self):
        self.event_patch.stop();self.owner.ledger.close()

    async def test_resume_ignores_paused_messages_but_accepts_later_messages(self):
        o=self.owner;old=item('old');paused=item('paused');new=item('new')
        o.ledger.observe('peer',[old],prime=True)
        await o.control('pause');self.snapshot['items']=[old,paused]
        await o.control('start')
        self.assertEqual(o.ledger.observe('peer',[old,paused]),[])
        self.assertEqual(o.ledger.observe('peer',[old,paused,new]),[new])

    async def test_automatic_resume_keeps_existing_baseline_path(self):
        o=self.owner;o.config['auto_switch_enabled']=True
        o.switching=NS(reset=Mock(),poll=AsyncMock())
        await o.control('start')
        o.switching.poll.assert_awaited_once()

    async def test_initialization_errors_clear_event_and_allow_next_message(self):
        o=self.owner
        for operation in (self.manager.get_curr_conversation_id,self.manager.new_conversation,o.platform.commit_event):
            with self.subTest(operation=operation):
                self.manager.get_curr_conversation_id.return_value=None
                previous=operation.side_effect;operation.side_effect=RuntimeError('synthetic initialization failure')
                try:
                    with self.assertRaises(RuntimeError):await o._process_items([item('first')],self.peer)
                    self.assertIsNone(o.current_event)
                    self.assertEqual(o.ledger.db.execute('SELECT state FROM jobs ORDER BY updated DESC LIMIT 1').fetchone()[0],'failed')
                finally:operation.side_effect=previous
                await o._process_items([item('next')],self.peer)
                self.assertIsNone(o.current_event)

    async def test_cancellation_clears_event(self):
        o=self.owner;entered=asyncio.Event()
        async def pending(*args):
            entered.set();await asyncio.Future()
        self.manager.get_curr_conversation_id.side_effect=pending
        task=asyncio.create_task(o._process_items([item('cancel')],self.peer))
        await entered.wait();event=o.current_event;task.cancel()
        with self.assertRaises(asyncio.CancelledError):await task
        self.assertIsNone(o.current_event);self.assertTrue(event.done.cancelled())
        self.assertEqual(o.ledger.db.execute('SELECT state FROM jobs').fetchone()[0],'interrupted')

    async def test_failed_and_skipped_media_do_not_receive_successful_summary(self):
        o=self.owner;self.peer['conversation_type']='group'
        items=[item('good','video'),item('failed','video'),item('skipped','video')]
        o.group_conversation.observe({'peer':self.peer,'items':items})
        o._prepare_video_item=AsyncMock(side_effect=[{'path':'fake.mp4'},BrowserError('download failed'),
            {'state':'skipped','message':'duration limit'}])
        transcript={'summary':'Only the first work was read','provider_id':'fake'}
        with patch.object(main,'transcribe_video',AsyncMock(return_value=transcript)):
            await o._process_items(items,self.peer)
        rows=o.group_conversation._load(self.peer)['messages']
        self.assertEqual(rows[0]['media_state'],'已实际读取')
        for row in rows[1:]:
            self.assertEqual(row['media_state'],'尚未读取');self.assertNotIn('media_observation',row)

    async def test_failed_transcription_does_not_mark_downloaded_media_read(self):
        o=self.owner;self.peer['conversation_type']='group';items=[item('good','video')]
        o.group_conversation.observe({'peer':self.peer,'items':items})
        o._prepare_video_item=AsyncMock(return_value={'path':'fake.mp4'})
        o.send_text=AsyncMock()
        with patch.object(main,'transcribe_video',AsyncMock(side_effect=BrowserError('perception failed'))):
            await o._process_items(items,self.peer)
        self.assertEqual(o.group_conversation._load(self.peer)['messages'][0]['media_state'],'尚未读取')
        self.assertEqual(o.send_text.await_args.args[1],'这条视频我这边没看清。')
        o.platform.commit_event.assert_not_called()

    async def test_platform_filtered_video_reads_card_cover_instead_of_unread_reply(self):
        o=self.owner
        o.send_text=AsyncMock()
        o._prepare_video_item=AsyncMock(return_value={
            'state':'filtered','reason':'core_dep','post_id':'123',
            'download_timing':{'detail_ms':22000},
        })
        shared=dict(item('shared','video'),text='',images=['https://cdn.example/cover.jpg'])
        with patch.object(main,'describe_image_source',AsyncMock(return_value='拟人鱼角色拦在林间路上')) as describe:
            await o._process_items([shared],self.peer)
        describe.assert_awaited_once()
        event=o.platform.commit_event.call_args.args[0]
        observation=event.get_extra('douyin_share_observation')
        self.assertIn('只读到聊天卡片标题和封面',observation)
        self.assertIn('拟人鱼角色拦在林间路上',observation)
        self.assertNotIn('没看清',observation)
        o.send_text.assert_not_called()
        details=json.loads(o.ledger.db.execute('SELECT details FROM jobs ORDER BY updated DESC LIMIT 1').fetchone()[0])
        self.assertEqual(details['media'][0]['state'],'filtered')
        self.assertEqual(details['media'][0]['reason'],'core_dep')
        self.assertTrue(details['media'][0]['cover_read'])

    async def test_platform_filtered_video_without_cover_does_not_use_unread_reply(self):
        o=self.owner
        o.send_text=AsyncMock()
        o._prepare_video_item=AsyncMock(return_value={
            'state':'filtered','reason':'core_dep','post_id':'123',
        })
        shared=dict(item('shared','video'),text='',images=[])
        await o._process_items([shared],self.peer)
        event=o.platform.commit_event.call_args.args[0]
        observation=event.get_extra('douyin_share_observation')
        self.assertIn('也没拿到封面',observation)
        o.send_text.assert_not_called()

    async def test_video_comment_sample_reaches_group_and_private_replies(self):
        for scene, duration, uncertain, text, enabled, work_kind, expect_sample in (
            ('private', 45, [], '', True, 'video', True),
            ('group', 12, ['没看出这是哪个原梗'], '', True, 'video', True),
            ('private', 12, ['背景招牌读不清'], '', True, 'video', True),
            ('private', 12, [], '这是什么梗？', True, 'video', True),
            ('private', 12, [], '', True, 'images', True),
            ('private', 45, [], '', False, 'video', False),
        ):
            with self.subTest(scene=scene,duration=duration,text=text,enabled=enabled,kind=work_kind):
                o=self.owner
                self.peer['conversation_type']=scene
                o.config['comment_sample_enabled']=enabled
                o._prepare_video_item=AsyncMock(return_value={
                    'path':'fake.mp4','post_id':'123','kind':work_kind,'duration':duration,
                })
                transcript={'summary':'鱼扭起来跳舞。','provider_id':'fake','uncertain':uncertain}
                o.browser.call.reset_mock()
                def browser_call(action,*args,**kwargs):
                    if action=='snapshot':
                        return self.snapshot
                    self.assertEqual(action,'sample_comments')
                    self.assertEqual(args[0]['url'],
                        'https://www.douyin.com/note/123' if work_kind=='images'
                        else 'https://www.douyin.com/video/123')
                    return {'rows':[{'text':'零赞','likes':0},{'text':'空点赞'},
                        {'text':'这鱼代替了原来那只老虎','likes':12},
                        {'text':'这鱼代替了原来那只老虎','likes':12},{'text':'笑死','likes':5}]}
                o.browser.call.side_effect=browser_call
                items=[item('shared','note' if work_kind=='images' else 'video')]+(
                    [dict(item('ask'),text=text)] if text else [])
                with patch.object(main,'transcribe_video',AsyncMock(return_value=transcript)):
                    await o._process_items(items,self.peer)
                event=o.platform.commit_event.call_args.args[0]
                sample=event.get_extra('douyin_comment_sample','')
                self.assertEqual('这鱼代替了原来那只老虎' in sample,expect_sample)
                if expect_sample:
                    payload=next(line for line in sample.splitlines()
                        if line.strip().startswith('[{"') or line.strip()=='[]')
                    self.assertEqual(json.loads(payload), [
                        {'留言':'这鱼代替了原来那只老虎'}, {'留言':'笑死'}, {'留言':'零赞'}])
                    request=NS(system_prompt='',extra_user_content_parts=[])
                    await o.describe_video_input(event,request)
                    self.assertIn(sample,[part.text for part in request.extra_user_content_parts])
                actions=[call.args[0] for call in o.browser.call.await_args_list]
                self.assertEqual(actions,['sample_comments','snapshot'] if expect_sample else ['snapshot'])

    async def test_comment_sampling_skips_posts_without_a_verified_id(self):
        o=self.owner
        o._prepare_video_item=AsyncMock(return_value={
            'path':'fake.mp4','post_id':'','kind':'video','duration':8,
        })
        o.browser.call.side_effect=lambda action,*args,**kwargs: self.snapshot
        transcript={'summary':'鱼扭起来跳舞。','provider_id':'fake'}
        with patch.object(main,'transcribe_video',AsyncMock(return_value=transcript)):
            await o._process_items([item('shared','video')],self.peer)
        actions=[call.args[0] for call in o.browser.call.await_args_list]
        self.assertEqual(actions,['snapshot'])

    async def test_sampled_comment_image_is_described_once(self):
        o=self.owner
        o._prepare_video_item=AsyncMock(return_value={
            'path':'fake.mp4','post_id':'123','kind':'video','duration':5,
        })
        o.browser.call.side_effect=lambda action,*args,**kwargs: (
            {'rows':[
                {'text':'','likes':10,'media':{'url':'https://cdn.example/comment.jpg','kind':'图片'}},
                {'text':'这个表情绝了','likes':4,'media':{
                    'url':'https://cdn.example/sticker.webp','kind':'表情包'}},
                {'text':'笑死','likes':1},
            ]} if action=='sample_comments' else self.snapshot)
        transcript={'summary':'鱼扭起来跳舞。','provider_id':'fake'}
        with patch.object(main,'transcribe_video',AsyncMock(return_value=transcript)), \
                patch.object(main,'describe_image_source',AsyncMock(return_value='鱼张大嘴笑的表情包')) as describe:
            await o._process_items([item('shared','video')],self.peer)
        sample=o.platform.commit_event.call_args.args[0].get_extra('douyin_comment_sample','')
        self.assertEqual(describe.await_count,1)
        self.assertIn('鱼张大嘴笑的表情包',sample)
        self.assertNotIn('https://',sample)

    async def test_comment_sampling_failure_does_not_interrupt_video_reply(self):
        o=self.owner
        o._prepare_video_item=AsyncMock(return_value={
            'path':'fake.mp4','post_id':'123','kind':'video','duration':45,
        })
        o.browser.call.side_effect=[BrowserError('comment timeout'),self.snapshot]
        transcript={'summary':'鱼扭起来跳舞。','provider_id':'fake'}
        with patch.object(main,'transcribe_video',AsyncMock(return_value=transcript)):
            await o._process_items([item('shared','video')],self.peer)
        event=o.platform.commit_event.call_args.args[0]
        self.assertIsNone(event.get_extra('douyin_comment_sample'))
        self.assertIn('鱼扭起来跳舞',event.get_extra('douyin_share_observation'))

    async def test_comment_context_lookup_requires_question_and_verified_card(self):
        for scene, case, expected in (
            ('private','same_turn',True), ('private','quoted',True),
            ('group','quoted',True), ('private','adjacent',True),
            ('group','other_sender',True), ('private','intervening',False),
            ('private','unmatched_quote',False), ('private','ambiguous',False),
            ('private','plain_card',False), ('private','failure',True),
        ):
            with self.subTest(scene=scene,case=case):
                owner=self.owner
                self.peer['conversation_type']=scene
                card=shared_comment()
                question=dict(item('question'),text='这条评论什么意思？')
                items=[question]
                visible=[card,question]
                if case in ('same_turn','failure','ambiguous','plain_card'):
                    items=[card,question] if case!='plain_card' else [card]
                if case=='ambiguous':
                    items.insert(1,dict(card,key='card2',native_id='card2'))
                if case in ('quoted','unmatched_quote'):
                    question.update(text='在阴阳吗？',quote={'message_id':'card' if case=='quoted' else 'missing'})
                if case=='intervening':
                    visible.insert(1,item('intervening'))
                if case=='other_sender':
                    card.update(sender_id='other')
                self.snapshot['items']=visible
                owner.browser.call.reset_mock()
                owner._prepare_video_item=AsyncMock(return_value={
                    'path':'fake.mp4','post_id':'9876543210987654321','kind':'video','duration':45,
                })
                def browser_call(action,*args,**kwargs):
                    if action=='snapshot':
                        return self.snapshot
                    self.assertEqual(action,'sample_comments')
                    self.assertEqual(args[0]['comment_id'],'1234567890123456789')
                    if case=='failure':
                        raise BrowserError('comment timeout')
                    return {'state':'read','parent':{'author':'甲','text':'原版是老虎'}}
                owner.browser.call.side_effect=browser_call
                transcript={'key_facts':['鱼扭起来跳舞。'],'provider_id':'fake'}
                with patch.object(main,'transcribe_video',AsyncMock(return_value=transcript)):
                    await owner._process_items(items,self.peer)
                event=owner.platform.commit_event.call_args.args[0]
                observation=event.get_extra('douyin_media_observation')
                lookups=[call for call in owner.browser.call.await_args_list if call.args[0]=='sample_comments']
                self.assertEqual(len(lookups),int(expected))
                self.assertEqual('原版是老虎' in observation,expected and case!='failure')
                if expected:
                    self.assertIn('演员换了',observation)
                    self.assertIn('鱼扭起来跳舞',observation)
                    self.assertIn('直接回复的上文',observation)
                if case=='failure':
                    self.assertIn('未确认',observation)

    async def test_comment_card_describes_own_or_parent_media(self):
        for case in ('own_sticker','parent_image'):
            with self.subTest(case=case):
                o=self.owner
                card=shared_comment()
                if case=='own_sticker':
                    card['comment_share'].update(
                        content_type=3,media_url='https://example.com/sticker.gif')
                question=dict(item('question'),text='这条评论什么意思？')
                self.snapshot['items']=[card,question]
                o.browser.call.reset_mock()
                o._prepare_video_item=AsyncMock(return_value={
                    'path':'fake.mp4','post_id':'9876543210987654321','kind':'video','duration':45,
                })
                def browser_call(action,*args,**kwargs):
                    if action=='snapshot':
                        return self.snapshot
                    self.assertEqual(action,'sample_comments')
                    if case=='own_sticker':
                        return {'state':'top_level','target':{'author':'乙','text':'演员换了'}}
                    return {'state':'read','target':{'author':'乙','text':'演员换了'},
                        'parent':{'author':'甲','text':'',
                            'media':{'url':'https://example.com/parent.png','kind':'图片'}}}
                o.browser.call.side_effect=browser_call
                transcript={'key_facts':['鱼扭起来跳舞。'],'provider_id':'fake'}
                with patch.object(main,'transcribe_video',AsyncMock(return_value=transcript)), \
                     patch('astrbot_plugin_douyin_dm.comment_share.describe_image_source',
                           AsyncMock(return_value='一条鱼张大嘴笑')) as describe:
                    await o._process_items([card,question],self.peer)
                event=o.platform.commit_event.call_args.args[0]
                observation=event.get_extra('douyin_media_observation')
                expected_url=('https://example.com/sticker.gif' if case=='own_sticker'
                    else 'https://example.com/parent.png')
                self.assertEqual(describe.await_count,1)
                self.assertEqual(describe.await_args.args[1],expected_url)
                self.assertEqual(describe.await_args.kwargs['timeout'],20)
                self.assertIn('一条鱼张大嘴笑',observation)
                if case=='parent_image':
                    self.assertLess(observation.index('演员换了'),observation.index('一条鱼张大嘴笑'))

    async def test_backfill_handles_images_video_and_skipped_without_aborting(self):
        o=self.owner;items=[item(key,'video') for key in ('skipped','images','video')]
        self.snapshot['items']=items
        o.ledger.job('historical','sent',{'kinds':['video'],'message_keys':[x['key'] for x in items]})
        watched=o.ledger.db.execute('SELECT updated FROM jobs').fetchone()[0]
        sources=[{'state':'skipped','reason':'duration_limit'},
            {'kind':'images','images':[{'path':'fake.jpg'}],'url':'https://www.douyin.com/note/123'},
            {'kind':'video','path':'fake.mp4'}]
        o._prepare_video_item=AsyncMock(side_effect=sources)
        remember=AsyncMock(return_value={'memory_id':'fake'})
        with patch.object(main,'remember_video',remember):result=await o.control('remember_videos')
        self.assertEqual(len(result['skipped']),1);self.assertEqual(len(result['saved_videos']),2)
        calls=remember.await_args_list
        self.assertEqual(calls[0].args[1].paths,[])
        self.assertEqual(calls[0].args[2],[sources[1]])
        self.assertEqual(calls[1].args[1].paths,['fake.mp4'])
        self.assertTrue(all(call.args[3]==watched for call in calls))


if __name__=='__main__':unittest.main(verbosity=2)
