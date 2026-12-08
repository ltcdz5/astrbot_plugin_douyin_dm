import assert from 'node:assert/strict';
import { ownReplyEchoes } from '../mimi_douyin/browser/browser_actions.mjs';

const sent = { sender: 'me', text: '先说结论。\n\n再补理由。' };
const rendered = { sender: 'me', text: '先说结论。\n再补理由。' };
const incoming = { ...rendered, sender: 'peer' };
const changed = { ...rendered, text: '先说结论。\n再补证据。' };
const pending = { ...rendered, pending: true };

assert.deepEqual(ownReplyEchoes([sent, rendered, incoming, changed, pending], sent.text), [sent, rendered, pending]);
assert.deepEqual(ownReplyEchoes([{sender: 'me', text: 'watch now'}], 'watchnow'), []);
assert.deepEqual(ownReplyEchoes([{sender: 'me', text: '第一段。 第二段。'}], '第一段。\n\n第二段。'), [
  {sender: 'me', text: '第一段。 第二段。'},
]);
console.log('Passed own-message echo matching across paragraph renderings');
