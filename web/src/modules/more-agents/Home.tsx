// More Agents card and live-status helpers, rendered inside the unified Agents tab.

import { useRef, useState } from 'preact/hooks'
import { moreAgentsVersion, moduleSessions, toastError } from '../../lib/store'
import { navigate } from '../../lib/router'
import { Spark } from '../../components/crab'
import { IconFolder, IconPlus, IconTag } from '../../components/icons'
import { haptic, relTime, shortPath } from '../../lib/util'
import { moreAgentsApi, type AgentKind, type MoreAgent } from './api'
import { MoreAgentAvatar } from './chat/Chat'
import { Sheet, promptDialog } from '../../components/ui'
import { DirPicker } from '../../components/DirPicker'

const painted = () => new Promise<void>((r) => requestAnimationFrame(() => requestAnimationFrame(() => setTimeout(r, 30))))

export function moreAgentKindLabel(kind: AgentKind): string {
  if (kind === 'acp') return 'ACP (HTTP)'
  if (kind === 'acp_stdio') return 'ACP (stdio)'
  return 'Codex'
}

/** Live counts for one More agent from the global feed. */
export function moreAgentLive(agentId: string) {
  let running = 0, live = 0, pending = 0, unread = 0
  for (const s of Object.values(moduleSessions.value)) {
    if (s.module !== 'more_agents' || s.agent_id !== agentId) continue
    if (s.unread) unread++
    if (s.state === 'running' || s.state === 'interrupting') running++
    if (s.state !== 'offline') live++
    pending += s.pending || 0
  }
  return { running, live, pending, unread }
}

export function MoreAgentCard({ agent, index, groups }: { agent: MoreAgent; index: number; groups: string[] }) {
  const [moving, setMoving] = useState(false)
  const [dirPicking, setDirPicking] = useState(false)
  const press = useRef<{ timer?: number; fired: boolean }>({ fired: false })
  const creating = useRef(false)

  const startPress = () => {
    if (!groups.length) return
    press.current.fired = false
    press.current.timer = window.setTimeout(() => { press.current.fired = true; haptic(); setMoving(true) }, 550)
  }
  const cancelPress = () => clearTimeout(press.current.timer)
  const moveTo = async (g: string) => {
    setMoving(false)
    if (g === (agent.group || '')) return
    try { await moreAgentsApi.update(agent.id, { group: g }); moreAgentsVersion.value++ } catch (e) { toastError(e) }
  }

  const live = moreAgentLive(agent.id)
  const running = live.running || agent.status?.running || 0
  const pending = live.pending || agent.status?.pending || 0
  const isLive = live.live || agent.status?.live || 0
  const last = agent.status?.last_session

  const newChat = async (e?: Event, cwd?: string) => {
    e?.stopPropagation()
    if (creating.current) return
    creating.current = true
    try {
      const s = await moreAgentsApi.createSession(agent.id, cwd)
      navigate({ name: 'more-agent', agentId: agent.id }, { animate: false })
      await painted()
      navigate({ name: 'more-agent-chat', agentId: agent.id, sessionId: s.id })
    } catch (err) { toastError(err) } finally { creating.current = false }
  }

  const openFolder = async (e: Event) => {
    e.stopPropagation()
    if (agent.capabilities?.local_cwd) {
      setDirPicking(true)
    } else {
      const cwd = await promptDialog({ title: 'Open folder', value: agent.cwd || '/', confirm: 'Start chat' })
      if (cwd?.trim()) newChat(undefined, cwd.trim())
    }
  }

  const openAgent = () => {
    if (press.current.fired) { press.current.fired = false; return }
    navigate({ name: 'more-agent', agentId: agent.id })
  }

  const kindTag = moreAgentKindLabel(agent.kind)
  const detailLine = agent.kind === 'acp'
    ? agent.cwd
    : agent.kind === 'acp_stdio'
      ? `${shortPath(agent.cwd)} · ${agent.command}`
      : `${shortPath(agent.cwd)} · ${agent.model || 'default'}`

  return (
    <div class="agent-card-wrap rise" style={{ '--i': index + 2 }}>
      <div class="agent-card press" role="button" tabIndex={0}
        onClick={openAgent}
        onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openAgent() } }}
        onContextMenu={(e) => { if (!groups.length) return; e.preventDefault(); setMoving(true) }}
        onTouchStart={startPress} onTouchEnd={cancelPress} onTouchMove={cancelPress} onTouchCancel={cancelPress}>
        <div class="agent-card-top">
          <MoreAgentAvatar a={agent} size={52} busy={running > 0} />
          <div class="agent-card-name">
            <div class="n">{agent.name}{live.unread > 0 && <span class="unread-dot" aria-label={`${live.unread} unread`} />}</div>
            <div class="p">{detailLine}</div>
          </div>
          <div class="agent-card-top-right">
            <span class="mtag">{kindTag}</span>
            {pending > 0 ? (
              <span class="chip warn pending-chip">Needs you</span>
            ) : running > 0 ? (
              <span class="chip pink"><Spark size={13} /> Working</span>
            ) : (
              <span class={`dot ${isLive ? 'live' : ''}`} title={isLive ? 'Connected' : 'Sleeping'} />
            )}
          </div>
        </div>
        <div class="agent-card-last">
          {last ? (
            <>
              <span class="lt">{last.title || 'Untitled'}</span>
              <span class="lp">{last.preview || ' '}</span>
            </>
          ) : (
            <span class="lp">{agent.description || 'No conversations yet.'}</span>
          )}
        </div>
        <div class="agent-card-more-foot" onClick={(e) => e.stopPropagation()} onTouchStart={(e) => e.stopPropagation()}>
          <div class="agent-card-actions">
            <button type="button" class="btn small" onClick={openFolder}><IconFolder width={16} height={16} /> Open folder</button>
            <button type="button" class="btn small primary" onClick={(e) => newChat(e)}><IconPlus width={16} height={16} /> New chat</button>
          </div>
          {last && <span class="when">{relTime(last.updated_at)}</span>}
        </div>
      </div>

      <DirPicker open={dirPicking} onClose={() => setDirPicking(false)}
        onPick={(cwd) => { setDirPicking(false); newChat(undefined, cwd) }} confirm="Start chat" />

      <Sheet open={moving} onClose={() => setMoving(false)} title={`Move ${agent.name} to`}>
        <div class="menu">
          {[...groups, ''].map((g) => (
            <button key={g || '_none'} onClick={() => moveTo(g)} aria-pressed={(agent.group || '') === g}>
              <IconTag /> {g || 'Ungrouped'}{(agent.group || '') === g && <span class="menu-check">Current</span>}
            </button>
          ))}
        </div>
      </Sheet>
    </div>
  )
}
