// Task arguments: a read view (task page) and an editor (task form) that stay usable for long values such as LLM prompts.
// A `--flag` followed by a non-flag argument is shown as one entry, the flag as its label.

import { useEffect, useRef, useState } from 'preact/hooks'
import { Sheet } from '../../components/ui'
import { IconClose, IconCopy, IconPlus } from '../../components/icons'
import { copy } from './ui'

const isFlag = (a: string) => /^--?[A-Za-z]/.test(a) && !/\s/.test(a)
const isLong = (v: string) => v.length > 120 || v.includes('\n')

interface Entry { flag?: string; value?: string; flagAt?: number; valueAt?: number }

/** Group a flat argv into flag / value entries. Indices point back into the argv for editing. */
function entries(args: string[]): Entry[] {
  const out: Entry[] = []
  for (let i = 0; i < args.length; i++) {
    if (isFlag(args[i]) && !args[i].includes('=') && i + 1 < args.length && !isFlag(args[i + 1])) {
      out.push({ flag: args[i], value: args[i + 1], flagAt: i, valueAt: i + 1 }); i++
    } else if (isFlag(args[i])) out.push({ flag: args[i], flagAt: i })
    else out.push({ value: args[i], valueAt: i })
  }
  return out
}

export function ArgList({ args }: { args: string[] }) {
  return <div class="arg-list">{entries(args).map((e, i) => <ArgView key={i} e={e} />)}</div>
}

function ArgView({ e }: { e: Entry }) {
  const [open, setOpen] = useState(false)
  const long = e.value !== undefined && isLong(e.value)
  return (
    <div class="arg-item">
      {e.flag && <div class="arg-flag">{e.flag}{long && <span class="arg-size">{e.value!.length} chars</span>}</div>}
      {e.value !== undefined && <div class={`arg-value ${long && !open ? 'clamped' : ''}`}>{e.value}</div>}
      {long && (
        <div class="arg-actions">
          <button class="btn small ghost" type="button" onClick={() => setOpen(!open)}>{open ? 'Show less' : 'Show all'}</button>
          <button class="btn small ghost" type="button" onClick={() => copy(e.value!)}><IconCopy width={14} height={14} /> Copy</button>
        </div>
      )}
    </div>
  )
}

/** Auto-growing textarea, capped so one long prompt doesn't take the whole page. */
function Grow({ value, onInput, placeholder, max = 8 }: { value: string; onInput: (v: string) => void; placeholder?: string; max?: number }) {
  const ref = useRef<HTMLTextAreaElement>(null)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    el.style.height = 'auto'
    const line = parseFloat(getComputedStyle(el).lineHeight) || 20
    el.style.height = `${Math.min(el.scrollHeight, line * max + 20)}px`
  }, [value, max])
  return <textarea ref={ref} class="input mono arg-input" rows={1} value={value} placeholder={placeholder} autocapitalize="off" spellcheck={false}
    onInput={(e) => onInput((e.target as HTMLTextAreaElement).value)} />
}

export function ArgEditor({ args, setArgs }: { args: string[]; setArgs: (a: string[]) => void }) {
  const [editing, setEditing] = useState<number | null>(null)
  const [draft, setDraft] = useState('')
  const put = (i: number, v: string) => setArgs(args.map((x, k) => (k === i ? v : x)))
  const remove = (e: Entry) => setArgs(args.filter((_, k) => k !== e.flagAt && k !== e.valueAt))
  const openEditor = (i: number) => { setDraft(args[i]); setEditing(i) }
  return <>
    <div class="group">
      {entries(args).map((e, n) => (
        <div key={n} class="arg-edit">
          <div class="arg-edit-main">
            {e.flag !== undefined && (e.value === undefined
              ? <Grow value={e.flag} onInput={(v) => put(e.flagAt!, v)} placeholder="argument" max={1} />
              : <input class="input mono arg-flag-input" value={e.flag} autocapitalize="off" spellcheck={false} onInput={(ev) => put(e.flagAt!, (ev.target as HTMLInputElement).value)} />)}
            {e.value !== undefined && <Grow value={e.value} onInput={(v) => put(e.valueAt!, v)} placeholder="argument" />}
            {e.value !== undefined && isLong(e.value) && (
              <button class="btn small ghost arg-open" type="button" onClick={() => openEditor(e.valueAt!)}>Open editor · {e.value.length} chars</button>
            )}
          </div>
          <button class="icon-btn" type="button" aria-label="Remove argument" onClick={() => remove(e)}><IconClose width={18} height={18} /></button>
        </div>
      ))}
      <button class="row press" type="button" onClick={() => setArgs([...args, ''])}><span class="label"><IconPlus width={16} height={16} /> Add argument</span></button>
    </div>
    <span class="fhint" style={{ display: 'block', padding: '6px 4px 0' }}>A --flag followed by a value is shown as one entry. Values can span several lines.</span>
    <Sheet open={editing !== null} onClose={() => setEditing(null)} title={editing !== null && editing > 0 && isFlag(args[editing - 1]) ? args[editing - 1] : 'Argument'}
      actions={<button class="btn small primary" type="button" onClick={() => { if (editing !== null) put(editing, draft); setEditing(null) }}>Done</button>}>
      <textarea class="input mono arg-sheet-input" value={draft} autocapitalize="off" spellcheck={false} onInput={(e) => setDraft((e.target as HTMLTextAreaElement).value)} />
      <span class="fhint">{draft.length} chars · {draft.split('\n').length} lines</span>
    </Sheet>
  </>
}
