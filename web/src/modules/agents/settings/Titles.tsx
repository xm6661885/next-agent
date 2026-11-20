// Settings > Agents > Titles: auto titles for Claude agent sessions (agents.toml [titles]), via an OpenAI-compatible API.

import { SecretInput, Switch } from '../../../components/ui'
import { SettingsFrame, useConfigForm } from '../../settings/Frame'
import type { ConfigForm } from '../../../lib/types'

type Titles = ConfigForm['titles']

export function AgentTitlesSettings({ title }: { title: string }) {
  const { form, setForm, dirty, saving, save } = useConfigForm()
  const t = form?.titles
  const set = <K extends keyof Titles>(k: K, v: Titles[K]) => setForm((f) => f && { ...f, titles: { ...f.titles, [k]: v } })
  const text = (k: 'base_url' | 'model') => (e: Event) => set(k, (e.target as HTMLInputElement).value)
  return (
    <SettingsFrame title={title} dirty={dirty} saving={saving} onSave={() => form && save({ titles: form.titles })}>
      {!t ? <div class="skeleton" style={{ height: '320px', borderRadius: '20px' }} /> : <>
        <div class="group">
          <div class="row"><span class="label">Generate titles<span class="hint">Name each new agent session with a short title written by a model</span></span>
            <Switch on={t.enabled} onChange={(v) => set('enabled', v)} label="Generate titles" /></div>
        </div>
        <p class="fhint" style={{ padding: '8px 4px 0' }}>The first message is used as the title right away. If generation fails, it stays. Renaming a session yourself always wins.</p>
        <div class="group-title">API</div>
        <div class="group">
          <label class="field"><span class="flabel">Base URL</span>
            <input class="input mono" value={t.base_url} disabled={!t.enabled} placeholder="https://api.openai.com/v1" autocapitalize="off" spellcheck={false} onInput={text('base_url')} />
            <span class="fhint">OpenAI-compatible; /chat/completions is added.</span>
          </label>
          <label class="field"><span class="flabel">API key</span>
            <SecretInput value={t.api_key} placeholder="sk-..." label="API key" onInput={(v) => set('api_key', v)} />
          </label>
          <label class="field"><span class="flabel">Model ID</span>
            <input class="input mono" value={t.model} disabled={!t.enabled} placeholder="gpt-4o-mini" autocapitalize="off" spellcheck={false} onInput={text('model')} />
          </label>
        </div>
        <div class="group-title">Prompt</div>
        <div class="group">
          <label class="field"><textarea class="input" rows={4} disabled={!t.enabled} value={t.prompt} placeholder={form?.default_title_prompt}
            onInput={(e) => set('prompt', (e.target as HTMLTextAreaElement).value)} /></label>
        </div>
        <p class="fhint" style={{ padding: '8px 4px 0' }}>Sent as the system prompt; empty uses the built-in instruction shown above. The first message of the session is sent after it.</p>
      </>}
    </SettingsFrame>
  )
}
