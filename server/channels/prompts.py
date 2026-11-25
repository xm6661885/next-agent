"""Permission requests, AskUserQuestion and ExitPlanMode as channel messages with buttons."""
import html
import json
import logging
from dataclasses import dataclass, field
from ..messaging import render

log = logging.getLogger(__name__)
OUTCOME = {'allow': 'Allowed', 'deny': 'Denied', 'cancelled': 'Cancelled'}


@dataclass
class Prompt:
    kind: object
    chat_id: str
    sid: str
    request: dict
    message_id: str = ''
    html: str = ''
    plain: str = ''
    step: int = 0
    answers: dict = field(default_factory=dict)   # question -> [labels]

    @property
    def pid(self): return self.request['id']

    @property
    def questions(self): return self.request['input'].get('questions') or []


class Prompts:
    def __init__(self, service):
        self.service = service
        self.open = {}   # permission id -> Prompt

    def awaiting_text(self, sid):
        """A question or plan on this session that a plain text message answers."""
        return next((p for p in self.open.values() if p.sid == sid and p.request.get('kind') in ('question', 'plan')), None)

    async def show(self, kind, chat_id, sid, request):
        prompt = Prompt(kind, chat_id, sid, request)
        self.open[prompt.pid] = prompt
        if request.get('kind') == 'plan':
            plan = (request['input'] or {}).get('plan') or ''
            for chunk in render.split(plan, kind.max_text):
                await kind.send_text(chat_id, render.markdown(chunk), chunk)
        await self.render(prompt, new=True)
        return prompt.message_id

    def body(self, prompt):
        request = prompt.request
        if 'tool_call' in request and 'options' in request:
            tc = request.get('tool_call') or {}
            title = tc.get('title') or tc.get('command') or tc.get('tool_kind') or 'Tool'
            raw_in = tc.get('input') or tc.get('rawInput')
            detail = tc.get('command') or (render.summary({'input': raw_in}) if isinstance(raw_in, dict) else '') or (json.dumps(raw_in, ensure_ascii=False)[:300] if raw_in else '')
            lines = [f"<b>Permission:</b> {html.escape(str(title))}"]
            if detail: lines.append(f"<code>{html.escape(str(detail))}</code>")
            if tc.get('reason'): lines.append(html.escape(str(tc['reason'])))
            opts = request.get('options') or []
            rows = [[(o['name'], self.service.token(self.reply_more, prompt.pid, o['option_id']))] for o in opts]
            plain = f'Permission: {title}' + (f'\n{detail}' if detail else '')
            return '\n'.join(lines), plain, rows
        if request.get('kind') == 'question':
            q = prompt.questions[prompt.step]
            picked = prompt.answers.get(q['question'], [])
            count = f' ({prompt.step + 1}/{len(prompt.questions)})' if len(prompt.questions) > 1 else ''
            lines = [f"<b>{html.escape(q.get('header') or 'Question')}</b>{count}", html.escape(q['question']), '']
            for o in q.get('options', []):
                desc = f" - {html.escape(o['description'])}" if o.get('description') else ''
                lines.append(f"• <b>{html.escape(o['label'])}</b>{desc}")
            lines.append('\n<i>Tap an option' + (', then Done' if q.get('multiSelect') else '') + ', or reply with your own answer.</i>')
            rows = [[(('[x] ' if o['label'] in picked else '') + o['label'], self.service.token(self.pick, prompt.pid, i))]
                    for i, o in enumerate(q.get('options', []))]
            if q.get('multiSelect'): rows.append([('Done', self.service.token(self.next_question, prompt.pid))])
            rows.append([('Skip', self.service.token(self.reply, prompt.pid, 'deny'))])
            text = '\n'.join(lines)
            return text, text, rows
        if request['kind'] == 'plan':
            text = '<b>Plan ready.</b> Approve it, or reply with what to change.'
            rows = [[('Approve, accept edits', self.service.token(self.reply, prompt.pid, 'allow', 'acceptEdits'))],
                    [('Approve, bypass permissions', self.service.token(self.reply, prompt.pid, 'allow', 'bypassPermissions'))],
                    [('Approve, ask first', self.service.token(self.reply, prompt.pid, 'allow', 'default'))],
                    [('Keep planning', self.service.token(self.reply, prompt.pid, 'deny'))]]
            return text, 'Plan ready. Approve it, or reply with what to change.', rows
        detail = render.summary({'input': request.get('input')}) or json.dumps(request.get('input'), ensure_ascii=False)[:300]
        title = request.get('title') or request['tool_name']
        lines = [f"<b>Permission:</b> {html.escape(title)}", f"<code>{html.escape(detail)}</code>"]
        if request.get('description'): lines.append(html.escape(request['description']))
        rows = [[('Allow', self.service.token(self.reply, prompt.pid, 'allow')),
                 ('Always allow', self.service.token(self.reply, prompt.pid, 'allow_always'))],
                [('Deny', self.service.token(self.reply, prompt.pid, 'deny'))]]
        return '\n'.join(lines), f'Permission: {title}\n{detail}', rows

    async def render(self, prompt, new=False):
        prompt.html, prompt.plain, rows = self.body(prompt)
        if new or not prompt.message_id:
            prompt.message_id = await prompt.kind.send_text(prompt.chat_id, prompt.html, prompt.plain, rows)
        else:
            await prompt.kind.edit_text(prompt.chat_id, prompt.message_id, prompt.html, prompt.plain, rows)

    async def resolved(self, sid, pid, decision):
        prompt = self.open.pop(pid, None)
        if not prompt or not prompt.message_id: return
        if 'options' in prompt.request:
            if decision is None: note = 'Cancelled'
            else: note = next((o['name'] for o in prompt.request['options'] if o['option_id'] == decision), str(decision))
        else:
            note = OUTCOME.get(decision, str(decision))
        try: await prompt.kind.edit_text(prompt.chat_id, prompt.message_id, f'{prompt.html}\n\n<i>{html.escape(note)}</i>',
                                         f'{prompt.plain}\n\n{note}', [])
        except Exception as exc: log.warning('Could not update prompt message: %s', exc)

    # Button and text handlers. Each returns a short toast text.
    async def reply_more(self, pid, option_id):
        prompt = self.open.get(pid)
        if not prompt: return 'Already answered'
        if not self.service.bridge.permission_reply(prompt.sid, pid, option_id=option_id):
            self.open.pop(pid, None)
            return 'Already answered'
        return ''

    async def reply(self, pid, decision, mode=None, message=''):
        prompt = self.open.get(pid)
        if not prompt: return 'Already answered'
        answers = None
        if prompt.request['kind'] == 'question' and decision == 'allow': answers = self.final(prompt)
        if not self.service.bridge.permission_reply(prompt.sid, pid, decision, message, answers, mode):
            self.open.pop(pid, None)
            return 'Already answered'
        return ''

    async def pick(self, pid, index):
        prompt = self.open.get(pid)
        if not prompt or prompt.request['kind'] != 'question': return 'Already answered'
        q = prompt.questions[prompt.step]
        label = q['options'][index]['label']
        picked = prompt.answers.setdefault(q['question'], [])
        if q.get('multiSelect'):
            picked.remove(label) if label in picked else picked.append(label)
            await self.render(prompt)
            return ''
        picked[:] = [label]
        return await self.next_question(pid)

    async def next_question(self, pid):
        prompt = self.open.get(pid)
        if not prompt: return 'Already answered'
        if prompt.step + 1 < len(prompt.questions):
            prompt.step += 1
            await self.render(prompt)
            return ''
        return await self.reply(pid, 'allow')

    async def text(self, prompt, text):
        """A plain message while a question or plan waits: a custom answer, or plan feedback."""
        if prompt.request['kind'] == 'plan':
            return await self.reply(prompt.pid, 'deny', message=text)
        q = prompt.questions[prompt.step]
        picked = prompt.answers.setdefault(q['question'], [])
        if q.get('multiSelect'): picked.append(text)
        else: picked[:] = [text]
        return await self.next_question(prompt.pid)

    @staticmethod
    def final(prompt):
        out = {}
        for q in prompt.questions:
            picked = prompt.answers.get(q['question'], [])
            out[q['question']] = list(picked) if q.get('multiSelect') else (picked[0] if picked else '')
        return out
