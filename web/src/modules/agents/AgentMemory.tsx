// Per-agent memory browser/editor (<cwd>/memory/ or Claude Code project memory) + Dream wake control.

import { useEffect, useState } from 'preact/hooks'
import { api } from '../../lib/api'
import { agents, toast, toastError } from '../../lib/store'
import { back, navigate } from '../../lib/router'
import { BackButton, Segmented, Sheet, Switch, TopBar, confirmDialog, promptDialog, useScrolled } from '../../components/ui'
import { IconAutomation, IconBrain, IconChevronDown, IconFile, IconMoon, IconPlus, IconRefresh, IconSearch, IconSettings, IconTrash } from '../../components/icons'
import { relTime, shortPath } from '../../lib/util'
import { renderMarkdown } from './chat/markdown'
import type { Agent, AgentMemoryListing, MemoryFile, RecallHit, RecallStatus } from '../../lib/types'

const NEW_TEMPLATE = (slug: string) => `---\nname: ${slug}\ndescription: \ntype: note\n---\n\n`
const INDEX_TEMPLATE = '# Memory\n\n## Preferences\n\n## Open loops\n\n## Topics\n'

function fmtEpoch(ts: number | null | undefined) {
  if (!ts) return ''
  return new Date(ts * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

export function AgentMemory({ agentId }: { agentId: string }) {
  const { scrolled, onScroll, ref } = useScrolled()
  const [agent, setAgent] = useState<Agent | null>(agents.value?.find((a) => a.id === agentId) || null)
  const [data, setData] = useState<AgentMemoryListing | null>(null)
  const [q, setQ] = useState('')
  const [open, setOpen] = useState<{ path: string; startEdit?: boolean } | null>(null)
  const [dreamBusy, setDreamBusy] = useState(false)
  const [runningDream, setRunningDream] = useState(false)
  const [dreamEditOpen, setDreamEditOpen] = useState(false)
  const [dreamCron, setDreamCron] = useState('')
  const [dreamPrompt, setDreamPrompt] = useState('')
  const [recallStatus, setRecallStatus] = useState<RecallStatus | null>(null)
  const [semQuery, setSemQuery] = useState('')
  const [semHits, setSemHits] = useState<{ hits: RecallHit[]; ms: number } | null>(null)
  const [semBusy, setSemBusy] = useState(false)
  const [rebuilding, setRebuilding] = useState(false)

  const load = async () => {
    try {
      const res = await api.agentMemory(agentId)
      setData(res)
      setDreamCron(res.dream?.schedule_value || res.dream_defaults.cron || '0 4 * * *')
      setDreamPrompt(res.dream?.prompt || res.dream_defaults.prompt || '')
      if (res.mode === 'workspace') {
        api.agentRecall(agentId).then(setRecallStatus).catch(() => setRecallStatus(null))
      } else {
        setRecallStatus(null)
      }
    } catch (e) { toastError(e) }
  }

  const runSemanticSearch = async (e: Event) => {
    e.preventDefault()
    const query = semQuery.trim()
    if (!query) return
    setSemBusy(true)
    try {
      const res = await api.searchAgentRecall(agentId, query)
      setSemHits(res)
    } catch (err) { toastError(err) } finally { setSemBusy(false) }
  }

  const rebuildIndex = async () => {
    setRebuilding(true)
    try {
      const r = await api.rebuildAgentRecall(agentId)
      toast(`Indexed ${r.chunks} chunks`)
      api.agentRecall(agentId).then(setRecallStatus).catch(() => {})
    } catch (err) { toastError(err) } finally { setRebuilding(false) }
  }

  useEffect(() => {
    api.agent(agentId).then(setAgent).catch(() => {})
    load()
  }, [agentId])

  const createFile = async (presetPath?: string, presetContent?: string) => {
    let rel = presetPath
    if (!rel) {
      const raw = await promptDialog({
        title: 'New memory file',
        placeholder: 'topics/project-notes.md',
        confirm: 'Create',
      })
      const cleaned = raw?.trim().replace(/^\/+/, '').replace(/\\/g, '/')
      if (!cleaned) return
      rel = cleaned.endsWith('.md') ? cleaned : `${cleaned}.md`
    }
    const slug = rel.split('/').pop()!.replace(/\.md$/, '')
    const content = presetContent ?? (rel === 'MEMORY.md' ? INDEX_TEMPLATE : NEW_TEMPLATE(slug))
    try {
      await api.putAgentMemoryFile(agentId, rel, content, true)
      await load()
      setOpen({ path: rel, startEdit: true })
    } catch (e) { toastError(e) }
  }

  const toggleDream = async (on: boolean) => {
    setDreamBusy(true)
    try {
      const res = await api.setAgentDream(agentId, on ? { enabled: true, cron: dreamCron, prompt: dreamPrompt } : { enabled: false })
      toast(on ? 'Dream schedule created in Automations' : 'Dream schedule deleted')
      if (!on) setDreamEditOpen(false)
      setData((prev) => prev ? { ...prev, dream: res.dream } : prev)
      await load()
    } catch (e) { toastError(e) } finally { setDreamBusy(false) }
  }

  const saveDream = async () => {
    setDreamBusy(true)
    try {
      const res = await api.setAgentDream(agentId, { enabled: true, cron: dreamCron, prompt: dreamPrompt })
      setData((prev) => prev ? { ...prev, dream: res.dream } : prev)
      toast('Dream schedule updated')
      setDreamEditOpen(false)
    } catch (e) { toastError(e) } finally { setDreamBusy(false) }
  }

  const runDreamNow = async () => {
    setRunningDream(true)
    try {
      const res = await api.runAgentDream(agentId)
      toast('Dream started')
      if (res.session_id) {
        navigate({ name: 'chat', agentId, sessionId: res.session_id })
      } else {
        await load()
      }
    } catch (e) { toastError(e) } finally { setRunningDream(false) }
  }

  const needle = q.trim().toLowerCase()
  const match = (f: MemoryFile) => !needle || [f.path, f.name, f.title, f.description, f.type].some((s) => s?.toLowerCase().includes(needle))
  const otherFiles = (data?.files || []).filter((f) => f.path !== 'MEMORY.md' && match(f))
  const grouped = new Map<string, MemoryFile[]>()
  for (const f of otherFiles) {
    const dir = f.path.includes('/') ? f.path.slice(0, f.path.lastIndexOf('/')) : ''
    const arr = grouped.get(dir) || []
    arr.push(f)
    grouped.set(dir, arr)
  }

  const isWorkspace = data?.mode === 'workspace'
  const isDisabled = data && data.mode === 'off'
  const dream = data?.dream || null

  return (
    <div class="page">
      <TopBar scrolled={scrolled}
        left={<BackButton label={agent?.name || 'Agent'} onClick={() => back({ name: 'agent', agentId })} />}
        right={data && data.mode !== 'off' && (
          <button class="btn ghost small" onClick={() => createFile()}><IconPlus width={16} height={16} /> New</button>
        )}>
        <span class="topbar-center">{agent ? `${agent.name} · Memory` : 'Memory'}</span>
      </TopBar>
      <div class="page-scroll" ref={ref} onScroll={onScroll}>
        <div class="container settings">
          {!data ? <div class="skeleton" style={{ height: '240px', marginTop: '16px', borderRadius: '20px' }} /> : isDisabled ? (
            <div class="empty rise" style={{ padding: '44px 20px' }}>
              <IconBrain width={34} height={34} style={{ color: 'var(--text-3)' }} />
              <p style={{ margin: '10px 0 14px' }}>
                {data.supported ? 'Memory is turned off for this agent.' : 'Remote ACP agents do not support local workspace memory.'}
              </p>
              {data.supported && (
                <button class="btn primary small" onClick={() => navigate({ name: 'agent-settings', agentId })}>
                  <IconSettings width={16} height={16} /> Agent settings
                </button>
              )}
            </div>
          ) : (
            <>
              <div class="mem-meta-bar">
                <span class={`mem-pill ${isWorkspace ? 'pink' : ''}`}>{isWorkspace ? 'Workspace' : 'Claude Code'}</span>
                <span class="mono-label mem-meta-path" title={data.root}>{shortPath(data.root)}</span>
                {isWorkspace && data.index && (
                  <span class={`mem-pill ${data.index.truncated ? 'warn' : ''}`}>
                    {data.index.lines ?? 0} / {data.limits.max_lines} lines
                  </span>
                )}
              </div>

              {isWorkspace && (
                <>
                  <div class="group-title">Dream</div>
                  <div class="group">
                    <div class="row">
                      <IconMoon width={18} height={18} class="dir-icon" />
                      <span class="label">
                        Scheduled consolidation
                        <span class="hint">
                          {dream?.enabled
                            ? `${dream.schedule_value || dream.schedule_type}${dream.next_run_at ? ` · next ${fmtEpoch(dream.next_run_at)}` : ''}${dream.last_run_at ? ` · last ${fmtEpoch(dream.last_run_at)}` : ''}`
                            : dream
                              ? 'Paused in Automations (turn on to re-enable, off to remove)'
                              : 'Creates a recurring Wake task in Automations. Deleting it in Automations turns Dream off.'}
                        </span>
                      </span>
                      <Switch on={!!dream?.enabled} disabled={dreamBusy} onChange={toggleDream} label="Scheduled consolidation" />
                    </div>
                    <div class="mem-dream-actions">
                      <button type="button" class="btn small" disabled={runningDream || dream?.running} onClick={runDreamNow}>
                        {runningDream || dream?.running ? <span class="spinner" /> : <IconMoon width={15} height={15} />}
                        {dream?.running ? 'Dreaming' : 'Dream now'}
                      </button>
                      {dream && (
                        <button type="button" class="btn ghost small" onClick={() => navigate({ name: 'automation-task', taskId: String(dream.task_id) })}>
                          <IconAutomation width={15} height={15} /> Automations
                        </button>
                      )}
                      {dream && (
                        <button type="button" class={`btn ghost small tool-adv ${dreamEditOpen ? 'open' : ''}`} style={{ margin: 0 }}
                          onClick={() => setDreamEditOpen(!dreamEditOpen)}>
                          Customize <IconChevronDown width={14} height={14} />
                        </button>
                      )}
                    </div>
                    {dream && dreamEditOpen && (
                      <div class="mem-dream-form">
                        <label class="field">
                          <span class="flabel">Cron schedule</span>
                          <input class="input mono" value={dreamCron} placeholder="0 4 * * *" autocapitalize="off" spellcheck={false}
                            onInput={(e) => setDreamCron((e.target as HTMLInputElement).value)} />
                        </label>
                        <label class="field">
                          <span class="flabel">Dream prompt</span>
                          <textarea class="input" rows={6} value={dreamPrompt}
                            onInput={(e) => setDreamPrompt((e.target as HTMLTextAreaElement).value)} />
                        </label>
                        <div style={{ display: 'flex', gap: '8px' }}>
                          <button type="button" class="btn primary small" disabled={dreamBusy} onClick={saveDream}>
                            {dreamBusy ? <span class="spinner" /> : 'Save schedule'}
                          </button>
                          <button type="button" class="btn ghost small" onClick={() => {
                            setDreamCron(data.dream_defaults.cron || '0 4 * * *')
                            setDreamPrompt(data.dream_defaults.prompt || '')
                          }}>Reset to default</button>
                        </div>
                      </div>
                    )}
                  </div>
                </>
              )}

              {isWorkspace && (
                <>
                  <div class="group-title">Semantic search</div>
                  <div class="group">
                    <form class="field" onSubmit={runSemanticSearch}>
                      <div class="field-row" style={{ alignItems: 'center', gap: '8px' }}>
                        <input class="input" style={{ flex: 1 }} value={semQuery} placeholder="Search memory by meaning..."
                          onInput={(e) => setSemQuery((e.target as HTMLInputElement).value)} />
                        <button type="submit" class="btn small primary" disabled={semBusy || !semQuery.trim()}>
                          {semBusy ? <span class="spinner" /> : <IconSearch width={15} height={15} />} Search
                        </button>
                      </div>
                    </form>
                    {recallStatus && (
                      <div class="mem-dream-actions">
                        <span class="fhint" style={{ margin: 0, flex: 1 }}>
                          {recallStatus.chunks > 0
                            ? `${recallStatus.chunks} chunk${recallStatus.chunks === 1 ? '' : 's'} · ${recallStatus.files} file${recallStatus.files === 1 ? '' : 's'}${recallStatus.updated_at ? ` · updated ${relTime(recallStatus.updated_at)}` : ''}`
                            : 'Not indexed yet'}
                          {recallStatus.effective ? ' · Recall on' : ' · Recall off'}
                        </span>
                        <button type="button" class="btn small" disabled={rebuilding} onClick={rebuildIndex}>
                          {rebuilding ? <span class="spinner" /> : <IconRefresh width={14} height={14} />} Rebuild
                        </button>
                      </div>
                    )}
                    {semHits && (
                      semHits.hits.length === 0 ? (
                        <div class="fhint" style={{ padding: '8px 16px 14px' }}>No indexed matches ({semHits.ms} ms).</div>
                      ) : (
                        semHits.hits.map((h, i) => (
                          <button key={`${h.ref}-${i}`} type="button" class="row" onClick={() => setOpen({ path: h.ref })}>
                            <IconFile width={18} height={18} class="dir-icon" />
                            <span class="label">
                              <span class="session-title">
                                {h.title ? `${h.ref} § ${h.title}` : h.ref}
                                <span class="mem-type t-user">{h.score.toFixed(2)}</span>
                              </span>
                              <span class="hint recall-hit-snippet">{h.text}</span>
                            </span>
                          </button>
                        ))
                      )
                    )}
                  </div>
                </>
              )}

              <div class="group-title">Index</div>
              <div class="group">
                {data.index ? (
                  <button class="row" onClick={() => setOpen({ path: 'MEMORY.md' })}>
                    <IconBrain width={18} height={18} class="dir-icon" />
                    <span class="label">
                      <span class="session-title">
                        MEMORY.md
                        <span class={`mem-type ${data.index.truncated ? 't-feedback' : 't-user'}`}>
                          {data.index.truncated ? 'truncated' : 'always loaded'}
                        </span>
                      </span>
                      <span class="hint">
                        {data.index.lines ?? 0} lines · {data.index.size} bytes
                        {isWorkspace ? ' · Re-injected automatically when edited' : ''}
                      </span>
                    </span>
                    <span class="session-meta">{relTime(data.index.mtime)}</span>
                  </button>
                ) : (
                  <button class="row" onClick={() => createFile('MEMORY.md', INDEX_TEMPLATE)}>
                    <IconPlus width={18} height={18} class="dir-icon" />
                    <span class="label">
                      Create MEMORY.md
                      <span class="hint">Compact index loaded into conversations automatically</span>
                    </span>
                  </button>
                )}
              </div>

              <label class="mem-search" style={{ marginTop: '18px' }}>
                <IconSearch width={16} height={16} />
                <input class="input" value={q} placeholder="Filter memory files" onInput={(e) => setQ((e.target as HTMLInputElement).value)} />
              </label>

              {otherFiles.length === 0 ? (
                <p class="fhint" style={{ padding: '14px 4px' }}>
                  {needle ? 'No matching files.' : 'No topic or journal files yet. The agent can write .md files under this folder or you can create one with New.'}
                </p>
              ) : (
                [...grouped.entries()].map(([dir, files]) => (
                  <section key={dir || '_root'}>
                    <div class="group-title temp-head">
                      <span class="mono-label">{dir ? `${dir}/` : 'Notes'}</span>
                    </div>
                    <div class="group">
                      {files.map((f) => (
                        <button key={f.path} class="row" onClick={() => setOpen({ path: f.path })}>
                          <IconFile width={18} height={18} class="dir-icon" />
                          <span class="label">
                            <span class="session-title">
                              {f.title || f.name}
                              {f.type && <span class={`mem-type t-${f.type}`}>{f.type}</span>}
                            </span>
                            <span class="hint">
                              {f.description || (f.title ? f.path : `${f.lines ?? 0} lines`)}
                            </span>
                          </span>
                          <span class="session-meta">{relTime(f.mtime)}</span>
                        </button>
                      ))}
                    </div>
                  </section>
                ))
              )}

              <div style={{ height: '40px' }} />
            </>
          )}
        </div>
      </div>

      <AgentMemorySheet
        agentId={agentId}
        open={open}
        onClose={() => setOpen(null)}
        onChanged={load}
      />
    </div>
  )
}

export function AgentMemorySheet({ agentId, open, onClose, onChanged }: {
  agentId: string
  open: { path: string; startEdit?: boolean } | null
  onClose: () => void
  onChanged: () => void
}) {
  const [text, setText] = useState<string | null>(null)
  const [orig, setOrig] = useState('')
  const [tab, setTab] = useState<'preview' | 'edit'>('preview')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    setText(null)
    if (!open) return
    setTab(open.startEdit ? 'edit' : 'preview')
    api.agentMemoryFile(agentId, open.path)
      .then((r) => { setText(r.content); setOrig(r.content) })
      .catch((e) => { toastError(e); onClose() })
  }, [agentId, open?.path])

  const close = async () => {
    if (text !== null && text !== orig && !(await confirmDialog({ title: 'Discard changes?', confirm: 'Discard', danger: true }))) return
    onClose()
  }

  const save = async () => {
    if (!open || text === null) return
    setSaving(true)
    try {
      const r = await api.putAgentMemoryFile(agentId, open.path, text)
      setOrig(r.content)
      toast('Saved')
      onChanged()
    } catch (e) { toastError(e) } finally { setSaving(false) }
  }

  const remove = async () => {
    if (!open || !(await confirmDialog({ title: 'Delete this memory file?', body: open.path, confirm: 'Delete', danger: true }))) return
    try {
      await api.deleteAgentMemoryFile(agentId, open.path)
      onClose()
      onChanged()
    } catch (e) { toastError(e) }
  }

  return (
    <Sheet open={!!open} onClose={close}
      title={<span class="mono-label">{open?.path}</span>}
      actions={<button class="icon-btn" aria-label="Delete" onClick={remove}><IconTrash width={18} height={18} /></button>}>
      {text === null ? <div class="skeleton" style={{ height: '300px' }} /> : (
        <>
          <div style={{ marginBottom: '12px' }}>
            <Segmented value={tab} onChange={(v) => setTab(v as 'preview' | 'edit')}
              options={[{ value: 'preview', label: 'Preview' }, { value: 'edit', label: 'Edit' }]} />
          </div>
          {tab === 'preview' ? (
            <div class="mem-preview md" dangerouslySetInnerHTML={{ __html: renderMarkdown(text || '_Empty file_') }} />
          ) : (
            <textarea class="textarea mono config-editor" rows={16} spellcheck={false} value={text}
              onInput={(e) => setText((e.target as HTMLTextAreaElement).value)} />
          )}
          <div style={{ display: 'flex', gap: '10px', marginTop: '12px' }}>
            <button class="btn small" disabled={text === orig} onClick={() => setText(orig)}>Revert</button>
            <button class="btn small primary" disabled={saving || text === orig} onClick={save}>
              {saving ? <span class="spinner" /> : 'Save'}
            </button>
          </div>
        </>
      )}
    </Sheet>
  )
}
