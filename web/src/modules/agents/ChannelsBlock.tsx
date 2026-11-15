// Per-agent "Channels" block in AgentSettings: pick the session each channel is bound to, and edit the injected prompt.

import { useEffect, useState } from 'preact/hooks'
import { Sheet, Switch } from '../../components/ui'
import { IconChevron } from '../../components/icons'
import { request } from '../../lib/api'
import { channelsVersion, toast, toastError } from '../../lib/store'
import type { Session } from '../../lib/types'
import { navigate } from '../../lib/router'
import { channelsApi, STATUS_LABEL, type Channel } from './channelsApi'

const PAGE = 30

function SessionPicker({ agentId, channel, onPick, onClose }: { agentId: string; channel: Channel | null; onPick: (sid: string) => void; onClose: () => void }) {
  const [items, setItems] = useState<Session[]>([])
  const [more, setMore] = useState(true)
  const [busy, setBusy] = useState(false)
  const loadMore = async (offset: number) => {
    setBusy(true)
    try {
      const r = await request<Session[]>('GET', `/api/agents/${encodeURIComponent(agentId)}/sessions?offset=${offset}&limit=${PAGE}`)
      setItems((l) => offset ? [...l, ...r] : r)
      setMore(r.length >= PAGE)
    } catch (e) { toastError(e) } finally { setBusy(false) }
  }
  useEffect(() => { if (channel) { setItems([]); setMore(true); loadMore(0) } }, [channel?.id])
  const cur = channel?.session_id || ''
  return (
    <Sheet open={!!channel} onClose={onClose} title="Bind to session">
      <div class="group" style={{ marginTop: 0 }}>
        <button class="row press" onClick={() => onPick('')}>
          <span class="label">New session on first message<span class="hint">A session is created and bound when the first message arrives.</span></span>
          {cur === '' && <span class="value">Current</span>}
        </button>
        {items.map((s) => (
          <button key={s.id} class="row press" onClick={() => onPick(s.id)}>
            <span class="label">{s.title || 'New conversation'}<span class="hint">{s.preview || s.updated_at}</span></span>
            {cur === s.id && <span class="value">Current</span>}
          </button>
        ))}
        {busy && <div class="row"><span class="spinner" /></div>}
        {!busy && more && <button class="row press" onClick={() => loadMore(items.length)}><span class="label">Load more</span></button>}
      </div>
    </Sheet>
  )
}

// Timestamp switches are not saved here: pending changes go to the parent and are applied by its Save button.
export function ChannelsBlock({ agentId, pending, setPending }: { agentId: string; pending: Record<string, boolean>; setPending: (p: Record<string, boolean>) => void }) {
  const [channels, setChannels] = useState<Channel[] | null>(null)
  const [prompt, setPrompt] = useState('')
  const [origPrompt, setOrigPrompt] = useState('')
  const [def, setDef] = useState('')
  const [picking, setPicking] = useState<Channel | null>(null)
  const [saving, setSaving] = useState(false)

  const load = () => channelsApi.forAgent(agentId).then((r) => { setChannels(r.channels); setDef(r.default_prompt) }).catch(toastError)
  useEffect(() => { load() }, [agentId, channelsVersion.value])
  useEffect(() => { channelsApi.forAgent(agentId).then((r) => { setPrompt(r.prompt); setOrigPrompt(r.prompt) }).catch(() => {}) }, [agentId])

  const bind = async (c: Channel, sid: string) => {
    setPicking(null)
    try { await channelsApi.update(c.id, { session_id: sid }); toast('Channel bound'); await load() } catch (e) { toastError(e) }
  }
  const setStamp = (c: Channel, v: boolean) => {
    const next = { ...pending }
    if (v === !!c.timestamp) delete next[c.id]; else next[c.id] = v
    setPending(next)
  }
  const savePrompt = async (v: string) => {
    setSaving(true)
    try { const r = await channelsApi.setPrompt(agentId, v); setPrompt(r.prompt); setOrigPrompt(r.prompt); toast('Channel prompt saved') } catch (e) { toastError(e) } finally { setSaving(false) }
  }

  return (
    <>
      <div class="group-title">Channels</div>
      <div class="group">
        {channels === null ? <div class="row"><span class="spinner" /></div> : !channels.length
          ? <div class="row press" onClick={() => navigate({ name: 'settings-section', module: 'agents', section: 'channels' })}>
            <span class="label"><span class="hint">No channel is bound to this agent. Add one in Settings, Channels.</span></span><IconChevron class="chev" /></div>
          : channels.map((c) => [
            <button key={c.id} class="row press" onClick={() => setPicking(c)}>
              <span class="label">{c.name}
                <span class="hint">{STATUS_LABEL[c.status] || c.status}{c.identity ? ` · ${c.identity}` : ''}</span>
                <span class="hint" style={c.session_missing ? { color: 'var(--danger)' } : undefined}>
                  {c.session_missing ? 'Warning: the bound session no longer exists. Pick another.' : c.session_id ? c.session_title || 'Untitled session' : 'New session on first message'}
                </span>
              </span>
              <IconChevron class="chev" />
            </button>,
            <div key={c.id + ':ts'} class="row">
              <span class="label">Add date and time<span class="hint">Prefix messages from {c.name} with [system] and the current date and time.</span></span>
              <Switch on={pending[c.id] ?? !!c.timestamp} onChange={(v) => setStamp(c, v)} label="Add date and time" />
            </div>,
          ])}
        <div class="field"><span class="flabel">Channel prompt</span>
          <textarea class="textarea mono" rows={6} value={prompt} placeholder={def} spellcheck={false}
            onInput={(e) => setPrompt((e.target as HTMLTextAreaElement).value)} />
          <span class="fhint">Appended to the system prompt of sessions bound to a channel of this agent. Empty uses the built-in text shown above. {'{channel}'} is replaced with the channel type, and the agent sends files back with {'<send-file path="..."/>'}.</span>
          <div style={{ display: 'flex', gap: '10px', marginTop: '8px' }}>
            <button class="btn small" disabled={saving || (!prompt && !origPrompt)} onClick={() => savePrompt('')}>Reset to default</button>
            <button class="btn primary small" disabled={saving || prompt === origPrompt} onClick={() => savePrompt(prompt)}>Save prompt</button>
          </div>
        </div>
      </div>
      <SessionPicker agentId={agentId} channel={picking} onPick={(sid) => picking && bind(picking, sid)} onClose={() => setPicking(null)} />
    </>
  )
}
