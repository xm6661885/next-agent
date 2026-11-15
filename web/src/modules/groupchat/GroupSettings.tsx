// Create or edit a group: name, mode, limits, prompt, members, IM platform and member bots.

import { useEffect, useState } from 'preact/hooks'
import { back, navigate } from '../../lib/router'
import { toast, toastError } from '../../lib/store'
import { BackButton, SecretInput, Segmented, Sheet, Switch, TopBar, confirmDialog, useScrolled } from '../../components/ui'
import { IconArrowUp, IconCheck, IconChevronDown, IconPlus, IconRefresh, IconTrash } from '../../components/icons'
import { gcApi, KIND_LABEL, MODES, memberName, type Cand, type Group, type ListResp, type Member, type MemberKind, type Mode } from './api'
import { PROMPT_VARS } from './Defaults'
import { MemberAvatar } from './ui'

type Draft = Pick<Group, 'name' | 'enabled' | 'mode' | 'host' | 'prompt' | 'max_hops' | 'max_rounds' | 'platform' | 'chat_id'> & { allow: string; members: Member[] }

const BLANK: Draft = { name: '', enabled: true, mode: 'mention', host: '', prompt: '', max_hops: 0, max_rounds: 0, platform: '', chat_id: '', allow: '', members: [] }
const KINDS: [MemberKind, string][] = [['agent', 'Agents'], ['more_agent', 'More Agents'], ['assistant', 'Assistants']]
const SECRET = new Set(['secret', 'password'])
const val = (e: Event) => (e.target as HTMLInputElement).value
const num = (e: Event) => Math.max(0, parseInt(val(e), 10) || 0)
const parseIds = (v: string) => [...new Set(v.split(/[\s,;]+/).map((s) => s.trim()).filter(Boolean))]
const slug = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'member'

export function GroupSettings({ gid }: { gid?: string }) {
  const isNew = !gid
  const { scrolled, onScroll, ref } = useScrolled()
  const [meta, setMeta] = useState<ListResp | null>(null)
  const [d, setD] = useState<Draft | null>(isNew ? { ...BLANK } : null)
  const [orig, setOrig] = useState('')
  const [group, setGroup] = useState<Group | null>(null)
  const [adding, setAdding] = useState(false)
  const [open, setOpen] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    gcApi.list().then((r) => {
      setMeta(r)
      if (isNew) { setOrig(JSON.stringify(BLANK)); return }
      const g = r.groups.find((x) => x.id === gid)
      if (!g) return toastError(new Error('Group not found'))
      const x: Draft = {
        name: g.name, enabled: g.enabled, mode: g.mode, host: g.host, prompt: g.prompt, max_hops: g.max_hops, max_rounds: g.max_rounds,
        platform: g.platform, chat_id: g.chat_id, allow: (g.allow_from || []).join('\n'), members: g.members.map((m) => ({ ...m, bot: { ...(m.bot || {}) } })),
      }
      setGroup(g); setD(x); setOrig(JSON.stringify(x))
    }).catch(toastError)
  }, [gid])

  if (!d) return <div class="page"><TopBar left={<BackButton onClick={() => back()} />} /><div class="page-scroll"><div class="container"><div class="skeleton" style={{ height: '200px', borderRadius: '20px', marginTop: '20px' }} /></div></div></div>

  const set = <K extends keyof Draft>(k: K, v: Draft[K]) => setD((x) => x && { ...x, [k]: v })
  const setMember = (id: string, p: Partial<Member>) => set('members', d.members.map((m) => m.id === id ? { ...m, ...p } : m))
  const move = (i: number, by: number) => {
    const l = [...d.members], j = i + by
    if (j < 0 || j >= l.length) return
    ;[l[i], l[j]] = [l[j], l[i]]
    set('members', l)
  }
  const add = (kind: MemberKind, c: Cand) => {
    const taken = new Set(d.members.map((m) => m.id))
    let id = slug(c.name || c.id), n = 2
    while (taken.has(id)) id = `${slug(c.name || c.id)}-${n++}`
    const names = new Set(d.members.map((m) => memberName(m).toLowerCase()))
    let name = '', k = 2
    if (names.has(c.name.toLowerCase())) { while (names.has(`${c.name} ${k}`.toLowerCase())) k++; name = `${c.name} ${k}` }
    set('members', [...d.members, { id, kind, ref: c.id, name, description: '', session_id: '', bot: {}, display_name: name || c.name, avatar: c.avatar, avatar_url: c.avatar_url }])
    setAdding(false); setOpen(id)
  }
  const remove = (id: string) => setD((x) => x && { ...x, members: x.members.filter((m) => m.id !== id), host: x.host === id ? '' : x.host })

  const save = async () => {
    if (!d.name.trim()) return toast('Give the group a name', 'error')
    if (!d.members.length) return toast('Add at least one member', 'error')
    const body = {
      name: d.name.trim(), enabled: d.enabled, mode: d.mode, host: d.host, prompt: d.prompt, max_hops: d.max_hops, max_rounds: d.max_rounds,
      platform: d.platform, chat_id: d.chat_id.trim(), allow_from: parseIds(d.allow),
      members: d.members.map((m) => ({ id: m.id, kind: m.kind, ref: m.ref, name: m.name.trim(), description: m.description, session_id: m.session_id, bot: d.platform ? m.bot || {} : {} })),
    }
    setSaving(true)
    try {
      const g = isNew ? await gcApi.create(body) : await gcApi.update(gid!, body)
      toast(isNew ? 'Group created' : 'Saved')
      if (isNew) navigate({ name: 'groupchat', gid: g.id }, { replace: true })
      else { setOrig(JSON.stringify(d)); setGroup(g) }
    } catch (e) { toastError(e) } finally { setSaving(false) }
  }
  const reset = async () => {
    if (!await confirmDialog({ title: 'Reset the conversation?', body: 'A divider is added; the history stays visible. Members start new sessions and only see messages after the divider. Their old sessions are kept.', confirm: 'Reset' })) return
    try { await gcApi.reset(gid!); toast('Conversation reset') } catch (e) { toastError(e) }
  }
  const del = async () => {
    if (!await confirmDialog({ title: `Delete ${group?.name || 'group'}?`, body: 'The group and its transcript are deleted. Member sessions are kept.', confirm: 'Delete group', danger: true })) return
    try { await gcApi.remove(gid!); navigate({ name: 'groupchats' }, { replace: true }) } catch (e) { toastError(e) }
  }

  const platform = meta?.platforms.find((p) => p.type === d.platform)
  const defPrompt = meta ? meta.defaults.prompt || meta.default_prompt : ''
  const dirty = JSON.stringify(d) !== orig
  const statusOf = (id: string) => group?.members.find((m) => m.id === id)?.bot_status

  return (
    <div class="page">
      <TopBar scrolled={scrolled} left={<BackButton label={isNew ? 'Cancel' : 'Back'} onClick={() => back()} />}
        right={<button class="btn primary small" disabled={saving || !dirty} onClick={save}>{saving ? <span class="spinner" /> : isNew ? 'Create' : 'Save'}</button>}>
        <span class="topbar-center">{isNew ? 'New group' : 'Group settings'}</span>
      </TopBar>
      <div class="page-scroll" ref={ref} onScroll={onScroll}>
        <div class="container">
          <div class="group-title">Group</div>
          <div class="group">
            <label class="field"><span class="flabel">Name</span>
              <input class="input" value={d.name} maxLength={60} placeholder="Design review" onInput={(e) => set('name', val(e))} />
            </label>
            <div class="row"><span class="label">Enabled<span class="hint">Off: members do not answer and IM bots stop.</span></span><Switch on={d.enabled} onChange={(v) => set('enabled', v)} label="Enabled" /></div>
          </div>

          <div class="group-title">Mode</div>
          <div class="group">
            {MODES.map((m) => (
              <button key={m.value} class="row press" onClick={() => set('mode', m.value as Mode)}>
                <span class="label">{m.label}<span class="hint">{m.hint}</span></span>
                {d.mode === m.value && <IconCheck class="chev" style={{ color: 'var(--pink-ink)' }} />}
              </button>
            ))}
            {d.mode === 'mention' && <label class="field"><span class="flabel">Host</span>
              <select class="select" value={d.host} onChange={(e) => set('host', val(e))}>
                <option value="">First member{d.members[0] ? ` (${memberName(d.members[0])})` : ''}</option>
                {d.members.map((m) => <option key={m.id} value={m.id}>{memberName(m)}</option>)}
              </select>
              <span class="fhint">Answers messages that mention nobody.</span>
            </label>}
            <label class="field"><span class="flabel">Max hops</span>
              <input class="input" type="number" min={0} value={d.max_hops} onInput={(e) => set('max_hops', num(e))} />
              <span class="fhint">Member turns per user message. 0 uses the default ({meta?.defaults.max_hops ?? 8}).</span>
            </label>
            {d.mode === 'free' && <label class="field"><span class="flabel">Max rounds</span>
              <input class="input" type="number" min={0} value={d.max_rounds} onInput={(e) => set('max_rounds', num(e))} />
              <span class="fhint">Discussion rounds per user message. 0 uses the default ({meta?.defaults.max_rounds ?? 3}).</span>
            </label>}
          </div>

          <div class="group-title">Members</div>
          <div class="group">
            {d.members.map((m, i) => {
              const st = statusOf(m.id), exp = open === m.id
              return (
                <div key={m.id} class="gc-member">
                  <div class="row">
                    <MemberAvatar m={m} size={34} />
                    <button class="label press" style={{ textAlign: 'left' }} onClick={() => setOpen(exp ? null : m.id)}>
                      {memberName(m)}
                      <span class="hint">{KIND_LABEL[m.kind]} · {m.ref}{m.missing ? ' · Missing' : ''}{d.platform && st ? ` · Bot ${st.status}${st.identity ? ` ${st.identity}` : ''}` : ''}</span>
                      {d.platform && st?.error && <span class="hint" style={{ color: 'var(--danger)' }}>{st.error}</span>}
                    </button>
                    <button class="icon-btn" aria-label="Move up" disabled={i === 0} onClick={() => move(i, -1)}><IconArrowUp width={18} height={18} /></button>
                    <button class="icon-btn" aria-label="Move down" disabled={i === d.members.length - 1} onClick={() => move(i, 1)}><IconChevronDown width={18} height={18} /></button>
                    <button class="icon-btn" aria-label={`Remove ${memberName(m)}`} onClick={() => remove(m.id)}><IconTrash width={18} height={18} /></button>
                  </div>
                  {exp && <div class="gc-member-body">
                    <label class="field"><span class="flabel">Display name</span>
                      <input class="input" value={m.name} maxLength={40} placeholder={m.display_name || m.ref} onInput={(e) => setMember(m.id, { name: val(e) })} />
                    </label>
                    <label class="field"><span class="flabel">Description</span>
                      <input class="input" value={m.description} placeholder="What this member is good at" onInput={(e) => setMember(m.id, { description: val(e) })} />
                      <span class="fhint">Shown to the other members.</span>
                    </label>
                    {platform?.fields.map((f) => (
                      <label key={f.key} class="field"><span class="flabel">{platform.label} {f.label}</span>
                        {SECRET.has(f.kind)
                          ? <SecretInput value={m.bot?.[f.key] || ''} placeholder={f.placeholder} label={f.label} onInput={(v) => setMember(m.id, { bot: { ...m.bot, [f.key]: v } })} />
                          : <input class="input mono" value={m.bot?.[f.key] || ''} placeholder={f.placeholder} autocapitalize="off" autocomplete="off" spellcheck={false}
                            onInput={(e) => setMember(m.id, { bot: { ...m.bot, [f.key]: val(e) } })} />}
                      </label>
                    ))}
                  </div>}
                </div>
              )
            })}
            <button class="row press" disabled={!meta} onClick={() => setAdding(true)}><span class="label"><IconPlus width={16} height={16} /> Add member</span></button>
          </div>
          <span class="fhint" style={{ display: 'block', padding: '6px 4px 0' }}>Tap a member to edit its name and description{d.platform ? ' and bot' : ''}. The same agent can be added twice under different names.</span>

          <div class="group-title">Group prompt</div>
          <div class="group">
            <div class="field">
              <textarea class="textarea mono" rows={12} value={d.prompt || defPrompt} spellcheck={false}
                onInput={(e) => { const v = val(e); set('prompt', v.trim() === defPrompt.trim() ? '' : v) }} />
              <span class="fhint">Given to every member. Starts from the default prompt (Settings &gt; Group chat); edit it or add to it. Variables: {PROMPT_VARS}</span>
              <div style={{ marginTop: '8px' }}><button class="btn small" disabled={!d.prompt} onClick={() => set('prompt', '')}>Reset to default</button></div>
            </div>
          </div>

          <div class="group-title">Platform</div>
          <div class="group">
            <div class="row"><Segmented value={d.platform} onChange={(v) => set('platform', v)}
              options={[{ value: '', label: 'Web only' }, ...(meta?.platforms || []).map((p) => ({ value: p.type, label: p.label }))]} /></div>
            {d.platform && <>
              <div class="row"><span class="label"><span class="hint">
                Every member needs its own {platform?.label || d.platform} bot (tap a member above). Add all bots to one group chat.{' '}
                {d.platform === 'telegram' ? 'Telegram bots must have privacy mode disabled (BotFather /setprivacy) to see every message.' : 'Feishu bots need the permission to read all group messages.'}
                {' '}Otherwise only @mentions reach them.
              </span></span></div>
              <label class="field"><span class="flabel">Allowed user IDs</span>
                <textarea class="textarea mono" rows={3} value={d.allow} placeholder={d.platform === 'feishu' ? 'ou_xxxxxxxx' : '12345678'} spellcheck={false} onInput={(e) => set('allow', val(e))} />
                <span class="fhint">One per line or separated by commas. Empty means nobody; * allows everyone. Others get their ID back once.</span>
              </label>
              <label class="field"><span class="flabel">Chat ID</span>
                <input class="input mono" value={d.chat_id} placeholder="Learned from the first allowed message" autocapitalize="off" spellcheck={false} onInput={(e) => set('chat_id', val(e))} />
              </label>
            </>}
          </div>

          {!isNew && <>
            <button class="btn block" style={{ marginTop: '28px' }} onClick={reset}><IconRefresh width={18} height={18} /> Reset conversation</button>
            <button class="btn danger block" style={{ marginTop: '12px' }} onClick={del}><IconTrash width={18} height={18} /> Delete group</button>
          </>}
          <div style={{ height: '40px' }} />
        </div>
      </div>
      <Sheet open={adding} onClose={() => setAdding(false)} title="Add member">
        {meta && KINDS.map(([kind, label]) => (meta.candidates[kind] || []).length > 0 && <>
          <div class="group-title">{label}</div>
          <div class="group">
            {meta.candidates[kind].map((c) => (
              <button key={c.id} class="row press" onClick={() => add(kind, c)}>
                <MemberAvatar m={c} size={30} />
                <span class="label">{c.name}{c.description && <span class="hint">{c.description}</span>}</span>
                {d.members.some((m) => m.kind === kind && m.ref === c.id) && <span class="value">Added</span>}
              </button>
            ))}
          </div>
        </>)}
      </Sheet>
    </div>
  )
}
