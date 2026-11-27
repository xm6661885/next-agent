// Settings > Group chat: defaults for every group (prompt template, hop and round limits).

import { useEffect, useState } from 'preact/hooks'
import { SettingsFrame } from '../settings/Frame'
import { toast, toastError } from '../../lib/store'
import { gcApi, type Defaults } from './api'

export const PROMPT_VARS = '{group} group name, {me} the member, {members} the other members, {mode} the mode rules, {platform} web or Telegram.'

export function GroupchatDefaults({ title }: { title: string }) {
  const [d, setD] = useState<Defaults | null>(null)
  const [orig, setOrig] = useState('')
  const [def, setDef] = useState('')
  const [saving, setSaving] = useState(false)
  useEffect(() => { gcApi.list().then((r) => { setD(r.defaults); setOrig(JSON.stringify(r.defaults)); setDef(r.default_prompt) }).catch(toastError) }, [])
  const save = async () => {
    if (!d) return
    setSaving(true)
    try { const r = await gcApi.setDefaults(d); setD(r); setOrig(JSON.stringify(r)); toast('Saved') } catch (e) { toastError(e) } finally { setSaving(false) }
  }
  const num = (e: Event) => Math.max(0, parseInt((e.target as HTMLInputElement).value, 10) || 0)
  return (
    <SettingsFrame title={title}>
      {!d ? <div class="skeleton" style={{ height: '160px', borderRadius: '20px' }} /> : <>
        <div class="group">
          <label class="field"><span class="flabel">Max hops</span>
            <input class="input" type="number" min={0} value={d.max_hops} onInput={(e) => setD({ ...d, max_hops: num(e) })} />
            <span class="fhint">Default member turns per user message for new groups. 0 = unlimited.</span>
          </label>
          <label class="field"><span class="flabel">Max rounds</span>
            <input class="input" type="number" min={0} value={d.max_rounds} onInput={(e) => setD({ ...d, max_rounds: num(e) })} />
            <span class="fhint">Free mode: default discussion rounds per user message for new groups. 0 = unlimited.</span>
          </label>
          <div class="field"><span class="flabel">Default group prompt</span>
            <textarea class="textarea mono" rows={12} value={d.prompt || def} spellcheck={false}
              onInput={(e) => { const v = (e.target as HTMLTextAreaElement).value; setD({ ...d, prompt: v.trim() === def.trim() ? '' : v }) }} />
            <span class="fhint">Given to every member. Starts from the built-in text; edit it or add to it. Variables: {PROMPT_VARS}</span>
            <div style={{ marginTop: '8px' }}><button class="btn small" disabled={!d.prompt} onClick={() => setD({ ...d, prompt: '' })}>Reset to built-in</button></div>
          </div>
        </div>
        <div style={{ display: 'flex', justifyContent: 'flex-end', padding: '12px 4px' }}>
          <button class="btn primary" disabled={saving || JSON.stringify(d) === orig} onClick={save}>{saving ? <span class="spinner" /> : 'Save'}</button>
        </div>
      </>}
    </SettingsFrame>
  )
}
