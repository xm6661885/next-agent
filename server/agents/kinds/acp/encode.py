"""Build ACP prompt content blocks from text and session attachments."""
import base64
from pathlib import Path
from ...store import IMAGE_MIMES


def prompt(text, attachments, capabilities, *, local_cwd=False):
    blocks = [{'type': 'text', 'text': text}] if text else []
    local_notes = []
    for attachment in attachments:
        path, mime = Path(attachment['path']), attachment['mime']
        if mime in IMAGE_MIMES and attachment['size'] <= 3750000 and capabilities.get('image'):
            blocks.append({'type': 'image', 'mimeType': mime, 'data': base64.b64encode(path.read_bytes()).decode()})
            continue
        if mime.startswith('audio/') and attachment['size'] <= 10 * 1024 * 1024 and capabilities.get('audio'):
            blocks.append({'type': 'audio', 'mimeType': mime, 'data': base64.b64encode(path.read_bytes()).decode()})
            continue
        if mime not in IMAGE_MIMES and attachment['size'] <= 200000 and capabilities.get('embeddedContext'):
            try: content = path.read_text(encoding='utf-8')
            except UnicodeDecodeError: pass
            else:
                if '\x00' not in content:
                    blocks.append({'type': 'resource', 'resource': {'uri': path.as_uri(), 'mimeType': mime, 'text': content}})
                    continue
        if local_cwd:
            blocks.append({'type': 'resource_link', 'uri': path.as_uri(), 'name': attachment['name'],
                           'mimeType': mime, 'size': attachment['size']})
            local_notes.append(f"Attached file: {attachment['path']}")
        else:
            blocks.append({'type': 'text', 'text': 'The user sent a file: ' + attachment['name']})
    if local_notes:
        blocks.append({'type': 'text', 'text': '\n'.join(local_notes)})
    return blocks
