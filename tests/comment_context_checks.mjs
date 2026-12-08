import assert from 'node:assert/strict';
import {samplePostComments} from '../mimi_douyin/browser/comment_sample.mjs';

const work = '9876543210987654321';
const rootId = '7710187027913294601';
const parentId = '7710187772824879891';
const targetId = '1234567890123456789';
const otherWork = '7710118134144929075';
const root = {aweme_id:work, cid:rootId, reply_id:'0', reply_to_reply_id:'0', text:'楼主'};
const parent = {aweme_id:work, cid:parentId, reply_id:rootId, reply_to_reply_id:'0',
  user:{nickname:'甲'}, text:'原版是老虎'};
const target = {aweme_id:work, cid:targetId, reply_id:rootId, reply_to_reply_id:parentId, text:'演员换了'};

globalThis.location = {origin:'https://www.douyin.com'};
const url = `${location.origin}/video/${work}`;
const page = {url:() => location.origin + '/im', evaluate:(callback, args) => callback(args)};

async function lookup(commentId, responses) {
  const requests = [];
  globalThis.fetch = async (url, options) => {
    requests.push({url, signal:options.signal});
    assert.equal(url.origin, location.origin);
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return {ok:true, json:async () => ({status_code:0, comments:next})};
  };
  const result = await samplePostComments({url, ...(commentId && {comment_id:commentId})}, page);
  assert.equal(responses.length, 0);
  return {result, requests};
}

const top = await lookup(rootId, [[root]]);
assert.equal(top.result.state, 'top_level');
assert.equal(top.requests[0].url.searchParams.get('insert_ids'), rootId);

const direct = await lookup(parentId, [[{...root, reply_comment:[parent]}]]);
assert.equal(direct.result.parent.text, '楼主');

const nested = await lookup(targetId, [[{...root, reply_comment:[parent, target]}]]);
assert.deepEqual(nested.result.parent, {author:'甲', text:'原版是老虎'});
assert.equal(nested.result.target.text, '演员换了');
assert.equal(nested.requests.length, 1);

const fallback = await lookup(targetId, [[{...root, reply_comment:[target]}], [{...root, reply_comment:[parent]}]]);
assert.equal(fallback.result.parent.text, '原版是老虎');
assert.equal(fallback.requests[1].url.searchParams.get('insert_ids'), parentId);
assert.equal(fallback.requests[0].signal, fallback.requests[1].signal);

const missing = await lookup(targetId, [[{...root, reply_comment:[target]}], [{...parent, aweme_id:otherWork}]]);
assert.equal(missing.result.state, 'parent_missing');
assert.equal(missing.result.target.text, '演员换了');
assert.equal(missing.result.parent, undefined);
assert.equal((await lookup(targetId, [[{...root, reply_comment:[target]}], new Error('timeout')])).result.state, 'parent_missing');
assert.equal((await lookup(targetId, [[{...root, reply_comment:[{...target, aweme_id:otherWork}]}]])).result.state, 'target_missing');
assert.equal((await lookup(targetId, [[{...root, aweme_id:otherWork, reply_comment:[target]}]])).result.state, 'target_missing');
assert.equal((await lookup(targetId, [[{...target, reply_to_reply_id:undefined}]])).result.state, 'parent_missing');
assert.deepEqual((await lookup(null, [[parent, {...target, aweme_id:otherWork}]])).result.rows,
  [{text:'原版是老虎', likes:undefined}]);

const mediaRows = (await lookup(null, [[
  {aweme_id:work, cid:'media-image', text:'', digg_count:9, content_type:2,
    image_list:[{origin_url:{url_list:['https://cdn.example/comment.jpg']}}]},
  {aweme_id:work, cid:'media-sticker', text:'doge', digg_count:7, content_type:2,
    sticker:{static_url:{url_list:['https://cdn.example/sticker.webp']}}},
  {aweme_id:work, cid:'text-only', text:'普通评论', digg_count:1},
]])).result.rows;
assert.deepEqual(mediaRows, [
  {text:'', likes:9, media:{url:'https://cdn.example/comment.jpg', kind:'图片'}},
  {text:'doge', likes:7, media:{url:'https://cdn.example/sticker.webp', kind:'表情包'}},
  {text:'普通评论', likes:1},
]);

globalThis.fetch = async url => {
  assert.equal(url.searchParams.get('aweme_id'), work);
  return {ok:true, json:async () => ({status_code:0, comments:[{aweme_id:work, text:'图文也有评论'}]})};
};
const note = await samplePostComments({url:`${location.origin}/note/${work}`}, page);
assert.deepEqual(note.rows, [{text:'图文也有评论', likes:undefined}]);
console.log('comment context checks passed');
