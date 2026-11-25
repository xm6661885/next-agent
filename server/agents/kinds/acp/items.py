"""Map ACP session/update notifications into normalized transcript items."""
import json

TOOL_KINDS = {'read', 'edit', 'delete', 'move', 'search', 'execute', 'think', 'fetch', 'mcp', 'other'}


def _content_text(block):
    if not isinstance(block, dict): return ''
    typ = block.get('type')
    if typ == 'text': return block.get('text') or ''
    if typ == 'image' and block.get('data'):
        return f"![](data:{block.get('mimeType', 'image/png')};base64,{block['data']})"
    if typ == 'resource_link' and block.get('uri'):
        label = block.get('title') or block.get('name') or block['uri']
        return f"[{label}]({block['uri']})"
    if typ == 'resource' and isinstance(block.get('resource'), dict):
        res = block['resource']
        if res.get('text'): return res['text']
        if res.get('uri'): return f"[{res['uri']}]({res['uri']})"
    return ''


class AcpItems:
    def __init__(self, items):
        self.items = items

    def consume(self, update, *, capture_user=False):
        b = self.items
        kind = update.get('sessionUpdate')
        if kind in ('agent_message_chunk', 'agent_thought_chunk'):
            content = update['content']
            typ = content.get('type')
            text = _content_text(content)
            if not text and typ != 'text':
                b.finish_stream()
                return
            item_kind = 'text' if kind == 'agent_message_chunk' else 'thinking'
            if kind == 'agent_message_chunk' and typ == 'text':
                b.turn_text.append(text)
            if not b.stream or b.stream['kind'] != item_kind:
                b.finish_stream()
                b.stream = b.add(item_kind, text=text, streaming=True)
            else:
                b.stream['text'] += text
                b.emit({'type': 'delta', 'id': b.stream['id'], 'field': 'text', 'text': text})
            if item_kind == 'text':
                b.last_text = b.stream['text']
        elif kind == 'user_message_chunk':
            b.finish_stream()
            if capture_user and isinstance(update.get('content'), dict):
                text = _content_text(update['content'])
                if text:
                    if b.items and b.items[-1]['kind'] == 'user' and not b.items[-1].get('pending'):
                        b.items[-1]['text'] += text
                    else:
                        b.add('user', text=text, attachments=[], pending=False, queued=False, client_id=None)
        elif kind in ('tool_call', 'tool_call_update'):
            b.finish_stream()
            tid = update['toolCallId']
            data = b.tool_data.setdefault(tid, {})
            for k, v in update.items():
                if v is not None or k not in data:
                    data[k] = v
            fields = {}
            for source, target in (('title', 'name'), ('kind', 'tool_kind'), ('rawInput', 'input'),
                                   ('status', 'status'), ('locations', 'locations')):
                if source in update and update[source] is not None:
                    value = update[source]
                    if target == 'tool_kind' and value not in TOOL_KINDS:
                        value = 'other'
                    fields[target] = value
                elif source == 'rawInput' and source in update and tid not in b.tools:
                    fields[target] = {}
            status = data.get('status')
            if status in ('pending', 'in_progress'):
                fields['streaming'] = True
            elif status in ('completed', 'failed'):
                contents = data.get('content') or []
                texts, images, diffs = [], [], []
                for c in contents:
                    if not isinstance(c, dict): continue
                    ctyp = c.get('type')
                    if ctyp == 'content' and isinstance(c.get('content'), dict):
                        inner = c['content']
                        if inner.get('type') == 'image' and inner.get('data'):
                            images.append(f"data:{inner.get('mimeType', 'image/png')};base64,{inner['data']}")
                        else:
                            t = _content_text(inner)
                            if t: texts.append(t)
                    elif ctyp == 'diff':
                        diffs.append(dict(path=c['path'], old_text=c.get('oldText'), new_text=c['newText']))
                raw_out = data.get('rawOutput')
                result_text = '\n'.join(texts) if texts else ('' if raw_out is None else json.dumps(raw_out, ensure_ascii=False))
                fields['result'] = dict(content=result_text, is_error=status == 'failed', images=images, diffs=diffs)
                fields['streaming'] = False
            if tid in b.tools:
                if fields: b.patch(b.tools[tid], **fields)
            else:
                defaults = dict(tool_use_id=tid, name='', tool_kind='other', input={}, status='pending',
                                locations=[], result=None, streaming=status in ('pending', 'in_progress'))
                b.tools[tid] = b.add('tool', **(defaults | fields))
        elif kind in ('plan', 'plan_update'):
            b.finish_stream()
            entries = update.get('entries') or []
            if b.plan: b.patch(b.plan, entries=entries)
            else: b.plan = b.add('plan', entries=entries)
        elif kind == 'plan_removed':
            b.finish_stream()
            if b.plan:
                b.patch(b.plan, entries=[])
                b.plan = None
        elif kind == 'notice':
            b.finish_stream()
            sev = update.get('severity') or 'info'
            level = 'error' if sev == 'error' else 'warn' if sev in ('warn', 'warning') else 'info'
            title = update.get('title') or ''
            desc = update.get('description') or ''
            text = f'{title}: {desc}' if title and desc else (title or desc)
            if text: b.notice(level, text)
        elif kind == 'compaction_update':
            b.finish_stream()
            if update.get('status') == 'completed':
                b.notice('info', 'Context compacted')
        elif kind in ('available_commands_update', 'current_mode_update', 'config_option_update',
                      'session_info_update', 'usage_update', 'compaction_summary_chunk', 'subagent_update'):
            b.finish_stream()
