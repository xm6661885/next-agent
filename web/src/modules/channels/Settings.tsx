// Settings > Channels: chat-app bots (Telegram, Feishu) bound to a Claude agent or a Chat assistant. Mirrors docs/protocol-channels.md.

import { useEffect, useState } from 'preact/hooks'
import { SettingsFrame } from '../settings/Frame'
import { SecretInput, Sheet, Switch, confirmDialog } from '../../components/ui'
import { AvatarBy } from '../../components/crab'
import { IconChevron, IconPlus, IconTrash } from '../../components/icons'
import { channelsVersion, toast, toastError } from '../../lib/store'
import { channelsApi, KIND_LABEL, STATUS_LABEL, type Channel, type ChannelType, type Target, type TargetKind } from './api'
import { SessionPicker } from './ChannelsBlock'

interface Draft {
  id: string; name: string; type: string; enabled: boolean; target_kind: TargetKind; target_id: string; session_id: string; allow: string
  stream: boolean; show_thinking: boolean; show_tools: boolean; timestamp: boolean; settings: Record<string, string>
}

const parseIds = (v: string) => [...new Set(v.split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean))]
const val = (e: Event) => (e.target as HTMLInputElement).value
const SECRET = new Set(['secret', 'password'])

export function ChannelsSettings({ title }: { title: string }) {
  const [channels, setChannels] = useState<Channel[] | null>(null)
  const [types, setTypes] = useState<ChannelType[]>([])
  const [targets, setTargets] = useState<{ agents: Target[]; assistants: Target[] }>({ agents: [], assistants: [] })
  const [draft, setDraft] = useState<Draft | null>(null)
  const [orig, setOrig] = useState<Channel | null>(null)
  const [pickTarget, setPickTarget] = useState(false)
  const [pickSession, setPickSession] = useState(false)
  const [saving, setSaving] = useState(false)

  const load = () => channelsApi.list().then((r) => { setChannels(r.channels); setTypes(r.types); setTargets(r.targets || { agents: [], assistants: [] }) }).catch(toastError)
  useEffect(() => { load() }, [channelsVersion.value])
  // Poll lightly while a channel is starting, in case the events feed is down.
  const starting = !!channels?.some((c) => c.status === 'starting')
  useEffect(() => {
    if (!starting) return
    const t = setInterval(load, 3000)
    return () => clearInterval(t)
  }, [starting])

  const targetOf = (kind: TargetKind, id: string) => (kind === 'agent' ? targets.agents : targets.assistants).find((x) => x.id === id)
  const targetLabel = (kind: TargetKind, id: string) => `${KIND_LABEL[kind] || kind} · ${targetOf(kind, id)?.name || id}`
  const typeOf = (t: string) => types.find((x) => x.type === t)
  const fresh = (): Draft => {
    const a = targets.agents[0], s = targets.assistants[0]
    return {
      id: '', name: '', type: types[0]?.type || 'telegram', enabled: true, target_kind: a ? 'agent' : 'assistant', target_id: (a || s)?.id || '',
      session_id: '', allow: '', stream: false, show_thinking: false, show_tools: false, timestamp: false, settings: {},
    }
  }
  const edit = (c: Channel): Draft => ({
    id: c.id, name: c.name, type: c.type, enabled: c.enabled, target_kind: c.target_kind, target_id: c.target_id, session_id: c.session_id,
    allow: (c.allow_from || []).join('\n'), stream: c.stream, show_thinking: c.show_thinking, show_tools: c.show_tools,
    timestamp: !!c.timestamp, settings: { ...(c.settings || {}) },
  })
  const open = (c: Channel | null) => { setOrig(c); setDraft(c ? edit(c) : fresh()) }

  const save = async () => {
    if (!draft) return
    if (!draft.name.trim()) return toast('Give the channel a name', 'error')
    if (!draft.target_id) return toast('Choose an agent or assistant', 'error')
    const body = {
      name: draft.name.trim(), type: draft.type, enabled: draft.enabled, target_kind: draft.target_kind, target_id: draft.target_id,
      session_id: draft.session_id, allow_from: parseIds(draft.allow), stream: draft.stream, show_thinking: draft.show_thinking,
      show_tools: draft.show_tools, timestamp: draft.timestamp, settings: draft.settings,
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
  const sessionLabel = (d: Draft) => {
    if (!d.session_id) return 'New session on first message'
    if (orig && orig.session_id === d.session_id && orig.target_kind === d.target_kind && orig.target_id === d.target_id)
      return orig.session_missing ? 'Bound session is gone' : orig.session_title || 'Untitled session'
    return 'Chosen session'
  }
  const pick = (kind: TargetKind, x: Target) => { setDraft((d) => d && { ...d, target_kind: kind, target_id: x.id, session_id: '' }); setPickTarget(false) }
  const cur = draft ? targetOf(draft.target_kind, draft.target_id) : undefined

  return (
    <SettingsFrame title={title}>
      <span class="fhint" style={{ display: 'block', padding: '0 4px' }}>A channel lets a chat app talk to one Claude agent or Chat assistant. Messages go to the bound session and replies come back.</span>
      {channels === null ? <div class="skeleton" style={{ height: '120px', borderRadius: '20px' }} /> : (
        <div class="group">
          {channels.map((c) => {
            const tg = targetOf(c.target_kind, c.target_id)
            return (
              <div key={c.id} class="row">
                <AvatarBy avatar={tg?.avatar} url={tg?.avatar_url} size={34} />
                <button class="label press" style={{ textAlign: 'left' }} onClick={() => open(c)}>
                  {c.name}
                  <span class="hint">{typeOf(c.type)?.label || c.type}{c.identity ? ` · ${c.identity}` : ''} · {STATUS_LABEL[c.status] || c.status}</span>
                  {c.status === 'error' && c.error && <span class="hint" style={{ color: 'var(--danger)' }}>{c.error}</span>}
                  <span class="hint">{targetLabel(c.target_kind, c.target_id)} · {c.session_missing ? 'Bound session is gone' : c.session_id ? (c.session_title || 'Untitled session') : 'New session on first message'}</span>
                </button>
                <Switch on={c.enabled} onChange={(v) => toggle(c, v)} label={`Enable ${c.name}`} />
              </div>
            )
          })}
          <button class="row press" disabled={!types.length || !(targets.agents.length + targets.assistants.length)} onClick={() => open(null)}>
            <span class="label"><IconPlus width={16} height={16} /> Add channel</span>
          </button>
        </div>
      )}
      <Sheet open={!!draft} onClose={() => setDraft(null)} title={draft?.id ? 'Edit channel' : 'New channel'}>
        {draft && <div class="group" style={{ marginTop: 0 }}>
          <label class="field"><span class="flabel">Name</span>
            <input class="input" value={draft.name} maxLength={60} placeholder="My bot" onInput={(e) => set('name', val(e))} />
          </label>
          <label class="field"><span class="flabel">Type</span>
            <select class="select" value={draft.type} onChange={(e) => set('type', val(e))}>
              {types.map((x) => <option key={x.type} value={x.type}>{x.label}</option>)}
            </select>
          </label>
          <button class="row press" onClick={() => setPickTarget(true)}>
            <AvatarBy avatar={cur?.avatar} url={cur?.avatar_url} size={30} />
            <span class="label">Talks to<span class="hint">{draft.target_id ? targetLabel(draft.target_kind, draft.target_id) : 'Choose an agent or assistant'}</span></span>
            <IconChevron class="chev" />
          </button>
          <button class="row press" disabled={!draft.target_id} onClick={() => setPickSession(true)}>
            <span class="label">Bound session<span class="hint">{sessionLabel(draft)}</span></span>
            <IconChevron class="chev" />
          </button>
          {t?.fields.map((f) => (
            <label key={f.key} class="field"><span class="flabel">{f.label}</span>
              {SECRET.has(f.kind)
                ? <SecretInput value={draft.settings[f.key] || ''} placeholder={f.placeholder} label={f.label} onInput={(v) => set('settings', { ...draft.settings, [f.key]: v })} />
                : <input class="input mono" type="text" value={draft.settings[f.key] || ''} placeholder={f.placeholder} autocapitalize="off" autocomplete="off" spellcheck={false}
                  onInput={(e) => set('settings', { ...draft.settings, [f.key]: val(e) })} />}
            </label>
          ))}
          <label class="field"><span class="flabel">Allowed sender IDs</span>
            <textarea class="textarea mono" rows={3} value={draft.allow} placeholder={draft.type === 'feishu' ? 'ou_xxxxxxxx' : '12345678'} spellcheck={false}
              onInput={(e) => set('allow', val(e))} />
            <span class="fhint">One ID per line, or separated by commas (Feishu uses open_ids). Empty means nobody can talk to the bot; * allows everyone. A sender who is not listed gets their ID back once, so you can add it here.</span>
          </label>
          <div class="row"><span class="label">Enabled</span><Switch on={draft.enabled} onChange={(v) => set('enabled', v)} label="Enabled" /></div>
          <div class="row"><span class="label">Stream replies<span class="hint">Edit one message while the turn runs instead of showing typing and a final reply.</span></span>
            <Switch on={draft.stream} onChange={(v) => set('stream', v)} label="Stream replies" /></div>
          <div class="row"><span class="label">Show thinking</span><Switch on={draft.show_thinking} onChange={(v) => set('show_thinking', v)} label="Show thinking" /></div>
          <div class="row"><span class="label">Show tool calls</span><Switch on={draft.show_tools} onChange={(v) => set('show_tools', v)} label="Show tool calls" /></div>
          <div class="row"><span class="label">Add date and time<span class="hint">Prefix incoming messages with [system] and the current date and time.</span></span>
            <Switch on={draft.timestamp} onChange={(v) => set('timestamp', v)} label="Add date and time" /></div>
          <div class="row" style={{ gap: '10px' }}>
            {draft.id && <button class="btn danger" onClick={() => remove(channels!.find((c) => c.id === draft.id)!)}><IconTrash width={18} height={18} /> Delete</button>}
            <span style={{ flex: 1 }} />
            <button class="btn primary" disabled={saving} onClick={save}>{saving ? <span class="spinner" /> : 'Save'}</button>
          </div>
        </div>}
      </Sheet>
      <Sheet open={pickTarget} onClose={() => setPickTarget(false)} title="Talks to">
        {([['agent', 'Agents', targets.agents], ['assistant', 'Assistants', targets.assistants]] as const).map(([kind, label, list]) => list.length > 0 && <>
          <div class="group-title">{label}</div>
          <div class="group">
            {list.map((x) => (
              <button key={x.id} class="row press" onClick={() => pick(kind, x)}>
                <AvatarBy avatar={x.avatar} url={x.avatar_url} size={30} />
                <span class="label">{x.name}</span>
                {draft?.target_kind === kind && draft.target_id === x.id && <span class="value">Current</span>}
              </button>
            ))}
          </div>
        </>)}
      </Sheet>
      {draft && <SessionPicker open={pickSession} kind={draft.target_kind} targetId={draft.target_id} current={draft.session_id}
        onPick={(sid) => { set('session_id', sid); setPickSession(false) }} onClose={() => setPickSession(false)} />}
    </SettingsFrame>
  )
}
