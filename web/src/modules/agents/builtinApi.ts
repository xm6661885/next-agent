// Built-in MCP REST client and types. Mirrors docs/builtin-mcp.md.

import { request } from '../../lib/api'

/** A session reached with agent_message (or listed by agent_sessions). */
export interface AgentSession {
  module: 'agents' | 'more_agents'; agent_id: string; session_id: string; title: string; state: string; created_at: number
  delivered?: 'started' | 'steered' | 'interrupted'
  result?: { text: string; stop_reason: string; is_error: boolean; error: string | null }
}

const enc = encodeURIComponent
export const builtinApi = {
  sessions: (sid: string) => request<AgentSession[]>('GET', `/api/builtin/sessions?session_id=${enc(sid)}`),
}
