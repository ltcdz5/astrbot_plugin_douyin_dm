"""Sequential, explicit-allowlist routing using observed IM message frontiers."""
from __future__ import annotations

import asyncio
import json
import time

from astrbot.api import logger

from .bridge import BrowserError


class ConversationSwitching:
    def __init__(self,owner):
        self.owner=owner
        self.frontiers=None
        self.served={}
        self.hold_until={}
        self.checked=set()

    def reset(self):
        self.frontiers=None;self.served.clear();self.hold_until.clear();self.checked.clear()

    def allowed(self,row):
        group=row.get('conversation_type')==2
        if row.get('conversation_type') not in (1,2) or not row.get('key'):return False
        if group and not self.owner.config.get('group_chat_enabled',True):return False
        return row['key'] in self.owner.config.get('group_whitelist' if group else 'private_whitelist',[])

    def _job_seen(self,key):
        if not key:return False
        db=getattr(self.owner.ledger,'db',None)
        if db is None:return False
        try:
            rows=db.execute('SELECT details FROM jobs ORDER BY updated DESC LIMIT 800').fetchall()
        except Exception:
            return True
        for row in rows:
            try:
                details=json.loads(row[0])
            except (TypeError,ValueError):
                continue
            if key in (details.get('message_keys') or []):return True
        return False

    async def poll(self):
        owner=self.owner
        if getattr(owner,'current_event',None) or owner.job_lock.locked():return None
        listing=await owner.browser.call('conversations')
        rows=[row for row in listing.get('conversations',[]) if self.allowed(row) and row.get('conversation_id')]
        if not rows:raise BrowserError('自动切换未找到白名单内的会话，请在专用窗口打开消息列表，并先绑定允许接入的会话。')
        bound=((owner.binding or {}).get('peer') or {}).get('conversation_id')
        bound_row=next((row for row in rows if row['conversation_id']==bound),None)
        if (bound_row and self.frontiers is not None
                and bound_row.get('latest_message_id')
                and bound_row['latest_message_id']==self.frontiers.get(bound)
                and (bound,bound_row['latest_message_id']) not in self.checked):
            current=await owner.browser.call('snapshot')
            active=(current.get('peer') or {}).get('conversation_id')
            latest=bound_row['latest_message_id']
            item=next((row for row in current.get('items') or []
                       if row.get('native_id')==latest),None)
            if active==bound and item:
                self.checked.add((bound,latest))
                if (item.get('sender')=='peer'
                        and item.get('kind') in ('video','note','image','sticker')
                        and not self._job_seen(item.get('key'))):
                    owner.ledger.observe(current['peer']['key'],current['items'],prime=True)
                    self.served[bound]=time.monotonic()
                    self.hold_until[bound]=time.monotonic()+max(3,float(owner.config.get('conversation_hold_seconds',3)))
                    logger.info('[与bot刷抖音] 补处理启动前未接住的媒体消息：%s',latest)
                    return current,[item]
        if self.frontiers is None:
            self.frontiers={row['conversation_id']:row.get('latest_message_id','') for row in rows}
            current=await owner.browser.call('snapshot')
            owner._check_peer(current)
            owner.ledger.observe(current['peer']['key'],current['items'],prime=True)
            active=(current.get('peer') or {}).get('conversation_id')
            for row in rows:
                cid=row['conversation_id'];latest=row.get('latest_message_id')
                if not latest or (cid,latest) in self.checked:continue
                if cid!=active and row.get('conversation_type')!=1:continue
                try:
                    target=current if cid==active else await owner.browser.call(
                        'select_conversation',{'conversation_id':cid})
                except Exception:
                    continue
                if (not target.get('ready')
                        or (target.get('peer') or {}).get('conversation_id')!=cid):
                    continue
                latest_item=next(
                    (item for item in target.get('items') or []
                     if item.get('native_id')==latest),
                    None,
                )
                if latest_item is None and row.get('conversation_type')==1:
                    latest_item=next(
                        (item for item in reversed(target.get('items') or [])
                         if item.get('sender')=='peer'),
                        None,
                    )
                    if latest_item:
                        latest=latest_item.get('native_id') or latest_item.get('key')
                if not latest_item or latest_item.get('sender')!='peer':continue
                self.checked.add((cid,latest))
                if latest_item.get('kind') not in ('video','note','image','sticker'):continue
                if self._job_seen(latest_item.get('key')):continue
                peer=target['peer']
                owner._check_whitelist(peer['key'],peer)
                owner._check_profile(peer['key'],peer)
                owner.binding={'peer':peer,'bound_at':time.time(),'automatic':True}
                owner.ledger.put('binding',owner.binding)
                owner.ledger.observe(peer['key'],target['items'],prime=True)
                self.served[cid]=time.monotonic()
                self.hold_until[cid]=time.monotonic()+max(3,float(owner.config.get('conversation_hold_seconds',3)))
                logger.info('[与bot刷抖音] 补处理启动前未接住的媒体消息：%s',latest)
                return target,[latest_item]
            return None
        candidates=[]
        for row in rows:
            cid=row['conversation_id'];latest=row.get('latest_message_id','')
            if cid not in self.frontiers:
                self.frontiers[cid]=latest;continue  # Newly authorized history is never replayed.
            if latest and latest!=self.frontiers[cid]:candidates.append(row)
        if not candidates:return None
        current=await owner.browser.call('snapshot')
        active=(current.get('peer') or {}).get('conversation_id') if current.get('ready') else None
        active_row=next((row for row in candidates if row['conversation_id']==active),None)
        now=time.monotonic()
        holding = bool(active and self.hold_until.get(active, 0) > now)
        if holding and not active_row:
            return None
        # Finish the initial active batch (e.g. video then @), but once
        # its fixed hold expires, use least-recently-served routing.
        if active_row and (holding or active not in self.served):
            row = active_row
        else:
            row = min(
                candidates,
                key=lambda item: self.served.get(
                    item['conversation_id'], float('-inf')
                ),
            )
        cid=row['conversation_id'];previous=self.frontiers[cid]
        self.served[cid]=time.monotonic()
        current=await owner.browser.call('snapshot')
        if not current.get('ready') or current['peer'].get('conversation_id')!=cid:
            current=await owner.browser.call('select_conversation',{'conversation_id':cid})
        if not current.get('ready') or current['peer'].get('conversation_id')!=cid:
            raise BrowserError('自动切换未能确认目标会话，未处理或发送消息。')
        peer=current['peer'];owner._check_whitelist(peer['key'],peer)
        if peer['key']!=row['key']:raise BrowserError('会话身份与白名单不一致，未处理或发送消息。')
        owner._check_profile(peer['key'],peer)
        for _ in range(6):
            items=current['items'];ids=[item.get('native_id') for item in items]
            if row['latest_message_id'] in ids:break
            await asyncio.sleep(0.5)
            current=await owner.browser.call('snapshot')
            if not current.get('ready') or current['peer'].get('conversation_id')!=cid:
                current=await owner.browser.call('select_conversation',{'conversation_id':cid})
        items=current['items'];ids=[item.get('native_id') for item in items]
        if row['latest_message_id'] not in ids:
            raise BrowserError('目标会话尚未显示最新消息，未将历史消息当作新消息处理。')
        if previous in ids:
            fresh=items[ids.index(previous)+1:]
        else:
            # The virtual list no longer contains our old boundary. Only the
            # newly observed latest ID is established as new, never all history.
            fresh=[items[ids.index(row['latest_message_id'])]]
        owner.binding={'peer':peer,'bound_at':time.time(),'automatic':True}
        owner.ledger.put('binding',owner.binding)
        owner.ledger.observe(peer['key'],items,prime=True)
        self.frontiers[cid]=items[-1].get('native_id') or row['latest_message_id']
        incoming=[item for item in fresh if item['sender']=='peer']
        if incoming and (cid != active or cid not in self.hold_until):
            configured = float(owner.config.get('conversation_hold_seconds', 3))
            # Explicit zero disables the grace period. Otherwise cover the
            # monitor sleep and merge window, rather than expiring before
            # the next normal poll can capture a following mention.
            cadence = (
                max(0, float(owner.config.get('poll_seconds', 4)))
                + max(0, float(owner.config.get('merge_seconds', 3)))
            )
            duration = min(15, max(configured, cadence)) if configured > 0 else 0
            # A follow-up on the same visit never renews this deadline.
            self.hold_until = {cid: time.monotonic() + duration}
        return current,incoming

    def observed(self,snapshot):
        if self.frontiers is not None and snapshot.get('items') and snapshot['items'][-1].get('native_id'):
            self.frontiers[snapshot['peer']['conversation_id']]=snapshot['items'][-1]['native_id']
