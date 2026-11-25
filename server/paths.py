"""Private filesystem layout for the backend."""
import os
from pathlib import Path


class DataDir:
    def __init__(self, root=None):
        self.root = Path(root or os.getenv('NEXT_AGENT_DATA') or Path(__file__).resolve().parents[1] / 'data').expanduser().resolve()
        self.config_dir = self.root / 'config'
        self.core_config = self.config_dir / 'core.toml'
        self.agents_config = self.config_dir / 'agents.toml'
        self.secret = self.root / 'core' / 'secret.key'
        self.agents_root = self.root / 'agents'
        self.sessions = self.agents_root / 'sessions.json'
        self.agents = self.agents_root / 'profiles'
        self.uploads = self.agents_root / 'uploads'
        self.items = self.agents_root / 'items'
        self.cache = self.agents_root / 'cache'

    def prepare(self):
        os.umask(0o077)
        for path in (self.root, self.config_dir, self.secret.parent, self.agents_root,
                     self.agents, self.uploads, self.items, self.cache):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            path.chmod(0o700)


def atomic_write(path: Path, content: str | bytes):
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(content.encode() if isinstance(content, str) else content)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
