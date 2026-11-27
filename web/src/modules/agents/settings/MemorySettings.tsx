// Settings > Agents > Memory: workspace memory prompt, injection limits, Dream defaults, and semantic recall overrides.

import { Switch } from '../../../components/ui'
import { IconBrain } from '../../../components/icons'
import { navigate } from '../../../lib/router'
import { SettingsFrame, useConfigForm } from '../../settings/Frame'
import type { ConfigForm } from '../../../lib/types'

type Mem = ConfigForm['memory']
type Rec = ConfigForm['recall']

export function AgentMemorySettings({ title }: { title: string }) {
  const { form, setForm, dirty, saving, save } = useConfigForm()
  const m = form?.memory
  const r = form?.recall
  const set = <K extends keyof Mem>(k: K, v: Mem[K]) => setForm((f) => f && { ...f, memory: { ...f.memory, [k]: v } })
  const setRec = <K extends keyof Rec>(k: K, v: Rec[K]) => setForm((f) => f && { ...f, recall: { ...f.recall, [k]: v } })
  const optNum = (raw: string) => {
    const s = raw.trim()
    if (!s) return null
    const n = Number(s)
    return Number.isFinite(n) ? n : null
  }

  return (
    <SettingsFrame title={title} dirty={dirty} saving={saving} onSave={() => form && save({ memory: form.memory, recall: form.recall })}>
      {!m ? <div class="skeleton" style={{ height: '320px', borderRadius: '20px' }} /> : <>
        <span class="fhint" style={{ display: 'block', padding: '0 4px' }}>
          Applies to agents using Workspace memory (&lt;cwd&gt;/memory/). Whenever MEMORY.md or the memory file list changes, the updated memory context is re-injected automatically.
        </span>

        <div class="group-title">Injection limits</div>
        <div class="group">
          <label class="field">
            <span class="flabel">Max MEMORY.md lines</span>
            <input class="input" type="number" min={20} max={2000} value={m.max_lines}
              onInput={(e) => set('max_lines', Number((e.target as HTMLInputElement).value))} />
            <span class="fhint">Lines of MEMORY.md automatically injected (20–2000). Longer files are truncated with a note.</span>
          </label>
          <label class="field">
            <span class="flabel">Max MEMORY.md characters</span>
            <input class="input" type="number" min={1000} max={200000} step={500} value={m.max_chars}
              onInput={(e) => set('max_chars', Number((e.target as HTMLInputElement).value))} />
            <span class="fhint">Character cap for MEMORY.md injection (1000–200000).</span>
          </label>
        </div>

        <div class="group-title">Memory prompt</div>
        <div class="group">
          <label class="field">
            <span class="flabel">Guidance injected with MEMORY.md</span>
            <textarea class="input" rows={9} value={m.prompt} placeholder={form?.default_memory_prompt}
              onInput={(e) => set('prompt', (e.target as HTMLTextAreaElement).value)} />
            <span class="fhint">
              Placeholders: {'{memory_dir}'} {'{max_lines}'} {'{max_chars}'}. Empty uses the built-in guidance shown above.
            </span>
            {!!m.prompt && (
              <button class="btn small" type="button" style={{ alignSelf: 'flex-start' }} onClick={() => set('prompt', '')}>
                Reset to default
              </button>
            )}
          </label>
        </div>

        <div class="group-title">Dream defaults</div>
        <div class="group">
          <label class="field">
            <span class="flabel">Default schedule (5-field cron)</span>
            <input class="input mono" value={m.dream_cron} placeholder="0 4 * * *" autocapitalize="off" spellcheck={false}
              onInput={(e) => set('dream_cron', (e.target as HTMLInputElement).value)} />
            <span class="fhint">Used when turning Dream on for an agent (e.g. 0 4 * * * for daily at 04:00). Dream runs as a recurring Wake task in Automations.</span>
          </label>
          <label class="field">
            <span class="flabel">Default dream prompt</span>
            <textarea class="input" rows={8} value={m.dream_prompt} placeholder={form?.default_dream_prompt}
              onInput={(e) => set('dream_prompt', (e.target as HTMLTextAreaElement).value)} />
            <span class="fhint">
              Placeholders: {'{memory_dir}'} {'{max_lines}'} {'{max_chars}'} {'{agent_name}'} {'{agent_id}'}. Empty uses the built-in consolidation prompt shown above.
            </span>
            {!!m.dream_prompt && (
              <button class="btn small" type="button" style={{ alignSelf: 'flex-start' }} onClick={() => set('dream_prompt', '')}>
                Reset to default
              </button>
            )}
          </label>
        </div>

        {r && <>
          <div class="group-title">Semantic recall</div>
          <div class="group">
            <div class="row">
              <span class="label">Enable for Agents<span class="hint">Required in addition to each agent's own Semantic recall toggle (workspace memory only)</span></span>
              <Switch on={r.enabled} onChange={(v) => setRec('enabled', v)} label="Enable semantic recall for Agents" />
            </div>
            <div class="field-row">
              <label class="field" style={{ flex: 1 }}>
                <span class="flabel">Top K override</span>
                <input class="input mono" type="number" min={1} max={50} placeholder="Default" value={r.top_k ?? ''}
                  onInput={(e) => setRec('top_k', optNum((e.target as HTMLInputElement).value))} />
              </label>
              <label class="field" style={{ flex: 1 }}>
                <span class="flabel">Min score override</span>
                <input class="input mono" type="number" min={-1} max={1} step={0.05} placeholder="Default" value={r.min_score ?? ''}
                  onInput={(e) => setRec('min_score', optNum((e.target as HTMLInputElement).value))} />
              </label>
              <label class="field" style={{ flex: 1 }}>
                <span class="flabel">Max chars override</span>
                <input class="input mono" type="number" min={200} max={50000} step={200} placeholder="Default" value={r.max_chars ?? ''}
                  onInput={(e) => setRec('max_chars', optNum((e.target as HTMLInputElement).value))} />
              </label>
            </div>
            <button type="button" class="row" onClick={() => navigate({ name: 'settings-section', module: 'recall', section: 'recall' })}>
              <IconBrain width={18} height={18} class="dir-icon" />
              <span class="label">Global Semantic recall settings<span class="hint">Configure the shared embedding API, model, and defaults</span></span>
            </button>
          </div>
        </>}
      </>}
    </SettingsFrame>
  )
}
