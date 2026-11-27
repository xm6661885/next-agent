// Collapsed semantic recall pill rendered above a user bubble (adapter chat copy).

import { useState } from 'preact/hooks'
import { IconBrain, IconChevronDown } from '../../../components/icons'
import type { RecallMeta } from '../../../lib/types'

export function RecallBlock({ recall }: { recall?: RecallMeta }) {
  const [open, setOpen] = useState(false)
  const hits = recall?.hits
  if (!hits || hits.length === 0) return null
  const label = `Recalled ${hits.length} ${hits.length === 1 ? 'memory' : 'memories'}`
  return (
    <div class={`recall-wrap ${open ? 'open' : ''}`}>
      <button type="button" class="recall-pill" aria-expanded={open} onClick={() => setOpen(!open)}>
        <IconBrain width={13} height={13} />
        <span>{label}</span>
        <IconChevronDown class="recall-chev" width={13} height={13} />
      </button>
      {open && (
        <div class="recall-list">
          {hits.map((h, i) => (
            <div key={`${h.ref}-${i}`} class="recall-hit">
              <div class="recall-hit-head">
                <span class="recall-hit-ref">{h.title ? `${h.ref} § ${h.title}` : h.ref}</span>
                <span class="recall-hit-score">{h.score.toFixed(2)}</span>
              </div>
              <div class="recall-hit-text">{h.text}</div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
