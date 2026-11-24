// REST client for /api/channels. Mirrors docs/protocol-channels.md.

import { request } from '../../lib/api'
import type { Session } from '../../lib/types'

export type TargetKind = 'agent' | 'more_agent' | 'assistant'
export interface ChannelField { key: string; label: string; kind: string; placeholder?: string }
export interface ChannelType { type: string; label: string; fields: ChannelField[] }
export interface Target { id: string; name: string; avatar: string; avatar_url?: string }
export interface Channel {
  id: string; name: string; type: string; enabled: boolean; target_kind: TargetKind; target_id: string; session_id: string
  allow_from: string[]; stream: boolean; show_thinking: boolean; show_tools: boolean
  settings: Record<string, string>
  status: 'starting' | 'running' | 'error' | 'stopped' | 'disabled'
  error?: string; identity?: string; session_title?: string; session_missing?: boolean
}
export type ChannelBody = Partial<Omit<Channel, 'id' | 'status' | 'error' | 'identity' | 'session_title' | 'session_missing'>>
/** A session as shown in the picker; agents, more agents and assistants all have these fields. */
export type PickSession = Pick<Session, 'id' | 'title' | 'preview' | 'updated_at'>

const enc = encodeURIComponent
const tpath = (kind: TargetKind, id: string) => `/api/channels/target/${enc(kind)}/${enc(id)}`

export const channelsApi = {
  list: () => request<{ channels: Channel[]; types: ChannelType[]; default_prompt: string; targets: { agents: Target[]; more_agents: Target[]; assistants: Target[] } }>('GET', '/api/channels'),
  create: (b: ChannelBody) => request<Channel>('POST', '/api/channels', b),
  update: (id: string, b: ChannelBody) => request<Channel>('PATCH', `/api/channels/${enc(id)}`, b),
  remove: (id: string) => request<{ ok: boolean }>('DELETE', `/api/channels/${enc(id)}`),
  forTarget: (kind: TargetKind, id: string) => request<{ channels: Channel[]; prompt: string; default_prompt: string }>('GET', tpath(kind, id)),
  setPrompt: (kind: TargetKind, id: string, prompt: string) => request<{ prompt: string }>('PUT', `${tpath(kind, id)}/prompt`, { prompt }),
  /** Agents and More Agents are paged; assistants return all sessions at once. */
  sessions: (kind: TargetKind, id: string, offset: number, limit: number) => kind === 'agent'
    ? request<PickSession[]>('GET', `/api/agents/${enc(id)}/sessions?offset=${offset}&limit=${limit}`)
    : kind === 'more_agent'
      ? request<PickSession[]>('GET', `/api/more-agents/agents/${enc(id)}/sessions?offset=${offset}&limit=${limit}`)
      : offset ? Promise.resolve([] as PickSession[]) : request<PickSession[]>('GET', `/api/chat/assistants/${enc(id)}/sessions`),
}

export const STATUS_LABEL: Record<Channel['status'], string> = { starting: 'Starting', running: 'Running', error: 'Error', stopped: 'Stopped', disabled: 'Disabled' }
export const KIND_LABEL: Record<TargetKind, string> = { agent: 'Agent', more_agent: 'More Agent', assistant: 'Assistant' }
