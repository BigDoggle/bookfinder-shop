// markdown-it 15.0.3 的同源浏览器构建，许可证随包分发。
globalThis.BookfinderMarkdown = (() => {
    const parser = globalThis.markdownit({html: false, breaks: true, linkify: true});

    function httpsUrl(value) {
        try {
            const url = new URL(value);
            return url.protocol === 'https:' && !url.username && !url.password && !url.port
                ? url : null;
        } catch {
            return null;
        }
    }

    parser.validateLink = value => Boolean(httpsUrl(value));
    parser.renderer.rules.link_open = (tokens, index, options, env, renderer) => {
        const token = tokens[index];
        token.attrSet('target', '_blank');
        token.attrSet('rel', 'noopener noreferrer');
        return renderer.renderToken(tokens, index, options);
    };
    // 助手输出中的图片只显示替代文字，聊天图片走原有附件接口。
    parser.renderer.rules.image = (tokens, index) => parser.utils.escapeHtml(tokens[index].content);
    parser.renderer.rules.table_open = () => '<div class="markdown-table" tabindex="0"><table>\n';
    parser.renderer.rules.table_close = () => '</table></div>\n';
    for (const name of ['th_open', 'td_open']) {
        parser.renderer.rules[name] = (tokens, index, options, env, renderer) => {
            const token = tokens[index];
            const position = token.attrIndex('style');
            if (position !== -1) {
                const [, alignment] = token.attrs[position][1].split(':');
                token.attrs.splice(position, 1);
                if (['left', 'center', 'right'].includes(alignment)) {
                    token.attrSet('class', 'align-' + alignment);
                }
            }
            return renderer.renderToken(tokens, index, options);
        };
    }

    function renderAssistant(text, sourceLinks = []) {
        const tail = '\n\n' + sourceLinks.join('\n');
        const body = sourceLinks.length && text.endsWith(tail) ? text.slice(0, -tail.length) : text;
        return {html: parser.render(body), sources: sourceLinks.map(httpsUrl).filter(Boolean)};
    }

    return {renderAssistant};
})();
