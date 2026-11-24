// Settings > Agents > Built-in tools: global switches for the in-process MCP server. Mirrors docs/builtin-mcp.md.

import { useEffect, useState } from 'preact/hooks'
import { SettingsFrame, useConfigForm } from '../../settings/Frame'
import { Switch } from '../../../components/ui'
import { toastError } from '../../../lib/store'
import { api, request } from '../../../lib/api'

const CATS = [
  { key: 'history', label: 'History', hint: 'Let an agent search and read its own past conversations.', tools: [
    ['history_list', 'Recent conversations of the same agent.'],
    ['history_search', 'Text search over them.'],
    ['history_read', 'Read one as plain user, assistant and tool lines.'],
  ] },
  { key: 'collab', label: 'Collaboration', hint: 'Let agents message each other: start a session on another agent or talk to one they already know.', tools: [
    ['agents_list', 'The reachable agents below: name and description, so the model can pick one.'],
    ['agent_message', 'Message an agent. With session_id it goes to that session (one it started or that messaged it), else a new session starts. A busy Claude agent gets it mid-turn; other agents are interrupted and get it next. wait returns the reply.'],
    ['agent_status', 'State and last reply of such a session.'],
    ['agent_stop', 'Interrupt a session it started.'],
    ['agent_sessions', 'Sessions it started or exchanged messages with.'],
  ] },
  { key: 'channels', label: 'Channels', hint: 'Let other sessions of an agent send messages and files to the Telegram channels bound to that agent.', tools: [
    ['channels_list', 'Channels bound to this agent, with the chats they can reach.'],
    ['channel_send', 'Send text and files to a channel chat.'],
  ] },
  { key: 'wake', label: 'Wake-ups', hint: 'Let an agent schedule a new session of itself, at a time or on a repeat, with a handoff prompt.', tools: [
    ['wake_create', 'Schedule a new session at a time or on a repeat, with a handoff prompt.'],
    ['wake_edit', 'Edit a pending or recurring wake-up.'],
    ['wake_list', 'Wake-ups created by this agent.'],
    ['wake_cancel', 'Cancel one.'],
  ] },
] as const

export function BuiltinMcpSettings({ title }: { title: string }) {
  const { form, setForm, dirty, saving, save } = useConfigForm()
  const b = form?.builtin_mcp
  const set = (k: string, v: boolean) => setForm((f) => f && { ...f, builtin_mcp: { ...f.builtin_mcp, [k]: v } })
  const setText = (k: 'wake_guide' | 'wake_header' | 'mcp_url', v: string) => setForm((f) => f && { ...f, builtin_mcp: { ...f.builtin_mcp, [k]: v } })
  const [subs, setSubs] = useState<{ module: string; id: string; name: string; description: string }[] | null>(null)
  useEffect(() => {
    Promise.all([api.agents(), request<{ id: string; name: string; description: string; reachable: boolean }[]>('GET', '/api/more-agents/agents').catch(() => [])]).then(([a, c]) => setSubs([
      ...a.filter((x) => x.reachable).map((x) => ({ module: 'Claude', id: x.id, name: x.name, description: x.description })),
      ...c.filter((x) => x.reachable).map((x) => ({ module: 'More Agents', id: x.id, name: x.name, description: x.description })),
    ])).catch(toastError)
  }, [])
  return (
    <SettingsFrame title={title} dirty={dirty} saving={saving} onSave={() => form && save({ builtin_mcp: form.builtin_mcp })}>
      {!b ? <div class="skeleton" style={{ height: '200px', borderRadius: '20px' }} /> : <>
        <span class="fhint" style={{ display: 'block', padding: '0 4px' }}>Tools Claude and ACP agents can call (ACP over HTTP MCP). Codex agents can also enable Collaboration in their settings. Each agent can override these in its own settings.</span>
        <div class="group">
          <div class="row"><span class="label">Enable built-in tools<span class="hint">Master switch.</span></span><Switch on={b.enabled} onChange={(v) => set('enabled', v)} label="Enable built-in tools" /></div>
          {CATS.map((c) => (
            <div key={c.key} class="row"><span class="label">{c.label}<span class="hint">{c.hint}</span></span>
              <Switch on={b[c.key]} disabled={!b.enabled} onChange={(v) => set(c.key, v)} label={c.label} /></div>
          ))}
        </div>
      </>}
      {b && <>
        <div class="group-title">More Agents</div>
        <div class="group">
          <label class="field"><span class="flabel">Server URL</span>
            <input class="input mono" disabled={!b.enabled} value={b.mcp_url || ''} placeholder={(form?.server?.host || '').includes(':') ? `http://[::1]:${form?.server?.port ?? 18793}` : `http://127.0.0.1:${form?.server?.port ?? 18793}`}
              onInput={(e) => setText('mcp_url', (e.target as HTMLInputElement).value)} />
            <span class="fhint">Base URL More Agents use to reach the built-in tools at /mcp/next. Empty uses loopback on this server's port ([::1] when it listens on IPv6), which works when the agent runs on this machine. Set it when a remote ACP agent connects, or the domain or port changes. Sessions pick it up on their next connect.</span>
          </label>
        </div>
        <div class="group-title">Wake-up prompts</div>
        <div class="group">
          <label class="field"><span class="flabel">Handoff guide</span>
            <textarea class="input" rows={8} disabled={!b.enabled || !b.wake} value={b.wake_guide} placeholder={form?.default_wake_guide}
              onInput={(e) => setText('wake_guide', (e.target as HTMLTextAreaElement).value)} />
            <span class="fhint">Appended to the system prompt when wake-ups are on. It teaches the model to write a self-contained prompt for a future session that has no memory. Empty uses the built-in text shown above.</span>
            {!!b.wake_guide && <button class="btn small" type="button" style={{ alignSelf: 'flex-start' }} onClick={() => setText('wake_guide', '')}>Reset to default</button>}
          </label>
          <label class="field"><span class="flabel">Wake header</span>
            <textarea class="input" rows={5} disabled={!b.enabled || !b.wake} value={b.wake_header} placeholder={form?.default_wake_header}
              onInput={(e) => setText('wake_header', (e.target as HTMLTextAreaElement).value)} />
            <span class="fhint">Prepended to every woken session's prompt. Placeholders: {'{title}'} {'{task_id}'} {'{run}'} {'{max_runs}'} {'{source_session_id}'} {'{now}'}. Empty uses the built-in text shown above.</span>
            {!!b.wake_header && <button class="btn small" type="button" style={{ alignSelf: 'flex-start' }} onClick={() => setText('wake_header', '')}>Reset to default</button>}
          </label>
        </div>
      </>}
      <div class="group-title">What the model gets</div>
      <span class="fhint" style={{ display: 'block', padding: '0 4px 8px' }}>One MCP server named next. Tools show up as mcp__next__&lt;name&gt; and never ask for permission. A session that waits on another is refused if that one is already waiting on it.</span>
      {CATS.map((c) => (
        <div key={c.key} class="group tool-doc">
          <div class="tool-doc-head">{c.label}</div>
          {c.tools.map(([n, d]) => <div key={n} class="tool-doc-row"><code>{n}</code><span>{d}</span></div>)}
        </div>
      ))}
      <div class="group-title">Reachable agents</div>
      <span class="fhint" style={{ display: 'block', padding: '0 4px 8px' }}>agents_list returns these. The description is all the model sees when it picks one, so say what each agent is good at. Turn an agent on with Reachable by other agents in its settings.</span>
      <div class="group">
        {!subs ? <div class="row"><span class="spinner" /></div> : !subs.length ? <div class="row"><span class="label"><span class="hint">No agent is reachable yet.</span></span></div>
          : subs.map((x) => (
            <div key={x.module + x.id} class="row"><span class="label">{x.name}<span class="hint">{x.module} · {x.description || 'No description. The model only sees the name.'}</span></span></div>
          ))}
      </div>
    </SettingsFrame>
  )
}
