// REST client and types for /api/groupchat. Mirrors docs/protocol-groupchat.md.

import { request } from '../../lib/api'
import type { Route } from '../../lib/router'

export type Mode = 'host' | 'mention' | 'sequential' | 'parallel' | 'free'
export type MemberKind = 'agent' | 'assistant'
export interface Field { key: string; label: string; kind: string; placeholder?: string }
export interface Platform { type: string; label: string; fields: Field[] }
export interface Cand { id: string; name: string; description: string; avatar: string; avatar_url?: string }
export interface BotStatus { status: string; error?: string; identity?: string }
export interface Member {
  id: string; kind: MemberKind; ref: string; name: string; description: string; session_id: string
  bot?: Record<string, string>
  display_name?: string; avatar?: string; avatar_url?: string; missing?: boolean; bot_status?: BotStatus
}
export interface Group {
  id: string; name: string; enabled: boolean; mode: Mode; host: string; prompt: string; max_hops: number; max_rounds: number
  platform: string; chat_id: string; allow_from: string[]; created_at: string; order: number; members: Member[]
  running: boolean; unread: boolean; last_message: { text: string; member: string | null; ts: string } | null
}
export interface Defaults { prompt: string; max_hops: number; max_rounds: number }
export interface Attachment { id: string; name: string; mime: string; size: number; is_image: boolean; url: string; path?: string }
export interface Message {
  id: string; ts: string; role: 'user' | 'member' | 'system'; member: string | null; text: string; attachments: Attachment[]
  source: string; user_name: string; status: 'streaming' | 'done' | 'stopped' | 'error'; activity: string; session_id?: string; error?: string; divider?: boolean
}
export interface ListResp {
  groups: Group[]; defaults: Defaults; default_prompt: string; platforms: Platform[]
  candidates: Record<MemberKind, Cand[]>
}
export type GroupBody = Partial<Pick<Group, 'name' | 'enabled' | 'mode' | 'host' | 'prompt' | 'max_hops' | 'max_rounds' | 'platform' | 'chat_id' | 'allow_from'>> & {
  members?: Pick<Member, 'id' | 'kind' | 'ref' | 'name' | 'description' | 'session_id' | 'bot'>[]
}
/** Server -> client over the group WebSocket. */
export type WsEvent =
  | { type: 'snapshot'; messages: Message[]; has_more: boolean; running: Record<string, string>; queue: string[] }
  | { type: 'message'; message: Message }
  | { type: 'patch'; id: string; patch: Partial<Message> }
  | { type: 'remove'; id: string }
  | { type: 'status'; running: Record<string, string>; queue: string[] }
  | { type: 'group'; group: Group }

const enc = encodeURIComponent
const g = (gid: string) => `/api/groupchat/${enc(gid)}`

export interface HistorySummary { id: string; created_at: string; archived_at: string; title: string; count: number }
export interface HistoryRecord extends HistorySummary { messages: Message[] }

export const gcApi = {
  list: () => request<ListResp>('GET', '/api/groupchat'),
  setDefaults: (d: Partial<Defaults>) => request<Defaults>('PATCH', '/api/groupchat/defaults', d),
  create: (b: GroupBody) => request<Group>('POST', '/api/groupchat', b),
  update: (gid: string, b: GroupBody) => request<Group>('PATCH', g(gid), b),
  remove: (gid: string) => request<{ ok: boolean }>('DELETE', g(gid)),
  reset: (gid: string) => request<{ ok: boolean; archived: HistorySummary | null }>('POST', `${g(gid)}/reset`),
  history: (gid: string) => request<{ history: HistorySummary[] }>('GET', `${g(gid)}/history`),
  historyGet: (gid: string, hid: string) => request<HistoryRecord>('GET', `${g(gid)}/history/${enc(hid)}`),
  historyDelete: (gid: string, hid: string) => request<{ ok: boolean }>('DELETE', `${g(gid)}/history/${enc(hid)}`),
  messages: (gid: string, before: string, limit = 100) => request<{ messages: Message[]; has_more: boolean }>('GET', `${g(gid)}/messages?before=${enc(before)}&limit=${limit}`),
  send: (gid: string, text: string, attachments: string[]) => request<Message | { ok: boolean }>('POST', `${g(gid)}/messages`, { text, attachments }),
  upload: (gid: string, f: File) => { const fd = new FormData(); fd.append('file', f); return request<Attachment>('POST', `${g(gid)}/uploads`, fd) },
  stop: (gid: string, member?: string) => request<{ ok: boolean }>('POST', `${g(gid)}/stop`, member ? { member } : {}),
  wsUrl: (gid: string) => `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}${g(gid)}/ws`,
}

export const MODES: { value: Mode; label: string; hint: string }[] = [
  { value: 'host', label: 'Host', hint: 'The host answers; members speak when @mentioned and can hand over with @Name.' },
  { value: 'mention', label: 'Mention', hint: 'Members only reply when @mentioned; plain messages get no reply.' },
  { value: 'sequential', label: 'Sequential', hint: 'Every member answers each message in turn, seeing the replies before it.' },
  { value: 'parallel', label: 'Parallel', hint: 'All members answer at once without seeing each other first.' },
  { value: 'free', label: 'Free', hint: 'Members discuss in rounds until everyone passes or the round limit.' },
]
export const modeLabel = (m: string) => MODES.find((x) => x.value === m)?.label || m
export const KIND_LABEL: Record<MemberKind, string> = { agent: 'Agent', assistant: 'Assistant' }
export const memberName = (m: Member | undefined, fallback = 'Member') => m ? m.display_name || m.name || m.ref : fallback

/** The backing session of a member, in its own module. */
export function sessionRoute(m: Member, sid: string): Route {
  if (m.kind === 'agent') return { name: 'chat', agentId: m.ref, sessionId: sid }
  return { name: 'llm-chat', assistantId: m.ref, sessionId: sid }
}

/** "thinking" | "tool:Bash" | "waiting" -> label. */
export function activityLabel(a: string) {
  if (a === 'thinking') return 'Thinking'
  if (a === 'waiting') return 'Waiting for approval'
  if (a.startsWith('tool:')) return `Using ${a.slice(5)}`
  return 'Working'
}
