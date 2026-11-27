"""Claude Code memory (~/.claude) and agent workspace memory (<cwd>/memory/)."""
import json
import os
import re
import unicodedata
from pathlib import Path
from fastapi import HTTPException
from .paths import atomic_write

DEFAULT_DREAM_CRON = '0 4 * * *'

DEFAULT_MEMORY_PROMPT = '''# Workspace memory
Your persistent cross-session memory lives in `{memory_dir}`.
- `{memory_dir}/MEMORY.md` is your compact index (loaded automatically; keep it concise, within {max_lines} lines):
  record user preferences, verified rules/pitfalls, active open loops (ongoing work/follow-ups), and one-line links to topic files.
- Put deeper notes in topic or journal Markdown files under `{memory_dir}/` (e.g. `topics/*.md`, `journal/YYYY-MM-DD.md`) and read them on demand with your file tools.
- Only save non-regenerable knowledge — things that aren't directly visible from files, code, or terminal output. Include why a rule holds and any pitfalls, and mark whether a fact is verified or inferred. Never store secrets.
- When uncertain about past events, verify against past transcripts (`history_search` / `history_read` if available) rather than trusting stale notes.
- Edit `{memory_dir}/*.md` directly using your normal file tools whenever you learn something durable or need to correct an outdated memory.
- Ignore `.recall.db`; it is a derived search index maintained by the server.'''

DEFAULT_DREAM_PROMPT = '''Review recent conversations and consolidate your workspace memory in `{memory_dir}`:
1. Inspect recent sessions (use `history_list` / `history_read` if available, or check what changed since the last consolidation). If nothing new is worth updating, reply briefly and finish.
2. Verify existing notes in `{memory_dir}/MEMORY.md` and subfiles against what actually happened: fix wrong or outdated facts, remove resolved open loops, and update ongoing ones.
3. Distill durable lessons, user preferences, and recurring workflows into concise topic files under `{memory_dir}/topics/` (and optionally a short dated summary in `{memory_dir}/journal/`). Write rules with context, why they hold, and pitfalls.
4. Keep `{memory_dir}/MEMORY.md` small and scannable (under {max_lines} lines): move details into topic files and leave one-line links in `MEMORY.md`. Never store secrets.'''

FILE_RE = re.compile(r'^(CLAUDE\.md|projects/[^/]+/memory/[^/]+\.md)$')
_NON_ALNUM = re.compile(r'[^a-zA-Z0-9]')
MAX_CLAUDE_PROJECT_NAME = 200
MAX_LISTED_FILES = 100


class Keep(dict):
    def __missing__(self, key):
        return '{' + key + '}'


def root() -> Path:
    return Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path.home() / '.claude')


def front(text: str) -> dict:
    """Read name/description/type from simple YAML frontmatter."""
    m = re.match(r'^---\n(.*?)\n---', text, re.S)
    out = {}
    for line in (m.group(1).splitlines() if m else []):
        k, _, v = line.strip().partition(':')
        if k in ('name', 'description', 'type') and v.strip():
            out['title' if k == 'name' else k] = v.strip().strip('"\'')
    return out


def project_cwd(pdir: Path) -> str | None:
    """The project folder, from the cwd field of any transcript in it."""
    for f in sorted(pdir.glob('*.jsonl'), key=lambda p: p.stat().st_mtime, reverse=True)[:3]:
        try:
            with f.open() as s:
                for _, line in zip(range(20), s):
                    cwd = json.loads(line).get('cwd')
                    if cwd: return cwd
        except (OSError, ValueError):
            continue
    return None


def stat(p: Path, rel: str) -> dict:
    st = p.stat()
    return {'path': rel, 'name': p.name, 'size': st.st_size, 'mtime': st.st_mtime}


def listing() -> dict:
    r = root()
    g = r / 'CLAUDE.md'
    projects = []
    for mdir in sorted((r / 'projects').glob('*/memory')):
        files = []
        for f in sorted(mdir.glob('*.md')):
            try:
                files.append({**stat(f, f'projects/{mdir.parent.name}/memory/{f.name}'), **front(f.read_text(errors='replace')[:2000])})
            except OSError:
                continue
        if not files: continue
        files.sort(key=lambda x: (x['name'] != 'MEMORY.md', x['name']))
        projects.append({'id': mdir.parent.name, 'cwd': project_cwd(mdir.parent), 'files': files,
                         'mtime': max(x['mtime'] for x in files)})
    projects.sort(key=lambda x: x['mtime'], reverse=True)
    return {'root': str(r), 'global': stat(g, 'CLAUDE.md') if g.exists() else None, 'projects': projects}


def resolve(rel: str) -> Path:
    if not FILE_RE.match(rel or '') or '..' in rel.split('/'):
        raise HTTPException(400, 'Not a memory file')
    return root() / rel


def read(rel: str) -> dict:
    p = resolve(rel)
    if not p.is_file(): raise HTTPException(404, 'File not found')
    return {**stat(p, rel), 'content': p.read_text(errors='replace')}


def write(rel: str, content: str, create: bool = False) -> dict:
    p = resolve(rel)
    if create and p.exists(): raise HTTPException(409, 'File already exists')
    if not create and not p.parent.is_dir(): raise HTTPException(404, 'Project not found')
    atomic_write(p, content)
    return {**stat(p, rel), 'content': content}


def delete(rel: str):
    p = resolve(rel)
    if not p.is_file(): raise HTTPException(404, 'File not found')
    p.unlink()


# ---------- Workspace & per-agent memory ----------

def workspace_root(cwd: str) -> Path:
    """<cwd>/memory resolved cleanly."""
    return Path(os.path.realpath(os.path.expanduser(cwd))) / 'memory'


def recall_db_path(mem_dir: Path) -> Path:
    """Path to the derived semantic recall SQLite index inside <cwd>/memory/."""
    return Path(mem_dir) / '.recall.db'


def claude_memory_root(cwd: str) -> Path | None:
    """~/.claude/projects/<encoded-cwd>/memory for a Claude Code agent."""
    if not cwd: return None
    try:
        real = os.path.realpath(os.path.expanduser(cwd))
    except OSError:
        real = cwd
    encoded = _NON_ALNUM.sub('-', unicodedata.normalize('NFC', real))
    pbase = root() / 'projects'
    if len(encoded) <= MAX_CLAUDE_PROJECT_NAME:
        return pbase / encoded / 'memory'
    if pbase.is_dir():
        for p in pbase.iterdir():
            if p.is_dir() and p.name.startswith(encoded[:MAX_CLAUDE_PROJECT_NAME] + '-'):
                return p / 'memory'
    return None


def agent_memory_root(agent, cwd: str | None = None) -> Path | None:
    mode = getattr(agent, 'memory_mode', 'off')
    target_cwd = cwd or getattr(agent, 'cwd', '')
    if not target_cwd: return None
    if mode == 'workspace':
        return workspace_root(target_cwd)
    if mode == 'claude':
        return claude_memory_root(target_cwd)
    return None


def validate_rel(rel: str) -> str:
    """Validate a relative path to a Markdown file inside a memory root."""
    if not isinstance(rel, str): raise HTTPException(400, 'Invalid memory path')
    clean = rel.strip().replace('\\', '/')
    if not clean or clean.startswith('/') or '\x00' in clean or not clean.endswith('.md'):
        raise HTTPException(400, 'Memory file must be a relative .md path')
    parts = clean.split('/')
    if any(not p or p in ('.', '..') or p.startswith('.') for p in parts):
        raise HTTPException(400, 'Invalid memory path')
    return '/'.join(parts)


def resolve_under(base: Path, rel: str) -> tuple[Path, str]:
    clean = validate_rel(rel)
    resolved_base = Path(os.path.realpath(base))
    candidate = Path(os.path.realpath(resolved_base / clean))
    try:
        candidate.relative_to(resolved_base)
    except ValueError:
        raise HTTPException(400, 'Path escapes memory directory') from None
    return candidate, clean


def _file_entry(p: Path, rel: str) -> dict:
    text = p.read_text(errors='replace')
    lines = len(text.splitlines()) if text else 0
    return {**stat(p, rel), 'lines': lines, **front(text[:2000])}


def list_dir(base: Path, max_lines: int = 200, max_chars: int = 16000) -> dict:
    """List all .md files under a memory directory, with MEMORY.md index metadata."""
    resolved_base = Path(os.path.realpath(base))
    files = []
    if resolved_base.is_dir():
        for dirpath, dirnames, filenames in os.walk(resolved_base):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
            for fname in sorted(filenames):
                if fname.startswith('.') or not fname.endswith('.md'): continue
                full = Path(dirpath) / fname
                try:
                    real = Path(os.path.realpath(full))
                    real.relative_to(resolved_base)
                    if not real.is_file(): continue
                    rel = full.relative_to(resolved_base).as_posix()
                    files.append(_file_entry(real, rel))
                except (OSError, ValueError):
                    continue
    files.sort(key=lambda x: (x['path'] != 'MEMORY.md', x['path']))
    index = None
    mem_file = resolved_base / 'MEMORY.md'
    if mem_file.is_file():
        try:
            text = mem_file.read_text(errors='replace')
            line_count = len(text.splitlines()) if text else 0
            index = {
                **stat(mem_file, 'MEMORY.md'),
                'lines': line_count,
                'chars': len(text),
                'truncated': line_count > max_lines or len(text) > max_chars,
            }
        except OSError:
            index = None
    return {
        'root': str(resolved_base),
        'exists': resolved_base.is_dir(),
        'index': index,
        'files': files,
    }


def read_under(base: Path, rel: str) -> dict:
    p, clean = resolve_under(base, rel)
    if not p.is_file(): raise HTTPException(404, 'File not found')
    content = p.read_text(errors='replace')
    return {**stat(p, clean), 'lines': len(content.splitlines()) if content else 0, **front(content[:2000]), 'content': content}


def write_under(base: Path, rel: str, content: str, create: bool = False) -> dict:
    p, clean = resolve_under(base, rel)
    if create and p.exists(): raise HTTPException(409, 'File already exists')
    atomic_write(p, content)
    return {**stat(p, clean), 'lines': len(content.splitlines()) if content else 0, **front(content[:2000]), 'content': content}


def delete_under(base: Path, rel: str):
    p, _ = resolve_under(base, rel)
    if not p.is_file(): raise HTTPException(404, 'File not found')
    p.unlink()
    resolved_base = Path(os.path.realpath(base))
    parent = p.parent
    while parent != resolved_base and parent.is_dir():
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def render_dream_prompt(mem_cfg, agent, mem_dir: Path) -> str:
    template = (mem_cfg.dream_prompt or '').strip() or DEFAULT_DREAM_PROMPT
    values = Keep(
        memory_dir=str(mem_dir),
        max_lines=mem_cfg.max_lines,
        max_chars=mem_cfg.max_chars,
        agent_name=agent.name,
        agent_id=agent.id,
    )
    try:
        return template.format_map(values)
    except (ValueError, IndexError):
        return DEFAULT_DREAM_PROMPT.format_map(values)


def _truncate_index(text: str, max_lines: int, max_chars: int, mem_file: Path) -> str:
    lines = text.splitlines()
    truncated = False
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        truncated = True
    body = '\n'.join(lines)
    if len(body) > max_chars:
        body = body[:max_chars]
        truncated = True
    if truncated:
        body = body.rstrip() + f'\n\n[MEMORY.md truncated to {max_lines} lines / {max_chars} chars; read {mem_file} directly for the rest]'
    return body


def prompt_for(agents, config_store, module: str, aid: str, session: dict) -> str:
    """core.prompts provider: inject workspace memory guidance, MEMORY.md and file listing."""
    if module != 'agents': return ''
    try:
        agent = agents.agent(aid)
    except Exception:
        return ''
    if getattr(agent, 'memory_mode', 'off') != 'workspace':
        return ''
    cwd = (session or {}).get('cwd') or getattr(agent, 'cwd', '')
    if not cwd: return ''
    mem_dir = workspace_root(cwd)
    mem_cfg = config_store.config.memory
    template = (mem_cfg.prompt or '').strip() or DEFAULT_MEMORY_PROMPT
    values = Keep(memory_dir=str(mem_dir), max_lines=mem_cfg.max_lines, max_chars=mem_cfg.max_chars)
    try:
        guide = template.format_map(values)
    except (ValueError, IndexError):
        guide = DEFAULT_MEMORY_PROMPT.format_map(values)
    parts = [guide]
    mem_file = mem_dir / 'MEMORY.md'
    if mem_file.is_file():
        try:
            content = mem_file.read_text(errors='replace').strip()
            if content:
                parts.append(f'## Current MEMORY.md ({mem_file})\n' + _truncate_index(content, mem_cfg.max_lines, mem_cfg.max_chars, mem_file))
        except OSError:
            pass
    info = list_dir(mem_dir, mem_cfg.max_lines, mem_cfg.max_chars)
    others = [f for f in info['files'] if f['path'] != 'MEMORY.md'][:MAX_LISTED_FILES]
    if others:
        rows = []
        for f in others:
            desc = f.get('description') or f.get('title') or ''
            rows.append(f"- `{f['path']}`" + (f' — {desc}' if desc else ''))
        parts.append(f'## Memory files in {mem_dir}\n' + '\n'.join(rows))
    return '\n\n'.join(parts)


def listing_with_agents(agents=None, config_store=None, automations=None) -> dict:
    """Claude Code memory listing plus all workspace-memory agents for the global Memory page."""
    data = listing()
    agent_rows = []
    if agents is not None:
        mem_cfg = config_store.config.memory if config_store else None
        max_lines = mem_cfg.max_lines if mem_cfg else 200
        max_chars = mem_cfg.max_chars if mem_cfg else 16000
        for agent in sorted(agents.config.config.agents, key=lambda a: (a.order, a.created_at)):
            if getattr(agent, 'memory_mode', 'off') != 'workspace': continue
            mem_dir = workspace_root(agent.cwd)
            info = list_dir(mem_dir, max_lines, max_chars)
            dream = automations.get_dream(agent.id) if automations else None
            agent_rows.append({
                'id': agent.id,
                'name': agent.name,
                'kind': agent.kind,
                'avatar': agent.avatar,
                'order': agent.order,
                'cwd': agent.cwd,
                'root': info['root'],
                'exists': info['exists'],
                'index': info['index'],
                'files': info['files'],
                'mtime': max((f['mtime'] for f in info['files']), default=0),
                'dream_enabled': bool(dream and dream.get('enabled')),
            })
    data['agents'] = agent_rows
    return data
