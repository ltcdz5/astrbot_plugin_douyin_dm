import assert from 'node:assert/strict';
import {detailFilterReason} from '../mimi_douyin/browser/post_media.mjs';

assert.equal(detailFilterReason({filter_detail:{filter_reason:'core_dep'}}),'core_dep');
assert.equal(detailFilterReason({filter_detail:{filter_reason:'  '}}),'');
assert.equal(detailFilterReason({aweme_detail:{aweme_id:'1'}}),'');
assert.equal(detailFilterReason(null),'');
console.log('post filter checks: core_dep detected, empty and normal details ignored');
