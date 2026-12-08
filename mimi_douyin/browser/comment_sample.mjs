export async function samplePostComments(args, page) {
  const url = new URL(args.url);
  const postId = /^\/(?:video|note)\/([0-9]+)\/?$/.exec(url.pathname)?.[1];
  if (url.origin !== 'https://www.douyin.com' || !postId || !page?.url().startsWith(`${url.origin}/`))
    throw new Error('无法确认评论所属作品。');
  const commentId = args.comment_id;
  if (commentId !== undefined && (typeof commentId !== 'string' || !/^[0-9]{12,24}$/.test(commentId)))
    throw new Error('无法确认目标评论标识。');
  const limit = Math.max(1, Math.min(20, Number(args.limit) || 20));
  return page.evaluate(async ({origin, postId, limit, commentId}) => {
    if (location.origin !== origin) throw new Error('抖音页已切换，跳过评论采样。');
    const signal = AbortSignal.timeout(4000);
    const onWork = comment => String(comment?.aweme_id) === postId;
    async function read(insertId) {
      const endpoint = new URL('/aweme/v1/web/comment/list/', origin);
      endpoint.search = new URLSearchParams({
        device_platform:'webapp', aid:'6383', channel:'channel_pc_web', pc_client_type:'1',
        version_code:'190500', version_name:'19.5.0', cookie_enabled:'true', platform:'PC',
        aweme_id:postId, cursor:'0', count:String(limit), item_type:'0',
      });
      if (insertId) endpoint.searchParams.set('insert_ids', insertId);
      const response = await fetch(endpoint, {credentials:'same-origin', redirect:'error', signal});
      if (!response.ok) throw new Error('评论列表请求失败。');
      const data = await response.json();
      if (data?.status_code !== 0 || (data.comments != null && !Array.isArray(data.comments)))
        throw new Error('评论列表暂不可读。');
      return (data.comments || []).filter(onWork);
    }
    const firstHTTPS = value => {
      const urls = Array.isArray(value?.url_list) ? value.url_list : [];
      return urls.find(url => typeof url === 'string' && url.startsWith('https://')) || '';
    };
    const mediaOf = comment => {
      const sticker = comment?.sticker;
      if (sticker) {
        const url = firstHTTPS(sticker.animate_url) || firstHTTPS(sticker.static_url);
        if (url) return {url, kind:'表情包'};
      }
      const image = Array.isArray(comment?.image_list) ? comment.image_list[0] : null;
      const url = image && (firstHTTPS(image.origin_url) || firstHTTPS(image.medium_url)
        || firstHTTPS(image.thumb_url) || firstHTTPS(image.crop_url));
      return url ? {url, kind:comment.content_type === 3 ? '表情包' : '图片'} : null;
    };

    const comments = await read(commentId);
    if (commentId) {
      const flatten = rows => rows.flatMap(row => [row, ...(Array.isArray(row.reply_comment)
        ? row.reply_comment.filter(onWork) : [])]);
      const find = (rows, id) => rows.find(row => row.cid === id);
      const excerpt = row => ({
        author: typeof row.user?.nickname === 'string' ? row.user.nickname.trim().slice(0, 60) : '',
        text: typeof row.text === 'string' ? row.text.trim().slice(0, 360) : '',
        ...(mediaOf(row) ? {media:mediaOf(row)} : {}),
      });
      const candidates = flatten(comments);
      const target = find(candidates, commentId);
      if (!target) return {state:'target_missing'};
      const targetText = excerpt(target);
      const replyTo = String(target.reply_to_reply_id ?? '');
      const root = String(target.reply_id ?? '');
      if (replyTo === '0' && root === '0') return {state:'top_level', target:targetText};
      const parentId = replyTo === '0' ? root : replyTo;
      if (!/^[0-9]{12,24}$/.test(parentId) || parentId === commentId)
        return {state:'parent_missing', target:targetText};
      let parent = find(candidates, parentId);
      if (!parent && !signal.aborted) {
        try {
          parent = find(flatten(await read(parentId)), parentId);
        } catch {
          return {state:'parent_missing', target:targetText};
        }
      }
      return parent ? {state:'read', target:targetText, parent:excerpt(parent)}
        : {state:'parent_missing', target:targetText};
    }
    const rows = comments.map(comment => ({
      text:typeof comment.text === 'string' ? comment.text : '',
      likes:comment.digg_count,
      ...(mediaOf(comment) ? {media:mediaOf(comment)} : {}),
    })).filter(comment => comment.text.trim() || comment.media).slice(0, limit);
    return {rows};
  }, {origin:url.origin, postId, limit, commentId});
}
