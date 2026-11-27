// Settings > Semantic recall: shared embedding API, retrieval thresholds, chunking, and per-module switches.

import { useEffect, useState } from 'preact/hooks'
import { api } from '../../lib/api'
import { toast, toastError } from '../../lib/store'
import { SecretInput, Switch } from '../../components/ui'
import { IconBolt } from '../../components/icons'
import { SettingsFrame } from '../settings/Frame'
import { chatApi } from '../chat/api'
import type { RecallConfig } from '../../lib/types'

export function RecallSettings({ title }: { title: string }) {
  const [cfg, setCfg] = useState<RecallConfig | null>(null)
  const [orig, setOrig] = useState('')
  const [apiKeyDraft, setApiKeyDraft] = useState<string | null>(null)
  const [agentsOn, setAgentsOn] = useState<boolean>(false)
  const [origAgentsOn, setOrigAgentsOn] = useState<boolean>(false)
  const [chatOn, setChatOn] = useState<boolean>(false)
  const [origChatOn, setOrigChatOn] = useState<boolean>(false)
  const [saving, setSaving] = useState(false)
  const [testing, setTesting] = useState(false)
  const [testRes, setTestRes] = useState<{ ok: boolean; dim: number; ms: number; error?: string } | null>(null)

  const load = async () => {
    try {
      const [r, a, c] = await Promise.all([api.recallConfig(), api.config(), chatApi.config()])
      setCfg(r)
      setOrig(JSON.stringify(r))
      setApiKeyDraft(null)
      const aOn = !!a.recall?.enabled
      const cOn = !!c.recall?.enabled
      setAgentsOn(aOn)
      setOrigAgentsOn(aOn)
      setChatOn(cOn)
      setOrigChatOn(cOn)
    } catch (e) {
      toastError(e)
    }
  }

  useEffect(() => { load() }, [])

  const dirty = cfg !== null && (
    JSON.stringify(cfg) !== orig ||
    apiKeyDraft !== null ||
    agentsOn !== origAgentsOn ||
    chatOn !== origChatOn
  )

  const save = async (): Promise<boolean> => {
    if (!cfg) return false
    setSaving(true)
    try {
      const apiPatch: Partial<RecallConfig['api']> & { api_key?: string } = {
        url: cfg.api.url,
        model: cfg.api.model,
        dimensions: cfg.api.dimensions,
        timeout: cfg.api.timeout,
        batch: cfg.api.batch,
      }
      if (apiKeyDraft !== null) apiPatch.api_key = apiKeyDraft
      const jobs: Promise<unknown>[] = [
        api.updateRecallConfig({ api: apiPatch, retrieval: cfg.retrieval, chunk: cfg.chunk }).then((saved) => {
          setCfg(saved)
          setOrig(JSON.stringify(saved))
          setApiKeyDraft(null)
        }),
      ]
      if (agentsOn !== origAgentsOn) {
        jobs.push(api.updateConfig({ recall: { enabled: agentsOn } }).then((a) => {
          const on = !!a.recall?.enabled
          setAgentsOn(on)
          setOrigAgentsOn(on)
        }))
      }
      if (chatOn !== origChatOn) {
        jobs.push(chatApi.saveConfig({ recall: { enabled: chatOn } as any }).then((c) => {
          const on = !!c.recall?.enabled
          setChatOn(on)
          setOrigChatOn(on)
        }))
      }
      await Promise.all(jobs)
      toast('Settings saved')
      return true
    } catch (e) {
      toastError(e)
      return false
    } finally {
      setSaving(false)
    }
  }

  const test = async () => {
    if (dirty) {
      const ok = await save()
      if (!ok) return
    }
    setTesting(true)
    setTestRes(null)
    try {
      const res = await api.testRecall()
      setTestRes(res)
    } catch (e) {
      toastError(e)
    } finally {
      setTesting(false)
    }
  }

  const setApi = <K extends keyof RecallConfig['api']>(k: K, v: RecallConfig['api'][K]) =>
    setCfg((c) => c && { ...c, api: { ...c.api, [k]: v } })
  const setRet = <K extends keyof RecallConfig['retrieval']>(k: K, v: RecallConfig['retrieval'][K]) =>
    setCfg((c) => c && { ...c, retrieval: { ...c.retrieval, [k]: v } })
  const setChunk = <K extends keyof RecallConfig['chunk']>(k: K, v: RecallConfig['chunk'][K]) =>
    setCfg((c) => c && { ...c, chunk: { ...c.chunk, [k]: v } })

  return (
    <SettingsFrame title={title} dirty={dirty} saving={saving} onSave={save}>
      {!cfg ? <div class="skeleton" style={{ height: '320px', borderRadius: '20px' }} /> : <>
        <span class="fhint" style={{ display: 'block', padding: '0 4px' }}>
          Shared embedding API and retrieval defaults for Agents (workspace memory) and Chat (assistant memory). Stored in recall.toml.
        </span>

        <div class="group-title">Embedding API</div>
        <div class="group">
          <label class="field">
            <span class="flabel">Base URL</span>
            <input class="input mono" value={cfg.api.url} placeholder="http://127.0.0.1:11234/v1" autocapitalize="off" spellcheck={false}
              onInput={(e) => setApi('url', (e.target as HTMLInputElement).value.trim())} />
            <span class="fhint">OpenAI-compatible base URL; requests go to POST {'{url}'}/embeddings.</span>
          </label>
          <label class="field">
            <span class="flabel">API key</span>
            <SecretInput
              value={apiKeyDraft ?? ''}
              placeholder={cfg.api.has_api_key ? 'Unchanged (key set)' : 'Optional bearer token'}
              label="API key"
              onInput={(v) => setApiKeyDraft(v)}
            />
            {cfg.api.has_api_key && apiKeyDraft === null && (
              <button type="button" class="btn small ghost" style={{ alignSelf: 'flex-start' }} onClick={() => setApiKeyDraft('')}>
                Clear stored key
              </button>
            )}
          </label>
          <label class="field">
            <span class="flabel">Model</span>
            <input class="input mono" value={cfg.api.model} placeholder="Qwen3-VL-Embedding-2B-bf16" autocapitalize="off" spellcheck={false}
              onInput={(e) => setApi('model', (e.target as HTMLInputElement).value)} />
          </label>
          <div class="field-row">
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Dimensions</span>
              <input class="input mono" type="number" min={0} max={8192} value={cfg.api.dimensions}
                onInput={(e) => setApi('dimensions', Number((e.target as HTMLInputElement).value))} />
            </label>
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Timeout (s)</span>
              <input class="input mono" type="number" min={1} max={120} step={1} value={cfg.api.timeout}
                onInput={(e) => setApi('timeout', Number((e.target as HTMLInputElement).value))} />
            </label>
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Batch</span>
              <input class="input mono" type="number" min={1} max={256} value={cfg.api.batch}
                onInput={(e) => setApi('batch', Number((e.target as HTMLInputElement).value))} />
            </label>
          </div>
          <span class="fhint" style={{ display: 'block', padding: '0 16px 10px' }}>
            Dimensions = 0 omits the parameter and uses the model default. Changing model or dimensions wipes cached vectors on next sync.
          </span>
          <div class="field" style={{ flexDirection: 'row', alignItems: 'center', gap: '12px', flexWrap: 'wrap' }}>
            <button type="button" class="btn small" disabled={testing} onClick={test}>
              {testing ? <span class="spinner" /> : <IconBolt width={15} height={15} />} Test connection
            </button>
            {testRes && (
              <span class={`fhint ${testRes.ok ? '' : 'err'}`} style={{ margin: 0 }}>
                {testRes.ok ? `ok · ${testRes.dim} dims · ${testRes.ms} ms` : (testRes.error || 'Connection failed')}
              </span>
            )}
          </div>
        </div>

        <div class="group-title">Retrieval</div>
        <div class="group">
          <div class="field-row">
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Top K</span>
              <input class="input mono" type="number" min={1} max={50} value={cfg.retrieval.top_k}
                onInput={(e) => setRet('top_k', Number((e.target as HTMLInputElement).value))} />
            </label>
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Min score</span>
              <input class="input mono" type="number" min={-1} max={1} step={0.05} value={cfg.retrieval.min_score}
                onInput={(e) => setRet('min_score', Number((e.target as HTMLInputElement).value))} />
            </label>
          </div>
          <div class="field-row">
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Max chars</span>
              <input class="input mono" type="number" min={200} max={50000} step={200} value={cfg.retrieval.max_chars}
                onInput={(e) => setRet('max_chars', Number((e.target as HTMLInputElement).value))} />
            </label>
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Min query chars</span>
              <input class="input mono" type="number" min={0} max={1000} value={cfg.retrieval.min_query_chars}
                onInput={(e) => setRet('min_query_chars', Number((e.target as HTMLInputElement).value))} />
            </label>
          </div>
          <div class="row">
            <span class="label">Deduplicate within session<span class="hint">Do not re-inject a memory chunk already recalled earlier in the same session</span></span>
            <Switch on={cfg.retrieval.dedupe_session} onChange={(v) => setRet('dedupe_session', v)} label="Deduplicate within session" />
          </div>
        </div>

        <div class="group-title">Chunking</div>
        <div class="group">
          <div class="field-row">
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Chunk size (chars)</span>
              <input class="input mono" type="number" min={100} max={8000} step={50} value={cfg.chunk.size}
                onInput={(e) => setChunk('size', Number((e.target as HTMLInputElement).value))} />
            </label>
            <label class="field" style={{ flex: 1 }}>
              <span class="flabel">Overlap (chars)</span>
              <input class="input mono" type="number" min={0} max={2000} step={20} value={cfg.chunk.overlap}
                onInput={(e) => setChunk('overlap', Number((e.target as HTMLInputElement).value))} />
            </label>
          </div>
          <span class="fhint" style={{ display: 'block', padding: '0 16px 12px' }}>
            Changing chunk size or overlap takes effect on the next rebuild.
          </span>
        </div>

        <div class="group-title">Modules</div>
        <div class="group">
          <div class="row">
            <span class="label">Agents (workspace memory)<span class="hint">Allows agents with Workspace memory to enable semantic recall</span></span>
            <Switch on={agentsOn} onChange={setAgentsOn} label="Agents (workspace memory)" />
          </div>
          <div class="row">
            <span class="label">Chat (assistant memory)<span class="hint">Allows chat assistants with Memory on to retrieve relevant notes per turn (above 30 entries)</span></span>
            <Switch on={chatOn} onChange={setChatOn} label="Chat (assistant memory)" />
          </div>
        </div>
      </>}
    </SettingsFrame>
  )
}
