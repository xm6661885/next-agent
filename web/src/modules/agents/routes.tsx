// Unified Agents tab routes (Claude, Antigravity, Codex, ACP, ACP stdio).

import { useEffect, useState } from 'preact/hooks'
import { api } from '../../lib/api'
import { agents, liveSessions } from '../../lib/store'
import { TEMP_AGENT, type Route } from '../../lib/router'
import type { AgentKind } from '../../lib/types'
import { Home } from './Home'
import { AgentPage } from './AgentPage'
import { AgentSettings as ClaudeAgentSettings } from './AgentSettings'
import { AdapterAgentSettings } from './AdapterAgentSettings'
import { AgentMemory } from './AgentMemory'
import { Memory } from './Memory'
import { Chat as ClaudeChat } from './chat/Chat'
import { AdapterChat } from './adapter-chat/Chat'

function useAgentKind(agentId?: string, fallback?: AgentKind): AgentKind | null {
  const cached = agentId === TEMP_AGENT ? 'claude' : agents.value?.find((a) => a.id === agentId)?.kind || null
  const [kind, setKind] = useState<AgentKind | null>(cached || fallback || null)
  useEffect(() => {
    if (!agentId) { setKind(fallback || 'claude'); return }
    if (agentId === TEMP_AGENT) { setKind('claude'); return }
    const hit = agents.value?.find((a) => a.id === agentId)?.kind
    if (hit) { setKind(hit); return }
    let cancelled = false
    api.agent(agentId).then((a) => { if (!cancelled) setKind(a.kind || 'claude') }).catch(() => { if (!cancelled) setKind('claude') })
    return () => { cancelled = true }
  }, [agentId, fallback])
  return kind
}

function UnifiedAgentSettings({ agentId, kind }: { agentId?: string; kind?: string }) {
  const initialKind = (kind as AgentKind) || 'claude'
  const resolved = useAgentKind(agentId, initialKind)
  if (!agentId) {
    return initialKind === 'claude' ? <ClaudeAgentSettings /> : <AdapterAgentSettings initialKind={initialKind} />
  }
  if (!resolved) return <div class="page"><div class="container"><div class="skeleton" style={{ height: '300px', marginTop: '20px', borderRadius: '20px' }} /></div></div>
  return resolved === 'claude' ? <ClaudeAgentSettings agentId={agentId} /> : <AdapterAgentSettings agentId={agentId} />
}

function UnifiedChat({ agentId, sessionId }: { agentId: string; sessionId: string }) {
  const liveKind = liveSessions.value[sessionId]?.kind
  const resolved = useAgentKind(agentId, liveKind)
  if (!resolved) return <div class="page"><div class="container"><div class="skeleton" style={{ height: '300px', marginTop: '20px', borderRadius: '20px' }} /></div></div>
  return resolved === 'claude'
    ? <ClaudeChat agentId={agentId} sessionId={sessionId} />
    : <AdapterChat agentId={agentId} sessionId={sessionId} />
}

export function AgentsRoute(r: Route) {
  switch (r.name) {
    case 'home': return <Home />
    case 'agent': return <AgentPage agentId={r.agentId} />
    case 'agent-settings': return <UnifiedAgentSettings agentId={r.agentId} />
    case 'agent-memory': return <AgentMemory agentId={r.agentId} />
    case 'new-agent': return <UnifiedAgentSettings kind={r.kind} />
    case 'chat': return <UnifiedChat agentId={r.agentId} sessionId={r.sessionId} />
    case 'memory': return <Memory />
  }
  return null
}

export function agentsSplit(r: Route) {
  if (r.name !== 'agent' && r.name !== 'chat' && r.name !== 'agent-settings' && r.name !== 'agent-memory') return null
  return (
    <div class="split">
      <div class="split-side" key={`side:${r.agentId}`}><AgentPage agentId={r.agentId} /></div>
      <div class="split-main">
        {r.name === 'chat'
          ? <div key={r.sessionId} class="route enter-fade"><UnifiedChat agentId={r.agentId} sessionId={r.sessionId} /></div>
          : r.name === 'agent-settings'
            ? <div key="settings" class="route enter-fade"><UnifiedAgentSettings agentId={r.agentId} /></div>
            : r.name === 'agent-memory'
              ? <div key="memory" class="route enter-fade"><AgentMemory agentId={r.agentId} /></div>
              : <div class="split-empty">Pick a conversation</div>}
      </div>
    </div>
  )
}
