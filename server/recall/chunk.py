"""Markdown and chat-memory chunking with stable SHA-1 hashes."""
import hashlib
import re

FRONTMATTER_RE = re.compile(r'^---\r?\n(.*?)\r?\n---(?:\r?\n|$)', re.S)
HEADING_RE = re.compile(r'^(#{1,3})\s+(.+?)\s*$')
FENCE_RE = re.compile(r'^\s*(`{3,}|~{3,})')


def sha1_text(text: str) -> str:
    return hashlib.sha1(text.encode('utf-8')).hexdigest()


def chunk_id(ref: str, index: int, text_hash: str) -> str:
    return hashlib.sha1(f'{ref}\0{index}\0{text_hash}'.encode('utf-8')).hexdigest()[:20]


def _strip_frontmatter(raw: str) -> tuple[str, str]:
    """Return (description, body_without_frontmatter)."""
    m = FRONTMATTER_RE.match(raw)
    if not m:
        return '', raw
    desc = ''
    for line in m.group(1).splitlines():
        k, sep, v = line.strip().partition(':')
        if sep and k.strip().lower() == 'description':
            val = v.strip().strip('"\'')
            if val:
                desc = val
            break
    return desc, raw[m.end():]


def _split_sections(body: str) -> list[tuple[str, str]]:
    """Split Markdown body into [(heading_path, text)] on #, ##, ### outside fenced blocks."""
    sections: list[tuple[str, list[str]]] = []
    stack: list[tuple[int, str]] = []
    cur_title = ''
    buf: list[str] = []
    fence: str | None = None

    def flush():
        text = '\n'.join(buf).strip()
        if text:
            sections.append((cur_title, [text]))
        buf.clear()

    for line in body.splitlines():
        fm = FENCE_RE.match(line)
        if fm:
            marker = fm.group(1)
            if fence is None:
                fence = marker[0]
            elif marker[0] == fence:
                fence = None
            buf.append(line)
            continue
        if fence is None:
            hm = HEADING_RE.match(line)
            if hm:
                flush()
                level = len(hm.group(1))
                title = hm.group(2).strip()
                while stack and stack[-1][0] >= level:
                    stack.pop()
                stack.append((level, title))
                cur_title = ' / '.join(t for _, t in stack)
                continue
        buf.append(line)
    flush()
    return [(title, parts[0]) for title, parts in sections]


def _split_long_paragraph(para: str, size: int, overlap: int) -> list[str]:
    """Split an oversized paragraph into pieces <= size with overlap."""
    if len(para) <= size:
        return [para]
    out: list[str] = []
    step = max(1, size - overlap)
    start = 0
    n = len(para)
    while start < n:
        end = min(n, start + size)
        if end < n:
            # Prefer breaking on a newline or whitespace near the end of the window.
            cut = para.rfind('\n', start + step // 2, end)
            if cut == -1:
                cut = para.rfind(' ', start + step // 2, end)
            if cut > start:
                end = cut
        piece = para[start:end].strip()
        if piece:
            out.append(piece)
        if end >= n:
            break
        next_start = max(start + 1, end - overlap)
        start = next_start
    return out


def _pack_paragraphs(text: str, size: int, overlap: int) -> list[str]:
    """Pack paragraphs of a section into chunks around `size` chars with `overlap`."""
    raw_paras = [p.strip() for p in re.split(r'\n\s*\n+', text) if p.strip()]
    if not raw_paras:
        return []
    paras: list[str] = []
    for p in raw_paras:
        if len(p) > size:
            paras.extend(_split_long_paragraph(p, size, overlap))
        else:
            paras.append(p)
    chunks: list[str] = []
    cur = ''
    for p in paras:
        if not cur:
            cur = p
        elif len(cur) + 2 + len(p) <= size:
            cur = cur + '\n\n' + p
        else:
            chunks.append(cur)
            if overlap > 0 and len(cur) > overlap:
                tail = cur[-overlap:].lstrip()
                if tail and len(tail) + 2 + len(p) <= size:
                    cur = tail + '\n\n' + p
                else:
                    cur = p
            else:
                cur = p
    if cur:
        chunks.append(cur)
    return chunks


def markdown_chunks(path_rel: str, raw_text: str, size: int = 600, overlap: int = 80) -> list[dict]:
    """Chunk a Markdown file into [{id, ref, title, text, text_hash}]."""
    desc, body = _strip_frontmatter(raw_text or '')
    sections = _split_sections(body)
    if not sections and desc:
        sections = [('', desc)]
        desc = ''
    raw_chunks: list[tuple[str, str]] = []
    for title, text in sections:
        for piece in _pack_paragraphs(text, size, overlap):
            raw_chunks.append((title, piece))
    if not raw_chunks:
        return []
    if desc:
        first_title, first_text = raw_chunks[0]
        raw_chunks[0] = (first_title, f'{desc}\n\n{first_text}')
    out: list[dict] = []
    for idx, (title, text) in enumerate(raw_chunks):
        h = sha1_text(text)
        out.append({
            'id': chunk_id(path_rel, idx, h),
            'ref': path_rel,
            'title': title,
            'text': text,
            'text_hash': h,
        })
    return out


def entry_chunks(entries: list[dict]) -> list[dict]:
    """Convert chat memory entries into one chunk per entry."""
    out: list[dict] = []
    for entry in entries:
        text = str(entry.get('text') or '').strip()
        eid = str(entry.get('id') or '').strip()
        if not text or not eid:
            continue
        ref = f'mem:{eid}'
        h = sha1_text(text)
        out.append({
            'id': chunk_id(ref, 0, h),
            'ref': ref,
            'title': '',
            'text': text,
            'text_hash': h,
        })
    return out
