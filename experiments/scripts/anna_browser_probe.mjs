/** 在调用方已进入安娜书库的匿名浏览器会话中查询；不初始化浏览器、不导出 Cookie。 */
export async function searchAnna(cdp, { query, expectedTitle }) {
  if (typeof query !== 'string' || !query.trim() || query.length > 240) {
    throw new Error('invalid_query');
  }
  if (typeof expectedTitle !== 'string' || !expectedTitle.trim() || expectedTitle.length > 240) {
    throw new Error('invalid_expected_title');
  }
  const expression = `(${async function (query, expectedTitle) {
    // 只访问当前站点的正常公开检索入口，沿用当前浏览器同源会话。
    const response = await fetch('/search?' + new URLSearchParams({ q: query }), {
      credentials: 'same-origin', signal: AbortSignal.timeout(20000),
    });
    const html = await response.text();
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const seen = new Set(), candidates = [];
    for (const a of doc.querySelectorAll('a[href^="/md5/"]')) {
      const match = a.getAttribute('href').match(/^\/md5\/([0-9a-f]{32})/);
      const title = a.textContent.trim();
      if (!match || !title || seen.has(match[1])) continue;
      seen.add(match[1]);
      candidates.push({ md5: match[1], title, detail_path: '/md5/' + match[1] });
    }
    const body = doc.body?.textContent || '';
    const normalize = text => text.normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]+/gu, ' ').trim();
    const expected = normalize(expectedTitle);
    // 网站在“没有精确结果”下仍会列出相似书；不能把所有 MD5 链接都当作目标命中。
    const exact = candidates.filter(c => normalize(c.title) === expected || normalize(c.title).startsWith(expected + ' '));
    return { query, http_status: response.status, page_title: doc.title,
      verification_page: /Checking your browser|DDoS-Guard|Human Verification/i.test(doc.title),
      explicit_no_results: /No files found/.test(body), expected_title: expectedTitle,
      exact_title_candidates: exact, similar_candidate_count: candidates.length - exact.length,
      similar_title_examples: candidates.filter(c => !exact.includes(c)).slice(0,5) };
  }})(${JSON.stringify(query)}, ${JSON.stringify(expectedTitle)})`;
  const result = await cdp.send('Runtime.evaluate', {
    expression, awaitPromise: true, returnByValue: true,
  }, { timeoutMs: 25000 });
  if (result.exceptionDetails) throw new Error('browser_search_failed');
  return result.result.value;
}
