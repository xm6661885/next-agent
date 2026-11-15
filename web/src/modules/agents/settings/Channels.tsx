// Settings > Agents > Channels: chat-app bots (Telegram) bound to a Claude agent. Mirrors docs/protocol-channels.md.

import { useEffect, useState } from 'preact/hooks'
import { SettingsFrame } from '../../settings/Frame'
import { Sheet, Switch, confirmDialog } from '../../../components/ui'
import { IconPlus, IconTrash } from '../../../components/icons'
import { api } from '../../../lib/api'
import { channelsVersion, toast, toastError } from '../../../lib/store'
import type { Agent } from '../../../lib/types'
import { channelsApi, STATUS_LABEL, type Channel, type ChannelType } from '../channelsApi'

interface Draft {
  id: string; name: string; type: string; enabled: boolean; agent_id: string; allow: string
  stream: boolean; show_thinking: boolean; show_tools: boolean; settings: Record<string, string>
}

const parseIds = (v: string) => [...new Set(v.split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean))]
const val = (e: Event) => (e.target as HTMLInputElement).value

export function ChannelsSettings({ title }: { title: string }) {
  const [channels, setChannels] = useState<Channel[] | null>(null)
  const [types, setTypes] = useState<ChannelType[]>([])
  const [agents, setAgents] = useState<Agent[]>([])
  const [draft, setDraft] = useState<Draft | null>(null)
  const [saving, setSaving] = useState(false)

  const load = () => channelsApi.list().then((r) => { setChannels(r.channels); setTypes(r.types) }).catch(toastError)
  useEffect(() => { load() }, [channelsVersion.value])
  useEffect(() => { api.agents().then((a) => setAgents(a.filter((x) => x.id !== '_temp'))).catch(toastError) }, [])
  // Poll lightly while a channel is starting, in case the events feed is down.
  const starting = !!channels?.some((c) => c.status === 'starting')
  useEffect(() => {
    if (!starting) return
    const t = setInterval(load, 3000)
    return () => clearInterval(t)
  }, [starting])

  const agentName = (id: string) => agents.find((a) => a.id === id)?.name || id
  const typeOf = (t: string) => types.find((x) => x.type === t)
  const fresh = (): Draft => ({
    id: '', name: '', type: types[0]?.type || 'telegram', enabled: true, agent_id: agents[0]?.id || '', allow: '',
    stream: false, show_thinking: false, show_tools: false, settings: {},
  })
  const edit = (c: Channel): Draft => ({
    id: c.id, name: c.name, type: c.type, enabled: c.enabled, agent_id: c.agent_id, allow: (c.allow_from || []).join('\n'),
    stream: c.stream, show_thinking: c.show_thinking, show_tools: c.show_tools, settings: { ...(c.settings || {}) },
  })

  const save = async () => {
    if (!draft) return
    if (!draft.name.trim()) return toast('Give the channel a name', 'error')
    if (!draft.agent_id) return toast('Choose an agent', 'error')
    const body = {
      name: draft.name.trim(), type: draft.type, enabled: draft.enabled, agent_id: draft.agent_id, allow_from: parseIds(draft.allow),
      stream: draft.stream, show_thinking: draft.show_thinking, show_tools: draft.show_tools, settings: draft.settings,
    }
    setSaving(true)
    try {
      if (draft.id) await channelsApi.update(draft.id, body); else await channelsApi.create(body)
      setDraft(null); toast('Channel saved'); await load()
    } catch (e) { toastError(e) } finally { setSaving(false) }
  }
  const remove = async (c: Channel) => {
    const ok = await confirmDialog({ title: `Delete ${c.name}?`, body: 'The bot stops answering. Its sessions stay.', confirm: 'Delete channel', danger: true })
    if (!ok) return
    try { await channelsApi.remove(c.id); setDraft(null); await load() } catch (e) { toastError(e) }
  }
  const toggle = async (c: Channel, v: boolean) => {
    try { await channelsApi.update(c.id, { enabled: v }); await load() } catch (e) { toastError(e) }
  }
  const set = <K extends keyof Draft>(k: K, v: Draft[K]) => setDraft((d) => d && { ...d, [k]: v })
  const t = draft ? typeOf(draft.type) : undefined

  return (
    <SettingsFrame title={title}>
      <span class="fhint" style={{ display: 'block', padding: '0 4px' }}>A channel lets a chat app talk to one Claude agent. Messages go to the bound session, set in the agent's own settings, and replies come back.</span>
      {channels === null ? <div class="skeleton" style={{ height: '120px', borderRadius: '20px' }} /> : (
        <div class="group">
          {channels.map((c) => (
            <div key={c.id} class="row">
              <button class="label press" style={{ textAlign: 'left' }} onClick={() => setDraft(edit(c))}>
                {c.name}
                <span class="hint">{typeOf(c.type)?.label || c.type}{c.identity ? ` · ${c.identity}` : ''} · {STATUS_LABEL[c.status] || c.status}</span>
                {c.status === 'error' && c.error && <span class="hint" style={{ color: 'var(--danger)' }}>{c.error}</span>}
                <span class="hint">{agentName(c.agent_id)} · {c.session_missing ? 'Bound session is gone' : c.session_id ? (c.session_title || 'Untitled session') : 'New session on first message'}</span>
              </button>
              <Switch on={c.enabled} onChange={(v) => toggle(c, v)} label={`Enable ${c.name}`} />
            </div>
          ))}
          <button class="row press" disabled={!types.length || !agents.length} onClick={() => setDraft(fresh())}><span class="label"><IconPlus width={16} height={16} /> Add channel</span></button>
        </div>
      )}
      <Sheet open={!!draft} onClose={() => setDraft(null)} title={draft?.id ? 'Edit channel' : 'New channel'}>
        {draft && <div class="group" style={{ marginTop: 0 }}>
          <label class="field"><span class="flabel">Name</span>
            <input class="input" value={draft.name} maxLength={60} placeholder="My bot" onInput={(e) => set('name', val(e))} />
          </label>
          <label class="field"><span class="flabel">Type</span>
            <select class="select" value={draft.type} disabled={!!draft.id} onChange={(e) => set('type', val(e))}>
              {types.map((x) => <option key={x.type} value={x.type}>{x.label}</option>)}
            </select>
          </label>
          <label class="field"><span class="flabel">Agent</span>
            <select class="select" value={draft.agent_id} onChange={(e) => set('agent_id', val(e))}>
              {!agents.some((a) => a.id === draft.agent_id) && <option value={draft.agent_id}>{draft.agent_id || 'Choose an agent'}</option>}
              {agents.map((a) => <option key={a.id} value={a.id}>{a.name}</option>)}
            </select>
            <span class="fhint">Changing the agent clears the bound session. Pick the session in the agent's settings.</span>
          </label>
          {t?.fields.map((f) => (
            <label key={f.key} class="field"><span class="flabel">{f.label}</span>
              <input class="input mono" type="text" value={draft.settings[f.key] || ''} placeholder={f.placeholder} autocapitalize="off" autocomplete="off" spellcheck={false}
                onInput={(e) => set('settings', { ...draft.settings, [f.key]: val(e) })} />
            </label>
          ))}
          <label class="field"><span class="flabel">Allowed sender IDs</span>
            <textarea class="textarea mono" rows={3} value={draft.allow} placeholder={'12345678'} spellcheck={false}
              onInput={(e) => set('allow', val(e))} />
            <span class="fhint">One ID per line, or separated by commas. Empty means nobody can talk to the bot. A sender who is not listed gets their ID back once, so you can add it here.</span>
          </label>
          <div class="row"><span class="label">Enabled</span><Switch on={draft.enabled} onChange={(v) => set('enabled', v)} label="Enabled" /></div>
          <div class="row"><span class="label">Stream replies<span class="hint">Edit one message while the turn runs instead of showing typing and a final reply.</span></span>
            <Switch on={draft.stream} onChange={(v) => set('stream', v)} label="Stream replies" /></div>
          <div class="row"><span class="label">Show thinking</span><Switch on={draft.show_thinking} onChange={(v) => set('show_thinking', v)} label="Show thinking" /></div>
          <div class="row"><span class="label">Show tool calls</span><Switch on={draft.show_tools} onChange={(v) => set('show_tools', v)} label="Show tool calls" /></div>
          <div class="row" style={{ gap: '10px' }}>
            {draft.id && <button class="btn danger" onClick={() => remove(channels!.find((c) => c.id === draft.id)!)}><IconTrash width={18} height={18} /> Delete</button>}
            <span style={{ flex: 1 }} />
            <button class="btn primary" disabled={saving} onClick={save}>{saving ? <span class="spinner" /> : 'Save'}</button>
          </div>
        </div>}
      </Sheet>
    </SettingsFrame>
  )
}
