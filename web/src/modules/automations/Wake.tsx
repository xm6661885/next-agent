// Wake tasks: list card, create/edit form and detail page. A wake starts a new Claude agent session with a stored prompt.

import { useEffect, useRef, useState } from 'preact/hooks'
import { BackButton, Segmented, Switch, TopBar, useScrolled } from '../../components/ui'
import { IconAlarm } from '../../components/icons'
import { ApiError, api, request } from '../../lib/api'
import { back, navigate } from '../../lib/router'
import { automationsVersion, toast, toastError } from '../../lib/store'
import type { Agent } from '../../lib/types'
import { autoApi, type Run, type Task, type TaskPayload, type WakeInfo } from './api'
import { describeCron, describeInterval, fmtDateTime, relWhen, runOutcome, taskOutcome } from './format'
import { MenuSheet, OutcomeBadge, attempt, deleteTask } from './ui'
import { IconMore } from '../../components/icons'

const val = (e: Event) => (e.target as HTMLInputElement).value
const pad = (n: number) => String(n).padStart(2, '0')
const localInput = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`
const CRON_PRESETS: [string, string][] = [['Every 5 min', '*/5 * * * *'], ['Daily 09:00', '0 9 * * *'], ['Weekdays 08:30', '30 8 * * 1-5']]

export const isWake = (t: Task) => t.action === 'wake'
export const wakeDone = (t: Task) => t.task_kind === 'one_off' && (t.one_off_state === 'completed' || t.one_off_state === 'cancelled' || t.one_off_state === 'failed')

export function wakeWhen(t: Task): string {
  if (t.task_kind === 'one_off') return 'Once'
  if (t.schedule_type === 'cron') return describeCron(t.schedule_value || '')
  if (t.schedule_type === 'interval') return describeInterval(t.schedule_value)
  return 'Manual'
}

interface MoreAgentRef { id: string; name: string; kind: string }

function sessionRoute(w: Pick<WakeInfo, 'module' | 'agent_id'>, sessionId: string) {
  return w.module === 'more_agents'
    ? ({ name: 'more-agent-chat', agentId: w.agent_id, sessionId } as const)
    : ({ name: 'chat', agentId: w.agent_id, sessionId } as const)
}

export function useAgentNames(): { agents: Agent[]; moreAgents: MoreAgentRef[]; name: (id: string, module?: string) => string } {
  const [agents, setAgents] = useState<Agent[]>([])
  const [moreAgents, setMoreAgents] = useState<MoreAgentRef[]>([])
  useEffect(() => {
    api.agents().then(setAgents).catch(() => {})
    request<MoreAgentRef[]>('GET', '/api/more-agents/agents').then(setMoreAgents).catch(() => {})
  }, [])
  return {
    agents,
    moreAgents,
    name: (id, module) => (module === 'more_agents' ? moreAgents.find((a) => a.id === id)?.name : agents.find((a) => a.id === id)?.name) || id,
  }
}

export function WakeCard({ t, i, agentName, onMenu, onToggle }: { t: Task; i: number; agentName: string; onMenu: () => void; onToggle: () => void }) {
  const w = t.wake
  const done = wakeDone(t)
  const oneOff = t.task_kind === 'one_off'
  const o = taskOutcome(t)
  const runs = (w?.max_runs ?? null) !== null ? `Runs ${t.run_count ?? 0}/${w!.max_runs}` : ''
  const next = t.enabled && !done && t.next_run_at ? `Next ${relWhen(t.next_run_at)}` : oneOff && !done && t.scheduled_at ? `At ${fmtDateTime(t.scheduled_at)}` : ''
  return (
    <div class={`auto-card rise ${(!oneOff && !t.enabled) || done ? 'off' : ''}`} style={{ '--i': Math.min(i, 8) }} role="button" tabIndex={0}
      onClick={() => navigate({ name: 'automation-task', taskId: String(t.id) })}
      onKeyDown={(e) => e.key === 'Enter' && navigate({ name: 'automation-task', taskId: String(t.id) })}
      onContextMenu={(e) => { e.preventDefault(); onMenu() }}>
      <div class="auto-card-top">
        <IconAlarm width={18} height={18} />
        <span class="auto-name">{t.description || t.name}</span>
        <OutcomeBadge o={o} />
        <button class="icon-btn auto-more" aria-label="Wake menu" onClick={(e) => { e.stopPropagation(); onMenu() }}><IconMore /></button>
      </div>
      <div class="auto-meta">
        <span>{wakeWhen(t)}</span>
        {next && <span class="auto-sep">{next}</span>}
        {w && <span class="auto-sep">{agentName}</span>}
        {runs && <span class="auto-sep">{runs}</span>}
        {w?.source_session_id && (
          <a class="auto-sep" href="#" onClick={(e) => { e.preventDefault(); e.stopPropagation(); navigate(sessionRoute(w, w.source_session_id!)) }}>Source session</a>
        )}
        {!oneOff && (
          <span class="auto-switch" onClick={(e) => e.stopPropagation()}>
            <Switch on={!!t.enabled} onChange={onToggle} label={`Enable ${t.description || t.name}`} />
          </span>
        )}
      </div>
    </div>
  )
}

function WakeForm({ task, onSaved }: { task?: Task; onSaved: (t: Task) => void }) {
  const w = task?.wake
  const sec = Number(task?.schedule_value) || 0
  const [title, setTitle] = useState(task?.description || '')
  const [kind, setKind] = useState<'one_off' | 'recurring'>(task?.task_kind || 'one_off')
  const [at, setAt] = useState(() => {
    if (task?.scheduled_at) return localInput(new Date(task.scheduled_at * 1000))
    const d = new Date(Date.now() + 3600e3); d.setMinutes(0, 0, 0); return localInput(d)
  })
  const [sched, setSched] = useState<'interval' | 'cron' | 'manual'>(task && task.task_kind === 'recurring' && ['interval', 'cron', 'manual'].includes(task.schedule_type) ? (task.schedule_type as 'interval') : 'interval')
  const [every, setEvery] = useState(sec && task?.schedule_type === 'interval' ? String(Math.max(1, Math.round(sec / 60))) : '60')
  const [cron, setCron] = useState(task?.schedule_type === 'cron' ? task.schedule_value || '' : '0 9 * * *')
  const [maxRuns, setMaxRuns] = useState(w?.max_runs ? String(w.max_runs) : '')
  const [until, setUntil] = useState(w?.until ? localInput(new Date(w.until * 1000)) : '')
  const [target, setTarget] = useState(w?.agent_id ? `${w.module || 'agents'}:${w.agent_id}` : '')
  const [prompt, setPrompt] = useState(w?.prompt || '')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const { agents, moreAgents } = useAgentNames()
  useEffect(() => {
    if (!target) {
      if (agents.length) setTarget(`agents:${agents[0].id}`)
      else if (moreAgents.length) setTarget(`more_agents:${moreAgents[0].id}`)
    }
  }, [agents, moreAgents])
  const editing = !!task
  const oneOff = kind === 'one_off'

  const submit = async () => {
    setError('')
    if (!title.trim()) return setError('Title is required')
    if (!target) return setError('Pick an agent')
    const sep = target.indexOf(':')
    const module = (sep > 0 ? target.slice(0, sep) : 'agents') as 'agents' | 'more_agents'
    const agentId = sep > 0 ? target.slice(sep + 1) : target
    if (!prompt.trim()) return setError('Prompt is required')
    if (oneOff && !at) return setError('Pick a date and time')
    if (!oneOff && sched === 'cron' && cron.trim().split(/\s+/).length !== 5) return setError('Cron needs five fields: minute hour day month weekday')
    if (!oneOff && sched === 'interval' && !(Number(every) > 0)) return setError('Interval must be greater than zero')
    const mr = maxRuns.trim() ? Math.floor(Number(maxRuns)) : null
    if (mr !== null && !(mr > 0)) return setError('Max runs must be a positive number')
    const un = !oneOff && until ? Math.floor(new Date(until).getTime() / 1000) : null
    const wake = { module, agent_id: agentId, prompt, max_runs: oneOff ? null : mr, until: un }
    const body: TaskPayload = { description: title.trim(), wake }
    if (oneOff) { body.one_off_trigger = 'scheduled'; body.scheduled_at_local = at } else {
      body.schedule_type = sched
      body.schedule_value = sched === 'cron' ? cron.trim() : sched === 'interval' ? String(Math.round(Number(every) * 60)) : null
    }
    setSaving(true)
    try {
      const t = editing ? await autoApi.edit(task!.id, body) : await autoApi.create({ ...body, action: 'wake', task_kind: kind, ...(oneOff ? {} : { enabled: true }) })
      toast('Saved'); onSaved(t)
    } catch (e) { setError(e instanceof Error ? e.message : String(e)) } finally { setSaving(false) }
  }

  const allTargets = new Set([...agents.map((a) => `agents:${a.id}`), ...moreAgents.map((a) => `more_agents:${a.id}`)])

  return (
    <>
      <div class="group">
        <label class="field"><span class="flabel">Title</span>
          <input class="input" value={title} maxLength={200} placeholder="Check the deploy" onInput={(e) => setTitle(val(e))} />
        </label>
        <label class="field"><span class="flabel">Agent</span>
          <select class="select" value={target} onChange={(e) => setTarget(val(e))}>
            {agents.length > 0 && <optgroup label="Claude Agents">{agents.map((a) => <option key={`agents:${a.id}`} value={`agents:${a.id}`}>{a.name}</option>)}</optgroup>}
            {moreAgents.length > 0 && <optgroup label="More Agents">{moreAgents.map((a) => <option key={`more_agents:${a.id}`} value={`more_agents:${a.id}`}>{a.name}</option>)}</optgroup>}
            {target && !allTargets.has(target) && <option value={target}>{target}</option>}
          </select>
          <span class="fhint">A new session of this agent is started on every wake.</span>
        </label>
      </div>
      <div class="group-title">When</div>
      <div class="group">
        {!editing && <div class="field"><Segmented value={kind} onChange={setKind} options={[{ value: 'one_off', label: 'Once' }, { value: 'recurring', label: 'Recurring' }]} /></div>}
        {oneOff ? (
          <label class="field"><span class="flabel">Date and time</span>
            <input class="input" type="datetime-local" value={at} onInput={(e) => setAt(val(e))} />
          </label>
        ) : <>
          <div class="field"><Segmented value={sched} onChange={setSched} options={[{ value: 'interval', label: 'Interval' }, { value: 'cron', label: 'Cron' }, { value: 'manual', label: 'Manual' }]} /></div>
          {sched === 'interval' && (
            <label class="field"><span class="flabel">Every (minutes)</span>
              <input class="input mono" type="number" min={1} value={every} onInput={(e) => setEvery(val(e))} />
            </label>
          )}
          {sched === 'cron' && (
            <div class="field"><span class="flabel">Cron expression</span>
              <input class="input mono" value={cron} placeholder="0 9 * * *" autocapitalize="off" spellcheck={false} onInput={(e) => setCron(val(e))} />
              <div class="auto-chips" style={{ marginTop: '8px' }}>
                {CRON_PRESETS.map(([l, v]) => <button key={v} type="button" class={`chip ${cron.trim() === v ? 'pink' : ''}`} onClick={() => setCron(v)}>{l}</button>)}
              </div>
              <span class="fhint">{describeCron(cron)}</span>
            </div>
          )}
          {sched === 'manual' && <div class="row"><span class="label hint">Wakes only when you press Run now.</span></div>}
          <label class="field"><span class="flabel">Max runs (optional)</span>
            <input class="input mono" type="number" min={1} value={maxRuns} placeholder="Unlimited" onInput={(e) => setMaxRuns(val(e))} />
          </label>
          <label class="field"><span class="flabel">Until (optional)</span>
            <input class="input" type="datetime-local" value={until} onInput={(e) => setUntil(val(e))} />
            <span class="fhint">The wake stops repeating after this time.</span>
          </label>
        </>}
      </div>
      <div class="group-title">Prompt</div>
      <div class="group">
        <label class="field">
          <textarea class="input" rows={12} value={prompt} placeholder="Everything the new session needs: it has no memory of this conversation." onInput={(e) => setPrompt(val(e))} />
          <span class="fhint">Sent as the first message of the woken session.</span>
        </label>
      </div>
      {error && <p class="fhint err auto-error" role="alert">{error}</p>}
      <button class="btn primary block" style={{ marginTop: '14px' }} disabled={saving} onClick={submit}>{saving ? <span class="spinner" /> : editing ? 'Save changes' : 'Create wake'}</button>
    </>
  )
}

export function WakeCreate() {
  const { scrolled, onScroll, ref } = useScrolled()
  return (
    <div class="page wide-page">
      <TopBar scrolled={scrolled} left={<BackButton label="Back" onClick={() => back({ name: 'automations' })} />}><span class="topbar-center">New wake</span></TopBar>
      <div class="page-scroll" ref={ref} onScroll={onScroll}>
        <div class="container settings">
          <WakeForm onSaved={(t) => navigate({ name: 'automation-task', taskId: String(t.id) }, { replace: true })} />
        </div>
      </div>
    </div>
  )
}

export function WakePage({ id }: { id: string }) {
  const { scrolled, onScroll, ref } = useScrolled()
  const [t, setT] = useState<Task | null>(null)
  const [missing, setMissing] = useState(false)
  const [runs, setRuns] = useState<Run[]>([])
  const [menu, setMenu] = useState(false)
  const timer = useRef<number>()
  const { name } = useAgentNames()
  useEffect(() => {
    clearTimeout(timer.current)
    timer.current = window.setTimeout(async () => {
      try {
        const task = await autoApi.task(id)
        setT(task)
        setRuns(await autoApi.taskRuns(task.id, 0, 30))
      } catch (e) { if (e instanceof ApiError && e.status === 404) setMissing(true); else toastError(e) }
    }, t ? 300 : 0)
    return () => clearTimeout(timer.current)
  }, [id, automationsVersion.value])

  if (missing) return <div class="page"><TopBar left={<BackButton label="Automations" onClick={() => back({ name: 'automations' })} />} /><div class="page-scroll"><div class="container"><div class="empty"><h3>Wake not found</h3></div></div></div></div>
  const oneOff = t?.task_kind === 'one_off'
  const run = async () => { if (t && await attempt(() => (oneOff && t.one_off_state === 'pending' ? autoApi.start(t.id) : oneOff ? autoApi.runAgain(t.id) : autoApi.run(t.id)), 'Started')) setT(null) }
  const open = (r: Run) => {
    if (r.session_id && t?.wake) navigate(sessionRoute(t.wake, r.session_id))
  }
  return (
    <div class="page">
      <TopBar scrolled={scrolled} left={<BackButton label="Automations" onClick={() => back({ name: 'automations' })} />}
        right={t && <div class="topbar-actions"><button class="icon-btn" aria-label="Wake menu" onClick={() => setMenu(true)}><IconMore /></button></div>}>
        {scrolled && t && <span class="fade-in">{t.description || t.name}</span>}
      </TopBar>
      <div class="page-scroll" ref={ref} onScroll={onScroll}>
        <div class="container settings">
          {!t ? <div class="skeleton" style={{ height: '160px', borderRadius: '20px' }} /> : <>
            <div class="auto-head rise">
              <div style={{ flex: 1, minWidth: 0 }}>
                <h1 class="large-title auto-title">{t.description || t.name}</h1>
                <div class="auto-meta">
                  <OutcomeBadge o={taskOutcome(t)} />
                  <span>{wakeWhen(t)}</span>
                  <span class="auto-sep">{name(t.wake?.agent_id || '', t.wake?.module)}</span>
                  {t.wake?.max_runs ? <span class="auto-sep">Runs {t.run_count ?? runs.length}/{t.wake.max_runs}</span> : null}
                </div>
              </div>
              {!oneOff && <Switch on={!!t.enabled} onChange={(v) => attempt(() => autoApi.setEnabled(t.id, v))} label="Enabled" />}
            </div>
            <div class="auto-actions rise" style={{ '--i': 1 }}>
              <button class="btn primary" onClick={run}>Run now</button>
              {oneOff && t.one_off_state === 'pending' && <button class="btn" onClick={() => attempt(() => autoApi.cancel(t.id), 'Cancelled')}>Cancel</button>}
              {t.wake?.source_session_id && <button class="btn" onClick={() => navigate(sessionRoute(t.wake!, t.wake!.source_session_id!))}>Source session</button>}
            </div>
            {t.next_run_at && t.enabled && !wakeDone(t) && <p class="fhint" style={{ padding: '0 4px' }}>Next wake {fmtDateTime(t.next_run_at)} ({relWhen(t.next_run_at)})</p>}

            <div class="group-title">Edit</div>
            <WakeForm key={t.updated_at} task={t} onSaved={(n) => setT(n)} />

            <div class="group-title">Run history</div>
            {runs.length === 0 ? <p class="fhint" style={{ margin: '0 4px' }}>No runs yet.</p> : (
              <div class="group">
                {runs.map((r) => (
                  <button key={r.id} class="row press auto-run" disabled={!r.session_id} onClick={() => open(r)}>
                    <span class="label">{fmtDateTime(r.started_at)}<span class="hint">{r.session_id ? 'Open session' : 'No session'}{r.trigger === 'manual' ? ' · Manual' : ''}</span></span>
                    <OutcomeBadge o={runOutcome(r)} />
                  </button>
                ))}
              </div>
            )}
          </>}
        </div>
      </div>
      <MenuSheet open={menu} title={t?.description} onClose={() => setMenu(false)} items={t ? [
        { label: 'Delete', danger: true, onClick: async () => { if (await deleteTask(t)) back({ name: 'automations' }) } },
      ] : []} />
    </div>
  )
}
