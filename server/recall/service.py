"""RecallService: incremental sync, per-turn retrieval, prompt formatting, and transcript parsing."""
import asyncio
import logging
import os
from pathlib import Path
import re
import time
from .chunk import entry_chunks, markdown_chunks
from .embed import EmbedError, embed, embed_strict
from .index import Index

log = logging.getLogger(__name__)

MAX_DIR_FILES = 500
RECALL_NOTE = 'Automatically retrieved from your memory; may be outdated. Verify before relying on it.'
RECALL_BLOCK_RE = re.compile(r'<recalled_memory\b[^>]*>\n(.*?)\n</recalled_memory>\s*', re.S)
RECALL_HIT_RE = re.compile(r'^\[([^\]]+)\]\s+\((-?\d+(?:\.\d+)?)\)\s+(.*)$')


def format_block(hits: list[dict]) -> str:
    """Format recalled hits into a <recalled_memory> XML block."""
    if not hits:
        return ''
    lines = []
    for h in hits:
        ref = h.get('ref') or ''
        title = h.get('title') or ''
        label = f'{ref} § {title}' if title else ref
        score = float(h.get('score') or 0.0)
        text = ' '.join(str(h.get('text') or '').splitlines()).strip()
        lines.append(f'[{label}] ({score:.2f}) {text}')
    body = '\n'.join(lines)
    return f'<recalled_memory note="{RECALL_NOTE}">\n{body}\n</recalled_memory>'


def strip_block(text: str) -> tuple[str, dict | None]:
    """Strip a leading/embedded <recalled_memory> block and reconstruct {hits} if present."""
    if not text or '<recalled_memory' not in text:
        return text, None
    match = RECALL_BLOCK_RE.search(text)
    if not match:
        return text, None
    hits = []
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line:
            continue
        hm = RECALL_HIT_RE.match(line)
        if not hm:
            continue
        label, score_str, body = hm.group(1), hm.group(2), hm.group(3)
        if ' § ' in label:
            ref, title = label.split(' § ', 1)
        else:
            ref, title = label, ''
        try:
            score = float(score_str)
        except ValueError:
            score = 0.0
        hits.append({'ref': ref, 'title': title, 'score': score, 'text': body})
    cleaned = (text[:match.start()] + text[match.end():]).strip()
    return cleaned, ({'hits': hits, 'ms': 0} if hits else None)


def _scan_markdown(mem_dir: Path) -> dict[str, tuple[Path, int, int]]:
    """Walk <mem_dir> for *.md files (excluding dot-files, dot-dirs, escaping symlinks, and MEMORY.md)."""
    resolved_base = Path(os.path.realpath(mem_dir))
    if not resolved_base.is_dir():
        return {}
    found: dict[str, tuple[Path, int, int]] = {}
    for dirpath, dirnames, filenames in os.walk(resolved_base):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
        for fname in sorted(filenames):
            if fname.startswith('.') or not fname.endswith('.md'):
                continue
            full = Path(dirpath) / fname
            try:
                real = Path(os.path.realpath(full))
                real.relative_to(resolved_base)
                if not real.is_file():
                    continue
                rel = full.relative_to(resolved_base).as_posix()
                if rel == 'MEMORY.md':
                    continue
                st = real.stat()
                found[rel] = (real, st.st_mtime_ns, st.st_size)
                if len(found) >= MAX_DIR_FILES:
                    return found
            except (OSError, ValueError):
                continue
    return found


def _apply_budget(hits: list[dict], max_chars: int) -> list[dict]:
    """Keep top hits within max_chars total budget."""
    out = []
    used = 0
    for h in hits:
        text = str(h.get('text') or '').strip()
        overhead = len(h.get('ref', '')) + len(h.get('title', '')) + 16
        remaining = max_chars - used - overhead
        if remaining <= 40:
            if not out and max_chars > overhead + 20:
                text = text[: max(20, max_chars - overhead - 1)].rstrip() + '…'
                out.append({**h, 'text': text})
            break
        if len(text) > remaining:
            if not out:
                text = text[: remaining - 1].rstrip() + '…'
                out.append({**h, 'text': text})
            break
        out.append({**h, 'text': text})
        used += overhead + len(text)
    return out


def _meta_mismatch(meta: dict, api_cfg) -> bool:
    if not meta:
        return False
    if meta.get('model', '') != api_cfg.model:
        return True
    req_dim = str(api_cfg.dimensions)
    if 'requested_dim' in meta and meta['requested_dim'] != req_dim:
        return True
    if api_cfg.dimensions > 0 and str(meta.get('dim', '')) != req_dim:
        return True
    return False


class RecallService:
    def __init__(self, core, config):
        self.core = core
        self.config = config
        self._locks: dict[str, asyncio.Lock] = {}
        self.transport = None  # optional httpx transport for tests

    def _lock(self, db_path: Path) -> asyncio.Lock:
        key = str(Path(os.path.realpath(db_path.parent)) / db_path.name)
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def resolve_params(self, overrides=None) -> dict:
        r = self.config.data.retrieval
        params = {
            'top_k': r.top_k,
            'min_score': r.min_score,
            'max_chars': r.max_chars,
            'min_query_chars': r.min_query_chars,
            'dedupe_session': bool(r.dedupe_session),
        }
        if overrides is not None:
            for key in ('top_k', 'min_score', 'max_chars'):
                val = overrides.get(key) if isinstance(overrides, dict) else getattr(overrides, key, None)
                if val is not None:
                    params[key] = val
        return params

    def _ensure_gitignore(self, mem_dir: Path):
        if not mem_dir.is_dir():
            return
        gi = mem_dir / '.gitignore'
        if not gi.exists():
            try:
                gi.write_text('.recall.db*\n')
            except OSError:
                pass

    def stats(self, db_path: Path) -> dict:
        return Index(db_path).stats()

    async def test_connection(self) -> dict:
        api_cfg = self.config.data.api
        try:
            vecs, ms = await embed_strict(['ping'], api_cfg, transport=self.transport)
            dim = len(vecs[0]) if vecs else 0
            return {'ok': True, 'dim': dim, 'ms': ms}
        except EmbedError as exc:
            return {'ok': False, 'dim': 0, 'ms': 0, 'error': str(exc)}

    async def _sync_dir_locked(self, db_path: Path, mem_dir: Path, *, force: bool = False, strict: bool = False) -> dict:
        api_cfg = self.config.data.api
        chunk_cfg = self.config.data.chunk
        index = Index(db_path)
        scanned = await asyncio.to_thread(_scan_markdown, mem_dir)
        state = await asyncio.to_thread(index.read_state)
        meta = state['meta']
        wipe = force or _meta_mismatch(meta, api_cfg)
        existing_files = {} if wipe else state['files']
        existing_hashes = {} if wipe else state['hashes']

        deleted_files = [p for p in existing_files if p not in scanned]
        changed_files = [
            (rel, real, mtime_ns, size)
            for rel, (real, mtime_ns, size) in scanned.items()
            if existing_files.get(rel) != (mtime_ns, size)
        ]

        if not wipe and not deleted_files and not changed_files:
            return await asyncio.to_thread(index.stats)

        if not scanned and not db_path.is_file():
            return {'chunks': 0, 'files': 0, 'model': api_cfg.model, 'dim': api_cfg.dimensions, 'updated_at': None}

        # Chunk changed files.
        def chunk_changed():
            out = {}
            for rel, real, _, _ in changed_files:
                try:
                    raw = real.read_text(errors='replace')
                except OSError:
                    continue
                out[rel] = markdown_chunks(rel, raw, chunk_cfg.size, chunk_cfg.overlap)
            return out

        chunked = await asyncio.to_thread(chunk_changed)
        needed: dict[str, str] = {}
        for chunks in chunked.values():
            for c in chunks:
                if c['text_hash'] not in existing_hashes and c['text_hash'] not in needed:
                    needed[c['text_hash']] = c['text']

        new_vecs: dict[str, bytes] = {}
        actual_dim = int(meta.get('dim', 0) or 0) if not wipe else 0
        if needed:
            hashes_list = list(needed.keys())
            texts_list = [needed[h] for h in hashes_list]
            timeout = max(float(api_cfg.timeout), 60.0) if strict else float(api_cfg.timeout)
            if strict:
                vecs, _ = await embed_strict(texts_list, api_cfg, timeout=timeout, transport=self.transport)
            else:
                vecs = await embed(texts_list, api_cfg, timeout=timeout, transport=self.transport)
                if vecs is None:
                    return await asyncio.to_thread(index.stats)
            for h, v in zip(hashes_list, vecs):
                new_vecs[h] = v.tobytes()
                actual_dim = len(v)

        replace_refs: dict[str, list[dict]] = {}
        upsert_files: list[tuple[str, int, int]] = []
        for rel, _, mtime_ns, size in changed_files:
            chunks = chunked.get(rel, [])
            rows = []
            for c in chunks:
                vec = existing_hashes.get(c['text_hash']) or new_vecs.get(c['text_hash'])
                if vec is None:
                    continue
                rows.append({**c, 'vec': vec})
            replace_refs[rel] = rows
            upsert_files.append((rel, mtime_ns, size))

        if mem_dir.is_dir():
            await asyncio.to_thread(self._ensure_gitignore, mem_dir)

        meta_updates = {
            'model': api_cfg.model,
            'requested_dim': str(api_cfg.dimensions),
            'dim': str(actual_dim or api_cfg.dimensions),
            'chunk_size': str(chunk_cfg.size),
            'chunk_overlap': str(chunk_cfg.overlap),
        }
        return await asyncio.to_thread(
            index.apply_sync,
            wipe=wipe,
            delete_refs=deleted_files,
            delete_files=deleted_files,
            upsert_files=upsert_files,
            replace_refs=replace_refs,
            meta_updates=meta_updates,
        )

    async def sync_dir(self, db_path: Path, mem_dir: Path, *, force: bool = False, strict: bool = False) -> dict:
        async with self._lock(db_path):
            return await self._sync_dir_locked(db_path, mem_dir, force=force, strict=strict)

    async def _sync_entries_locked(self, db_path: Path, entries: list[dict], *, force: bool = False, strict: bool = False) -> dict:
        api_cfg = self.config.data.api
        index = Index(db_path)
        chunks = entry_chunks(entries)
        state = await asyncio.to_thread(index.read_state)
        meta = state['meta']
        wipe = force or _meta_mismatch(meta, api_cfg)
        existing_hashes = {} if wipe else state['hashes']
        existing_refs = set() if wipe else state['refs']
        existing_files = {} if wipe else state['files']

        current_refs = {c['ref'] for c in chunks}
        deleted_refs = [r for r in existing_refs if r not in current_refs]

        # Track each entry's ref -> (0, len) or hash in `files`? Simpler: check existing chunk text_hash per ref.
        # Since each entry has one chunk, compare existing_files[ref] = (0, hash_int) or just track ref -> (mtime_ns, size)
        # using sha1 prefix as mtime_ns!
        changed: list[dict] = []
        for c in chunks:
            sig = (int(c['text_hash'][:12], 16), len(c['text']))
            if existing_files.get(c['ref']) != sig:
                changed.append(c)

        if not wipe and not deleted_refs and not changed:
            return await asyncio.to_thread(index.stats)

        if not chunks and not db_path.is_file():
            return {'chunks': 0, 'files': 0, 'model': api_cfg.model, 'dim': api_cfg.dimensions, 'updated_at': None}

        needed: dict[str, str] = {}
        for c in changed:
            if c['text_hash'] not in existing_hashes and c['text_hash'] not in needed:
                needed[c['text_hash']] = c['text']

        new_vecs: dict[str, bytes] = {}
        actual_dim = int(meta.get('dim', 0) or 0) if not wipe else 0
        if needed:
            hashes_list = list(needed.keys())
            texts_list = [needed[h] for h in hashes_list]
            timeout = max(float(api_cfg.timeout), 60.0) if strict else float(api_cfg.timeout)
            if strict:
                vecs, _ = await embed_strict(texts_list, api_cfg, timeout=timeout, transport=self.transport)
            else:
                vecs = await embed(texts_list, api_cfg, timeout=timeout, transport=self.transport)
                if vecs is None:
                    return await asyncio.to_thread(index.stats)
            for h, v in zip(hashes_list, vecs):
                new_vecs[h] = v.tobytes()
                actual_dim = len(v)

        replace_refs: dict[str, list[dict]] = {}
        upsert_files: list[tuple[str, int, int]] = []
        for c in changed:
            vec = existing_hashes.get(c['text_hash']) or new_vecs.get(c['text_hash'])
            if vec is None:
                continue
            replace_refs[c['ref']] = [{**c, 'vec': vec}]
            upsert_files.append((c['ref'], int(c['text_hash'][:12], 16), len(c['text'])))

        meta_updates = {
            'model': api_cfg.model,
            'requested_dim': str(api_cfg.dimensions),
            'dim': str(actual_dim or api_cfg.dimensions),
        }
        return await asyncio.to_thread(
            index.apply_sync,
            wipe=wipe,
            delete_refs=deleted_refs,
            delete_files=deleted_refs,
            upsert_files=upsert_files,
            replace_refs=replace_refs,
            meta_updates=meta_updates,
        )

    async def sync_entries(self, db_path: Path, entries: list[dict], *, force: bool = False, strict: bool = False) -> dict:
        async with self._lock(db_path):
            return await self._sync_entries_locked(db_path, entries, force=force, strict=strict)

    async def search_dir(
        self,
        db_path: Path,
        mem_dir: Path,
        query: str,
        *,
        k: int | None = None,
        min_score: float = 0.0,
        sync: bool = True,
    ) -> dict:
        """Debug/preview search against workspace memory directory. Raises EmbedError on API error."""
        started = time.monotonic()
        api_cfg = self.config.data.api
        top_k = k if k is not None else self.config.data.retrieval.top_k
        async with self._lock(db_path):
            if sync:
                await self._sync_dir_locked(db_path, mem_dir, force=False, strict=True)
            vecs, _ = await embed_strict([query], api_cfg, transport=self.transport)
            hits = await asyncio.to_thread(Index(db_path).search, vecs[0], top_k, min_score)
        ms = int((time.monotonic() - started) * 1000)
        return {
            'hits': [{k_: h[k_] for k_ in ('ref', 'title', 'score', 'text')} for h in hits],
            'ms': ms,
        }

    async def search_entries(
        self,
        db_path: Path,
        entries: list[dict],
        query: str,
        *,
        k: int | None = None,
        min_score: float = 0.0,
        sync: bool = True,
    ) -> dict:
        """Debug/preview search against chat memory entries. Raises EmbedError on API error."""
        started = time.monotonic()
        api_cfg = self.config.data.api
        top_k = k if k is not None else self.config.data.retrieval.top_k
        async with self._lock(db_path):
            if sync:
                await self._sync_entries_locked(db_path, entries, force=False, strict=True)
            vecs, _ = await embed_strict([query], api_cfg, transport=self.transport)
            hits = await asyncio.to_thread(Index(db_path).search, vecs[0], top_k, min_score)
        ms = int((time.monotonic() - started) * 1000)
        return {
            'hits': [{k_: h[k_] for k_ in ('ref', 'title', 'score', 'text')} for h in hits],
            'ms': ms,
        }

    async def _run_recall(
        self,
        db_path: Path,
        query: str,
        sync_fn,
        *,
        overrides=None,
        seen_ids: set[str] | None = None,
    ) -> dict | None:
        api_cfg = self.config.data.api
        if not api_cfg.url or not api_cfg.model:
            return None
        params = self.resolve_params(overrides)
        clean_query = (query or '').strip()
        if len(clean_query) < params['min_query_chars']:
            return None
        started = time.monotonic()

        async def work():
            async with self._lock(db_path):
                stats = await sync_fn()
                if not stats.get('chunks'):
                    return None
                vecs = await embed([clean_query], api_cfg, transport=self.transport)
                if not vecs:
                    return None
                exclude = seen_ids if (params['dedupe_session'] and seen_ids is not None) else None
                raw_hits = await asyncio.to_thread(
                    Index(db_path).search, vecs[0], params['top_k'], params['min_score'], exclude,
                )
                return raw_hits

        try:
            raw_hits = await asyncio.wait_for(work(), timeout=float(api_cfg.timeout))
        except Exception as exc:
            log.debug('Recall skipped: %s', exc)
            return None
        if not raw_hits:
            return None
        budgeted = _apply_budget(raw_hits, params['max_chars'])
        if not budgeted:
            return None
        if params['dedupe_session'] and seen_ids is not None:
            for h in budgeted:
                seen_ids.add(h['id'])
        public_hits = [{k: h[k] for k in ('ref', 'title', 'score', 'text')} for h in budgeted]
        ms = int((time.monotonic() - started) * 1000)
        return {
            'block': format_block(public_hits),
            'hits': public_hits,
            'ms': ms,
        }

    async def recall_dir(
        self,
        db_path: Path,
        mem_dir: Path,
        query: str,
        *,
        overrides=None,
        seen_ids: set[str] | None = None,
    ) -> dict | None:
        return await self._run_recall(
            db_path,
            query,
            lambda: self._sync_dir_locked(db_path, mem_dir, force=False, strict=False),
            overrides=overrides,
            seen_ids=seen_ids,
        )

    async def recall_entries(
        self,
        db_path: Path,
        entries: list[dict],
        query: str,
        *,
        overrides=None,
        seen_ids: set[str] | None = None,
    ) -> dict | None:
        if not entries:
            return None
        return await self._run_recall(
            db_path,
            query,
            lambda: self._sync_entries_locked(db_path, entries, force=False, strict=False),
            overrides=overrides,
            seen_ids=seen_ids,
        )
