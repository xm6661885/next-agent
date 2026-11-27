"""On-demand SQLite vector index (no resident connection, stdlib array + heapq)."""
from array import array
import heapq
import operator
from pathlib import Path
import sqlite3
import time

SCHEMA = '''
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    mtime_ns INTEGER NOT NULL,
    size INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    ref TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    text_hash TEXT NOT NULL,
    vec BLOB NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_ref ON chunks(ref);
CREATE INDEX IF NOT EXISTS idx_chunks_hash ON chunks(text_hash);
'''


class Index:
    """Stateless wrapper around a single SQLite file; opens and closes per operation."""

    def __init__(self, db_path: Path):
        self.path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), timeout=5.0)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA synchronous=NORMAL')
        conn.execute('PRAGMA busy_timeout=5000')
        conn.executescript(SCHEMA)
        return conn

    def stats(self) -> dict:
        if not self.path.is_file():
            return {'chunks': 0, 'files': 0, 'model': '', 'dim': 0, 'updated_at': None}
        conn = self._connect()
        try:
            meta = dict(conn.execute('SELECT key, value FROM meta').fetchall())
            chunks = conn.execute('SELECT COUNT(*) FROM chunks').fetchone()[0]
            files = conn.execute('SELECT COUNT(*) FROM files').fetchone()[0]
            if not files and chunks:
                files = conn.execute('SELECT COUNT(DISTINCT ref) FROM chunks').fetchone()[0]
            updated = meta.get('updated_at')
            return {
                'chunks': int(chunks),
                'files': int(files),
                'model': meta.get('model', ''),
                'dim': int(meta.get('dim', 0) or 0),
                'updated_at': float(updated) if updated else None,
            }
        finally:
            conn.close()

    def read_state(self) -> dict:
        """Read meta, tracked files, and existing hash -> vec bytes map in one open/close."""
        if not self.path.is_file():
            return {'meta': {}, 'files': {}, 'hashes': {}, 'refs': set()}
        conn = self._connect()
        try:
            meta = dict(conn.execute('SELECT key, value FROM meta').fetchall())
            files = {
                path: (mtime_ns, size)
                for path, mtime_ns, size in conn.execute('SELECT path, mtime_ns, size FROM files').fetchall()
            }
            hashes = {
                h: bytes(vec)
                for h, vec in conn.execute('SELECT text_hash, vec FROM chunks').fetchall()
            }
            refs = {row[0] for row in conn.execute('SELECT DISTINCT ref FROM chunks').fetchall()}
            return {'meta': meta, 'files': files, 'hashes': hashes, 'refs': refs}
        finally:
            conn.close()

    def apply_sync(
        self,
        *,
        wipe: bool,
        delete_refs: list[str],
        delete_files: list[str],
        upsert_files: list[tuple[str, int, int]],
        replace_refs: dict[str, list[dict]],
        meta_updates: dict[str, str],
    ) -> dict:
        """Apply incremental sync mutations in a single transaction."""
        now_ts = time.time()
        conn = self._connect()
        try:
            with conn:
                if wipe:
                    conn.execute('DELETE FROM chunks')
                    conn.execute('DELETE FROM files')
                for ref in delete_refs:
                    conn.execute('DELETE FROM chunks WHERE ref = ?', (ref,))
                for path in delete_files:
                    conn.execute('DELETE FROM files WHERE path = ?', (path,))
                for ref, rows in replace_refs.items():
                    conn.execute('DELETE FROM chunks WHERE ref = ?', (ref,))
                    for row in rows:
                        vec = row['vec']
                        blob = vec.tobytes() if isinstance(vec, array) else bytes(vec)
                        conn.execute(
                            'INSERT OR REPLACE INTO chunks (id, ref, title, text, text_hash, vec, updated_at) '
                            'VALUES (?, ?, ?, ?, ?, ?, ?)',
                            (row['id'], row['ref'], row['title'], row['text'], row['text_hash'], blob, now_ts),
                        )
                for path, mtime_ns, size in upsert_files:
                    conn.execute(
                        'INSERT OR REPLACE INTO files (path, mtime_ns, size) VALUES (?, ?, ?)',
                        (path, mtime_ns, size),
                    )
                for key, value in meta_updates.items():
                    conn.execute('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)', (key, str(value)))
                conn.execute('INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)', ('updated_at', str(now_ts)))
            chunks = conn.execute('SELECT COUNT(*) FROM chunks').fetchone()[0]
            files = conn.execute('SELECT COUNT(*) FROM files').fetchone()[0]
            if not files and chunks:
                files = conn.execute('SELECT COUNT(DISTINCT ref) FROM chunks').fetchone()[0]
            meta = dict(conn.execute('SELECT key, value FROM meta').fetchall())
            return {
                'chunks': int(chunks),
                'files': int(files),
                'model': meta.get('model', ''),
                'dim': int(meta.get('dim', 0) or 0),
                'updated_at': float(meta.get('updated_at') or now_ts),
            }
        finally:
            conn.close()

    def search(
        self,
        qvec: array,
        top_k: int = 5,
        min_score: float = 0.0,
        exclude_ids: set[str] | None = None,
    ) -> list[dict]:
        """Brute-force cosine similarity (dot product of normalized float32 vectors) streamed from SQLite."""
        if not self.path.is_file() or top_k <= 0 or not qvec:
            return []
        qlen = len(qvec)
        excluded = exclude_ids or set()
        heap: list[tuple[float, str, str, str, str]] = []
        conn = self._connect()
        try:
            cur = conn.execute('SELECT id, ref, title, text, vec FROM chunks')
            while True:
                batch = cur.fetchmany(256)
                if not batch:
                    break
                for cid, ref, title, text, blob in batch:
                    if cid in excluded:
                        continue
                    v = array('f')
                    v.frombytes(blob)
                    if len(v) != qlen:
                        continue
                    score = sum(map(operator.mul, qvec, v))
                    if score < min_score:
                        continue
                    entry = (score, cid, ref, title, text)
                    if len(heap) < top_k:
                        heapq.heappush(heap, entry)
                    elif score > heap[0][0]:
                        heapq.heapreplace(heap, entry)
        finally:
            conn.close()
        heap.sort(key=lambda x: x[0], reverse=True)
        return [
            {'id': cid, 'ref': ref, 'title': title, 'score': round(float(score), 4), 'text': text}
            for score, cid, ref, title, text in heap
        ]
