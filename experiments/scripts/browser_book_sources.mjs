/** 浏览器内的只读检索原型；调用方负责提供已进入对应站点的 cdp。 */

async function evaluate(cdp, origin, task, input) {
  const expression = `(${async function run(expectedOrigin, fn, arg) {
    if (location.origin !== expectedOrigin) throw new Error('unexpected_origin');
    return await fn(arg);
  }.toString()})(${JSON.stringify(origin)}, ${task.toString()}, ${JSON.stringify(input)})`;
  const response = await cdp.send('Runtime.evaluate', {
    expression, awaitPromise: true, returnByValue: true,
  }, { timeoutMs: 20000 });
  if (response.exceptionDetails) {
    throw new Error(response.exceptionDetails.exception?.description || response.exceptionDetails.text);
  }
  return response.result.value;
}

export async function searchHep(cdp, { query, page = 1 }) {
  if (typeof query !== 'string' || !query.trim() || query.length > 200) throw new Error('invalid_query');
  if (!Number.isInteger(page) || page < 1 || page > 20) throw new Error('invalid_page');
  return evaluate(cdp, 'https://xuanshu.hep.com.cn', async ({ query, page }) => {
    const url = new URL('/front/book/bookSearch', location.origin);
    url.searchParams.set('wd', query);
    url.searchParams.set('pageNum', String(page));
    const response = await fetch(url, { credentials: 'same-origin', signal: AbortSignal.timeout(15000) });
    if (!response.ok) return { status: 'source_error', http_status: response.status };
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    doc.querySelectorAll('script,style,template').forEach(e => e.remove());
    const text = doc.body.textContent.replace(/\s+/g, ' ');
    // 同页还包含数字产品等数量；优先使用图书分页总数。
    const pagination = text.match(/总(\d+)页，共(\d+)条/);
    const total = pagination ? Number(pagination[2]) : Number(text.match(/共找到\s*(\d+)个相关产品/)?.[1] ?? NaN);
    const items = [...doc.querySelectorAll('h3 a[href*="/front/book/findBookDetails?"]')].map(a => ({
      title: a.textContent.trim(), url: new URL(a.getAttribute('href'), location.origin).href,
      book_id: new URL(a.getAttribute('href'), location.origin).searchParams.get('bookId'),
    }));
    // 空结果页也有 h3 提示，必须只解析带书目详情链接的条目。
    return { status: Number.isFinite(total) && (total === 0 || items.length) ? 'ok' : 'parse_error',
      http_status: response.status, source: 'hep', query, page, total, items, source_url: response.url,
      fulltext_status: 'not_checked', commercial_delivery_rights: 'not_checked' };
  }, { query: query.trim(), page });
}

export async function getHepDetail(cdp, { bookId }) {
  if (!/^[a-f0-9]{24}$/.test(bookId)) throw new Error('invalid_book_id');
  return evaluate(cdp, 'https://xuanshu.hep.com.cn', async ({ bookId }) => {
    const response = await fetch('/front/book/findBookDetails?bookId=' + encodeURIComponent(bookId), {
      credentials: 'same-origin', signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) return { status: 'source_error', http_status: response.status };
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    doc.querySelectorAll('script,style,template').forEach(e => e.remove());
    const text = doc.body.textContent.replace(/\s+/g, ' ');
    const title = [...doc.querySelectorAll('h1')].find(h => h.textContent.trim() !== '高等教育出版社产品信息检索系统')?.textContent.trim();
    const author = text.match(/作者：\s*(.*?)\s*定价：/)?.[1];
    const isbn = text.match(/ISBN：\s*([0-9Xx-]+)/)?.[1]?.replaceAll('-', '');
    const publication = text.match(/出版时间：\s*(.*?)\s*读者对象：/)?.[1];
    const cover = doc.querySelector('.book-detail-image img')?.getAttribute('src');
    return { status: title && isbn ? 'ok' : 'parse_error', http_status: response.status,
      source: 'hep', book_id: bookId, title, author, isbn, publication,
      cover_url: cover ? new URL(cover, location.origin).href : null,
      has_sample_entry: [...doc.querySelectorAll('button,a')].some(e => e.textContent.includes('样章试读')),
      source_url: response.url, fulltext_status: 'not_checked', commercial_delivery_rights: 'not_checked' };
  }, { bookId });
}
