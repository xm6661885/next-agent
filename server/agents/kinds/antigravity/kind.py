"""First-class Antigravity CLI (`agy acp`) agent kind over ACP stdio."""
from pathlib import Path
from ..acp.adapter import AcpStdioKind


class AntigravityKind(AcpStdioKind):
    kind = 'antigravity'
    name = 'Antigravity'
    description = 'Antigravity CLI (agy) over ACP stdio'
    capabilities = dict(
        images=True, steer=False, modes=True, local_cwd=True, keepalive=False,
        edit=False, rewind=False, fork=False, btw=False, compact=False,
        importable=True, claude_md=False, agents_md=True, test=True, options=True, models_api=False,
        artifacts=False, genui=False,
    )

    def launch_spec(self, agent):
        """Build `agy acp [flags]` from typed AntigravityAgent settings + extra args."""
        command = agent.command or 'agy'
        extra = list(agent.args or [])
        args = ['acp'] if (not extra or extra[0] != 'acp') else []
        if agent.process_per_session and '--process-per-session' not in extra:
            args.append('--process-per-session')
        if agent.sandbox and '--sandbox' not in extra:
            args.append('--sandbox')
        if agent.dangerously_skip_permissions and '--dangerously-skip-permissions' not in extra:
            args.append('--dangerously-skip-permissions')
        for directory in (agent.add_dirs or []):
            if directory:
                args.extend(['--add-dir', str(Path(directory).expanduser())])
        args.extend(extra)
        return command, args
