"""Turn transcript items into channel messages: a small Markdown to HTML subset, chunking and <send-file> tags."""
import html
import json
import re

SEND_FILE = re.compile(r'<send-file\s+path\s*=\s*"([^"]+)"\s*/?>(?:\s*</send-file>)?', re.I)
INLINE = re.compile(r'`([^`\n]+)`|\*\*(.+?)\*\*|\[([^\]\n]+)\]\((https?://[^)\s]+)\)|(?<![\w*])\*([^*\n]+)\*(?![\w*])')


def extract_files(text):
    """-> (text without tags, [paths])"""
    paths = SEND_FILE.findall(text or '')
    cleaned = re.sub(r'\n{3,}', '\n\n', SEND_FILE.sub('', text or '')).strip()
    return cleaned, paths


def inline(text):
    out, last = [], 0
    for m in INLINE.finditer(text):
        out.append(html.escape(text[last:m.start()], quote=False))
        code, bold, label, url, italic = m.groups()
        if code is not None: out.append(f'<code>{html.escape(code, quote=False)}</code>')
        elif bold is not None: out.append(f'<b>{html.escape(bold, quote=False)}</b>')
        elif label is not None: out.append(f'<a href="{html.escape(url)}">{html.escape(label, quote=False)}</a>')
        else: out.append(f'<i>{html.escape(italic, quote=False)}</i>')
        last = m.end()
    out.append(html.escape(text[last:], quote=False))
    return ''.join(out)


def markdown(text):
    """Markdown subset to Telegram-style HTML. Code fences become <pre>, headings bold."""
    out, code, lang = [], None, ''
    for line in text.split('\n'):
        fence = re.match(r'^\s*```(\S*)', line)
        if fence:
            if code is None: code, lang = [], fence.group(1)
            else:
                attr = f' class="language-{html.escape(lang)}"' if lang else ''
                out.append(f'<pre><code{attr}>' + html.escape('\n'.join(code), quote=False) + '</code></pre>')
                code = None
            continue
        if code is not None: code.append(line); continue
        heading = re.match(r'^#{1,6}\s+(.*)', line)
        if heading: out.append('<b>' + inline(heading.group(1)) + '</b>'); continue
        bullet = re.match(r'^(\s*)[-*]\s+(.*)', line)
        if bullet: out.append(bullet.group(1) + '• ' + inline(bullet.group(2))); continue
        out.append(inline(line))
    if code is not None: out.append('<pre>' + html.escape('\n'.join(code), quote=False) + '</pre>')
    return '\n'.join(out)


def split(text, limit):
    """Split Markdown into chunks under `limit`, on line boundaries, reopening code fences that get cut."""
    limit = max(limit, 100)
    chunks, current, fence = [], [], None
    size = 0
    for line in text.split('\n'):
        while len(line) > limit:   # one huge line
            head, line = line[:limit], line[limit:]
            if current: chunks.append('\n'.join(current)); current, size = [], 0
            chunks.append(head)
        if size + len(line) + 1 > limit and current:
            if fence is not None: current.append('```')
            chunks.append('\n'.join(current))
            current = [f'```{fence}'] if fence is not None else []
            size = sum(len(x) + 1 for x in current)
        current.append(line)
        size += len(line) + 1
        m = re.match(r'^\s*```(\S*)', line)
        if m: fence = m.group(1) if fence is None else None
    if current and '\n'.join(current).strip(): chunks.append('\n'.join(current))
    return chunks


def summary(value):
    data = value.get('input') or {}
    if not isinstance(data, dict): return ''
    for key in ('command', 'file_path', 'path', 'pattern', 'url', 'query', 'description', 'prompt'):
        if isinstance(data.get(key), str) and data[key].strip():
            return data[key].strip().split('\n')[0][:100]
    text = json.dumps(data, ensure_ascii=False)
    return '' if text == '{}' else text[:100]


def blocks(items, show_thinking=False, show_tools=False):
    """Top-level transcript items -> [(kind, markdown text)] with consecutive tool lines merged.
    kind is text | thinking | tools; text keeps <send-file> tags (the caller extracts them)."""
    out = []
    for value in items:
        if value.get('parent_tool_use_id'): continue
        kind = value['kind']
        if kind == 'text' and value.get('text', '').strip():
            out.append(('text', value['text']))
        elif kind == 'thinking' and show_thinking and value.get('text', '').strip():
            out.append(('thinking', value['text']))
        elif kind == 'tool' and show_tools and not value.get('name', '').startswith('mcp__next__channel'):
            line = f"`{value.get('name', 'tool')}` {summary(value)}".strip()
            if out and out[-1][0] == 'tools': out[-1] = ('tools', out[-1][1] + '\n' + line)
            else: out.append(('tools', line))
        elif kind == 'notice' and value.get('level') == 'error':
            out.append(('text', 'Error: ' + value.get('text', '')))
    return out


def to_html(kind, text):
    if kind == 'thinking':
        return '<blockquote expandable>' + html.escape(text[:3000], quote=False) + '</blockquote>'
    if kind == 'tools':
        return '<blockquote>' + markdown(text) + '</blockquote>'
    return markdown(text)


def plain(kind, text):
    return text
