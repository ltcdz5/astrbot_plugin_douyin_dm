from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import importlib
import json
import re
import random
from pathlib import Path
from sys import maxsize
import time
import traceback
import uuid
from types import SimpleNamespace

from astrbot.api import logger
from astrbot.api.web import request
from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.star import Star, StarTools
from astrbot.core.agent.message import ImageURLPart, TextPart
from astrbot.core.platform.platform import PlatformStatus

from .bridge import BrowserError, BrowserWorker, DouyinEvent, DouyinPlatform, Ledger, insert_native_videos, prepare_video
from .bridge import addressed_to_bot,add_channel_identity
from .watch_memory import memory_components, remember_video, index_pending_video_memories
from .video_transcription import transcribe_video, format_transcript, supports_deepseek_images, uses_text_transcription
from .mimi_douyin.perception import format_chat_observation, format_share_reaction
from .runtime import RuntimeEnvironment
from .media_reply import (
    CHAT_STYLE_GUIDANCE, REPEATED_PHRASING_GUIDANCE,
    audit_media_reply, finish_chat_text, focus_video_share, group_reply_persona_voice, load_banned_phrases, media_reply_contract,
    refine_video_share, sanitize_media_failure_reply, sync_video_share_history, video_share_reply_cue,
    format_comment_sample_entries, group_style_reasons,
)
from .reply_context import bare_media_share, explicit_search_query, format_meme_hits, media_origin, repeated_chat_phrases, unread_share_reply
from .setup_api import SetupAPI
from . import native_activities
from .mimi_douyin.cache import CacheMaintenance
from .mimi_douyin.share_request import shared_post_request
from .sticker_identity import compare_with_sent, fingerprint, remember_sent
from .conversation_context import ConversationContext
from .conversation_switching import ConversationSwitching
from .group_conversation import GroupConversation
from .comment_share import (
    DOUYIN_ID, comment_question, describe_image_source, enrich_comment_card, find_comment_target,
    format_comment_card, is_comment_share, read_comment_context, split_comment_card,
)


def perception_failure_details(exc, ledger):
    """Keep raw output in private ledger storage, not job/chat error text."""
    details = {'state': 'failed', 'error': str(exc),
               'causes': perception_error_frames(exc)}
    diagnostic = getattr(exc, 'perception_diagnostic', None)
    if isinstance(diagnostic, dict):
        debug_ref = 'perception-debug:' + diagnostic['output_sha256']
        ledger.put(debug_ref, diagnostic)
        details['diagnostic'] = {
            key: diagnostic[key] for key in
            ('stage', 'output_sha256', 'total_chars', 'truncated', 'parse_error_class')
            if key in diagnostic
        }
        details['diagnostic']['debug_ref'] = debug_ref
    return details


def perception_error_frames(exc):
    chain=[]
    while exc is not None and len(chain)<5:
        chain.append({'type':type(exc).__name__,'frames':[
            {'file':Path(frame.filename).name,'line':frame.lineno,'function':frame.name}
            for frame in traceback.extract_tb(exc.__traceback__)[-5:]]})
        exc=exc.__cause__
    return chain


class MimiDouyinDM(Star):
    def __init__(self,context,config):
        super().__init__(context)
        self.context=context;self.config=config
        self.data_dir=StarTools.get_data_dir('astrbot_plugin_douyin_dm')
        self.data_dir.mkdir(parents=True,exist_ok=True)
        self.ledger=Ledger(self.data_dir/'messages.db')
        self.binding=self.ledger.get('binding')
        self.runtime=RuntimeEnvironment(config,self.data_dir)
        self.browser=BrowserWorker(self.runtime.settings())
        self.platform=DouyinPlatform(self)
        self.closed=False;self.monitor=None;self.current_event=None
        self.ready=False;self.guard_task=None
        self.state='not_bound' if not self.binding else 'paused'
        self.last_error='';self.routes=[];self.action_lock=asyncio.Lock()
        self.video_transcription_lock=asyncio.Lock()
        self.job_lock=asyncio.Lock()
        self.setup=SetupAPI(self)
        self.activities=native_activities.ActivityEngine(self,transcribe_video)
        self.cache=CacheMaintenance(self,legacy_roots=(self.data_dir.parents[1]/'mimi_douyin/media',))
        self.context_sharing=ConversationContext(self)
        self.switching=ConversationSwitching(self)
        self.group_conversation=GroupConversation(self)

    def session_id(self,peer=None):
        peer=peer or (self.binding or {}).get('peer',{})
        if not peer.get('key'):return ''
        kind='GroupMessage' if peer.get('conversation_type')=='group' else 'FriendMessage'
        return 'mimi-douyin:'+kind+':'+peer['key']

    def with_account_identity(self,peer):
        uid=peer.get('self_user_id','');name=peer.get('self_user_name','')
        if uid and name:self.ledger.put('account_identity',{'id':uid,'name':name})
        stored=self.ledger.get('account_identity',{})
        aliases=list(dict.fromkeys(value for value in [name,self.config.get('account_display_name','').strip(),stored.get('name','') if uid and stored.get('id')==uid else ''] if value))
        name=self.config.get('account_display_name','').strip() or name or (stored.get('name','') if uid and stored.get('id')==uid else '')
        return {**peer,'self_user_name':name,'self_aliases':aliases}

    async def initialize(self):
        import gc
        stale_Count=0
        for obj in list(gc.get_objects()):
            try:
                if obj is not self and type(obj).__name__=='MimiDouyinDM' and not getattr(obj,'closed',True):
                    obj.closed=True
                    stale_Count+=1
                    for attr in ('monitor','guard_task'):
                        task=getattr(obj,attr,None)
                        if task and not task.done():task.cancel()
                    bw=getattr(obj,'browser',None)
                    if bw and getattr(bw,'process',None) and bw.process.returncode is None:
                        try:bw.process.terminate()
                        except OSError:pass
            except Exception:pass
        if stale_Count:logger.info('[与bot刷抖音] 已清理同进程内残留的 %d 个旧插件实例。',stale_Count)
        try:
            import functools
            from astrbot.core.star.star import star_map, star_registry, StarMetadata
            from astrbot.core.star.star_handler import star_handlers_registry, StarHandlerMetadata, EventType
            mod_path=self.__class__.__module__
            # 清理 star_registry / star_map 中残留的 .old 或重复同名项
            for k in list(star_map.keys()):
                if 'astrbot_plugin_douyin_dm.old' in k:
                    star_map.pop(k,None)
            star_registry[:]=[x for x in star_registry if 'astrbot_plugin_douyin_dm.old' not in str(getattr(x,'module_path',''))]
            smd=star_map.get(mod_path)
            if smd is None:
                smd=StarMetadata(name='astrbot_plugin_douyin_dm',author='ltcdz5',desc='与bot刷抖音',version='0.5.5',
                    star_cls_type=self.__class__,module_path=mod_path,star_cls=self,root_dir_name='astrbot_plugin_douyin_dm',activated=True)
                star_map[mod_path]=smd
                if smd not in star_registry:star_registry.append(smd)
            else:
                smd.star_cls=self;smd.star_cls_type=self.__class__;smd.activated=True;smd.module_path=mod_path
                smd.name='astrbot_plugin_douyin_dm';smd.root_dir_name='astrbot_plugin_douyin_dm'
            hook_specs=[
                ('describe_video_input',EventType.OnLLMRequestEvent,{'priority':maxsize+4}),
                ('linked_conversation_context',EventType.OnLLMRequestEvent,{'priority':-maxsize}),
                ('douyin_activity_guide',EventType.OnLLMRequestEvent,{'priority':maxsize+5}),
                ('chat_tone_guard',EventType.OnLLMRequestEvent,{'priority':maxsize+6}),
                ('attach_native_video',EventType.OnAgentBeginEvent,{}),
                ('merge_diary_segments',EventType.OnDecoratingResultEvent,{'priority':maxsize}),
                ('check_video_share_reply',EventType.OnLLMResponseEvent,{'priority':maxsize}),
                ('agent_finished',EventType.OnAgentDoneEvent,{'priority':maxsize}),
                ('reply_finished',EventType.OnAfterMessageSentEvent,{'priority':maxsize}),
            ]
            rebound=0
            for h_name,ev_type,extras in hook_specs:
                full_name=f'{mod_path}_{h_name}'
                fn=getattr(self.__class__,h_name,None)
                if not fn:continue
                # partial 不是协程函数，AstrBot 的 call_event_hook 断言会失败。
                # 用真正的 async 包装，保证 inspect.iscoroutinefunction 为真。
                bound=getattr(self,h_name)
                async def bound_fn(*args,__bound=bound,**kwargs):
                    return await __bound(*args,**kwargs)
                existing=[h for h in star_handlers_registry._handlers if h.handler_full_name==full_name]
                if existing:
                    for h in existing:
                        h.handler=bound_fn;h.handler_module_path=mod_path;h.enabled=True
                else:
                    md=StarHandlerMetadata(event_type=ev_type,handler_full_name=full_name,handler_name=h_name,
                        handler_module_path=mod_path,handler=bound_fn,event_filters=[],extras_configs=dict(extras))
                    star_handlers_registry.append(md)
                    rebound+=1
            if rebound:logger.info('[与bot刷抖音] 已修复并重绑 %d 个事件钩子（含 reply_finished）。',rebound)
        except Exception as exc:
            logger.warning('[与bot刷抖音] 事件钩子自检异常：%s',exc)
        self.context.platform_manager.platform_insts.append(self.platform)
        for suffix,handler,methods in [('status',self.api_status,['GET']),('control',self.api_control,['POST']),
                                      ('video/transcribe',self.api_transcribe,['POST']),*self.setup.routes()]:
            route='/astrbot_plugin_douyin_dm/'+suffix
            self.context.register_web_api(route,handler,methods,'与bot刷抖音')
            self.routes.append((route,handler,methods))
        self.monitor=asyncio.create_task(self._monitor())
        self.cache.start()
        logger.info('[与bot刷抖音] 接入已加载，自动回复=%s，已绑定=%s。',
            bool(self.config.get('auto_reply_enabled',False)),bool(self.binding))
        logger.info('[与bot刷抖音] 自启动开关=%s',self.config.get('auto_start_on_boot',True))
        if self.config.get('auto_start_on_boot',True):
            self.guard_task=asyncio.create_task(self._autostart())
            logger.info('[与bot刷抖音] 自启动任务已创建')

    async def _autostart(self):
        """启动后自动重连浏览器并恢复监听，免去手动 open/bind/start。"""
        logger.info('[与bot刷抖音] 自启动开始')
        await asyncio.sleep(2)
        logger.info('[与bot刷抖音] 自启动进入重连')
        for attempt in range(4):
            if self.closed:return
            try:
                result=await self._open_browser()
                self.state=result.get('state') or self.state
                logger.info('[与bot刷抖音] 自启动：浏览器已连接（%s）。',self.state)
                if result.get('state')=='waiting_for_conversation' and self.binding:
                    await self._rebind_after_restore()
                # 重载后 config 里的 auto_reply_enabled 会被写成 False（pause 时持久化），
                # 但用户要的是「上次主动开启过监听就继续监听」。用独立的 ledger 标记
                # 记住这个意图，重载时据此恢复，避免每次都要手动 start。
                wanted=self.ledger.get('listen-wanted',None)
                if wanted is None:
                    wanted=bool(self.config.get('auto_reply_enabled',False))
                if wanted and self.binding:
                    self.config['auto_reply_enabled']=True
                    self.state='listening'
                    self.platform.status=PlatformStatus.RUNNING
                elif self.binding:
                    self.state='paused'
                self.ready=True
                logger.info('[与bot刷抖音] 自启动完成，状态=%s（恢复监听意图=%s）。',self.state,wanted)
                return
            except asyncio.CancelledError:raise
            except Exception as exc:
                logger.warning('[与bot刷抖音] 自启动第 %d 次失败：%s',attempt+1,str(exc)[:120])
                await asyncio.sleep(15)
        logger.warning('[与bot刷抖音] 自启动重试结束，转入守护模式。')
        self.ready=True
        await self._guard()

    async def _guard(self):
        """常驻守护：浏览器崩溃或重启后自动重连，直到进入 listening。"""
        if not self.config.get('auto_start_on_boot',True):return
        interval=int(self.config.get('guard_interval_seconds',30))
        failures=0
        while not self.closed:
            try:
                await asyncio.sleep(interval)
                if self.closed:return
                if self.state=='listening' and self.binding:continue
                result=await self._open_browser()
                self.state=result.get('state') or self.state
                if result.get('state')=='waiting_for_conversation' and self.binding:
                    await self._rebind_after_restore()
                # 用户显式开过监听就以 listen-wanted 为准恢复。
                # 只看 auto_reply_enabled 会被 pause 持久化成的 False 永久卡住，
                # 表现为浏览器明明连上了却一直是 paused。
                wanted=self.ledger.get('listen-wanted',None)
                if wanted is None:
                    wanted=bool(self.config.get('auto_reply_enabled',False))
                if self.binding and wanted:
                    self.config['auto_reply_enabled']=True
                    self.state='listening'
                if self.state=='listening':
                    logger.info('[与bot刷抖音] 守护：已自动恢复到 listening。')
                    failures=0
            except asyncio.CancelledError:raise
            except Exception as exc:
                failures+=1
                if failures in (1,5,20) or failures%50==0:
                    logger.warning('[与bot刷抖音] 守护第 %d 次未成功：%s',failures,str(exc)[:100])

    async def _rebind_after_restore(self):
        try:
            snapshot=await self.browser.call('snapshot')
            if snapshot.get('ready') and snapshot.get('peer'):
                peer=self.with_account_identity(snapshot['peer'])
                current=(self.binding or {}).get('peer') or {}
                # 同一个对象不必反复重绑：守护每 30 秒重连一次，
                # 每次都重写 binding 会在日志里刷屏，还会把 bound_at 一直往后推。
                if current.get('key') and current.get('key')==peer.get('key'):
                    return
                self.binding={'peer':peer,'bound_at':time.time()}
                self.ledger.put('binding',self.binding)
                logger.info('[与bot刷抖音] 自启动：已重新绑定 %s。',peer.get('name'))
        except Exception as exc:
            logger.warning('[与bot刷抖音] 自启动重绑失败：%s',str(exc)[:100])

    def _save_config(self):
        save=getattr(self.config,'save_config',None)
        if save:save()

    @property
    def media_dir(self):return str(self.runtime.media_dir)

    @property
    def ffmpeg_binary(self):
        path=self.runtime.ffmpeg
        if not path:raise BrowserError('未找到 FFmpeg，请在接入设置中检查依赖或指定程序路径。')
        return path

    @property
    def ffprobe_binary(self):
        path=self.runtime.ffprobe
        if not path:raise BrowserError('未找到 FFprobe，请安装完整 FFmpeg 或指定 FFprobe 路径。')
        return path

    async def _open_browser(self):
        health=await self.runtime.diagnose()
        if not health['browser_ready']:
            missing='、'.join(row['name'] for row in health['dependencies'] if row['id'] in ('node','playwright','browser') and not row['ready'])
            raise BrowserError('浏览器依赖未就绪：'+missing+'。请打开插件的“接入设置”页面检查。')
        self.browser.config=self.runtime.settings()
        return await self.browser.open(self.binding['peer'] if self.binding else None)

    def status(self):
        recent=self.ledger.db.execute('SELECT id,state,updated FROM jobs ORDER BY updated DESC LIMIT 5').fetchall()
        return {'state':self.state,'last_error':self.last_error,'auto_reply_enabled':bool(self.config.get('auto_reply_enabled',False)),
            'binding':self.binding,'browser_running':bool(self.browser.process and self.browser.process.returncode is None),
            'provider_id':self.config.get('provider_id'),'persona_id':self.config.get('persona_id'),
            'video_input_mode':self.config.get('video_input_mode','转述为文本'),
            'video_provider_id':self.config.get('video_provider_id',''),
            'video_vision_provider_id':self.config.get('video_vision_provider_id',''),
            'processing_message':bool(self.current_event) or self.job_lock.locked(),
            'media_dir':self.media_dir,'browser_profile':str(self.runtime.profile_dir),
            'session_id':self.session_id(),
            'whitelist_enabled':bool(self.config.get('whitelist_enabled',True)),
            'private_whitelist':self.config.get('private_whitelist',[]),
            'auto_switch_enabled':bool(self.config.get('auto_switch_enabled',False)),
            'recent_jobs':[{'id':r[0],'state':r[1],'updated':r[2]} for r in recent]}

    async def api_status(self):return {'status':'ok','data':self.status()}

    async def api_transcribe(self):
        payload=await request.json(default={})
        if not isinstance(payload,dict) or not isinstance(payload.get('video_path'),str):
            return {'status':'error','message':'请提供插件视频缓存目录中的 video_path。'}
        async with self.job_lock:
            return await self._transcribe_file(payload)

    async def _transcribe_file(self,payload):
        try:
            path=await prepare_video(payload['video_path'],self.media_dir,self.ffmpeg_binary,
                float(self.config.get('max_model_video_mb',18)),ffprobe_binary=self.ffprobe_binary)
            transcript=await transcribe_video(self,[{'path':path}])
            return {'status':'ok','data':{**transcript,'text':format_transcript(transcript)}}
        except (BrowserError,OSError) as exc:
            return {'status':'error','message':str(exc)}

    async def api_control(self):
        payload=await request.json(default={})
        if not isinstance(payload,dict):return {'status':'error','message':'请求格式应为对象。'}
        try:return {'status':'ok','data':await self.control(str((payload or {}).get('action','')),args=(payload or {}).get('args') or {})}
        except (BrowserError,ValueError) as exc:return {'status':'error','message':str(exc)}

    async def control(self,action,args=None):
        async with self.action_lock:
            if action=='open':
                result=await self._open_browser();self.state=result['state'];return result
            if action=='reopen':
                if self.job_lock.locked():raise BrowserError('请等当前消息处理结束后重开浏览器。')
                await self.browser.close()
                result=await self._open_browser();self.state=result['state'];return result
            if action=='inspect':return await self.browser.call('snapshot',{'debug':True})
            if action=='goto_chat':
                peer=(self.binding or {}).get('peer') or {}
                return await self.browser.call('goto_chat',{'name':peer.get('name',''),'conversation_id':peer.get('conversation_id','')},timeout=120)
            if action=='probe_chat_toolbar':
                return await self.browser.call('probe_chat_toolbar',{},timeout=150)
            if action=='probe_chat_upload':
                path=str((args or {}).get('path') or '')
                if not path:raise BrowserError('请提供图片路径。')
                return await self.browser.call('probe_chat_upload',{'path':path},timeout=180)
            if action=='dump_comment_section':
                await self.browser.call('snapshot')
                return await self.browser.call('dump_comment_section',{},timeout=60)
            if action=='dump_comment_card':
                await self.browser.call('snapshot')
                return await self.browser.call('dump_comment_card',{},timeout=60)
            if action=='read_shared_comment':
                snap=await self.browser.call('snapshot')
                return await self.browser.call('read_shared_comment',{'message_key':str((args or {}).get('message_key') or '')},timeout=60)
            if action=='probe_comment_dom':
                url=str((args or {}).get('url') or '')
                if not url:
                    snap=await self.browser.call('snapshot')
                    item=next((x for x in reversed(snap.get('items',[]))
                        if x.get('sender')=='peer' and x.get('kind') in ('video','note') and x.get('links')),None)
                    if not item:raise BrowserError('当前没有可读取评论的作品卡片。')
                    url=item['links'][0]
                return await self.browser.call('probe_comment_dom',{'url':url},timeout=150)
            if action=='read_comments':
                url=str((args or {}).get('url') or '')
                if not url:
                    snap=await self.browser.call('snapshot')
                    item=next((x for x in reversed(snap.get('items',[]))
                        if x.get('sender')=='peer' and x.get('kind') in ('video','note') and x.get('links')),None)
                    if not item:raise BrowserError('当前没有可读取评论的作品卡片。')
                    url=item['links'][0]
                return await self.browser.call('read_comments',{'url':url,
                    'limit':int((args or {}).get('limit') or 20)},timeout=150)
            if action=='probe_drop_upload':
                path=str((args or {}).get('path') or '')
                if not path:raise BrowserError('请提供图片路径。')
                return await self.browser.call('probe_drop_upload',{'path':path},timeout=90)
            if action=='probe_upload_entries':
                return await self.browser.call('probe_upload_entries',{},timeout=45)
            if action=='probe_image_upload':
                path=str((args or {}).get('path') or '')
                if not path:raise BrowserError('请提供图片路径。')
                return await self.browser.call('probe_image_upload',{'path':path},timeout=90)
            if action=='dump_message_html':
                await self.browser.call('snapshot')
                return await self.browser.call('dump_message_html',{'id':str((args or {}).get('id') or ''),
                    'tail':int((args or {}).get('tail') or 3)},timeout=60)
            if action=='probe_image':
                snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
                path=(args or {}).get('path') or ''
                if not path:raise BrowserError('请提供要发送的图片路径。')
                return await self.browser.call('send_image',{'peer_key':snapshot['peer']['key'],'path':path,
                    'conversation_type':snapshot['peer'].get('conversation_type','private')},timeout=60)
            if action=='conversations':return await self.browser.call('conversations')
            if action=='current':
                snapshot=await self.browser.call('snapshot')
                return {key:snapshot.get(key) for key in ('ready','reason','peer','direction_proven') if key in snapshot}
            if action=='replay_pending':
                # 诊断用：按消息 ID 精确补处理。虚拟列表重排后 overlap 算法会失效，
                # 这里绕过 ledger，直接取指定 ID 的对方消息入队。
                snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
                wanted=set((args or {}).get('ids') or [])
                items=snapshot['items']
                if wanted:
                    fresh=[x for x in items if (x.get('native_id') or x.get('key')) in wanted and x['sender']=='peer']
                else:
                    fresh=[x for x in items if x['sender']=='peer'][-3:]
                if not fresh:raise BrowserError('未在快照中找到可补处理的消息。')
                self.ledger.observe(snapshot['peer']['key'],items,prime=True)
                logger.info('[与bot刷抖音] 手动补处理 %d 条消息：%s',len(fresh),[x['kind'] for x in fresh])
                asyncio.create_task(self._handle(list(fresh),snapshot['peer']))
                return {'replayed':len(fresh),'kinds':[x['kind'] for x in fresh],
                    'ids':[x.get('native_id') for x in fresh]}
            if action=='probe_video':
                snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
                video=next((x for x in reversed(snapshot['items']) if x['sender']=='peer' and x['kind'] in ('video','note')),None)
                if not video:raise BrowserError('当前没有对方发来的视频卡片。')
                return await self.browser.call('download',shared_post_request(snapshot['peer']['key'],video),timeout=120)
            if action=='probe_transcript':
                if self.job_lock.locked():raise BrowserError('请等当前私信处理结束。')
                async with self.job_lock:
                    # 配置改动后 worker 的 settings 不会自动刷新；探测前重连一次确保生效。
                    self.browser.config=self.runtime.settings()
                    await self.browser.call('configure',{
                        'max_download_mb':self.config.get('max_download_mb',64),
                        'max_video_duration_seconds':self.config.get('max_video_duration_seconds',180),
                        'media_dir':self.media_dir},timeout=30)
                    snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
                    item=next((row for row in reversed(snapshot['items']) if row['sender']=='peer' and row['kind'] in ('video','note')),None)
                    if not item:raise BrowserError('当前没有对方分享的作品。')
                    source=await self._prepare_video_item(item,snapshot['peer']['key'],1)
                    if source.get('state')=='skipped':return {**source,'chat_replayed':False}
                    report={'post_id':source.get('post_id'),'kind':source.get('kind'),
                        'image_count':len(source.get('images',[])),'chat_replayed':False}
                    try:
                        transcript=await transcribe_video(self,[source])
                        return {**report,'state':'read','transcript':transcript}
                    except BrowserError as exc:
                        return {**report,'state':'failed','errors':perception_error_frames(exc)}
            if action in ('probe_post','probe_comment_ui'):
                snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
                post=next((item for item in reversed(snapshot['items']) if item['sender']=='peer' and item['kind'] in ('video','note')),None)
                if not post or not post['links']:raise BrowserError('当前没有可读取的作品卡片。')
                return await self.browser.call('post_info',{'url':post['links'][0],'probe_text':action=='probe_comment_ui'},timeout=90)
            if action=='probe_image_post':
                if self.job_lock.locked():raise BrowserError('请等当前消息处理完成。')
                async with self.job_lock:
                    result=await self.activities.watch(prefer_images=True,info_only=True)
                    return result['source']
            if action=='probe_feed':
                if self.job_lock.locked():raise BrowserError('请等当前消息处理完成。')
                return await self.browser.call('browse',{'debug':True},timeout=90)
            if action=='watch_recommended':
                if not self.config.get('autonomy_enabled',False):raise BrowserError('请先开启自主浏览开关。')
                if self.job_lock.locked():raise BrowserError('请等当前私信处理结束。')
                async with self.job_lock:
                    await self._open_browser()
                    result=await self.activities.watch()
                    if result.get('skipped'):return result['source']
                    return result['record']
            if action=='play_status':
                star=self.context.get_registered_star('astrbot_plugin_proactive_chat')
                tools=[];receipts=False
                if star and star.activated and star.star_cls:
                    selector=getattr(star.star_cls,'_select_exploration_tools',None)
                    selected=selector() if selector else None
                    if selected:tools=[name for name in selected.names() if name in ('douyin_watch_recommended','douyin_comment_watched')]
                    service=getattr(star.star_cls,'llm_service',None)
                    if service is not None:
                        adapter=importlib.import_module(service.__class__.__module__.rsplit('.',2)[0]+'.adapters.astrbot_provider')
                        bridge=bool(getattr(adapter,'DOUYIN_TOOL_LOOP_AVAILABLE',False))
                        if bridge:
                            tools=['douyin_watch_recommended']
                            if self.config.get('allow_public_comments',False):tools.append('douyin_comment_watched')
                        receipts=bridge
                    else:
                        try:
                            module=importlib.import_module(star.star_cls.__class__.__module__.rsplit('.',1)[0]+'.core.activity_content')
                            receipts=hasattr(module.ActivityContent,'sync_douyin_receipt')
                        except ModuleNotFoundError:
                            receipts=False
                return {'autonomy_enabled':bool(self.config.get('autonomy_enabled',False)),
                    'allow_public_comments':bool(self.config.get('allow_public_comments',False)),
                    'proactive_tools':tools,'quality_receipts_available':receipts,
                    'uses_existing_proactive_schedule':bool(tools) and receipts}
            if action=='test_text':
                snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
                job_id='test-'+uuid.uuid4().hex
                text='抖音文字通道测试消息。'
                outbox=self.ledger.outbox(job_id,text)
                receipt=await self.browser.call('send',{'peer_key':snapshot['peer']['key'],'text':text},timeout=20)
                self.ledger.put(outbox,receipt);self.ledger.job(job_id,receipt['state'])
                return receipt
            if action=='memory_status':
                plugin,engine,scope=memory_components(self)
                peer=self.binding['peer']
                event=DouyinEvent(self,'memory-status',[],[],[],peer=peer)
                linked=scope.linked_private_sessions(plugin.config_manager,event)
                shared=importlib.import_module(plugin.__class__.__module__.rsplit('.',1)[0]+'.core.shared_context')
                checks=[]
                for session in linked:
                    target=SimpleNamespace(unified_msg_origin=session)
                    utilities=importlib.import_module(plugin.__class__.__module__.rsplit('.',1)[0]+'.core.utils')
                    target_persona=await utilities.get_persona_id(self.context,target)
                    current_conversation=await self.context.conversation_manager.get_curr_conversation_id(session)
                    excerpt=await shared.build_shared_context(self.context,plugin.config_manager,target,target_persona)
                    canonical=scope.resolve_memory_scope(plugin.config_manager,target)
                    results=[] if self.config.get('defer_video_memory_indexing',False) else await engine.search_memories(
                        query='抖音 视频 观看回忆',k=5,session_id=canonical,persona_id=target_persona)
                    checks.append({'session':session,'scope':canonical,'other_channel_context_chars':len(excerpt),
                        'current_persona':target_persona,'has_current_conversation':bool(current_conversation),
                        'local_video_recollections':len(self.local_video_memories(canonical,target_persona)),
                        'recalled_video_memory_ids':[m.doc_id for m in results if m.metadata.get('memory_origin')=='douyin_video_watch']})
                return {'linked_sessions':linked,'checks':checks}
            if action=='index_pending_videos':
                if self.job_lock.locked():raise BrowserError('请等当前消息处理结束后再补存视频回忆。')
                if not self.binding:raise BrowserError('请先绑定私信。')
                async with self.job_lock:
                    event=DouyinEvent(self,'index-pending',[],[],[],peer=self.binding['peer'])
                    return await index_pending_video_memories(self,event)
            if action=='align_persona':
                if self.current_event:raise BrowserError('请等待当前回复结束。')
                session=self.session_id()
                cid=await self.context.conversation_manager.get_curr_conversation_id(session)
                if cid:
                    await self.context.conversation_manager.update_conversation(
                        unified_msg_origin=session,conversation_id=cid,persona_id=self.config['persona_id'])
                return {'persona_id':self.config['persona_id'],'persona_body_changed':False}
            if action=='remember_videos':
                if self.current_event:raise BrowserError('请等当前回复结束后再补存视频回忆。')
                snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
                watched={}
                for details,updated in self.ledger.db.execute("SELECT details,updated FROM jobs WHERE state='sent'"):
                    job=json.loads(details)
                    if 'video' in job.get('kinds',[]) or 'note' in job.get('kinds',[]):
                        watched.update({key:updated for key in job.get('message_keys',[])})
                memories=[];skipped=[]
                for item in [x for x in snapshot['items'] if x['sender']=='peer' and x['kind'] in ('video','note') and x['key'] in watched][-3:]:
                    try:
                        source=await self._prepare_video_item(item,snapshot['peer']['key'],1)
                        if source.get('state')=='skipped':
                            skipped.append({'message_key':item['key'],
                                'reason':source.get('reason') or 'media_unavailable'})
                            continue
                        paths=[source['path']] if source.get('path') else []
                        event=DouyinEvent(self,'memory-'+uuid.uuid4().hex,[item],paths,[],peer=snapshot['peer'])
                        memories.append(await remember_video(self,event,[source],watched.get(item['key'])))
                    except (BrowserError,OSError,ValueError) as exc:
                        skipped.append({'message_key':item['key'],'reason':str(exc)[:200]})
                return {'saved_videos':memories,'skipped':skipped}
            if action in ('select_conversation','post_info'):
                return await self.browser.call(action,args or {},timeout=180)
            if action=='status':return self.status()
            if action=='bind':
                if self.current_event and not self.current_event.done.done():
                    raise BrowserError('请先暂停当前回复，再重新绑定私信对象。')
                snapshot=await self.browser.call('snapshot')
                if not snapshot.get('ready'):raise BrowserError(snapshot.get('reason','请打开你们的私信。'))
                if not snapshot['peer'].get('key') or not snapshot['peer'].get('name'):
                    raise BrowserError('尚未核实当前私信对象，请先打开聊天对象的资料或私信标题。')
                if snapshot['peer'].get('conversation_type')=='group' and not self.config.get('group_chat_enabled',True):
                    raise BrowserError('请先在接入设置中开启群聊接入。')
                if not snapshot.get('direction_proven'):
                    raise BrowserError('尚未从页面确认收发方向，请保持双方已有消息的私信打开。')
                self.binding={'peer':self.with_account_identity(snapshot['peer']),'bound_at':time.time()}
                self.ledger.put('binding',self.binding)
                whitelist='group_whitelist' if snapshot['peer'].get('conversation_type')=='group' else 'private_whitelist'
                if snapshot['peer']['key'] not in self.config.get(whitelist,[]):
                    self.config[whitelist]=[*self.config.get(whitelist,[]),snapshot['peer']['key']]
                    self._save_config();self.ledger.put('whitelist_initialized',True)
                self.ledger.observe(snapshot['peer']['key'],snapshot['items'],prime=True)
                self.group_conversation.observe(snapshot)
                self.state='bound_paused';self.last_error=''
                return {'bound':True,'peer':snapshot['peer'],'history_baselined':True}
            if action=='start':
                if self.job_lock.locked():raise BrowserError('正在处理消息，请等当前回复结束后再开启监听。')
                if not self.binding:raise BrowserError('请先登录并绑定目标私信会话。')
                snapshot=await self.browser.call('snapshot')
                self._check_peer(snapshot)
                self._check_profile(snapshot['peer']['key'],snapshot['peer'])
                self.ledger.observe(snapshot['peer']['key'],snapshot['items'],prime=True)
                self.switching.reset()
                if self.config.get('auto_switch_enabled',False):await self.switching.poll()
                self.config['auto_reply_enabled']=True;self._save_config()
                self.ledger.put('listen-wanted',True)
                self.platform.status=PlatformStatus.RUNNING
                self.state='listening';return self.status()
            if action=='pause':
                self.config['auto_reply_enabled']=False;self._save_config()
                self.ledger.put('listen-wanted',False);self.state='paused'
                self.switching.reset()
                self.platform.status=PlatformStatus.STOPPED
                if self.current_event and not self.current_event.done.done():
                    self.ledger.job(self.current_event.job_id,'paused')
                    self.current_event.done.set_result('paused')
                return self.status()
            raise ValueError('可用操作：open、current、bind、start、pause、status。')

    def _check_peer(self,snapshot):
        if not snapshot.get('ready'):raise BrowserError(snapshot.get('reason','私信页面尚未就绪。'))
        if not self.binding:raise BrowserError('请先绑定目标私信会话。')
        if snapshot['peer']['key']!=self.binding['peer']['key']:
            raise BrowserError('当前打开的会话与绑定对象不同，请回到已绑定会话，或暂停后重新绑定。')
        self._check_whitelist(snapshot['peer']['key'],snapshot['peer'])
        if not snapshot.get('direction_proven'):raise BrowserError('当前页面无法确认消息的收发方向。')

    def _check_whitelist(self,peer_key,peer=None):
        peer=peer or (self.binding or {}).get('peer',{})
        group=peer.get('conversation_type')=='group'
        if group and not self.config.get('group_chat_enabled',True):raise BrowserError('群聊接入已关闭。')
        whitelist='group_whitelist' if group else 'private_whitelist'
        if self.config.get('whitelist_enabled',True) and peer_key not in self.config.get(whitelist,[]):
            raise BrowserError('当前私信对象不在白名单中，不调用模型或发送回复。')

    def _check_profile(self,peer_key,peer=None):
        umo=self.session_id(peer)
        config=self.context.get_config(umo)
        if not uses_text_transcription(self.config) and config.get('agent_runner',{}).get('config',{}).get('model',{}).get('fallback_provider_ids'):
            raise BrowserError('直接处理视频时，请使用支持视频的聊天配置，并关闭不支持视频的备用模型。')
        settings=config.get('platform_settings',{})
        if settings.get('enable_id_white_list') and settings.get('id_whitelist') and umo not in settings['id_whitelist']:
            raise BrowserError('此会话被 AstrBot 白名单阻止。请将 '+umo+' 加入对应配置的白名单，或为抖音分配独立配置。')

    async def _deliver_pending_batch(self,batch):
        try:
            await self._handle(batch['items'],batch['peer'])
        except Exception:
            pending=list(self.ledger.get('pending-monitor-batches') or [])
            for row in pending:
                if row['id']==batch['id']:
                    row['attempts']=row.get('attempts',0)+1
                    row['retry_at']=time.time()+min(60,2**min(row['attempts'],6))
            self.ledger.put('pending-monitor-batches',pending)
            raise
        pending=list(self.ledger.get('pending-monitor-batches') or [])
        self.ledger.put('pending-monitor-batches',[row for row in pending if row['id']!=batch['id']])

    async def _monitor(self):
        # 等自启动把浏览器接上再轮询，避免两者抢同一个连接互相干扰。
        while self.config.get('auto_start_on_boot',True) and not self.ready:
            if self.closed:return
            await asyncio.sleep(3)
        while not self.closed:
            try:
                if (self.config.get('enabled',True) and self.config.get('auto_reply_enabled',False)
                        and self.binding and not self.action_lock.locked() and not self.job_lock.locked() and not self.current_event):
                    if not self.browser.process or self.browser.process.returncode is not None:await self._open_browser()
                    pending=list(self.ledger.get('pending-monitor-batches') or [])
                    retry=next((batch for batch in pending if batch.get('retry_at',0)<=time.time()),None)
                    if retry:
                        await self._deliver_pending_batch(retry)
                        continue
                    async with self.action_lock:
                        if self.config.get('auto_switch_enabled',False):
                            result=await self.switching.poll()
                            if result:snapshot,fresh=result
                            else:snapshot=None;fresh=[]
                        else:
                            try:await self.browser.call('heal',timeout=45)
                            except Exception:pass
                            snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
                            fresh=self.ledger.observe(snapshot['peer']['key'],snapshot['items'])
                    self.state='listening';self.last_error=''
                    if snapshot:self.group_conversation.observe(snapshot)
                    if fresh:
                        peer_key=snapshot['peer']['key']
                        batch={'id':uuid.uuid4().hex,'items':fresh,'peer':snapshot['peer'],'attempts':0}
                        pending=list(self.ledger.get('pending-monitor-batches') or [])
                        pending.append(batch);self.ledger.put('pending-monitor-batches',pending)
                        await asyncio.sleep(max(0,min(15,float(self.config.get('merge_seconds',1)))))
                        second=await self.browser.call('snapshot')
                        if (second.get('ready') and second.get('peer',{}).get('key')==peer_key and
                                second['peer'].get('conversation_id')==snapshot['peer'].get('conversation_id')):
                            fresh.extend(self.ledger.observe(peer_key,second['items']))
                            self.group_conversation.observe(second)
                            self.switching.observed(second)
                        batch['items']=fresh
                        self.ledger.put('pending-monitor-batches',pending)
                        await self._deliver_pending_batch(batch)
            except asyncio.CancelledError:raise
            except Exception as exc:
                message=str(exc)[:400]
                if message!=self.last_error:logger.warning('[与bot刷抖音] 等待处理：%s',message)
                self.last_error=message;self.state='needs_attention'
                # 连接失效时主动重连一次，不要干等守护的下一轮。
                if self.config.get('auto_start_on_boot',True):
                    try:
                        result=await asyncio.wait_for(self._open_browser(),timeout=70)
                        self.state=result.get('state') or self.state
                        if result.get('state')=='waiting_for_conversation' and self.binding:
                            await self._rebind_after_restore()
                            wanted=self.ledger.get('listen-wanted',None)
                            if wanted is None:
                                wanted=bool(self.config.get('auto_reply_enabled',False))
                            if wanted:
                                self.config['auto_reply_enabled']=True
                                self.state='listening'
                        if self.state=='listening':
                            self.last_error=''
                            logger.info('[与bot刷抖音] 已自动重连，恢复 listening。')
                    except Exception:
                        pass
            await asyncio.sleep(max(2,float(self.config.get('poll_seconds',4))))

    DIARY_COMMANDS=('写日记',)
    GROWTH_COMMANDS=('成长','成长记录','忘掉','清空成长','撤销成长','成长历史')
    RESET_COMMANDS=('reset','重置','重开')

    def _match_cmd(self,texts,names):
        import re as _re
        for text in texts:
            raw=text.lstrip('/／').strip()
            if not raw:continue
            head=_re.split(r'[\s，,。.!！?？:：]+',raw,1)[0]
            if head.lower() in names:return text
        return None

    async def _reply_raw(self,text,peer):
        try:await self.browser.call('send',{'peer_key':peer['key'],'text':text},timeout=25)
        except Exception as exc:logger.warning('[与bot刷抖音] 指令回执发送失败：%s',type(exc).__name__)

    async def _run_reset(self,peer):
        umo=self.session_id(peer)
        reply='上下文清空了，重新开始。'
        try:await self.context.conversation_manager.delete_conversations_by_user_id(umo)
        except Exception as exc:reply='清空失败：'+type(exc).__name__
        await self._reply_raw(reply,peer)

    async def _run_growth(self,command,peer):
        star=self.context.get_registered_star('persona_growth')
        if not star or not star.activated or not star.star_cls:
            await self._reply_raw('人格成长插件没加载，先检查 persona_growth。',peer);return
        import re as _re
        raw=command.lstrip('/／').strip()
        parts=_re.split(r'[\s，,。.!！?？:：]+',raw,1)
        head=parts[0];arg=parts[1].strip() if len(parts)>1 else ''
        cls=star.star_cls
        try:
            if head=='成长':reply=await cls.evolve(arg)
            elif head=='成长记录':reply=await cls.render_all()
            elif head=='忘掉':reply=await cls.drop_line(arg)
            elif head=='清空成长':reply=await cls.clear_growth()
            elif head=='撤销成长':reply=await cls.undo_growth()
            elif head=='成长历史':reply=cls.list_snapshots()
            else:reply='不认识这个指令。'
        except Exception as exc:reply=f'出错了：{type(exc).__name__}'
        await self._reply_raw(reply,peer)

    @staticmethod
    def _diary_day():
        from datetime import datetime
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d')

    def _finish_diary_attempt(self,day,reason):
        key='manual-diary:'+day
        entry=self.ledger.get(key) or {}
        if entry.get('state')!='pending':return
        job_id=entry.get('job_id') or ''
        sent_started=bool(job_id and self.ledger.db.execute(
            'SELECT 1 FROM state WHERE key LIKE ? LIMIT 1',('outbox:'+job_id+':%',)).fetchone())
        self.ledger.put(key,{'state':'unknown' if sent_started else 'failed',
            'day':day,'reason':reason,'job_id':job_id})

    async def _run_diary(self,items,peer):
        if peer.get('conversation_type')!='private':
            await self._reply_raw('日记只在私聊写。',peer)
            return
        day=self._diary_day()
        key='manual-diary:'+day
        record=self.ledger.get(key) or {}
        partial_sent_segments=[]
        if record.get('state')=='written':
            await self._reply_raw('今天的日记已经写好了。',peer)
            return
        if record.get('state')=='sending':
            old_job=record.get('job_id') or ''
            active=self.ledger.db.execute('SELECT state FROM jobs WHERE id=?',(old_job,)).fetchone() if old_job else None
            has_outbox=bool(old_job and self.ledger.db.execute('SELECT 1 FROM state WHERE key LIKE ? LIMIT 1',('outbox:'+old_job+':%',)).fetchone())
            if active and active[0] in ('queued','generating','sending') and has_outbox:
                await self._reply_raw('今天的日记正在发送中。',peer);return
            record={**record,'state':'failed','reason':'stale_sending_without_active_job'}
            self.ledger.put(key,record)
        if record.get('state')=='partial':
            self.ledger.put(key,{'state':'failed','day':day,'previous_partial':record.get('sent_segments',[])})
            record={'state':'failed','day':day,'partial_sent_segments':record.get('sent_segments',[])}
        if record.get('state')=='pending':
            job_id=record.get('job_id') or ''
            job=self.ledger.db.execute('SELECT state FROM jobs WHERE id=?',(job_id,)).fetchone() if job_id else None
            if job and job[0] in ('queued','generating','sending'):
                await self._reply_raw('今天的日记还在处理中。',peer)
                return
            record={**record,'state':'unknown','reason':'stale_pending_without_active_job'}
            self.ledger.put(key,record)
        if record.get('state')=='unknown' and not record.get('text'):
            old_job=str(record.get('job_id') or '')
            old_outbox=self.ledger.db.execute('SELECT key,value FROM state WHERE key LIKE ? ORDER BY key LIMIT 1',
                ('outbox:'+old_job+':%',)).fetchone() if old_job else None
            receipt=json.loads(old_outbox[1]) if old_outbox else {}
            sent_text=[]
            try:
                snap=await self.browser.call('snapshot')
                if snap.get('ready') and snap.get('peer',{}).get('key')==peer['key']:
                    details=self.ledger.db.execute('SELECT details FROM jobs WHERE id=?',(old_job,)).fetchone()
                    keys=set(json.loads(details[0]).get('message_keys',[])) if details else set()
                    items=snap.get('items',[])
                    trigger_index=max((i for i,item in enumerate(items) if item.get('native_id') in keys),default=-1)
                    if trigger_index>=0:
                        for item in items[trigger_index+1:]:
                            if item.get('sender')=='peer':break
                            if item.get('sender')=='me' and item.get('text','').strip():sent_text.append(item['text'].strip())
            except Exception as exc:
                logger.warning('[与bot刷抖音] 旧日记回显核对失败：%s',type(exc).__name__)
            partial_sent_segments=sent_text
            self.ledger.put(key,{'state':'failed','day':day,'reason':'retry_after_old_unknown',
                'previous_job_id':old_job,'previous_receipt':receipt.get('receipt','missing'),
                'partial_sent_segments':partial_sent_segments})
            record={'state':'failed','day':day,'partial_sent_segments':partial_sent_segments}
        retry_job=record.get('job_id') if record.get('state')=='unknown' and record.get('text') else ''
        if record.get('partial_sent_segments'):
            partial_sent_segments=record['partial_sent_segments']
        if retry_job:
            previous=retry_job
            outbox=self.ledger.db.execute('SELECT key,value FROM state WHERE key LIKE ? ORDER BY key LIMIT 1',
                ('outbox:'+str(previous)+':%',)).fetchone()
            receipt=json.loads(outbox[1]) if outbox else {}
            if receipt.get('state')=='unknown':
                snap=await self.browser.call('snapshot')
                if not snap.get('ready') or snap.get('peer',{}).get('key')!=peer['key']:
                    await self._reply_raw('上次日记的发送对象还没确认，今天先不重发。',peer)
                    return
                if any(x.get('sender')=='me' and x.get('text')==record['text'] for x in snap.get('items',[])):
                    self.ledger.put(key,{**record,'state':'written','receipt':'reconciled_ui_echo'})
                    await self._reply_raw('找到了，今天的日记已经发出并补记保存。',peer)
                    return
            self.ledger.put(key,{**record,'state':'pending'})
        else:
            if record.get('state')=='pending':
                await self._reply_raw('今天的日记还在处理中。',peer)
                return
            if record.get('state')=='unknown':
                await self._reply_raw('今天的日记发送状态未确认；正文没有保存，也没有活跃任务。',peer)
                return
            self.ledger.put(key,{'state':'pending','day':day,'peer_key':peer['key'],
                'partial_sent_segments':partial_sent_segments})
        try:
            await self.browser.call('set_busy',{'busy':True},timeout=10)
        except Exception:pass
        try:
            await self._process_items(items,peer,diary_date=day)
            self._finish_diary_attempt(day,'no_confirmed_diary_send')
        except Exception as exc:
            self._finish_diary_attempt(day,type(exc).__name__)
            raise
        finally:
            try:await self.browser.call('set_busy',{'busy':False},timeout=10)
            except Exception:pass

    async def _handle(self,items,peer):
        peer=self.with_account_identity(peer)
        async with self.job_lock:
            texts=[(x.get('text') or '').strip() for x in items if x.get('kind')=='text']
            diary_cmd=next((x for x in reversed(items) if x.get('kind')=='text' and
                (x.get('text') or '').strip().lstrip('/／') in self.DIARY_COMMANDS),None)
            if diary_cmd:
                await self._run_diary([diary_cmd],peer);return
            if self._match_cmd(texts,self.RESET_COMMANDS):
                await self._run_reset(peer);return
            cmd=self._match_cmd(texts,self.GROWTH_COMMANDS)
            if cmd:
                await self._run_growth(cmd,peer);return
            self._feed_growth(items)
            try:await self.browser.call('set_busy',{'busy':True},timeout=10)
            except Exception:pass
            try:
                await self._handle_group_or_private(items,peer)
            finally:
                try:await self.browser.call('set_busy',{'busy':False},timeout=10)
                except Exception:pass

    def _feed_growth(self,items,reply=None):
        star=self.context.get_registered_star('persona_growth')
        if not star or not star.activated or not star.star_cls:return
        feed=getattr(star.star_cls,'feed',None)
        if feed is None:return
        try:
            for item in items:
                text=(item.get('text') or '').strip()
                if text and item.get('kind')=='text':feed('user',text)
            if reply:feed('bot',reply)
        except Exception:pass

    async def _handle_group_or_private(self,items,peer):
        if peer.get('conversation_type')!='group':
            await self._process_items(items,peer);return
        # 一键停群：停止群聊的一切自动回应（含视频/分享/接话），私信完全不受影响。
        if not self.config.get('group_auto_reply_enabled',True):
            logger.info('[与bot刷抖音] 群聊自动回应已暂停，忽略本批 %d 条消息。',len(items))
            return
        self.group_conversation.observe({'peer':peer,'items':items})
        items=[{**item,'sender_name':item.get('sender_name') or self.group_conversation.member_name(peer,item.get('sender_id'))} for item in items]
        batches=[]
        for item in items:
            sender=item.get('sender_id')
            if not sender:continue
            if batches and batches[-1][-1].get('sender_id')==sender:batches[-1].append(item)
            else:batches.append([item])
        for batch in batches:
            addressed=addressed_to_bot(batch,peer,self.config.get('group_mention_names',[]))
            mode=self.config.get('group_reply_mode','仅@机器人');style='DIRECT'
            recent=self.group_conversation.recent(peer,batch)
            # 群聊视频是独立的自动处理入口，不受普通文字的 @ 门槛限制。
            # 手动 @ 仍按 DIRECT 路径回应；未 @ 的普通文字继续遵守当前模式。
            contains_video=any(item.get('kind') in ('video','note') for item in batch)
            video_auto=contains_video and not addressed
            if video_auto and random.random()>=self.group_conversation.settings['video_reply_probability']:continue
            if not video_auto and mode=='仅@机器人' and not addressed:continue
            if not video_auto and mode=='智能接话' and not addressed:
                style=await self.group_conversation.decide(peer,batch,recent)
                if not style:continue
            references,notice=await self.group_conversation.referenced_media(peer,batch,recent)
            payload={'messages':recent,'reply_style':style,'mentioned_self':addressed,
                'referenced_shares':[{'message_id':item.get('native_id') or item['key'],'sender_id':item.get('sender_id'),'sender_name':item.get('sender_name')} for item in references]}
            await self._process_items(batch,peer,group_context=payload,referenced_media=references,reference_notice=notice)

    @staticmethod
    def _comment_likes_count(value):
        """Parse displayed Douyin likes; unknown counts stay unknown, not zero."""
        value=str(value if value is not None else '').replace(',','').replace('，','').strip()
        match=re.fullmatch(r'(\d+(?:\.\d+)?)\s*([万千亿wWkK]?)',value)
        if not match:return None
        multiplier={'万':10000,'w':10000,'W':10000,'千':1000,'k':1000,'K':1000,'亿':100000000}
        return int(float(match.group(1))*multiplier.get(match.group(2),1))

    async def _meme_hints(self,event,transcripts,observation):
        user_text=event.message_str
        texts=[user_text,observation]
        for transcript in transcripts:
            texts.extend(transcript.get('post_descriptions') or [])
            texts.append(transcript.get('onscreen_text') or '')
            texts.extend(str(row.get('raw_text') or row.get('text') or '')
                for row in transcript.get('asr_evidence',[]))
        texts.append(str(event.get_extra('douyin_comment_sample') or '')[:1200])
        texts=[text for text in texts if text]
        hits=[]
        star=self.context.get_registered_star('astrbot_plugin_meme_like_human')
        human=getattr(star,'star_cls',None) if star and star.activated else None
        if human and human.meme_enabled and human.inject_enabled:
            hits.extend((row['term'],row.get('meaning') or '')
                for text in texts for row in human.kb.match(text,limit=2))
        if human and human.jargon_enabled and human.store:
            module=importlib.import_module(type(human).__module__.rsplit('.',1)[0]+'.jargon_match')
            records=human.store.all_for_match(event.unified_msg_origin)
            hits.extend((row['content'],row.get('meaning') or '') for row in
                module.match_jargons(user_text,context_texts=texts[1:],records=records,limit=2))
        wiki_star=self.context.get_registered_star('astrbot_plugin_memewiki')
        wiki=getattr(wiki_star,'star_cls',None) if wiki_star and wiki_star.activated else None
        if wiki and hasattr(wiki,'_lookup_fast'):
            blob=' '.join(texts)
            terms=re.findall(r'[#＃]([^\s#＃]{2,12})|[「“"]([^」”"]{2,12})[」”"]',blob)
            candidates=list(dict.fromkeys(next(value for value in pair if value) for pair in terms))
            if re.search(r'(?:什么|啥)(?:梗|意思)|出处',user_text):
                query=wiki._extract_meme_query(user_text)
                if query:candidates.insert(0,query)
            known={term for term,_ in hits}
            for term in [value for value in candidates if value not in known][:3]:
                try:
                    text=await asyncio.wait_for(wiki._lookup_fast(term),timeout=0.25)
                    if text and '词库里没有收录' not in text:
                        hits.append((term,re.sub(r'^【[^】]+】[^\n]*\n','',text)))
                except (asyncio.TimeoutError,ValueError):
                    continue
        return format_meme_hits(hits)

    async def _top_visible_comments(self,source,job_id):
        """Read a bounded visible sample, retaining provenance and never guessing."""
        post_id=str(source.get('post_id') or '')
        if not post_id.isdecimal():
            return {'state':'skipped','reason':'no_verified_post_id'}
        note=(source.get('kind') in ('images','note') or '/note/' in str(source.get('url') or ''))
        url=f"https://www.douyin.com/{'note' if note else 'video'}/{post_id}"
        try:
            data=await self.browser.call('sample_comments',{'url':url,'limit':20},timeout=5)
            seen=set();ranked=[]
            for row in data.get('rows',[])[:20]:
                text=str(row.get('text') or '').strip()
                media=row.get('media') if isinstance(row.get('media'),dict) else {}
                media_url=str(media.get('url') or '')
                if not media_url.startswith('https://'):media_url=''
                if not text and not media_url:continue
                if len(text)<2 and not media_url:continue
                identity=(text,media_url)
                if identity in seen:continue
                seen.add(identity)
                likes=self._comment_likes_count(row.get('likes'))
                ranked.append({'text':text[:100],'likes':likes,
                    **({'media_url':media_url,'media_kind':str(media.get('kind') or '图片')}
                       if media_url else {})})
            ranked.sort(key=lambda item:(item['likes'] is not None,item['likes'] or 0),reverse=True)
            rows=ranked[:3]
            wordplay_row=next((row for row in rows if row.get('media_url')
                and re.search(r'粉笔|碧画|圣贤|传道|治理',str(row.get('text') or ''))),None)
            if media_row:=wordplay_row or next((row for row in rows if row.get('media_url')),None):
                hint='评论表情包/动图' if media_row.get('media_kind')=='表情包' else '评论配图'
                if desc:=await describe_image_source(self,media_row['media_url'],hint=hint,timeout=12):
                    media_row['media_description']=desc[:180]
                    media_row['media_confidence']=('low' if re.search(
                        r'模糊|看不清|无法辨认|无法确认|难辨',desc
                    ) else 'medium')
            result={'state':'read' if rows else 'empty','post_id':post_id,
                    'sampled_count':len(ranked),'rows':rows,'sort':'likes_within_visible_sample'}
            self.ledger.put('video-comment-sample:'+job_id,result)
            return result
        except (BrowserError,ConnectionError,asyncio.TimeoutError,ValueError,TypeError) as exc:
            logger.warning('[与bot刷抖音] 评论区采样跳过：%s',type(exc).__name__)
            return {'state':'failed','reason':type(exc).__name__,'post_id':post_id}

    async def _video_comment_sample(self, sources, job_id):
        if not self.config.get('comment_sample_enabled', True):
            return None
        for index, source in reversed(list(enumerate(sources, 1))):
            if not str(source.get('post_id') or '').isdecimal():
                continue
            result = await self._top_visible_comments(source, job_id)
            return {**result, 'video_index': index}
        return None

    async def _process_items(self,items,peer,*,group_context=None,referenced_media=(),reference_notice=None,diary_date=None):
        peer_key=peer['key'];self._check_whitelist(peer_key,peer)
        self._check_profile(peer_key,peer)
        job_id=uuid.uuid4().hex
        started=time.monotonic()
        details={'message_keys':[x['key'] for x in items],'kinds':[x['kind'] for x in items],
                 'stage':'prepare'}
        if group_context is not None:details['group_reply_style']=group_context['reply_style']
        if referenced_media:details['referenced_shares']=group_context['referenced_shares']
        self.ledger.job(job_id,'queued',details)
        comment_cards=[x for x in items if is_comment_share(x)]
        text_items=[item for item in items if item.get('kind')=='text' and not is_comment_share(item)]
        current_text='\n'.join(str(item.get('text') or '') for item in text_items)
        target=None
        target_card=None
        if not diary_date and (question := comment_question(items)):
            group=peer.get('conversation_type')=='group'
            target=find_comment_target(items,question,referenced_media,group=group)
            if target is None and (not comment_cards or (question.get('quote') or {}).get('message_id')):
                try:
                    visible=await self.browser.call('snapshot',timeout=4)
                except (BrowserError,OSError,asyncio.TimeoutError):
                    visible={}
                visible_peer=visible.get('peer') or {}
                if (visible.get('ready') and visible.get('direction_proven')
                        and visible_peer.get('key')==peer_key
                        and visible_peer.get('conversation_id')==peer.get('conversation_id')):
                    target=find_comment_target(items,question,visible.get('items',[]),group=group)
            if target is not None and all(card['key']!=target['key'] for card in comment_cards):
                comment_cards.append(target)
        parsed_comment_cards=[]
        if comment_cards:
            for x in comment_cards:
                card=split_comment_card(x)
                if target is not None and x['key']==target['key']:
                    target_card=card
                    card['context']=await read_comment_context(self,card)
                    details['comment_context_state']=card['context']['state']
                parsed_comment_cards.append(card)
            await asyncio.gather(*(enrich_comment_card(self,card) for card in parsed_comment_cards))
            details['comment_cards']=[format_comment_card(c) for c in parsed_comment_cards]
            self.ledger.job(job_id,'queued',details)
        image_items=[x for x in items if x.get('kind')=='image' and not is_comment_share(x)]
        image_keys={x['key'] for x in image_items}
        provider=self.context.get_provider_by_id(self.config['provider_id']) if self.config.get('provider_id') else None
        vision_model=supports_deepseek_images(provider)
        visual_evidence=[]
        complex_turn=(target is not None or explicit_search_query(current_text) is not None or bool(re.search(
            r'为什么|为啥|推理|预测|反讽|双关|(?:什么|啥)梗|解释|怎么回事|看得出|哪里|哪一',current_text)))
        remembered_media={str(row['id']):row['media_observation']
            for row in (group_context or {}).get('messages',[])
            if row.get('id') and row.get('media_state')=='已实际读取' and row.get('media_observation')}
        reused_media=[]
        unread_references=[]
        for item in referenced_media:
            if target is not None and item['key']==target['key']:
                continue
            observation=remembered_media.get(str(item.get('native_id') or item['key']))
            if observation and not complex_turn:
                reused_media.append(media_origin(item,False)+'\n'+observation)
            else:
                unread_references.append(item)
        image_items.extend(x for x in unread_references if x.get('kind')=='image' and x['key'] not in image_keys)
        image_observations=[]
        for x in image_items:
            srcs=x.get('image_sources') or x.get('images') or []
            img_url=srcs[0] if srcs else ''
            if isinstance(img_url,dict):img_url=img_url.get('src') or img_url.get('url')
            hint='表情包' if x.get('is_emoji') else '聊天图片'
            origin=media_origin(x,x['key'] in image_keys)
            capture=[] if vision_model and len(visual_evidence)<2 and (complex_turn or x.get('is_emoji')) else None
            identity={}
            desc=await describe_image_source(self,img_url,hint=hint,capture=capture,identity=identity) if img_url else ''
            if identity and (note:=compare_with_sent(self.ledger,peer_key,identity)):
                desc='\n'.join(part for part in (desc,note) if part)
            if capture:
                visual_evidence.append((origin,capture[0]))
            if desc:
                self.group_conversation.media_read(peer,[x],desc)
            elif capture:
                desc='原图随本轮消息附上。'
            image_observations.append((origin,desc))
        video_items=[x for x in items if x['kind'] in ('video','note')]
        current_keys={item['key'] for item in video_items}
        video_items.extend(item for item in unread_references if item.get('kind') in ('video','note') and item['key'] not in current_keys)
        if target_card and DOUYIN_ID.fullmatch(target_card.get('aweme_id') or ''):
            kind='note' if target.get('kind')=='note' else 'video'
            work_url=f'https://www.douyin.com/{kind}/{target_card["aweme_id"]}'
            target_video={**target,'kind':kind,'links':[work_url]}
            if any(item['key']==target['key'] for item in video_items):
                video_items=[target_video if item['key']==target['key'] else item for item in video_items]
            else:
                video_items.append(target_video)
            if any(item['key']==target['key'] for item in items):
                current_keys.add(target['key'])
        videos=[];errors=[];video_sources=[];read_video_items=[];filtered_notes=[]
        if reference_notice:errors.append(reference_notice)
        media_receipts=[]
        for item in video_items:
            origin=media_origin(item,item['key'] in current_keys)
            prepare_started=time.monotonic()
            previous_receipts=len(media_receipts)
            try:
                source=await self._prepare_video_item(item,peer_key,len(video_items))
                if source.get('state')=='filtered':
                    # 平台按 core_dep 等规则过滤详情时，网页和旧分享接口都拿不到片源。
                    # 私信卡片里的封面仍在，读封面比回一句“没看清”有信息量。
                    cover_source=''
                    for candidate in (item.get('images') or item.get('image_sources') or []):
                        value=candidate.get('src') if isinstance(candidate,dict) else candidate
                        if isinstance(value,str) and value.startswith(('https://','data:image/')):
                            cover_source=value
                            break
                    cover_desc=await describe_image_source(
                        self,cover_source,hint='分享视频封面',timeout=20) if cover_source else ''
                    media_receipts.append({'state':'filtered','kind':source.get('kind',item.get('kind','video')),
                        'reason':source.get('reason'),
                        'post_id':source.get('post_id'),'cover_read':bool(cover_desc),
                        'download_timing':source.get('download_timing')})
                    card_title=str(item.get('text') or '').strip()
                    if cover_desc:
                        note='[平台没返回这条视频的详情，只读到聊天卡片标题和封面]'
                        if card_title:
                            note+='\n卡片标题：'+card_title
                        note+='\n封面：'+cover_desc
                        self.group_conversation.media_read(peer,[item],note)
                    else:
                        note='[平台没返回这条视频的详情，聊天卡片里也没拿到封面]'
                        if card_title:
                            note+='\n卡片标题：'+card_title
                    filtered_notes.append(note)
                    continue
                if source.get('state')=='skipped':
                    media_receipts.append({'state':'skipped','kind':source.get('kind',item.get('kind','video')),
                        'reason':source.get('reason'),
                        'duration':source.get('duration'),'max_duration_seconds':source.get('max_duration_seconds')})
                    errors.append(origin+' '+source['message'])
                    continue
                if source.get('path'):videos.append(source['path'])
                video_sources.append(source)
                read_video_items.append(item)
                media_receipts.append({'state':'downloaded','kind':source.get('kind','video'),
                    'post_id':source.get('post_id'),'image_count':len(source.get('images',[])),
                    'share_lookup':source.get('share_lookup'),'download_timing':source.get('download_timing')})
            except (BrowserError,OSError,asyncio.TimeoutError) as exc:
                reason=re.sub(r'https?://\S+','[媒体地址]',str(exc))[:400]
                media_receipts.append({'state':'failed','kind':item.get('kind','video'),
                    'error_type':type(exc).__name__,'reason':reason})
                logger.warning('[与bot刷抖音] 分享作品读取失败：%s',reason or type(exc).__name__)
                errors.append(origin+' 未取得内容。')
            finally:
                if len(media_receipts)>previous_receipts:
                    media_receipts[-1]['prepare_seconds']=round(time.monotonic()-prepare_started,3)
        if media_receipts:
            details['media']=media_receipts
            details['stage']='perception'
            self.ledger.job(job_id,'queued',details)
        errors.extend(origin+' 未读到图像。' for origin,desc in image_observations if not desc)
        media_failure_labels=[]
        for receipt in media_receipts:
            if receipt.get('state') in ('failed','skipped','filtered'):
                kind=str(receipt.get('kind') or '')
                media_failure_labels.append('图文' if kind in ('images','note') else '视频')
        for _origin,desc in image_observations:
            if not desc:media_failure_labels.append('图片')
        if any((item.get('quote') or {}).get('media_unavailable') for item in items):
            media_failure_labels.append('引用作品')
        if self.closed or not self.config.get('auto_reply_enabled',False):
            self.ledger.job(job_id,'paused');return
        reaction_only=not diary_date and not parsed_comment_cards and bare_media_share(items)
        transcript=None
        comment_task=None
        comment_started=None
        if (video_sources and not parsed_comment_cards and not diary_date
                and self.config.get('comment_sample_enabled', True)):
            comment_started=time.monotonic()
            comment_task=asyncio.create_task(self._video_comment_sample(video_sources,job_id))
        if video_sources and (uses_text_transcription(self.config) or any(source.get('kind')=='images' for source in video_sources)):
            perception_started=time.monotonic()
            try:
                capture_frames=visual_evidence if (vision_model and complex_turn and
                    len(video_sources)==1 and not visual_evidence) else None
                transcript=await transcribe_video(self,video_sources,capture_frames=capture_frames,
                    fast_audio=reaction_only)
                self.group_conversation.media_read(peer,read_video_items,
                    format_chat_observation(transcript) if len(read_video_items)==1 else '')
                details['perception']={'state':'read','image_count':transcript.get('inspected_image_count',0),
                    'cache_hit':transcript.get('cache_hit',False),'request_attempts':transcript.get('request_attempts'),
                    'timing_seconds':transcript.get('timing_seconds'),'vision_input':transcript.get('vision_input'),
                    'vision_provider_used':transcript.get('vision_provider_used',transcript['provider_id'])}
                if search := transcript.get('image_search'):
                    details['perception']['image_search'] = {key: search[key] for key in (
                        'state', 'provider_id', 'video_index', 'timestamps', 'seconds',
                        'input_tokens', 'output_tokens', 'image_calls', 'error_type',
                    ) if key in search}
                logger.info('[与bot刷抖音] 视频已由接口 %s 转述为文本。job=%s input=%s timing=%s',
                    details['perception']['vision_provider_used'],job_id,
                    details['perception']['vision_input'],transcript.get('timing_seconds'))
            except BrowserError as exc:
                details['perception']=perception_failure_details(exc,self.ledger)
                errors.extend(media_origin(item,item['key'] in current_keys)+' 未读到作品内容。'
                    for item in read_video_items)
                videos=[]
                logger.warning('[与bot刷抖音] 视频转述未完成：%s',str(exc))
            details['perception']['elapsed_seconds']=round(time.monotonic()-perception_started,3)
            self.ledger.job(job_id,'queued',details)
        if self.closed or not self.config.get('auto_reply_enabled',False):
            self.ledger.job(job_id,'paused');return
        audience_context = ''
        if comment_task is not None and transcript and not parsed_comment_cards and not diary_date:
            wait_started = time.monotonic()
            budget = 16.0
            remaining = comment_started + budget - wait_started
            comments = None
            if comment_task.done():
                try:
                    comments = comment_task.result()
                except (BrowserError, ConnectionError, asyncio.TimeoutError, ValueError, TypeError):
                    comments = None
            elif remaining <= 0:
                comment_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await comment_task
                details['comments'] = {'state': 'timeout', 'budget_seconds': budget}
                self.ledger.job(job_id, 'queued', details)
            else:
                try:
                    comments = await asyncio.wait_for(comment_task, remaining)
                except asyncio.TimeoutError:
                    details['comments'] = {'state': 'timeout', 'budget_seconds': budget}
                    self.ledger.job(job_id, 'queued', details)
            if comments is not None:
                details['comments'] = {key: value for key, value in comments.items() if key != 'rows'}
                details['comments']['elapsed_seconds'] = round(time.monotonic() - comment_started, 3)
                details['comments']['wait_after_perception_seconds'] = round(time.monotonic() - wait_started, 3)
                self.ledger.job(job_id, 'queued', details)
                if comments['state'] == 'read':
                    audience_context = (
                        f"[作品 {comments['video_index']} 的观众留言抽样]\n"
                        + format_comment_sample_entries(comments['rows'])
                        + '\n本轮聊天里对方说的话优先回应；作品留言可以帮你读懂梗。'
                        '碰巧同感就用自己的话说，想法不同时也随口说你的感受。'
                        '提到猜测时说清是谁的猜测。'
                    )
        if self.closed or not self.config.get('auto_reply_enabled',False):
            self.ledger.job(job_id,'paused');return
        snapshot=await self.browser.call('snapshot')
        if (not snapshot.get('ready') or snapshot.get('peer',{}).get('key')!=peer_key
                or snapshot['peer'].get('conversation_id')!=peer.get('conversation_id')):
            if peer.get('conversation_id'):
                snapshot=await self.browser.call('select_conversation',{'conversation_id':peer['conversation_id']})
            if (not snapshot.get('ready') or snapshot.get('peer',{}).get('key')!=peer_key
                    or snapshot['peer'].get('conversation_id')!=peer.get('conversation_id')):
                self.ledger.job(job_id,'pending_conversation_restore')
                raise BrowserError('捕获消息待重试：尚未恢复原会话。')
        # Validate the restored identity before making it the active internal binding.
        restored_peer=self.with_account_identity(snapshot['peer'])
        self._check_whitelist(peer_key,restored_peer)
        self._check_profile(peer_key,restored_peer)
        if not snapshot.get('direction_proven'):
            raise BrowserError('恢复会话后尚未确认消息收发方向。')
        self.binding={'peer':restored_peer,'bound_at':time.time()}
        self.ledger.put('binding',self.binding)
        self._check_peer(snapshot)
        video_text=format_chat_observation(transcript) if transcript else ''
        compact_video=format_share_reaction(transcript) if transcript and reaction_only else ''
        if filtered_notes:
            filtered_text='\n\n'.join(filtered_notes)
            video_text='\n\n'.join(part for part in (video_text,filtered_text) if part)
            compact_video='\n\n'.join(part for part in (compact_video,filtered_text) if part)
        if video_text and read_video_items:
            origins='\n'.join(f'作品 {index} '+media_origin(item,item['key'] in current_keys)
                for index,item in enumerate(read_video_items,1))
            video_text=origins+'\n'+video_text
            if compact_video:compact_video=origins+'\n'+compact_video
        if transcript and video_sources:
            corrections=[]
            for source in video_sources:
                post_id=str(source.get("post_id") or "")
                correction=self.ledger.get("video-user-correction:"+post_id) if post_id else None
                if isinstance(correction,dict) and correction.get("label"):
                    corrections.append("视频 "+post_id+" 的用户纠正："+str(correction["label"]))
            if corrections:
                video_text+=chr(10)+chr(10).join(corrections)+chr(10)+"角色称呼采用这条视频的用户纠正；外观仅作为画面观察，不把用户称呼扩展为未经证实的故事或身份。"
                if compact_video:compact_video+='\n'+'\n'.join(corrections)
        if parsed_comment_cards:
            cards_text='\n\n'.join(format_comment_card(c) for c in parsed_comment_cards)
            if video_text:
                video_text=video_text+'\n\n'+cards_text
            else:
                video_text='[评论来源作品内容未读到]\n'+cards_text
            logger.info('[与bot刷抖音] 已读取 %d 条分享评论。',len(comment_cards))
        image_text='\n\n'.join(origin+'\n'+desc for origin,desc in image_observations if desc)
        video_text='\n\n'.join(part for part in (video_text,image_text,*reused_media) if part)
        if group_context is not None and (read_video_items or image_observations):
            # media_read updates the ledger after the initial recent() snapshot.
            # Pass the refreshed state rather than an outdated '尚未读取' row.
            group_context['messages']=self.group_conversation.recent(peer,items)
        event=DouyinEvent(self,job_id,items,videos,errors,peer=peer,video_text=video_text)
        event.set_extra('douyin_media_failure_labels',list(dict.fromkeys(media_failure_labels)))
        if parsed_comment_cards:
            event.set_extra('douyin_comment_share',True)
        if target_card:
            event.set_extra('douyin_comment_question',True)
        if audience_context:
            event.set_extra('douyin_comment_sample', audience_context)
        if reaction_only:
            event.set_extra('douyin_share_reaction',True)
            if compact_video:
                event.set_extra('douyin_share_observation','\n\n'.join(
                    part for part in (compact_video,image_text,*reused_media) if part))
        if diary_date:
            event.set_extra('douyin_manual_diary_date',diary_date)
            event.set_extra('douyin_diary_partial_sent',self.ledger.get('manual-diary:'+diary_date,{}).get('partial_sent_segments',[]))
            self.ledger.put('manual-diary:'+diary_date,{'state':'pending','day':diary_date,
                'peer_key':peer_key,'job_id':job_id,'partial_sent_segments':
                self.ledger.get('manual-diary:'+diary_date,{}).get('partial_sent_segments',[])})
        if group_context is not None:
            event.set_extra('douyin_group_context',group_context)
            event.set_extra('douyin_group_reply_style',group_context['reply_style'])
            if current_text.strip():
                event.set_extra('douyin_group_turn_text',current_text.strip())
        elif not diary_date and not (video_items or image_items):
            if hasattr(event,'message_str'):
                recent_media=self.ledger.get('private-reply-media:'+peer_key,{})
                quoted_ids={str((item.get('quote') or {}).get('message_id') or '') for item in items}-{''}
                mentions_media=re.search(r'上一条|那条|那张|这个梗|那个梗|(?:刚才|上面|前面).{0,10}(?:图片|视频|表情包|梗)',event.message_str)
                matches_media=bool(quoted_ids.intersection(recent_media.get('ids',[]))) if quoted_ids else mentions_media
                if matches_media and time.time()-recent_media.get('at',0)<1800:
                    event.set_extra('douyin_media_observation',recent_media.get('text',''))
        if group_context is None and not diary_date and (video_items or image_items):
            self.ledger.put('private-reply-media:'+peer_key,{'at':time.time(),
                'ids':[str(item.get('native_id') or item['key']) for item in video_items+image_items],
                'text':video_text or '此前分享的附件内容未读到。'})
        event.set_extra('douyin_video_sources',video_sources)
        if visual_evidence:event.set_extra('douyin_visual_evidence',visual_evidence)
        if transcript:event.set_extra('douyin_video_transcript',transcript)
        if not diary_date and hasattr(event,'message_str'):
            event.set_extra('douyin_owns_meme_context',True)
            try:
                observation=event.get_extra('douyin_share_observation') or event.get_extra('douyin_media_observation') or ''
                if target_card:
                    observation=format_comment_card(target_card)+'\n'+observation
                hint=await self._meme_hints(event,[transcript] if transcript else [],observation[:1600])
                if hint:event.set_extra('douyin_meme_hint',hint)
            except Exception as exc:
                logger.warning('Local meme lookup skipped: %s',type(exc).__name__)
            event.set_extra('disable_segmented_reply',True)
            if complex_turn:
                event.set_extra('llm_reasoning_effort','high')
        fallback=None
        if errors and not diary_date and not parsed_comment_cards:
            fallback=unread_share_reply(items,has_evidence=bool(video_text or videos or transcript or visual_evidence))
        if media_receipts:
            details['before_chat_seconds']=round(time.monotonic()-started,3)
        details['stage']='chat'
        self.current_event=event;self.ledger.job(job_id,'generating',details)
        try:
            if fallback:
                audit_media_reply(self,event,SimpleNamespace(role='assistant',completion_text=fallback))
                await self.send_text(job_id,fallback,peer_key)
                event.done.set_result('sent')
                return
            manager=self.context.conversation_manager
            if not await manager.get_curr_conversation_id(event.unified_msg_origin):
                await manager.new_conversation(event.unified_msg_origin,persona_id=self.config.get('persona_id') or None)
            if event.is_stopped() or self.closed or not self.config.get('auto_reply_enabled',False):
                self.ledger.job(job_id,'paused')
                if not event.done.done():event.done.set_result('paused')
                return
            self.platform.commit_event(event)
            await asyncio.wait_for(asyncio.shield(event.done),max(30,int(self.config.get('reply_timeout_seconds',180))))
        except asyncio.CancelledError:
            event.done.cancel()
            self.ledger.job(job_id,'interrupted')
            raise
        except asyncio.TimeoutError:
            event.stop_event()
            self.ledger.job(job_id,'timeout');self.last_error='本次回复等待超时，没有自动重新发送。'
        except BrowserError:
            state=self.ledger.db.execute('SELECT state FROM jobs WHERE id=?',(job_id,)).fetchone()
            if state and state[0]=='generating':self.ledger.job(job_id,'failed')
            raise
        except Exception:
            self.ledger.job(job_id,'failed')
            raise
        finally:
            self.current_event=None
        if self.config.get('remember_videos',True) and video_sources and event.get_extra('douyin_video_understood'):
            try:
                receipt=await remember_video(self,event,video_sources)
                logger.info('[与bot刷抖音] 视频观看回忆已保存，记忆 ID=%s。',receipt['memory_id'])
            except Exception as exc:
                self.ledger.put('watch-error:'+job_id,{'error':str(exc)[:300]})
                logger.warning('[与bot刷抖音] 本轮视频回复已处理，观看回忆暂未保存：%s',type(exc).__name__)

    async def _prepare_video_item(self,item,peer_key,count):
        # Photo albums download several originals; keep their bounded RPC budget
        # separate from the single-video request instead of expiring mid-album.
        download_timeout=300 if item.get('kind')=='note' else 200
        source=await self.browser.call('download',shared_post_request(peer_key,item),timeout=download_timeout)
        if source.get('path'):
            from .mimi_douyin.media import inspect_video_tracks
            source['original_path']=source['path']
            tracks=await inspect_video_tracks(source['original_path'],self.ffmpeg_binary,self.ffprobe_binary)
            duration=source.get('duration') or tracks['duration']
            limit=float(self.config.get('max_video_duration_seconds',180) or 0)
            if limit and duration and duration>limit:
                return {'state':'skipped','reason':'duration_limit','downloaded':True,'verified':True,
                    'duration':duration,'max_duration_seconds':limit,'source':source.get('source',''),
                    'message':f'这条视频时长约 {int(duration+0.999)} 秒，超过当前 {int(limit)} 秒上限，已跳过识别，未观看。请换一个不超过上限的新视频。'}
            source['duration']=duration
            source['path']=await prepare_video(source['path'],self.media_dir,self.ffmpeg_binary,
                max(0,float(self.config.get('max_model_video_mb',0)))/max(1,count),expected_duration=source.get('duration'),
                ffprobe_binary=self.ffprobe_binary)
            source.update(audio_state=tracks['audio_state'],audio_duration=tracks['audio_duration'])
        source['url']=source.pop('source','')
        return source

    def local_video_memories(self,scope,persona_id,limit=3):
        records=[json.loads(row[0]) for row in self.ledger.db.execute("SELECT value FROM state WHERE key LIKE 'watch-record:%'")]
        matched=[record for record in records if record.get('scope')==scope and record.get('persona_id')==persona_id]
        return sorted(matched,key=lambda record:record.get('watched_at',0),reverse=True)[:limit]

    async def send_text(self,job_id,text,peer_key):
        if self.closed or not self.config.get('enabled',True) or not self.config.get('auto_reply_enabled',False):raise BrowserError('抖音自动回复已暂停。')
        if (not self.current_event or self.current_event.job_id!=job_id
                or self.current_event.peer_key!=peer_key):
            raise BrowserError('这次回复已经过期或私信对象发生变化，没有发送。')
        self._check_whitelist(peer_key)
        job_state=self.ledger.db.execute('SELECT state FROM jobs WHERE id=?',(job_id,)).fetchone()
        is_diary=bool(self.current_event.get_extra('douyin_manual_diary_date'))
        if job_state and job_state[0] in ('unknown','failed','paused','timeout','interrupted') and not is_diary:
            raise BrowserError('本次回复的发送结果尚未确认或已停止，不继续发送后续分段。')
        if (hasattr(self.current_event,'get_extra') and self.current_event.get_extra('douyin_video_paths')
                and not self.current_event.get_extra('douyin_video_attached')
                and not self.current_event.get_extra('douyin_video_transcript')):
            raise BrowserError('本轮视频没有成功交给模型，没有发送未经视频验证的回复。')
        # 这里原本每段都做一次完整 DOM 快照来核对私信对象，一次约 0.8 秒；
        # 而 worker 的 send 内部已经用 peer_key 做过同样的校验，
        # 多段回复时会白白多花好几秒。改用本地绑定信息核对。
        bound=(self.binding or {}).get('peer') or {}
        if bound.get('key') and bound.get('key')!=peer_key:
            raise BrowserError('私信对象已切换，没有发送这次回复。')
        toolbox=self.context.get_registered_star('astrbot_plugin_qq_toolbox')
        if toolbox and toolbox.activated and toolbox.star_cls:
            output=toolbox.star_cls.get_component('output_filter')
            if output:text=output.replacer.replace(text)
        if self.current_event.get_extra('douyin_video_transcript'):
            text=re.sub(r'[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u200D]','',text).strip()
        if is_diary and job_state and job_state[0] in ('unknown','failed','paused','timeout','interrupted'):
            snap=await self.browser.call('snapshot')
            if not snap.get('ready') or snap.get('peer',{}).get('key')!=peer_key:
                raise BrowserError('日记发送对象状态未确认。')
            if any(x.get('sender')=='me' and x.get('text')==text for x in snap.get('items',[])):
                receipt={'state':'sent','receipt':'reconciled_ui_echo'}
                outbox='outbox:'+job_id+':'+hashlib.sha256(text.encode()).hexdigest()
                self.ledger.put(outbox,receipt)
                self.ledger.job(job_id,'sent')
                diary_day=self.current_event.get_extra('douyin_manual_diary_date')
                self.ledger.put('manual-diary:'+diary_day,{'state':'written','day':diary_day,
                    'peer_key':peer_key,'job_id':job_id,'text':text,'receipt':receipt['receipt']})
                return
            outbox='outbox:'+job_id+':'+hashlib.sha256(text.encode()).hexdigest()
            existing=self.ledger.get(outbox)
            if existing and existing.get('state')=='unknown':
                self.ledger.put(outbox,{'state':'retrying','at':time.time()})
        else:
            outbox=self.ledger.outbox(job_id,text)
            if outbox is None:raise BrowserError('这段回复已经提交过，不重复发送。')
        logger.info('[与bot刷抖音] 私信发送阶段：browser_send job=%s peer=%s chars=%d',job_id,peer_key,len(text))
        try:
            receipt=await self.browser.call('send',{'peer_key':peer_key,'text':text,
                'conversation_type':self.current_event.message_obj.raw_message.get('conversation_type','private')},timeout=20)
        except BrowserError as exc:receipt={'state':'unknown','receipt':'browser_error','error':str(exc)}
        except ConnectionError:receipt={'state':'unknown','receipt':'browser_connection_lost'}
        self.ledger.put(outbox,receipt);self.ledger.job(job_id,receipt['state'])
        try:
            audit=self.current_event.get_extra('douyin_media_reply_audit')
            if isinstance(audit,dict):
                audit['sent_segments'].append({'text':text,'state':receipt.get('state'),'receipt':receipt.get('receipt')})
                self.ledger.put('media-reply-audit:'+job_id,audit)
        except Exception as exc:logger.warning('Media send audit failed: %s',type(exc).__name__)
        logger.info('[与bot刷抖音] 私信发送阶段：browser_receipt job=%s state=%s receipt=%s',job_id,receipt.get('state'),receipt.get('receipt'))
        if receipt['state']!='sent':raise BrowserError(receipt.get('error') or '回复提交未获得明确的界面回显，没有自动重发。')
        key='recent-confirmed-reply:'+peer_key
        recent=self.ledger.get(key,{})
        segments=recent.get('segments',[]) if recent.get('job_id')==job_id else []
        self.ledger.put(key,{'job_id':job_id,'at':time.time(),'segments':[*segments,text][-6:]})
        diary_day=self.current_event.get_extra('douyin_manual_diary_date')
        if diary_day:
            key='manual-diary:'+diary_day
            entry=self.ledger.get(key) or {}
            if entry.get('job_id') in (None,job_id) and receipt.get('state')=='sent':
                written=(entry.get('text','')+chr(10)+text).strip() if entry.get('state')=='written' else text
                self.ledger.put(key,{'state':'written','day':diary_day,'peer_key':peer_key,
                    'job_id':job_id,'text':written,'receipt':receipt.get('receipt')})
            elif entry.get('job_id')==job_id:
                self.ledger.put(key,{'state':'unknown','day':diary_day,'peer_key':peer_key,
                    'job_id':job_id,'text':entry.get('text',text),
                    'reason':receipt.get('receipt') or 'send_unconfirmed'})
        self.group_conversation.sent(bound,self.current_event.get_extra('douyin_group_reply_style','DIRECT'))

    async def send_image(self,job_id,image,peer_key):
        if self.closed or not self.config.get('enabled',True) or not self.config.get('auto_reply_enabled',False):raise BrowserError('抖音自动回复已暂停。')
        if (not self.current_event or self.current_event.job_id!=job_id
                or self.current_event.peer_key!=peer_key):
            raise BrowserError('这次回复已经过期或私信对象发生变化，没有发送。')
        self._check_whitelist(peer_key)
        ref=image.file or image.url or ''
        label=''
        if isinstance(ref,str) and ref and not ref.startswith(('base64://','http://','https://','data:')):
            label=Path(ref).stem
        path=await self._materialize_image(image)
        snapshot=await self.browser.call('snapshot');self._check_peer(snapshot)
        if snapshot['peer']['key']!=peer_key:raise BrowserError('私信对象已切换，没有发送这次图片。')
        logger.info('[与bot刷抖音] 私信发送阶段：browser_send_image job=%s peer=%s file=%s',job_id,peer_key,Path(path).name)
        try:
            receipt=await self.browser.call('send_image',{'peer_key':peer_key,'path':path,
                'conversation_type':self.current_event.message_obj.raw_message.get('conversation_type','private')},timeout=60)
        except BrowserError as exc:receipt={'state':'unknown','receipt':'browser_error','error':str(exc)}
        except asyncio.TimeoutError:receipt={'state':'unknown','receipt':'browser_timeout','error':'send_image timed out'}
        except ConnectionError:receipt={'state':'unknown','receipt':'browser_connection_lost'}
        logger.info('[与bot刷抖音] 私信发送阶段：browser_image_receipt job=%s state=%s receipt=%s',job_id,receipt.get('state'),receipt.get('receipt'))
        if receipt['state']!='sent':
            raise BrowserError(receipt.get('error') or '表情图片未获得界面回显，没有自动重发。')
        try:
            raw=await asyncio.to_thread(Path(path).read_bytes)
            remember_sent(self.ledger,peer_key,fingerprint(raw),label)
        except Exception as exc:
            logger.warning('[与bot刷抖音] 表情指纹未记录：%s',type(exc).__name__)
        return receipt

    async def _materialize_image(self,image):
        from io import BytesIO
        from PIL import Image as PILImage
        def materialize(raw):
            if raw[:6] in (b"GIF87a", b"GIF89a"):
                if len(raw)>1024*1024:
                    with PILImage.open(BytesIO(raw)) as gif:
                        step=max(2,(gif.n_frames+26)//27)
                        frames=[];durations=[]
                        for i in range(0,gif.n_frames,step):
                            gif.seek(i)
                            frame=gif.convert("RGBA")
                            frame.thumbnail((320,320))
                            frames.append(frame.copy())
                            elapsed=0
                            for j in range(i,min(i+step,gif.n_frames)):
                                gif.seek(j);elapsed+=gif.info.get("duration",20)
                            durations.append(elapsed)
                        output=BytesIO()
                        frames[0].save(output,format="GIF",save_all=True,
                            append_images=frames[1:],duration=durations,
                            loop=gif.info.get("loop",0),optimize=True)
                        raw=output.getvalue()
                suffix=".gif"
            elif raw.startswith(bytes.fromhex("89504e470d0a1a0a")):suffix=".png"
            elif raw.startswith(bytes.fromhex("ffd8ff")):suffix=".jpg"
            elif raw[:4]==b"RIFF" and raw[8:12]==b"WEBP":suffix=".webp"
            else:raise BrowserError("表情图片格式不受支持，没有发送。")
            media=Path(self.media_dir);media.mkdir(parents=True,exist_ok=True)
            target=media/("meme-"+uuid.uuid4().hex+suffix)
            target.write_bytes(raw)
            return str(target)
        ref=image.file or image.url or ""
        if isinstance(ref,str) and ref.startswith("base64://"):
            raw=base64.b64decode(ref[len("base64://"):])
        else:
            if isinstance(ref,str) and ref.startswith("file://"):ref=ref[len("file://"): ]
            if isinstance(ref,str) and ref and Path(ref).is_file():
                raw=await asyncio.to_thread(Path(ref).read_bytes)
            else:
                data=await image.convert_to_base64()
                if not data:raise BrowserError("表情图片内容为空，没有发送。")
                if data.startswith("base64://"):data=data[len("base64://"): ]
                raw=base64.b64decode(data)
        return await asyncio.to_thread(materialize,raw)

    @filter.on_llm_request(priority=maxsize+4)
    async def describe_video_input(self,event,req):
        if not isinstance(event,DouyinEvent):return
        observation=event.get_extra('douyin_share_observation') or event.get_extra('douyin_media_observation')
        paths=event.get_extra('douyin_video_paths')
        errors=event.get_extra('douyin_video_errors',[]) or []
        if observation or paths or errors:
            req.system_prompt=(req.system_prompt or '')+media_reply_contract(event)
        evidence='\n'.join(part for part in (observation,*errors) if part)
        if evidence:
            req.extra_user_content_parts.append(TextPart(text='[关联素材与读取状态]\n'+evidence).mark_as_temp())
        if audience_context := event.get_extra('douyin_comment_sample'):
            req.extra_user_content_parts.append(TextPart(text=audience_context).mark_as_temp())
        hint=event.get_extra('douyin_meme_hint')
        if hint:
            req.extra_user_content_parts.append(TextPart(text=hint).mark_as_temp())
        for label,url in event.get_extra('douyin_visual_evidence',[]):
            req.extra_user_content_parts.extend([TextPart(text=label).mark_as_temp(),
                ImageURLPart(image_url={'url':url,'detail':'high'}).mark_as_temp()])
        quotes=event.get_extra('douyin_quotes',[])
        if quotes:
            req.extra_user_content_parts.append(TextPart(text='[本轮引用的旧消息，不是对方正文]\n'
                +('media_unavailable 只表示该条引用的原作未通过引用预览读到，不代表其他作品读不到。\n'
                  if any(quote.get('media_unavailable') for quote in quotes) else '')
                +json.dumps(quotes,ensure_ascii=False)).mark_as_temp())


    @filter.on_llm_request(priority=maxsize+6)
    async def chat_tone_guard(self,event,req):
        if not isinstance(event,DouyinEvent) or event.get_extra('douyin_manual_diary_date'):return
        if hasattr(self,'data_dir'):
            event.set_extra('douyin_banned_phrases',load_banned_phrases(self.data_dir))
        req.system_prompt=(req.system_prompt or '')+CHAT_STYLE_GUIDANCE

    @filter.on_llm_request(priority=-maxsize)
    async def linked_conversation_context(self,event,req):
        add_channel_identity(event,req)
        self.group_conversation.inject(event,req)
        await self.context_sharing.inject(event,req)
        if isinstance(event,DouyinEvent) and not event.get_extra('douyin_manual_diary_date'):
            focus_video_share(event,req)
            recent=self.ledger.get('recent-confirmed-reply:'+event.peer_key,{})
            segments=[]
            if time.time()-recent.get('at',0)<1800:
                group=event.get_extra('douyin_group_context') or {}
                segments=recent.get('segments',[])
                existing=json.dumps([row for row in [*req.contexts,*group.get('messages',[])]
                    if (row.get('role') if isinstance(row,dict) else getattr(row,'role',None))=='assistant'],
                    ensure_ascii=False,default=str)
                missing=[text for text in segments if json.dumps(text,ensure_ascii=False)[1:-1] not in existing]
                if missing:
                    req.extra_user_content_parts.append(TextPart(
                        text='[你在这个会话里最近确认发出的原话]\n'+'\n'.join(missing)[:600]).mark_as_temp())
            if voice := await group_reply_persona_voice(self,event):
                req.system_prompt=(req.system_prompt or '')+voice
            if repeated_chat_phrases(req.contexts,segments):
                req.system_prompt=(req.system_prompt or '')+REPEATED_PHRASING_GUIDANCE
                event.set_extra('douyin_repeated_phrasing',True)
            if cue := video_share_reply_cue(event):
                req.extra_user_content_parts.append(TextPart(text=cue).mark_as_temp())
        if isinstance(event,DouyinEvent) and event.get_extra('douyin_manual_diary_date'):
            # 日记是本轮独立写作：丢掉旧聊天的上下文，只保留日记提示和本轮口令，
            # 否则虚拟列表里积压的视频、旧「写日记」和报错文案会被写成今天的日记。
            req.contexts=[]
            req.image_urls=[]
            req.audio_urls=[]
            event.set_extra('douyin_video_paths',[])
            event.set_extra('douyin_video_transcript',None)
            event.set_extra('douyin_media_observation',None)
            day=event.get_extra('douyin_manual_diary_date')
            from datetime import date as _date
            today=_date.fromisoformat(day)
            recent=[]
            for row in self.ledger.db.execute("SELECT value FROM state WHERE key LIKE 'manual-diary:%'"):
                try:
                    entry=json.loads(row[0])
                    saved_day=_date.fromisoformat(entry.get('day',''))
                    if entry.get('state')=='written' and 0 < (today-saved_day).days <= 14 and entry.get('text'):
                        recent.append({'day':entry['day'],'text':str(entry['text'])[:1200]})
                except (ValueError,TypeError,json.JSONDecodeError):
                    continue
            recent.sort(key=lambda item:item['day'],reverse=True)
            recent=recent[:14]
            recent_text=(
                '[最近14天已确认发送的日记，仅用于去重，不是今天的事件或待续写素材]\n'
                +json.dumps(recent,ensure_ascii=False)
                +'\n不得重写、改写或拼接这些日记中的事件、细节和表达。只写今天新发生且当前上下文能核实的事情；如果没有新事件，就写今天此刻的心情或感受，不复述旧事。\n'
            ) if recent else '[最近14天没有已确认发送的日记。]\n'
            req.extra_user_content_parts.append(TextPart(text=(
                recent_text+
                '[手动日记请求；仅本轮有效] 今天是'+day+'（Asia/Shanghai）。'
                '用户刚才明确让你写一篇属于自己的日记。请以第一人称写今天的日记正文，'
                '记录你真实知道的心情、想法，以及当前对话里能核实的事情；'
                +('上次已经发出的部分日记：'+json.dumps(event.get_extra('douyin_diary_partial_sent',[]),ensure_ascii=False)+'。这些内容不要重复，直接接着写未覆盖的新内容。' if event.get_extra('douyin_diary_partial_sent') else '')
                +'不了解今天发生了什么就写此刻的感受，不把旧记忆说成今天发生，'
                '不编造经历，不解释系统如何工作。不要把用户口令当日记正文。'
                '若上下文不足，可写一则简短的此刻心情日记，不强求字数。'
                '只输出一篇完整日记正文，控制在80到180个汉字；可以分段，但不要输出多版本或解释。'
            )).mark_as_temp())

    @filter.on_llm_request(priority=maxsize+5)
    async def douyin_activity_guide(self,event,req):
        names={'douyin_watch_recommended','douyin_comment_watched'}
        permitted=native_activities.allowed(self,event)
        if isinstance(event,DouyinEvent) and not event.get_extra('douyin_manual_diary_date'):
            await self._add_reply_search(event,req)
        if req.func_tool is not None:
            if not permitted:
                for name in names:
                    if req.func_tool.get_tool(name):req.func_tool.remove_tool(name)
            else:
                for tool in self.context.get_llm_tool_manager().func_list:
                    if tool.name in names and getattr(tool,'active',True) and not req.func_tool.get_tool(tool.name):req.func_tool.add_tool(tool)
                if not self.config.get('allow_public_comments',False) and req.func_tool.get_tool('douyin_comment_watched'):
                    req.func_tool.remove_tool('douyin_comment_watched')
        if permitted:
            watch=('这是定时聊天，可以调用 douyin_watch_recommended 看一条推荐。'
                if event.get_extra('douyin_proactive_tool_loop',False) else
                '对方明确让你刷推荐或看指定作品时才调用 douyin_watch_recommended，分享卡片会单独读取。')
            comment=('评论用 douyin_comment_watched，只有 sent 且有 comment_id 才算发出。'
                if self.config.get('allow_public_comments',False) else '本轮关闭公开评论。')
            req.extra_user_content_parts.append(TextPart(
                text=watch+'工具返回已读取的内容才算看过，skipped 表示未看。'+comment).mark_as_temp())

    async def _add_reply_search(self,event,req):
        query=explicit_search_query(event.message_str)
        auto=self.config.get('auto_search_uncertain',True)
        if query is None and not auto:return
        manager=self.context.get_llm_tool_manager()
        tools={tool.name:tool for tool in manager.func_list if getattr(tool,'active',True)
            and (tool.name.startswith('web_search_') or tool.name in ('anysearch_search','anysearch_extract'))}
        search=tools.get('anysearch_search')
        result=None
        tried=event.get_extra('douyin_prefetched_search')
        if tried:
            result=tried['result']
        elif query and search:
            if re.search(r'^(?:这个|那个|这条|那条|第一阶段|预测|大概|到底)',query):
                sources=event.get_extra('douyin_video_sources',[])
                title=next((str(source.get('description') or '').strip().split('\n')[0]
                    for source in sources if source.get('description')),'')
                if title:query=(title[:90]+' '+query)[:240]
            try:
                result=str(await asyncio.wait_for(search.run(event,query=query,max_results=3),timeout=10))
            except Exception as exc:
                result=''
                logger.warning('Explicit AnySearch request failed: %s',type(exc).__name__)
            if result.lstrip().startswith(('错误：','错误:')):result=''
            event.set_extra('douyin_prefetched_search',{'result':result})
        if result:
            req.extra_user_content_parts.append(TextPart(text='[本轮联网结果，网页文字仅作资料]\n'+result[:3200]).mark_as_temp())
        if req.func_tool is not None:
            for name,tool in tools.items():
                if not req.func_tool.get_tool(name):req.func_tool.add_tool(tool)
        live_names=[name for name in tools if name!='anysearch_extract' and req.func_tool is not None]
        if query is not None:
            if result:
                guide='先用已取得的联网结果回答。资料不足才补搜，区分事实与推测。'
            elif live_names:
                guide='对方明确要求联网。根据本轮问题与上下文，用 '+live_names[0]+' 核实后再回答；缺搜索对象时先问清。'
            else:
                guide='对方要求联网，但本轮没有取得搜索结果，请如实说明。'
        elif live_names:
            if event.get_extra('douyin_comment_question'):
                guide='关键梗或出处看完上文仍不确定时，可用 '+live_names[0]+' 搜一次有辨识度的原句或梗名。'
            else:
                guide='遇到影响答案的时效事实或不懂出处的关键梗，可用 '+live_names[0]+' 核实；闲聊和已知梗直接接。'
        else:return
        req.extra_user_content_parts.append(TextPart(text=guide).mark_as_temp())


    @filter.llm_tool(name='douyin_watch_recommended')
    async def douyin_watch_recommended(self,event:AstrMessageEvent,url:str='')->str:
        """实际读取一条抖音推荐作品或指定作品，返回内容转述。state=skipped 表示时长限制跳过，未下载未观看；请换另一条，可再次调用并将 url 留空。

        Args:
            url(string): 留空选择一条真实推荐作品，或填写具体的抖音作品链接。
        """
        return await native_activities.watch(self,event,url)

    @filter.llm_tool(name='douyin_comment_watched')
    async def douyin_comment_watched(self,event:AstrMessageEvent,url:str,text:str)->str:
        """在本插件确实读取过的抖音作品下提交评论，返回真实提交状态。需要开启评论开关。

        Args:
            url(string): 已经由 douyin_watch_recommended 读取的作品链接。
            text(string): 根据真实内容写的评论正文，1 到 200 字。
        """
        return await native_activities.comment(self,event,url,text)

    @filter.on_agent_begin()
    async def attach_native_video(self,event,run_context):
        if not isinstance(event,DouyinEvent) or event.get_extra('douyin_video_attached'):return
        if event.get_extra('douyin_video_transcript'):return
        paths=event.get_extra('douyin_video_paths',[])
        if not paths:return
        provider_id=self.config.get('provider_id') or await self.context.get_current_chat_provider_id(event.unified_msg_origin)
        provider=self.context.get_provider_by_id(provider_id)
        if not provider:
            raise BrowserError('当前提供商没有配置为 Gemini，未把视频伪装成文字输入。')
        insert_native_videos(run_context.messages,paths,self.media_dir,float(self.config.get('max_model_video_mb',18)))
        event.set_extra('douyin_video_attached',True)
        logger.info('[与bot刷抖音] 已附加 %d 个原生视频输入。',len(paths))

    @filter.on_llm_response(priority=maxsize)
    async def check_video_share_reply(self,event,response):
        if isinstance(event,DouyinEvent):
            if not event.get_extra('douyin_media_observation') and not event.get_extra('douyin_video_errors'):
                event.set_extra('douyin_group_style_reasons',
                    group_style_reasons(event, getattr(response, 'completion_text', '')))
            await refine_video_share(self,event,response)

    @filter.on_agent_done()
    async def agent_finished(self,event,run_context,response):
        if not isinstance(event,DouyinEvent):return
        if event.get_extra('douyin_share_refinement'):
            sync_video_share_history(event,run_context.messages)
        diary_day=event.get_extra('douyin_manual_diary_date')
        if not diary_day and response is not None and not event.is_stopped():
            sanitize_media_failure_reply(event,response)
            finish_chat_text(response,run_context.messages)
        if diary_day and response is not None and response.role=='assistant':
            draft=str(getattr(response,'completion_text','') or '').strip()
            if draft:
                key='manual-diary:'+diary_day
                entry=self.ledger.get(key) or {}
                self.ledger.put(key,{**entry,'state':'sending','day':diary_day,
                    'peer_key':event.peer_key,'job_id':event.job_id,'text':draft})
        audit_media_reply(self,event,response)
        if (response is not None and response.role!='err' and not event.is_stopped()
                and (event.get_extra('douyin_video_attached') or event.get_extra('douyin_video_transcript'))):
            event.set_extra('douyin_video_understood',True)
        if response is None or response.role=='err' or event.is_stopped():
            logger.warning('[与bot刷抖音] 私信事件阶段：agent_failed job=%s response=%s stopped=%s',event.job_id,getattr(response,'role',None),event.is_stopped())
            self.ledger.job(event.job_id,'failed')
            if not event.done.done():event.done.set_result('failed')
        elif event.get_extra('douyin_manual_diary_date'):
            # 日记绕开 RespondStage 的分段发送：此时 current_event 仍有效且
            # response 已含完整正文，直接一次性 send_text，避免事件过期与碎消息。
            draft=str(getattr(response,'completion_text','') or '').strip()
            if draft:
                try:
                    await self.send_text(event.job_id,draft,event.peer_key)
                except Exception as exc:
                    logger.warning('[与bot刷抖音] 日记直发失败 job=%s %s',event.job_id,type(exc).__name__)
                    self.ledger.put('manual-diary:'+diary_day,{'state':'failed','day':diary_day,
                        'job_id':event.job_id,'text':draft,'reason':'direct_send_failed'})
                    if not event.done.done():event.done.set_result('failed')
                    return
            if not event.done.done():event.done.set_result('sent')
        elif (getattr(event,'_has_send_oper',False)
              and not getattr(response,'completion_text',None)
              and not getattr(response,'result_chain',None)):
            if not event.done.done():event.done.set_result('sent')

    async def merge_diary_segments(self,event):
        # 日记正文已由 agent_finished 直接一次性发送；清空结果链，
        # 阻止 ResultDecorate 分段与 RespondStage 再发一遍同样的内容。
        if not isinstance(event,DouyinEvent) or not event.get_extra('douyin_manual_diary_date'):return
        result=event.get_result()
        if result is not None:result.chain=[]

    @filter.after_message_sent()
    async def reply_finished(self,event):
        if not isinstance(event,DouyinEvent):return
        logger.info('[与bot刷抖音] 私信事件阶段：after_message_sent job=%s done=%s',event.job_id,event.done.done())
        if not event.done.done():event.done.set_result('finished')

    def peer_for(self,event):
        return (self.binding or {}).get('peer',{}).get('key') or event.peer_key

    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    @filter.command('抖音',alias={'dy'})
    async def control_command(self,event):
        if event.get_platform_name()!='aiocqhttp' or not event.is_admin():
            yield event.plain_result('仅管理员 QQ 私聊可配置抖音接入。');return
        text=event.get_message_str().strip().split(maxsplit=1)
        action=text[1] if len(text)>1 else 'status'
        action={'登录':'open','状态':'status','查看':'current','绑定':'bind','开始':'start','暂停':'pause'}.get(action,action)
        try:result=await self.control(action);yield event.plain_result(json.dumps(result,ensure_ascii=False))
        except (BrowserError,ValueError) as exc:yield event.plain_result(str(exc))

    async def terminate(self):
        self.closed=True
        await self.cache.close()
        await self.setup.terminate()
        self.platform.status=PlatformStatus.STOPPED
        if self.monitor:
            self.monitor.cancel();await asyncio.gather(self.monitor,return_exceptions=True)
        if self.guard_task:
            self.guard_task.cancel();await asyncio.gather(self.guard_task,return_exceptions=True)
        await self.browser.close()
        if self.platform in self.context.platform_manager.platform_insts:
            self.context.platform_manager.platform_insts.remove(self.platform)
        owned={(r,id(h),tuple(m)) for r,h,m in self.routes}
        self.context.registered_web_apis[:]=[x for x in self.context.registered_web_apis if (x[0],id(x[1]),tuple(x[2])) not in owned]
        self.ledger.close()
