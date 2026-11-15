// "Channels" block on an agent's or assistant's settings: pick the session each channel is bound to, and edit the
// injected prompt. Also exports the session picker used by Settings > Channels.

import { useEffect, useState } from 'preact/hooks'
import { Sheet, Switch } from '../../components/ui'
import { IconChevron } from '../../components/icons'
import { channelsVersion, toast, toastError } from '../../lib/store'
import { navigate } from '../../lib/router'
import { relTime } from '../../lib/util'
import { channelsApi, STATUS_LABEL, type Channel, type PickSession, type TargetKind } from './api'

const PAGE = 30

export function SessionPicker({ open, kind, targetId, current, onPick, onClose }: {
  open: boolean; kind: TargetKind; targetId: string; current: string; onPick: (sid: string) => void; onClose: () => void
}) {
  const [items, setItems] = useState<PickSession[]>([])
  const [more, setMore] = useState(true)
  const [busy, setBusy] = useState(false)
  const loadMore = async (offset: number) => {
    setBusy(true)
    try {
      const r = await channelsApi.sessions(kind, targetId, offset, PAGE)
      setItems((l) => offset ? [...l, ...r] : r)
      setMore(kind === 'agent' && r.length >= PAGE)
    } catch (e) { toastError(e) } finally { setBusy(false) }
  }
  useEffect(() => { if (open && targetId) { setItems([]); setMore(true); loadMore(0) } }, [open, kind, targetId])
  return (
    <Sheet open={open} onClose={onClose} title="Bind to session">
      <div class="group" style={{ marginTop: 0 }}>
        <button class="row press" onClick={() => onPick('')}>
          <span class="label">New session on first message<span class="hint">A session is created and bound when the first message arrives.</span></span>
          {current === '' && <span class="value">Current</span>}
        </button>
        {items.map((s) => (
          <button key={s.id} class="row press" onClick={() => onPick(s.id)}>
            <span class="label">{s.title || 'New conversation'}<span class="hint">{s.preview || relTime(s.updated_at)}</span></span>
            {current === s.id && <span class="value">Current</span>}
          </button>
        ))}
        {busy && <div class="row"><span class="spinner" /></div>}
        {!busy && more && <button class="row press" onClick={() => loadMore(items.length)}><span class="label">Load more</span></button>}
      </div>
    </Sheet>
  )
}

/**
 * With `pending`/`setPending`, timestamp switches are not saved here: the parent applies them with its Save button.
 * Without them, a switch saves at once.
 */
export function ChannelsBlock({ kind, targetId, pending, setPending }: {
  kind: TargetKind; targetId: string; pending?: Record<string, boolean>; setPending?: (p: Record<string, boolean>) => void
}) {
  const [channels, setChannels] = useState<Channel[] | null>(null)
  const [prompt, setPrompt] = useState('')
  const [origPrompt, setOrigPrompt] = useState('')
  const [def, setDef] = useState('')
  const [picking, setPicking] = useState<Channel | null>(null)
  const [saving, setSaving] = useState(false)

  const load = () => channelsApi.forTarget(kind, targetId).then((r) => { setChannels(r.channels); setDef(r.default_prompt) }).catch(toastError)
  useEffect(() => { load() }, [kind, targetId, channelsVersion.value])
  useEffect(() => { channelsApi.forTarget(kind, targetId).then((r) => { setPrompt(r.prompt); setOrigPrompt(r.prompt) }).catch(() => {}) }, [kind, targetId])

  const bind = async (c: Channel, sid: string) => {
    setPicking(null)
    try { await channelsApi.update(c.id, { session_id: sid }); toast('Channel bound'); await load() } catch (e) { toastError(e) }
  }
  const setStamp = async (c: Channel, v: boolean) => {
    if (!pending || !setPending) {
      try { await channelsApi.update(c.id, { timestamp: v }); await load() } catch (e) { toastError(e) }
      return
    }
    const next = { ...pending }
    if (v === !!c.timestamp) delete next[c.id]; else next[c.id] = v
    setPending(next)
  }
  const savePrompt = async (v: string) => {
    setSaving(true)
    try { const r = await channelsApi.setPrompt(kind, targetId, v); setPrompt(r.prompt); setOrigPrompt(r.prompt); toast('Channel prompt saved') } catch (e) { toastError(e) } finally { setSaving(false) }
  }
  const who = kind === 'agent' ? 'agent' : 'assistant'

  return (
    <>
      <div class="group-title">Channels</div>
      <div class="group">
        {channels === null ? <div class="row"><span class="spinner" /></div> : !channels.length
          ? <div class="row press" onClick={() => navigate({ name: 'settings-section', module: 'channels', section: 'channels' })}>
            <span class="label"><span class="hint">No channel is bound to this {who}. Add one in Settings, Channels.</span></span><IconChevron class="chev" /></div>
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
              <Switch on={pending?.[c.id] ?? !!c.timestamp} onChange={(v) => setStamp(c, v)} label="Add date and time" />
            </div>,
          ])}
        <div class="field"><span class="flabel">Channel prompt</span>
          <textarea class="textarea mono" rows={10} value={prompt || def} spellcheck={false}
            onInput={(e) => { const v = (e.target as HTMLTextAreaElement).value; setPrompt(v.trim() === def.trim() ? '' : v) }} />
          <span class="fhint">Appended to the system prompt of sessions bound to a channel of this {who}. Starts from the built-in text; edit it or add to it. {'{channel}'} is replaced with the channel type, and files are sent back with {'<send-file path="..."/>'}.</span>
          <div style={{ display: 'flex', gap: '10px', marginTop: '8px' }}>
            <button class="btn small" disabled={saving || (!prompt && !origPrompt)} onClick={() => savePrompt('')}>Reset to default</button>
            <button class="btn primary small" disabled={saving || prompt === origPrompt} onClick={() => savePrompt(prompt)}>Save prompt</button>
          </div>
        </div>
      </div>
      <SessionPicker open={!!picking} kind={kind} targetId={targetId} current={picking?.session_id || ''}
        onPick={(sid) => picking && bind(picking, sid)} onClose={() => setPicking(null)} />
    </>
  )
}
