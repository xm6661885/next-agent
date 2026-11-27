// Create or edit Antigravity, Codex, ACP (TCP), or ACP (stdio) agents via unified /api/agents endpoints.

import { useEffect, useRef, useState } from 'preact/hooks'
import { api } from '../../lib/api'
import { agentsVersion, toast, toastError } from '../../lib/store'
import { back, navigate } from '../../lib/router'
import { Avatar, CRAB_COLORS, Crab, Spark } from '../../components/crab'
import { BackButton, SecretInput, Segmented, Switch, TopBar, confirmDialog, useScrolled } from '../../components/ui'
import { IconBolt, IconBrain, IconRefresh, IconTrash } from '../../components/icons'
import { ModelPicker } from '../../components/ModelPicker'
import { EffortSlider } from '../../components/EffortSlider'
import { DirPicker } from '../../components/DirPicker'
import { ChannelsBlock } from '../channels/ChannelsBlock'
import { relTime } from '../../lib/util'
import type { Agent, AgentKind, AgentModes, AgentOptions, CodexModel, ConfigForm, ConfigOption, RecallStatus } from '../../lib/types'

const BLANK_ANTIGRAVITY: Partial<Agent> = {
  kind: 'antigravity', name: '', avatar: 'crab:blue', description: '', group: '',
  command: 'agy', args: [], env: {}, cwd: '~', process_per_session: true, sandbox: false,
  dangerously_skip_permissions: false, add_dirs: [], system_prompt: '', memory_mode: 'off', recall: false,
  config_defaults: {}, mode_default: '', mcp_servers: {}, builtin_mcp: {}, reachable: false, timestamp: false,
}
const BLANK_ACP: Partial<Agent> = {
  kind: 'acp', name: '', avatar: 'crab:blue', description: '', group: '',
  host: '', port: 8788, token: '', cwd: '/', system_prompt: '',
  config_defaults: {}, mode_default: '', mcp_servers: {}, builtin_mcp: {}, reachable: false, timestamp: false,
}
const BLANK_ACP_STDIO: Partial<Agent> = {
  kind: 'acp_stdio', name: '', avatar: 'crab:blue', description: '', group: '',
  command: '', args: [], env: {}, cwd: '~', add_dirs: [], system_prompt: '', memory_mode: 'off', recall: false,
  config_defaults: {}, mode_default: '', mcp_servers: {}, builtin_mcp: {}, reachable: false, timestamp: false,
}
const BLANK_CODEX: Partial<Agent> = {
  kind: 'codex', name: '', avatar: 'crab:blue', description: '', group: '',
  command: 'codex', args: [], env: {}, cwd: '~', model: '', effort: '',
  mode: 'full-access', instructions: '', memory_mode: 'off', recall: false, reachable: false, timestamp: false, builtin_tools: false,
}

function blankFor(kind: AgentKind): Partial<Agent> {
  if (kind === 'antigravity') return { ...BLANK_ANTIGRAVITY }
  if (kind === 'codex') return { ...BLANK_CODEX }
  if (kind === 'acp_stdio') return { ...BLANK_ACP_STDIO }
  return { ...BLANK_ACP }
}

export function AdapterAgentSettings({ agentId, initialKind }: { agentId?: string; initialKind?: AgentKind }) {
  const isNew = !agentId
  const { scrolled, onScroll, ref } = useScrolled()
  const [a, setA] = useState<Partial<Agent> | null>(null)
  const [orig, setOrig] = useState('')
  const [groups, setGroups] = useState<string[]>([])
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [tested, setTested] = useState<{ ok: boolean; error?: string; config_options?: ConfigOption[]; modes?: AgentModes | null; updated_at?: string | null; info?: Agent['info']; models?: CodexModel[] } | null>(null)
  const [cachedOpts, setCachedOpts] = useState<AgentOptions>({ config_options: [], modes: null, updated_at: null })
  const [refreshing, setRefreshing] = useState(false)
  const [refreshErr, setRefreshErr] = useState('')
  const [models, setModels] = useState<CodexModel[]>([])
  const [dirPicker, setDirPicker] = useState(false)
  const [form, setForm] = useState<ConfigForm | null>(null)
  const [recallStatus, setRecallStatus] = useState<RecallStatus | null>(null)
  const [rebuilding, setRebuilding] = useState(false)
  const [mcpJson, setMcpJson] = useState('{}')
  const [mcpErr, setMcpErr] = useState('')
  const [agentsMd, setAgentsMd] = useState<{ content: string; path: string; exists: boolean } | null>(null)
  const [mdDirty, setMdDirty] = useState(false)
  const fileRef = useRef<HTMLInputElement>(null)

  useEffect(() => { api.config().then(setForm).catch(() => {}) }, [])
  useEffect(() => {
    if (!isNew && agentId && a?.memory_mode === 'workspace') {
      api.agentRecall(agentId).then(setRecallStatus).catch(() => setRecallStatus(null))
    } else {
      setRecallStatus(null)
    }
  }, [agentId, a?.memory_mode])

  const rebuildRecall = async () => {
    if (!agentId) return
    setRebuilding(true)
    try {
      const r = await api.rebuildAgentRecall(agentId)
      toast(`Indexed ${r.chunks} chunks`)
      api.agentRecall(agentId).then(setRecallStatus).catch(() => {})
    } catch (e) { toastError(e) } finally { setRebuilding(false) }
  }

  useEffect(() => {
    setTested(null)
    setCachedOpts({ config_options: [], modes: null, updated_at: null })
    setRefreshErr('')
    setAgentsMd(null)
    setMdDirty(false)
    if (!isNew) {
      api.agent(agentId!).then((x) => {
        setA(x)
        setOrig(JSON.stringify(x))
        if (x.kind === 'acp' || x.kind === 'acp_stdio' || x.kind === 'antigravity') {
          setMcpJson(JSON.stringify(x.mcp_servers || {}, null, 2))
          setMcpErr('')
          api.agentOptions(agentId!).then(setCachedOpts).catch(() => {})
        }
        if (x.kind === 'codex') api.agentModels(agentId!).then(setModels).catch(() => {})
        if (x.kind === 'codex' || x.kind === 'antigravity') {
          api.getAgentsMd(agentId!).then(setAgentsMd).catch(() => setAgentsMd(null))
        }
      }).catch(toastError)
    } else {
      const k = initialKind && initialKind !== 'claude' ? initialKind : 'antigravity'
      setA(blankFor(k))
      setMcpJson('{}')
      setMcpErr('')
    }
    api.groups().then((g) => setGroups(g.groups)).catch(() => {})
  }, [agentId, initialKind])

  if (!a) return (
    <div class="page">
      <TopBar left={<BackButton onClick={() => back()} />} title="Agent" />
      <div class="container"><div class="skeleton" style={{ height: '300px', marginTop: '20px', borderRadius: '20px' }} /></div>
    </div>
  )
  const set = (k: string, v: any) => setA({ ...a, [k]: v })
  const onMcpInput = (v: string) => {
    setMcpJson(v)
    try {
      const parsed = v.trim() ? JSON.parse(v) : {}
      if (typeof parsed !== 'object' || Array.isArray(parsed) || parsed === null) throw new Error('Must be a JSON object')
      setMcpErr('')
    } catch (e: any) {
      setMcpErr(e.message)
    }
  }
  const kind = (a.kind || 'antigravity') as AgentKind
  const isAcpLike = kind === 'acp' || kind === 'acp_stdio' || kind === 'antigravity'
  const isAntigravity = kind === 'antigravity'
  const isStdio = kind === 'acp_stdio' || kind === 'antigravity'
  const isTcpAcp = kind === 'acp'
  const isCodex = kind === 'codex'
  const supportsAgentsMd = isAntigravity || isCodex
  const cwdChanged = !isNew && !!orig && (() => {
    try { return (JSON.parse(orig).cwd || '') !== (a.cwd || '') } catch { return false }
  })()

  const mcpDirty = isAcpLike && (() => {
    try { return JSON.stringify(JSON.parse(mcpJson.trim() || '{}')) !== JSON.stringify((JSON.parse(orig || '{}') as any).mcp_servers || {}) } catch { return true }
  })()
  const dirty = isNew || JSON.stringify(a) !== orig || mcpDirty || mdDirty

  const save = async () => {
    if (!a.name?.trim()) return toast('Give the agent a name', 'error')
    if (isTcpAcp && (!a.host?.trim() || !a.port)) return toast('Host and port are required', 'error')
    if (isStdio && !a.command?.trim()) return toast('Command is required', 'error')
    if (isAcpLike && mcpErr) return toast('Fix the MCP servers JSON first', 'error')
    const body: any = { ...a }
    if (isAcpLike) body.mcp_servers = mcpJson.trim() ? JSON.parse(mcpJson) : {}
    delete body.status; delete body.info; delete body.capabilities; delete body.recent; delete body.effective
    setSaving(true)
    try {
      const saved = isNew ? await api.createAgent(body) : await api.updateAgent(agentId!, body)
      if (!isNew && supportsAgentsMd && mdDirty && agentsMd && !cwdChanged) {
        await api.putAgentsMd(saved.id, agentsMd.content)
      }
      agentsVersion.value++
      toast(isNew ? 'Agent added' : 'Saved')
      if (isNew) navigate({ name: 'agent', agentId: saved.id }, { replace: true })
      else {
        setA(saved); setOrig(JSON.stringify(saved)); setMdDirty(false)
        if (saved.kind === 'acp' || saved.kind === 'acp_stdio' || saved.kind === 'antigravity') {
          setMcpJson(JSON.stringify(saved.mcp_servers || {}, null, 2))
        }
        if (saved.kind === 'codex' || saved.kind === 'antigravity') {
          api.getAgentsMd(saved.id).then(setAgentsMd).catch(() => {})
        }
      }
    } catch (e) { toastError(e) } finally { setSaving(false) }
  }

  const connDirty = (() => {
    if (isNew || !orig) return isNew
    try {
      const o = JSON.parse(orig) as any
      if (isTcpAcp) return a.host !== o.host || a.port !== o.port || (a.token || '') !== (o.token || '') || a.cwd !== o.cwd
      if (isStdio) {
        return a.command !== o.command
          || JSON.stringify(a.args || []) !== JSON.stringify(o.args || [])
          || JSON.stringify(a.env || {}) !== JSON.stringify(o.env || {})
          || a.cwd !== o.cwd
          || !!a.process_per_session !== !!o.process_per_session
          || !!a.sandbox !== !!o.sandbox
          || !!a.dangerously_skip_permissions !== !!o.dangerously_skip_permissions
      }
    } catch { return true }
    return false
  })()

  const test = async () => {
    if (isNew || dirty) return toast('Save first, then test the connection', 'error')
    setTesting(true); setTested(null)
    try {
      const result = await api.testAgent(agentId!)
      setTested(result)
      if (result.models) setModels(result.models)
      if (result.ok && isAcpLike) {
        setCachedOpts({ config_options: result.config_options || [], modes: result.modes ?? null, updated_at: result.updated_at ?? null })
        setRefreshErr('')
      }
    } catch (e) { toastError(e) } finally { setTesting(false) }
  }

  const refreshOptions = async () => {
    if (isNew) return toast('Save the agent first, then refresh options', 'error')
    if (connDirty) return toast('Save connection settings first, then refresh options', 'error')
    setRefreshing(true); setRefreshErr('')
    try {
      const result = await api.refreshAgentOptions(agentId!)
      if (result.ok) {
        setCachedOpts({ config_options: result.config_options || [], modes: result.modes ?? null, updated_at: result.updated_at ?? null })
        toast('Options refreshed')
      } else {
        const msg = result.error || 'Failed to fetch options'
        setRefreshErr(msg)
        toast(msg, 'error')
      }
    } catch (e) { toastError(e) } finally { setRefreshing(false) }
  }

  const remove = async () => {
    if (!await confirmDialog({ title: `Delete ${a.name}?`, body: 'The agent and its conversation list are removed from next-agent.', confirm: 'Delete agent', danger: true })) return
    try { await api.deleteAgent(agentId!); agentsVersion.value++; toast('Agent deleted'); navigate({ name: 'home' }, { replace: true }) } catch (e) { toastError(e) }
  }

  const onAvatarFile = async (e: Event) => {
    const f = (e.target as HTMLInputElement).files?.[0]
    ;(e.target as HTMLInputElement).value = ''
    if (!f) return
    if (isNew) return toast('Save the agent first, then upload a picture', 'error')
    try { const saved = await api.uploadAvatar(agentId!, f); setA({ ...a, avatar: saved.avatar, order: saved.order }); toast('Avatar updated') } catch (err) { toastError(err) }
  }

  const options = cachedOpts.config_options || []
  const cachedModes = cachedOpts.modes
  const currentModel = isCodex ? models.find((m) => m.id === a.model) : null
  const currentEffort = a.effort || currentModel?.defaultReasoningEffort || ''

  const envText = Object.entries(a.env || {}).map(([k, v]) => `${k}=${v}`).join('\n')
  const setEnvText = (raw: string) => {
    const env: Record<string, string> = {}
    for (const l of raw.split('\n')) {
      const [k, ...v] = l.split('=')
      if (k.trim()) env[k.trim()] = v.join('=')
    }
    set('env', env)
  }

  const agentsMdField = supportsAgentsMd && (
    <div class="field"><span class="flabel">AGENTS.md</span>
      <span class="fhint">
        {isCodex
          ? 'Edits AGENTS.md in the working directory, read automatically by Codex CLI.'
          : 'Edits AGENTS.md in the working directory, read automatically by Antigravity CLI.'}
      </span>
      {isNew ? (
        <span class="fhint">You can edit AGENTS.md after creating the agent.</span>
      ) : agentsMd && !cwdChanged ? (
        <>
          <textarea class="textarea mono md-editor" rows={10} value={agentsMd.content} spellcheck={false}
            placeholder="# Instructions for this agent"
            onInput={(e) => { setAgentsMd({ ...agentsMd, content: (e.target as HTMLTextAreaElement).value }); setMdDirty(true) }} />
          <span class="fhint mono-hint">{agentsMd.path}{agentsMd.exists ? '' : ' (will be created)'}</span>
        </>
      ) : cwdChanged ? (
        <span class="fhint">Save to switch working directory, then edit AGENTS.md here.</span>
      ) : null}
    </div>
  )

  return (
    <div class="page">
      <TopBar scrolled={scrolled} left={<BackButton label={isNew ? 'Cancel' : 'Back'} onClick={() => back()} />}
        right={<button class="btn primary small" disabled={saving || !dirty} onClick={save}>{saving ? <span class="spinner" /> : isNew ? 'Add' : 'Save'}</button>}>
        <span class="topbar-center">{isNew ? 'New agent' : 'Agent settings'}</span>
      </TopBar>
      <div class="page-scroll" ref={ref} onScroll={onScroll}>
        <div class="container settings">
          <div class="avatar-editor rise">
            <Avatar agent={{ id: agentId || 'new', avatar: a.avatar || 'crab:blue', order: a.order || 0 }} size={92} />
            <div class="crab-swatches">
              {Object.entries(CRAB_COLORS).map(([k, c]) => (
                <button key={k} type="button" class={`swatch ${a.avatar === `crab:${k}` ? 'on' : ''}`} style={{ background: c.bg }} aria-label={`${k} crab`} onClick={() => set('avatar', `crab:${k}`)}>
                  <Crab color={c.body} />
                </button>
              ))}
              <button type="button" class={`swatch upload ${a.avatar === 'file' ? 'on' : ''}`} onClick={() => fileRef.current?.click()}>Photo</button>
              <input ref={fileRef} type="file" accept="image/png,image/jpeg,image/webp,image/gif" hidden onChange={onAvatarFile} />
            </div>
          </div>

          {isNew && (
            <div class="group">
              <div class="field">
                <span class="flabel">Agent type</span>
                <div class="chips" role="radiogroup">
                  {([
                    ['claude', 'Claude'],
                    ['antigravity', 'Antigravity'],
                    ['codex', 'Codex'],
                    ['acp', 'ACP (TCP)'],
                    ['acp_stdio', 'ACP (stdio)'],
                  ] as const).map(([k, label]) => (
                    <button key={k} type="button" role="radio" aria-checked={kind === k} class={`chip ${kind === k ? 'pink' : ''}`}
                      onClick={() => {
                        if (k === 'claude') navigate({ name: 'new-agent', kind: 'claude' }, { replace: true })
                        else setA({ ...blankFor(k), name: a.name, description: a.description, group: a.group })
                      }}>{label}</button>
                  ))}
                </div>
              </div>
            </div>
          )}

          <div class="group-title">Identity</div>
          <div class="group">
            <label class="field"><span class="flabel">Name</span>
              <input class="input" value={a.name} placeholder={isAntigravity ? 'Antigravity' : 'Agent name'} onInput={(e) => set('name', (e.target as HTMLInputElement).value)} />
            </label>
            {isNew && <label class="field"><span class="flabel">ID</span>
              <input class="input mono" value={a.id || ''} autocapitalize="off" spellcheck={false} maxLength={40} placeholder="derived from name"
                onInput={(e) => set('id', (e.target as HTMLInputElement).value.toLowerCase())} />
              <span class="fhint">Lowercase letters, digits and -. It can't be changed later.</span>
            </label>}
            <label class="field"><span class="flabel">Description</span>
              <input class="input" value={a.description} placeholder="What this agent is for" onInput={(e) => set('description', (e.target as HTMLInputElement).value)} />
            </label>
            {groups.length > 0 && <div class="field"><span class="flabel">Group</span>
              <div class="chips" role="radiogroup">
                {['', ...groups].map((g) => (
                  <button key={g || '_none'} type="button" role="radio" aria-checked={(a.group || '') === g}
                    class={`chip ${(a.group || '') === g ? 'pink' : ''}`} onClick={() => set('group', g)}>{g || 'None'}</button>
                ))}
              </div>
              <span class="fhint">Manage groups from the tag button on Home.</span>
            </div>}
          </div>

          {isTcpAcp && (
            <>
              <div class="group-title">Endpoint</div>
              <div class="group">
                <div class="field-row">
                  <label class="field" style={{ flex: 2 }}><span class="flabel">Host</span>
                    <input class="input mono" value={a.host} placeholder="mi-10 or 100.64.0.2" autocapitalize="off" spellcheck={false} onInput={(e) => set('host', (e.target as HTMLInputElement).value.trim())} />
                  </label>
                  <label class="field" style={{ flex: 1 }}><span class="flabel">Port</span>
                    <input class="input mono" type="number" min={1} max={65535} value={a.port} onInput={(e) => set('port', Number((e.target as HTMLInputElement).value))} />
                  </label>
                </div>
                <label class="field"><span class="flabel">Token</span>
                  <SecretInput value={a.token || ''} placeholder="Optional" label="token" onInput={(v) => set('token', v)} />
                  <span class="fhint">Sent as the first line, AUTH &lt;token&gt;, when the connection opens.</span>
                </label>
                <label class="field"><span class="flabel">Working directory on the agent</span>
                  <input class="input mono" value={a.cwd} placeholder="/" autocapitalize="off" spellcheck={false} onInput={(e) => set('cwd', (e.target as HTMLInputElement).value)} />
                </label>
                {!isNew && (
                  <div class="field">
                    <button type="button" class="btn small" disabled={testing} onClick={test}>{testing ? <Spark size={16} /> : <IconBolt width={16} height={16} />} Test connection</button>
                    {tested && <span class={`fhint ${tested.ok ? '' : 'err'}`}>{tested.ok ? `Connected: ${tested.info?.title || tested.info?.name || 'agent'}${tested.info?.version ? ` ${tested.info.version}` : ''}` : tested.error}</span>}
                  </div>
                )}
              </div>
            </>
          )}

          {isStdio && (
            <>
              <div class="group-title">{isAntigravity ? 'Antigravity CLI' : 'Command'}</div>
              <div class="group">
                <label class="field"><span class="flabel">Command</span>
                  <input class="input mono" value={a.command} placeholder={isAntigravity ? 'agy' : 'command'} autocapitalize="off" spellcheck={false} onInput={(e) => set('command', (e.target as HTMLInputElement).value)} />
                  {isAntigravity && <span class="fhint">Defaults to agy. Set HTTP_PROXY / HTTPS_PROXY in Environment below if a proxy is required.</span>}
                </label>
                {isAntigravity && (
                  <>
                    <div class="row">
                      <span class="label">Process per session<span class="hint">Passes --process-per-session to agy acp (required for custom and built-in MCP servers).</span></span>
                      <Switch on={a.process_per_session !== false} onChange={(v) => set('process_per_session', v)} label="Process per session" />
                    </div>
                    <div class="row">
                      <span class="label">Terminal sandbox<span class="hint">Passes --sandbox to run with terminal restrictions enabled.</span></span>
                      <Switch on={!!a.sandbox} onChange={(v) => set('sandbox', v)} label="Terminal sandbox" />
                    </div>
                    <div class="row">
                      <span class="label">Skip permission prompts<span class="hint">Passes --dangerously-skip-permissions to auto-approve tool calls.</span></span>
                      <Switch on={!!a.dangerously_skip_permissions} onChange={(v) => set('dangerously_skip_permissions', v)} label="Skip permission prompts" />
                    </div>
                  </>
                )}
                <label class="field"><span class="flabel">{isAntigravity ? 'Extra arguments' : 'Arguments'}</span>
                  <input class="input mono" value={(a.args || []).join(' ')} placeholder={isAntigravity ? 'Optional extra flags for agy acp' : 'acp --stdio'}
                    autocapitalize="off" spellcheck={false} onInput={(e) => set('args', (e.target as HTMLInputElement).value.split(' ').filter(Boolean))} />
                  <span class="fhint">{isAntigravity ? 'Appended after agy acp.' : 'Separate with spaces.'}</span>
                </label>
                <label class="field"><span class="flabel">Environment</span>
                  <textarea class="input mono" rows={4} value={envText} placeholder={'HTTP_PROXY=http://127.0.0.1:7890\nHTTPS_PROXY=http://127.0.0.1:7890'}
                    autocapitalize="off" spellcheck={false} onInput={(e) => setEnvText((e.target as HTMLTextAreaElement).value)} />
                </label>
                <div class="field"><span class="flabel">Working directory</span>
                  <div class="field-row" style={{ alignItems: 'center', gap: '8px' }}>
                    <input class="input mono" value={a.cwd} placeholder="~" style={{ flex: 1 }} autocapitalize="off" spellcheck={false} onInput={(e) => set('cwd', (e.target as HTMLInputElement).value)} />
                    <button type="button" class="btn small" style={{ flex: 'none' }} onClick={() => setDirPicker(true)}>Browse</button>
                  </div>
                </div>
                <label class="field"><span class="flabel">Additional directories</span>
                  <textarea class="input mono" rows={2} value={(a.add_dirs || []).join('\n')} placeholder="/path/to/extra-dir (one per line)"
                    autocapitalize="off" spellcheck={false} onInput={(e) => set('add_dirs', (e.target as HTMLTextAreaElement).value.split('\n').map((x) => x.trim()).filter(Boolean))} />
                </label>
                {!isNew && (
                  <div class="field">
                    <button type="button" class="btn small" disabled={testing} onClick={test}>{testing ? <Spark size={16} /> : <IconBolt width={16} height={16} />} Test connection</button>
                    {tested && <span class={`fhint ${tested.ok ? '' : 'err'}`}>{tested.ok ? `Connected: ${tested.info?.title || tested.info?.name || 'agent'}${tested.info?.version ? ` ${tested.info.version}` : ''}` : tested.error}</span>}
                  </div>
                )}
              </div>
            </>
          )}

          {isAcpLike && (
            <>
              <div class="group-title">Instructions</div>
              <div class="group">
                {agentsMdField}
                <label class="field"><span class="flabel">System prompt</span>
                  <textarea class="input" rows={4} value={a.system_prompt || ''} placeholder="Optional system instructions for this agent"
                    onInput={(e) => set('system_prompt', (e.target as HTMLTextAreaElement).value)} />
                </label>
              </div>
            </>
          )}

          {isAcpLike && !isNew && (() => {
            const defaults = a.config_defaults || {}
            const optionIds = new Set(options.map((o) => o.id))
            const extraDefaults = Object.entries(defaults).filter(([k]) => !optionIds.has(k))
            const hasModeOption = options.some((o) => o.category === 'mode')
            const availModes = cachedModes?.availableModes || []
            const modeDefault = a.mode_default || ''
            const showModes = !hasModeOption && (availModes.length > 1 || !!modeDefault)
            const hasContent = showModes || options.length > 0 || extraDefaults.length > 0
            return (
              <>
                <div class="group-title" style={{ display: 'flex', alignItems: 'center' }}>
                  <span style={{ flex: 1 }}>Defaults for new chats</span>
                  <button type="button" class="btn small ghost" style={{ textTransform: 'none', letterSpacing: 'normal' }}
                    disabled={refreshing || testing} onClick={refreshOptions}>
                    {refreshing ? <span class="spinner" /> : <IconRefresh width={14} height={14} />} Refresh
                  </button>
                </div>
                <div class="group">
                  {refreshErr && <div class="field"><span class="fhint err">{refreshErr}</span></div>}
                  {showModes && (
                    <div class="field"><span class="flabel">Mode</span>
                      <div class="chips">
                        <button key="__agent_default__" type="button" class={`chip ${!modeDefault ? 'pink' : ''}`}
                          onClick={() => set('mode_default', '')}>Agent default</button>
                        {availModes.map((m) => (
                          <button key={m.id} type="button" title={m.description} class={`chip ${modeDefault === m.id ? 'pink' : ''}`}
                            onClick={() => set('mode_default', m.id)}>{m.name}</button>
                        ))}
                        {modeDefault && !availModes.some((m) => m.id === modeDefault) && (
                          <button key="__stale_mode__" type="button" class="chip pink"
                            onClick={() => set('mode_default', '')}>{modeDefault} (unavailable) ×</button>
                        )}
                      </div>
                    </div>
                  )}
                  {options.map((o) => {
                    const hasVal = Object.prototype.hasOwnProperty.call(defaults, o.id)
                    const curVal = hasVal ? defaults[o.id] : undefined
                    const optsList = o.options || []
                    const knownVals = new Set(optsList.map((v) => v.value))
                    return (
                      <div key={o.id} class="field"><span class="flabel">{o.name}</span>
                        <div class="chips">
                          <button key="__agent_default__" type="button" class={`chip ${!hasVal ? 'pink' : ''}`}
                            onClick={() => { const d = { ...defaults }; delete d[o.id]; set('config_defaults', d) }}>Agent default</button>
                          {o.type === 'boolean' ? [true, false].map((v) => (
                            <button key={String(v)} type="button" class={`chip ${hasVal && curVal === v ? 'pink' : ''}`}
                              onClick={() => { const d = { ...defaults }; d[o.id] = v; set('config_defaults', d) }}>{v ? 'On' : 'Off'}</button>
                          )) : optsList.map((v) => (
                            <button key={v.value} type="button" title={v.description} class={`chip ${hasVal && curVal === v.value ? 'pink' : ''}`}
                              onClick={() => { const d = { ...defaults }; d[o.id] = v.value; set('config_defaults', d) }}>{v.name}</button>
                          ))}
                          {o.type !== 'boolean' && hasVal && !knownVals.has(String(curVal)) && (
                            <button key="__stale__" type="button" class="chip pink"
                              onClick={() => { const d = { ...defaults }; delete d[o.id]; set('config_defaults', d) }}>{String(curVal) || '(empty)'} (unavailable) ×</button>
                          )}
                        </div>
                      </div>
                    )
                  })}
                  {extraDefaults.length > 0 && (
                    <div class="field"><span class="flabel">{options.length ? 'Other saved defaults' : 'Saved defaults'}</span>
                      <div class="chips">
                        {extraDefaults.map(([k, v]) => (
                          <button key={k} type="button" class="chip pink"
                            onClick={() => { const d = { ...defaults }; delete d[k]; set('config_defaults', d) }}>{k} = {String(v)} ×</button>
                        ))}
                      </div>
                      <span class="fhint">Click a chip to remove it, or tap Refresh to fetch current options.</span>
                    </div>
                  )}
                  {!hasContent && !refreshErr && (
                    <div class="field"><span class="fhint">No options fetched yet. Tap Refresh to pull available settings from the agent.</span></div>
                  )}
                </div>
                {cachedOpts.updated_at && (
                  <p class="fhint" style={{ padding: '6px 4px 0' }}>Applied when starting a new conversation. Last fetched {new Date(cachedOpts.updated_at).toLocaleString()}.</p>
                )}
              </>
            )
          })()}

          {isCodex && (
            <>
              <div class="group-title">Command</div>
              <div class="group">
                <label class="field"><span class="flabel">Command</span>
                  <input class="input mono" value={a.command} placeholder="codex" autocapitalize="off" spellcheck={false} onInput={(e) => set('command', (e.target as HTMLInputElement).value)} />
                </label>
                <label class="field"><span class="flabel">Arguments</span>
                  <input class="input mono" value={(a.args || []).join(' ')} placeholder="Extra app-server arguments"
                    autocapitalize="off" spellcheck={false} onInput={(e) => set('args', (e.target as HTMLInputElement).value.split(' ').filter(Boolean))} />
                  <span class="fhint">Separate with spaces. These are passed to the app-server.</span>
                </label>
                <label class="field"><span class="flabel">Environment</span>
                  <textarea class="input mono" rows={3} value={envText} placeholder="KEY=value, one per line"
                    autocapitalize="off" spellcheck={false} onInput={(e) => setEnvText((e.target as HTMLTextAreaElement).value)} />
                </label>
                <div class="field"><span class="flabel">Working directory</span>
                  <div class="field-row" style={{ alignItems: 'center', gap: '8px' }}>
                    <input class="input mono" value={a.cwd} readonly placeholder="~" style={{ flex: 1 }} />
                    <button type="button" class="btn small" style={{ flex: 'none' }} onClick={() => setDirPicker(true)}>Browse</button>
                  </div>
                </div>
              </div>

              <div class="group-title">Model</div>
              <div class="group">
                <div class="field"><span class="flabel">Model</span>
                  <ModelPicker value={a.model || ''} onChange={(m) => set('model', m)} noneLabel="Default" />
                </div>
              </div>

              <div class="group-title">Reasoning</div>
              <div class="group">
                <div class="field"><span class="flabel">Effort</span>
                  <EffortSlider value={currentEffort} onChange={(e) => set('effort', e)} />
                  <span class="fhint">How deeply the model thinks before responding.</span>
                </div>
              </div>

              <div class="group-title">Permissions</div>
              <div class="group">
                <div class="field"><span class="flabel">Mode</span>
                  <div class="chips" role="radiogroup">
                    {(['full-access', 'auto', 'read-only'] as const).map((m) => (
                      <button key={m} type="button" role="radio" aria-checked={a.mode === m}
                        class={`chip ${a.mode === m ? 'pink' : ''}`} onClick={() => set('mode', m)}>{m}</button>
                    ))}
                  </div>
                </div>
              </div>

              <div class="group-title">Instructions</div>
              <div class="group">
                {agentsMdField}
                <label class="field"><span class="flabel">Developer instructions</span>
                  <textarea class="input" rows={6} value={a.instructions} placeholder="Custom instructions for this agent"
                    onInput={(e) => set('instructions', (e.target as HTMLTextAreaElement).value)} />
                </label>
              </div>
            </>
          )}

          {!isTcpAcp && (
            <>
              <div class="group-title">Memory</div>
              <div class="group">
                <div class="row">
                  <span class="label">Workspace memory<span class="hint">Injects &lt;cwd&gt;/memory/MEMORY.md into conversations and re-injects when memory files change.</span></span>
                  <Switch on={a.memory_mode === 'workspace'} onChange={(v) => set('memory_mode', v ? 'workspace' : 'off')} label="Workspace memory" />
                </div>
                {a.memory_mode === 'workspace' && (
                  <>
                    <div class="row">
                      <span class="label">
                        Semantic recall
                        <span class="hint">
                          {form && !form.recall?.enabled
                            ? 'Turned off globally in Settings > Semantic recall.'
                            : 'Retrieve related memory chunks before each turn.'}
                        </span>
                      </span>
                      <Switch on={!!a.recall} disabled={!!(form && !form.recall?.enabled)} onChange={(v) => set('recall', v)} label="Semantic recall" />
                    </div>
                    {!isNew && recallStatus && (
                      <div class="mem-dream-actions">
                        <span class="fhint" style={{ margin: 0, flex: 1 }}>
                          {recallStatus.chunks > 0
                            ? `${recallStatus.chunks} chunk${recallStatus.chunks === 1 ? '' : 's'} · ${recallStatus.files} file${recallStatus.files === 1 ? '' : 's'}${recallStatus.updated_at ? ` · updated ${relTime(recallStatus.updated_at)}` : ''}`
                            : 'Not indexed yet'}
                        </span>
                        <button type="button" class="btn small" disabled={rebuilding} onClick={rebuildRecall}>
                          {rebuilding ? <span class="spinner" /> : <IconRefresh width={14} height={14} />} Rebuild index
                        </button>
                      </div>
                    )}
                  </>
                )}
                {!isNew && a.memory_mode === 'workspace' && (
                  <button type="button" class="row" onClick={() => navigate({ name: 'agent-memory', agentId: agentId! })}>
                    <IconBrain width={18} height={18} class="dir-icon" />
                    <span class="label">View memory &amp; Dream<span class="hint">Browse &lt;cwd&gt;/memory/ files and manage the consolidation schedule</span></span>
                  </button>
                )}
              </div>
            </>
          )}

          {isAcpLike ? (
            <>
              <div class="group-title">Built-in tools</div>
              <div class="group">
                {(() => {
                  const bm = a.builtin_mcp || {}
                  const tri = (k: 'enabled' | 'history' | 'collab' | 'channels' | 'wake', label: string) => {
                    const cur = bm[k]
                    const g = form?.builtin_mcp?.[k]
                    return (
                      <div class="field" key={k}><span class="flabel">{label}</span>
                        <Segmented value={cur === undefined ? 'inherit' : cur ? 'on' : 'off'} onChange={(x) => {
                          const next = { ...bm }
                          if (x === 'inherit') delete next[k]; else next[k] = x === 'on'
                          set('builtin_mcp', next)
                        }} options={[{ value: 'inherit', label: `Global (${g ? 'on' : 'off'})` }, { value: 'on', label: 'On' }, { value: 'off', label: 'Off' }]} />
                      </div>
                    )
                  }
                  const master = bm.enabled ?? !!form?.builtin_mcp?.enabled
                  return <>
                    {tri('enabled', 'Built-in tools')}
                    <div class={`builtin-cats ${master ? '' : 'off'}`} aria-disabled={!master}>
                      <span class="fhint">{master ? 'Categories (delivered over HTTP MCP; the agent must support mcpCapabilities.http).' : 'Built-in tools are off for this agent, so these categories have no effect.'}</span>
                      {tri('history', 'History')}
                      {tri('collab', 'Collaboration')}
                      {tri('channels', 'Channels')}
                      {tri('wake', 'Wake-ups')}
                    </div>
                  </>
                })()}
                <div class="row">
                  <span class="label">Reachable by other agents<span class="hint">Agents with Collaboration on can message this one with agent_message.</span></span>
                  <Switch on={!!a.reachable} onChange={(v) => set('reachable', v)} label="Reachable by other agents" />
                </div>
                <div class="row">
                  <span class="label">Add date and time<span class="hint">Prefix every message the agent gets with [system] and the current date and time.</span></span>
                  <Switch on={!!a.timestamp} onChange={(v) => set('timestamp', v)} label="Add date and time" />
                </div>
              </div>

              {!isNew && <ChannelsBlock kind="agent" targetId={agentId!} />}

              <div class="group-title">MCP servers</div>
              <div class="group">
                <label class="field"><span class="flabel">Custom MCP servers (JSON)</span>
                  <textarea class="textarea mono" rows={6} value={mcpJson} spellcheck={false}
                    placeholder={'{\n  "fs": { "command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"] },\n  "docs": { "type": "http", "url": "https://example.com/mcp", "headers": { "Authorization": "Bearer ..." } }\n}'}
                    onInput={(e) => onMcpInput((e.target as HTMLTextAreaElement).value)} />
                  {mcpErr
                    ? <span class="fhint" style={{ color: 'var(--danger)' }}>{mcpErr}</span>
                    : <span class="fhint">Passed to ACP session/new and session/load. Supports stdio (command, args, env) and http/sse (type, url, headers). Applied on next connect.</span>}
                </label>
              </div>
            </>
          ) : (
            <>
              <div class="group-title">Collaboration</div>
              <div class="group">
                <div class="row">
                  <span class="label">Reachable by other agents<span class="hint">Agents with Collaboration on can message this one with agent_message.</span></span>
                  <Switch on={!!a.reachable} onChange={(v) => set('reachable', v)} label="Reachable by other agents" />
                </div>
                <div class="row">
                  <span class="label">Collaboration tools<span class="hint">Give this agent agents_list and agent_message over an HTTP MCP server. Needs built-in tools and Collaboration on in Settings.</span></span>
                  <Switch on={!!a.builtin_tools} onChange={(v) => set('builtin_tools', v)} label="Collaboration tools" />
                </div>
                <div class="row">
                  <span class="label">Add date and time<span class="hint">Prefix every message the agent gets with [system] and the current date and time.</span></span>
                  <Switch on={!!a.timestamp} onChange={(v) => set('timestamp', v)} label="Add date and time" />
                </div>
              </div>
              {!isNew && <ChannelsBlock kind="agent" targetId={agentId!} />}
            </>
          )}

          {!isNew && <button class="btn danger block" style={{ marginTop: '28px' }} onClick={remove}><IconTrash width={18} height={18} /> Delete agent</button>}
        </div>
      </div>
      {(isCodex || isStdio) && <DirPicker open={dirPicker} onClose={() => setDirPicker(false)} onPick={(p) => { set('cwd', p); setDirPicker(false) }} />}
    </div>
  )
}
