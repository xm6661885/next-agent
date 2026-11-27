// REST helpers. All requests send the auth cookie; a 401 flips the app to the login screen.

import { authed } from './store'
import type {
  Agent, AgentKindInfo, AgentMemoryListing, AgentModes, AgentOptions, Artifact, Attachment, CodexModel,
  ConfigForm, ConfigOption, DirListing, DreamStatus, Importable, Item, MemoryFile, MemoryListing,
  Meta, RecallConfig, RecallHit, RecallStatus, RunningRow, SearchHit, Session,
} from './types'

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message)
  }
}

export async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const init: RequestInit = { method, credentials: 'same-origin', headers: {} }
  if (body instanceof FormData) {
    init.body = body
  } else if (body !== undefined) {
    init.body = JSON.stringify(body)
    ;(init.headers as Record<string, string>)['Content-Type'] = 'application/json'
  }
  let res: Response
  try {
    res = await fetch(path, init)
  } catch {
    throw new ApiError(0, 'Network error. Check your connection.')
  }
  if (res.status === 401 && path !== '/api/login') {
    authed.value = false
  }
  if (!res.ok) {
    let msg = res.statusText || `Request failed (${res.status})`
    try {
      const data = await res.json()
      if (typeof data.detail === 'string') msg = data.detail
      else if (Array.isArray(data.detail)) msg = data.detail.map((d: any) => d.msg).join('; ')
    } catch { /* not json */ }
    throw new ApiError(res.status, msg)
  }
  if (res.status === 204) return undefined as T
  return res.json() as Promise<T>
}

export function uploadTo(url: string, files: File[], onProgress?: (p: number) => void): Promise<Attachment[]> {
  return new Promise((resolve, reject) => {
    const fd = new FormData()
    files.forEach((f) => fd.append('files', f, f.name))
    const xhr = new XMLHttpRequest()
    xhr.open('POST', url)
    xhr.withCredentials = true
    xhr.upload.onprogress = (e) => { if (e.lengthComputable && onProgress) onProgress(e.loaded / e.total) }
    xhr.onload = () => {
      if (xhr.status === 401) authed.value = false
      if (xhr.status >= 200 && xhr.status < 300) {
        try { resolve(JSON.parse(xhr.responseText)) } catch { reject(new ApiError(xhr.status, 'Bad response')) }
      } else {
        let msg = `Upload failed (${xhr.status})`
        try { msg = JSON.parse(xhr.responseText).detail || msg } catch { /* ignore */ }
        reject(new ApiError(xhr.status, msg))
      }
    }
    xhr.onerror = () => reject(new ApiError(0, 'Upload failed. Check your connection.'))
    xhr.send(fd)
  })
}

const get = <T>(p: string) => request<T>('GET', p)
const post = <T>(p: string, b?: unknown) => request<T>('POST', p, b ?? {})
const patch = <T>(p: string, b: unknown) => request<T>('PATCH', p, b)
const put = <T>(p: string, b: unknown) => request<T>('PUT', p, b)
const del = <T>(p: string) => request<T>('DELETE', p)

const enc = encodeURIComponent

export const api = {
  login: (password: string) => post<{ ok: boolean }>('/api/login', { password }),
  logout: () => post<{ ok: boolean }>('/api/logout'),
  me: () => get<{ authenticated: boolean }>('/api/me'),
  meta: () => get<Meta>('/api/meta'),
  setModels: (custom_models: string[]) => request<{ custom_models: string[]; models: string[] }>('PUT', '/api/models', { custom_models }),
  subagent: (sid: string, toolUseId: string) => get<{ agent_id: string | null; items: Item[] }>(`/api/sessions/${enc(sid)}/subagents/${enc(toolUseId)}`),

  kinds: () => get<AgentKindInfo[]>('/api/agents/kinds'),
  agents: () => get<Agent[]>('/api/agents'),
  agent: (id: string) => get<Agent>(`/api/agents/${enc(id)}`),
  createAgent: (a: Partial<Agent>) => post<Agent>('/api/agents', a),
  updateAgent: (id: string, a: Partial<Agent>) => patch<Agent>(`/api/agents/${enc(id)}`, a),
  deleteAgent: (id: string) => del<{ ok: boolean }>(`/api/agents/${enc(id)}`),
  groups: () => get<{ groups: string[] }>('/api/groups'),
  setGroups: (groups: string[], renames?: Record<string, string>) => put<{ groups: string[] }>('/api/groups', { groups, renames }),
  reorderAgents: (idsOrOrders: string[] | Record<string, number>) =>
    post<{ ok: boolean }>('/api/agents/reorder', Array.isArray(idsOrOrders) ? { ids: idsOrOrders } : { orders: idsOrOrders }),
  getClaudeMd: (id: string) => get<{ content: string; path: string; exists: boolean }>(`/api/agents/${enc(id)}/claude-md`),
  putClaudeMd: (id: string, content: string) =>
    put<{ content: string; path: string; exists: boolean }>(`/api/agents/${enc(id)}/claude-md`, { content }),
  getAgentsMd: (id: string) => get<{ content: string; path: string; exists: boolean }>(`/api/agents/${enc(id)}/agents-md`),
  putAgentsMd: (id: string, content: string) =>
    put<{ content: string; path: string; exists: boolean }>(`/api/agents/${enc(id)}/agents-md`, { content }),
  testAgent: (id: string) =>
    post<{ ok: boolean; info?: Agent['info']; config_options?: ConfigOption[]; modes?: AgentModes | null; updated_at?: string | null; models?: CodexModel[]; auth_methods?: { id: string; name: string; description?: string }[]; error?: string }>(`/api/agents/${enc(id)}/test`),
  agentOptions: (id: string) => get<AgentOptions>(`/api/agents/${enc(id)}/options`),
  refreshAgentOptions: (id: string) =>
    post<{ ok: boolean; info?: Agent['info']; config_options?: ConfigOption[]; modes?: AgentModes | null; updated_at?: string | null; error?: string }>(`/api/agents/${enc(id)}/options/refresh`),
  agentModels: (id: string) => get<CodexModel[]>(`/api/agents/${enc(id)}/models`),
  uploadAvatar: (id: string, file: File) => {
    const fd = new FormData()
    fd.append('file', file)
    return post<Agent>(`/api/agents/${enc(id)}/avatar`, fd)
  },
  avatarUrl: (a: Pick<Agent, 'id' | 'avatar' | 'order'>) => `/api/agents/${enc(a.id)}/avatar?v=${enc(a.avatar)}-${enc(String(a.order))}`,

  sessions: (agentId: string) => get<Session[]>(`/api/agents/${enc(agentId)}/sessions`),
  createSession: (agentId: string, title?: string, cwd?: string) =>
    post<Session>(`/api/agents/${enc(agentId)}/sessions`, { ...(title ? { title } : {}), ...(cwd ? { cwd } : {}) }),
  tempSessions: () => get<Session[]>('/api/temp/sessions'),
  running: () => get<RunningRow[]>('/api/running'),
  createTempSession: (cwd: string) => post<Session>('/api/temp/sessions', { cwd }),
  dirs: (path: string, hidden = false) => get<DirListing>(`/api/fs/dirs?path=${enc(path)}${hidden ? '&hidden=1' : ''}`),
  importable: (agentId: string) => get<Importable[]>(`/api/agents/${enc(agentId)}/importable`),
  importSessions: (agentId: string, ids: string[]) =>
    post<Session[]>(`/api/agents/${enc(agentId)}/import`, { ids, sdk_session_ids: ids }),
  searchSessions: (agentId: string, q: string) =>
    get<SearchHit[]>(`/api/agents/${enc(agentId)}/search?q=${enc(q)}`),
  deleteSessions: (ids: string[]) => post<{ ok: boolean; deleted: string[] }>('/api/sessions/delete', { ids }),
  session: (sid: string) => get<Session>(`/api/sessions/${enc(sid)}`),
  updateSession: (sid: string, p: Partial<Pick<Session, 'title' | 'overrides'>>) => patch<Session>(`/api/sessions/${enc(sid)}`, p),
  retitleSession: (sid: string) => post<Session>(`/api/sessions/${enc(sid)}/retitle`, {}),
  deleteSession: (sid: string, purge = false) => del<{ ok: boolean }>(`/api/sessions/${enc(sid)}${purge ? '?purge=1' : ''}`),
  markAgentRead: (aid: string) => post<{ ok: boolean; read: string[] }>(`/api/agents/${enc(aid)}/read`, {}),
  markRead: (sid: string) => post<Session>(`/api/sessions/${enc(sid)}/read`, {}),
  sleepSession: (sid: string) => post<Session>(`/api/sessions/${enc(sid)}/sleep`, {}),
  connectSession: (sid: string, fresh = false) => post<Session>(`/api/sessions/${enc(sid)}/connect${fresh ? '?fresh=true' : ''}`, {}),
  forkSession: (sid: string, at_uuid?: string | null) => post<Session>(`/api/sessions/${enc(sid)}/fork`, { at_uuid: at_uuid ?? null }),
  items: (sid: string, before: string, limit = 200) =>
    get<{ items: Item[]; has_more: boolean }>(`/api/sessions/${enc(sid)}/items?before=${enc(before)}&limit=${limit}`),
  upload: (sid: string, files: File[], onProgress?: (p: number) => void) =>
    uploadTo(`/api/sessions/${enc(sid)}/uploads`, files, onProgress),

  status: () => get<{ live: number; max_concurrent: number; queued: number; memory_mb: number }>('/api/status'),
  config: () => get<ConfigForm>('/api/config'),
  updateConfig: (p: Partial<{ server: Partial<ConfigForm['server']>; defaults: Partial<ConfigForm['defaults']>; pricing: ConfigForm['pricing']; builtin_mcp: Partial<ConfigForm['builtin_mcp']>; titles: Partial<ConfigForm['titles']>; memory: Partial<ConfigForm['memory']>; recall: Partial<ConfigForm['recall']> }>) =>
    patch<ConfigForm>('/api/config', p),
  fileUrl: (sid: string, path: string, download = false) =>
    `/api/sessions/${enc(sid)}/files?path=${enc(path)}${download ? '&download=1' : ''}`,
  artifacts: (sid: string) => get<Artifact[]>(`/api/sessions/${enc(sid)}/artifacts`),
  getRawConfig: (file = 'agents') => get<{ content: string; path?: string }>(`/api/config/raw?file=${enc(file)}`),
  putRawConfig: (content: string, file = 'agents') => put<{ content: string; path?: string }>(`/api/config/raw?file=${enc(file)}`, { content }),
  memory: () => get<MemoryListing>('/api/memory'),
  memoryFile: (path: string) => get<MemoryFile & { content: string }>(`/api/memory/file?path=${enc(path)}`),
  putMemoryFile: (path: string, content: string, create = false) =>
    put<MemoryFile & { content: string }>('/api/memory/file', { path, content, create }),
  deleteMemoryFile: (path: string) => del<{ ok: boolean }>(`/api/memory/file?path=${enc(path)}`),
  agentMemory: (aid: string) => get<AgentMemoryListing>(`/api/agents/${enc(aid)}/memory`),
  agentMemoryFile: (aid: string, path: string) =>
    get<MemoryFile & { content: string }>(`/api/agents/${enc(aid)}/memory/file?path=${enc(path)}`),
  putAgentMemoryFile: (aid: string, path: string, content: string, create = false) =>
    put<MemoryFile & { content: string }>(`/api/agents/${enc(aid)}/memory/file`, { path, content, create }),
  deleteAgentMemoryFile: (aid: string, path: string) =>
    del<{ ok: boolean }>(`/api/agents/${enc(aid)}/memory/file?path=${enc(path)}`),
  setAgentDream: (aid: string, body: { enabled: boolean; cron?: string; prompt?: string }) =>
    put<{ dream: DreamStatus | null }>(`/api/agents/${enc(aid)}/memory/dream`, body),
  runAgentDream: (aid: string) =>
    post<{ ok: boolean; task_id?: number; run_id?: number; session_id?: string | null }>(`/api/agents/${enc(aid)}/memory/dream/run`),

  recallConfig: () => get<RecallConfig>('/api/recall/config'),
  updateRecallConfig: (p: { api?: Partial<RecallConfig['api']> & { api_key?: string }; retrieval?: Partial<RecallConfig['retrieval']>; chunk?: Partial<RecallConfig['chunk']> }) =>
    patch<RecallConfig>('/api/recall/config', p),
  testRecall: () => post<{ ok: boolean; dim: number; ms: number; error?: string }>('/api/recall/test'),
  agentRecall: (aid: string) => get<RecallStatus>(`/api/agents/${enc(aid)}/recall`),
  rebuildAgentRecall: (aid: string) => post<{ ok: boolean; chunks: number; files: number; model: string; dim: number; updated_at: number | null }>(`/api/agents/${enc(aid)}/recall/rebuild`),
  searchAgentRecall: (aid: string, query: string, k?: number) =>
    post<{ hits: RecallHit[]; ms: number }>(`/api/agents/${enc(aid)}/recall/search`, k !== undefined ? { query, k } : { query }),
}
