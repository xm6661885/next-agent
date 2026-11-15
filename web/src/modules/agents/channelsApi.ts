// REST client for /api/channels. Mirrors docs/protocol-channels.md.

import { request } from '../../lib/api'

export interface ChannelField { key: string; label: string; kind: string; placeholder?: string }
export interface ChannelType { type: string; label: string; fields: ChannelField[] }
export interface Channel {
  id: string; name: string; type: string; enabled: boolean; agent_id: string; session_id: string
  allow_from: string[]; stream: boolean; show_thinking: boolean; show_tools: boolean; timestamp: boolean
  settings: Record<string, string>
  status: 'starting' | 'running' | 'error' | 'stopped' | 'disabled'
  error?: string; identity?: string; session_title?: string; session_missing?: boolean
}
export type ChannelBody = Partial<Omit<Channel, 'id' | 'status' | 'error' | 'identity' | 'session_title' | 'session_missing'>>

export const channelsApi = {
  list: () => request<{ channels: Channel[]; types: ChannelType[]; default_prompt: string }>('GET', '/api/channels'),
  create: (b: ChannelBody) => request<Channel>('POST', '/api/channels', b),
  update: (id: string, b: ChannelBody) => request<Channel>('PATCH', `/api/channels/${encodeURIComponent(id)}`, b),
  remove: (id: string) => request<{ ok: boolean }>('DELETE', `/api/channels/${encodeURIComponent(id)}`),
  forAgent: (agentId: string) => request<{ channels: Channel[]; prompt: string; default_prompt: string }>('GET', `/api/channels/agent/${encodeURIComponent(agentId)}`),
  setPrompt: (agentId: string, prompt: string) => request<{ prompt: string }>('PUT', `/api/channels/agent/${encodeURIComponent(agentId)}/prompt`, { prompt }),
}

export const STATUS_LABEL: Record<Channel['status'], string> = { starting: 'Starting', running: 'Running', error: 'Error', stopped: 'Stopped', disabled: 'Disabled' }
