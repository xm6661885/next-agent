// Settings > More Agents: connection idle timeout. (Groups are shared with Claude agents on Home.)

import { useEffect, useState } from 'preact/hooks'
import { SettingsFrame } from '../settings/Frame'
import { toast, toastError } from '../../lib/store'
import { moreAgentsApi } from './api'

export function MoreAgentsSettings({ title }: { title: string }) {
  const [idle, setIdle] = useState<number | null>(null)
  const [orig, setOrig] = useState<number | null>(null)
  const [saving, setSaving] = useState(false)
  const load = async () => {
    const s = await moreAgentsApi.settings()
    setIdle(s.idle_timeout_min)
    setOrig(s.idle_timeout_min)
  }
  useEffect(() => { load().catch(toastError) }, [])
  const dirty = idle !== null && idle !== orig
  const save = async () => {
    if (idle === null) return
    setSaving(true)
    try {
      await moreAgentsApi.setSettings({ idle_timeout_min: idle })
      await load(); toast('Settings saved')
    } catch (e) { toastError(e) } finally { setSaving(false) }
  }
  return (
    <SettingsFrame title={title} dirty={dirty} saving={saving} onSave={save}>
      {idle === null ? <div class="skeleton" style={{ height: '140px', borderRadius: '20px' }} /> : <>
        <div class="group-title">Connection</div>
        <div class="group">
          <label class="field"><span class="flabel">Close idle connections after (minutes)</span>
            <input class="input mono" type="number" min={0} value={idle} onInput={(e) => setIdle(Number((e.target as HTMLInputElement).value))} />
            <span class="fhint">0 keeps connections open. Sessions reconnect on the next message either way.</span>
          </label>
        </div>
      </>}
    </SettingsFrame>
  )
}
