// A group conversation: IM-style message list over /api/groupchat/{gid}/ws, plus a composer with @ autocomplete.

import { useEffect, useLayoutEffect, useRef, useState } from 'preact/hooks'
import { back, navigate } from '../../lib/router'
import { groupchatVersion, toast, toastError } from '../../lib/store'
import { fmtBytes, haptic, msgTime } from '../../lib/util'
import { Spark } from '../../components/crab'
import { BackButton, Sheet, TopBar, confirmDialog } from '../../components/ui'
import { openViewer } from '../../components/ImageViewer'
import { IconBack, IconChevron, IconClose, IconFile, IconHistory, IconPaperclip, IconRefresh, IconSend, IconSettings, IconStop, IconTrash } from '../../components/icons'
import { activityLabel, gcApi, memberName, modeLabel, sessionRoute, type Attachment, type Group, type HistoryRecord, type HistorySummary, type Member, type Message, type WsEvent } from './api'
import { renderMd } from './markdown'
import { AvatarStack, MemberAvatar } from './ui'

interface Pending { key: number; file: File; att?: Attachment; error?: boolean }

export function GroupChatPage({ gid }: { gid: string }) {
  const [group, setGroup] = useState<Group | null>(null)
  const [msgs, setMsgs] = useState<Message[]>([])
  const [loaded, setLoaded] = useState(false)
  const [hasMore, setHasMore] = useState(false)
  const [olderBusy, setOlderBusy] = useState(false)
  const [running, setRunning] = useState<Record<string, string>>({})
  const [queue, setQueue] = useState<string[]>([])
  const [online, setOnline] = useState(true)
  const [menu, setMenu] = useState<Message | null>(null)
  const [histOpen, setHistOpen] = useState(false)
  const [histList, setHistList] = useState<HistorySummary[]>([])
  const [histLoading, setHistLoading] = useState(false)
  const [histView, setHistView] = useState<HistoryRecord | null>(null)
  const scroller = useRef<HTMLDivElement>(null)
  const stick = useRef(true)

  useEffect(() => {
    gcApi.list().then((r) => {
      const g = r.groups.find((x) => x.id === gid)
      if (g) setGroup(g); else { toastError(new Error('Group not found')); navigate({ name: 'groupchats' }, { replace: true }) }
    }).catch(toastError)
  }, [gid, groupchatVersion.value])

  useEffect(() => {
    let ws: WebSocket | null = null, timer = 0, tries = 0, dead = false
    const connect = () => {
      ws = new WebSocket(gcApi.wsUrl(gid))
      ws.onopen = () => { tries = 0; setOnline(true) }
      ws.onmessage = (ev) => {
        let e: WsEvent
        try { e = JSON.parse(ev.data) } catch { return }
        if (e.type === 'snapshot') { stick.current = true; setMsgs(e.messages); setHasMore(e.has_more); setRunning(e.running || {}); setQueue(e.queue || []); setLoaded(true) }
        else if (e.type === 'message') setMsgs((l) => l.some((m) => m.id === e.message.id) ? l.map((m) => m.id === e.message.id ? e.message : m) : [...l, e.message])
        else if (e.type === 'patch') setMsgs((l) => l.map((m) => m.id === e.id ? { ...m, ...e.patch } : m))
        else if (e.type === 'remove') setMsgs((l) => l.filter((m) => m.id !== e.id))
        else if (e.type === 'status') { setRunning(e.running || {}); setQueue(e.queue || []) }
        else if (e.type === 'group') setGroup(e.group)
      }
      ws.onclose = (ev) => {
        if (dead) return
        setOnline(false)
        if (ev.code === 4404) return
        tries = Math.min(tries + 1, 6)
        timer = window.setTimeout(connect, Math.min(500 * 2 ** tries, 15000))
      }
    }
    connect()
    return () => { dead = true; clearTimeout(timer); ws?.close() }
  }, [gid])

  // Keep the view pinned to the bottom unless the user scrolled up.
  useLayoutEffect(() => {
    const el = scroller.current
    if (el && stick.current) el.scrollTop = el.scrollHeight
  }, [msgs])
  const onScroll = () => {
    const el = scroller.current
    if (el) stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80
  }

  const loadOlder = async () => {
    if (!msgs.length) return
    setOlderBusy(true)
    const el = scroller.current, h = el?.scrollHeight || 0
    try {
      const r = await gcApi.messages(gid, msgs[0].id)
      stick.current = false
      setMsgs((l) => [...r.messages.filter((m) => !l.some((x) => x.id === m.id)), ...l])
      setHasMore(r.has_more)
      requestAnimationFrame(() => { if (el) el.scrollTop += el.scrollHeight - h })
    } catch (e) { toastError(e) } finally { setOlderBusy(false) }
  }

  const members = group?.members || []
  const byId = (id: string | null) => members.find((m) => m.id === id)
  const busy = Object.keys(running).length > 0 || queue.length > 0
  const openSession = (m: Member | undefined, sid?: string) => { if (m && sid) navigate(sessionRoute(m, sid)) }
  const stop = async (member?: string) => {
    haptic()
    const name = member ? memberName(byId(member)) : ''
    if (!await confirmDialog({ title: member ? `Stop ${name}?` : 'Stop the group?', body: member ? 'Its turn ends now and it leaves the queue.' : 'The queue is cleared and every running member stops.', confirm: 'Stop', danger: true })) return
    try { await gcApi.stop(gid, member) } catch (e) { toastError(e) }
  }
  const reset = async () => {
    haptic()
    if (!await confirmDialog({ title: 'Reset the conversation?', body: 'The current conversation is archived to History and the chat is cleared. Members start new sessions.', confirm: 'Reset' })) return
    try { await gcApi.reset(gid); toast('Conversation reset') } catch (e) { toastError(e) }
  }
  const openHistory = async () => {
    setHistOpen(true); setHistView(null); setHistLoading(true)
    try { const r = await gcApi.history(gid); setHistList(r.history) }
    catch (e) { toastError(e) } finally { setHistLoading(false) }
  }
  const viewHistory = async (hid: string) => {
    setHistLoading(true)
    try { setHistView(await gcApi.historyGet(gid, hid)) }
    catch (e) { toastError(e) } finally { setHistLoading(false) }
  }
  const deleteHistory = async (hid: string, e: Event) => {
    e.stopPropagation()
    if (!await confirmDialog({ title: 'Delete archived conversation?', body: 'This cannot be undone.', confirm: 'Delete', danger: true })) return
    try {
      await gcApi.historyDelete(gid, hid)
      setHistList((l) => l.filter((x) => x.id !== hid))
      if (histView?.id === hid) setHistView(null)
    } catch (err) { toastError(err) }
  }

  return (
    <div class="page chat-page gc-page">
      <TopBar left={<BackButton label="" onClick={() => back({ name: 'groupchats' })} />}
        right={<div class="gc-top-actions">
          <button class="icon-btn" aria-label="Conversation history" title="History" onClick={openHistory}><IconHistory /></button>
          <button class="icon-btn" aria-label="Reset conversation" title="Reset conversation" onClick={reset}><IconRefresh /></button>
          <button class="icon-btn" aria-label="Group settings" title="Settings" onClick={() => navigate({ name: 'groupchat-settings', gid })}><IconSettings /></button>
        </div>}>
        <button class="chat-title press" onClick={() => navigate({ name: 'groupchat-settings', gid })}>
          <AvatarStack members={members} size={26} max={4} />
          <span class="titles">
            <span class="t1">{group?.name || ' '}</span>
            <span class="t2">{group ? `${modeLabel(group.mode)} · ${members.length} member${members.length === 1 ? '' : 's'}${group.enabled ? '' : ' · Off'}` : ''}</span>
          </span>
        </button>
      </TopBar>
      {!online && loaded && <div class="conn-banner"><span class="spinner" style={{ width: '14px', height: '14px' }} /> Reconnecting. Members keep working.</div>}
      <div class="chat-scroll" ref={scroller} onScroll={onScroll}>
        <div class="chat-inner gc-list">
          {!loaded && <div class="chat-loading"><Spark size={28} /></div>}
          {hasMore && <div class="older">{olderBusy ? <span class="spinner" /> : <button class="btn small ghost" onClick={loadOlder}>Load earlier messages</button>}</div>}
          {loaded && !msgs.length && (
            <div class="chat-empty rise">
              <AvatarStack members={members} size={44} max={5} />
              <h2 class="serif">{group?.name || 'Group chat'}</h2>
              <p>{group?.mode === 'mention' ? 'Use @Name to talk to a member' : group?.mode === 'host' ? 'Message the host, or use @Name to talk to a member' : modeLabel(group?.mode || '')}</p>
            </div>
          )}
          {msgs.map((m) => <MessageView key={m.id} m={m} member={byId(m.member)} onOpen={openSession} onMenu={setMenu} />)}
          <div style={{ height: '8px' }} />
        </div>
      </div>
      <div class="chat-bottom">
        {busy && (
          <div class="gc-status">
            {Object.entries(running).map(([id, act]) => (
              <span key={id} class="gc-chip run">
                <MemberAvatar m={byId(id)} size={18} busy />
                <span>{memberName(byId(id), id)} · {activityLabel(act)}</span>
                <button class="gc-chip-x" aria-label={`Stop ${memberName(byId(id), id)}`} onClick={() => stop(id)}><IconClose width={12} height={12} /></button>
              </span>
            ))}
            {queue.length > 0 && <span class="gc-chip">Queued: {queue.map((id) => memberName(byId(id), id)).join(', ')}</span>}
          </div>
        )}
        <Composer gid={gid} members={members} busy={busy} onStop={() => stop()} />
      </div>
      <Sheet open={!!menu} onClose={() => setMenu(null)} title={menu ? memberName(byId(menu.member)) : ''}>
        {menu && <div class="group" style={{ marginTop: 0 }}>
          <button class="row press" disabled={!menu.session_id || !byId(menu.member)} onClick={() => { const m = menu; setMenu(null); openSession(byId(m.member), m.session_id) }}>
            <span class="label"><IconChevron width={18} height={18} /> Open session<span class="hint">See tools and thinking behind this reply</span></span>
          </button>
          <button class="row press" onClick={() => { navigator.clipboard?.writeText(menu.text).catch(() => {}); setMenu(null) }}>
            <span class="label">Copy text</span>
          </button>
        </div>}
      </Sheet>
      <Sheet open={histOpen} onClose={() => { setHistOpen(false); setHistView(null) }} title={histView ? histView.title : 'History'}>
        {histLoading ? <div class="chat-loading"><Spark size={24} /></div>
          : histView ? (
            <div class="gc-history-view">
              <div class="gc-history-bar">
                <button class="btn small ghost" onClick={() => setHistView(null)}><IconBack width={16} height={16} /> Back</button>
                <span class="gc-muted">{histView.count} message{histView.count === 1 ? '' : 's'} · {msgTime(histView.archived_at)}</span>
              </div>
              <div class="gc-list gc-history-msgs">
                {histView.messages.map((m) => <MessageView key={m.id} m={m} member={byId(m.member)} onOpen={openSession} onMenu={setMenu} />)}
              </div>
            </div>
          ) : !histList.length ? (
            <div class="gc-empty" style={{ padding: '28px 16px' }}><p>No archived conversations yet.</p></div>
          ) : (
            <div class="group" style={{ marginTop: 0 }}>
              {histList.map((h) => (
                <div key={h.id} class="row">
                  <button class="label press" style={{ textAlign: 'left' }} onClick={() => viewHistory(h.id)}>
                    {h.title}
                    <span class="hint">{h.count} message{h.count === 1 ? '' : 's'} · {msgTime(h.archived_at)}</span>
                  </button>
                  <button class="icon-btn" aria-label="Delete history" onClick={(e) => deleteHistory(h.id, e)}><IconTrash width={17} height={17} /></button>
                </div>
              ))}
            </div>
          )}
      </Sheet>
    </div>
  )
}

function Atts({ list }: { list: Attachment[] }) {
  if (!list?.length) return null
  const imgs = list.filter((a) => a.is_image), files = list.filter((a) => !a.is_image)
  return <>
    {imgs.length > 0 && <div class="gc-images">{imgs.map((a, i) => (
      <img key={a.id} src={a.url} alt={a.name} loading="lazy" onClick={() => openViewer(imgs.map((x) => ({ src: x.url, name: x.name })), i)} />
    ))}</div>}
    {files.map((a) => <a key={a.id} class="gc-file" href={a.url} target="_blank" rel="noopener"><IconFile width={16} height={16} /><span>{a.name}</span><span class="sz">{fmtBytes(a.size)}</span></a>)}
  </>
}

function MessageView({ m, member, onOpen, onMenu }: { m: Message; member?: Member; onOpen: (m: Member | undefined, sid?: string) => void; onMenu: (m: Message) => void }) {
  const time = msgTime(m.ts)
  if (m.divider) return <div class="gc-divider"><span>{m.text}{time && ` · ${time}`}</span></div>
  if (m.role === 'system') return <div class="gc-system"><span>{m.text}</span>{time && <span class="t">{time}</span>}</div>
  if (m.role === 'user') {
    const name = m.user_name || 'You'
    return (
      <div class="gc-msg me">
        <div class="gc-body">
          <div class="gc-meta"><span class="t">{time}</span>{m.source && m.source !== 'web' && <span class="gc-src">Telegram</span>}<span class="n">{name}</span></div>
          {m.text && <div class="gc-bubble user">{m.text}</div>}
          <Atts list={m.attachments} />
        </div>
        <span class="gc-av"><MemberAvatar m={{ avatar: 'crab:pink' }} size={34} /></span>
      </div>
    )
  }
  const live = m.status === 'streaming'
  const name = memberName(member, m.member || 'Member')
  return (
    <div class={`gc-msg ${live ? 'live' : ''}`}>
      <button class="gc-av press" aria-label={`Open ${name}'s session`} onClick={() => onOpen(member, m.session_id)}><MemberAvatar m={member} size={34} busy={live} /></button>
      <div class="gc-body">
        <div class="gc-meta"><span class="n">{name}</span><span class="t">{time}</span>
          {m.session_id && member && <button class="gc-open" aria-label="Open session" title="Open session" onClick={() => onOpen(member, m.session_id)}><IconChevron width={13} height={13} /></button>}
        </div>
        <div class="gc-bubble" onContextMenu={(e) => { e.preventDefault(); onMenu(m) }} onDblClick={() => onMenu(m)}>
          {m.text ? <div class={`md ${live ? 'streaming' : ''}`} dangerouslySetInnerHTML={{ __html: renderMd(m.text, live) }} />
            : live ? null : <span class="gc-muted">(empty)</span>}
          {live && (
            m.activity === 'waiting'
              ? <button class="gc-activity waiting" onClick={() => onOpen(member, m.session_id)}><span class="dot waiting" /> Waiting for approval. Open session</button>
              : <span class="gc-activity"><Spark size={13} /> {activityLabel(m.activity || '')}</span>
          )}
          {m.status === 'stopped' && <span class="gc-activity">Stopped</span>}
          {m.status === 'error' && <span class="gc-activity err">{m.error || 'Error'}</span>}
        </div>
        <Atts list={m.attachments} />
      </div>
    </div>
  )
}

/** Text + attachments + @ autocomplete. Sends over REST; the reply arrives on the socket. */
function Composer({ gid, members, busy, onStop }: { gid: string; members: Member[]; busy: boolean; onStop: () => void }) {
  const [text, setText] = useState('')
  const [files, setFiles] = useState<Pending[]>([])
  const [sending, setSending] = useState(false)
  const [caret, setCaret] = useState(0)
  const [sel, setSel] = useState(0)
  const ta = useRef<HTMLTextAreaElement>(null)
  const fileIn = useRef<HTMLInputElement>(null)
  const seq = useRef(0)

  useLayoutEffect(() => {
    const el = ta.current
    if (el) { el.style.height = 'auto'; el.style.height = `${Math.min(el.scrollHeight, 200)}px` }
  }, [text])

  const q = /(?:^|\s)@([^\s@]*)$/.exec(text.slice(0, caret))
  const sugg = q ? members.filter((m) => memberName(m).toLowerCase().startsWith(q[1].toLowerCase())).slice(0, 8) : []
  const pickMention = (m: Member) => {
    if (!q) return
    const start = caret - q[1].length - 1
    const ins = `@${memberName(m)} `
    const next = text.slice(0, start) + ins + text.slice(caret)
    setText(next)
    const pos = start + ins.length
    requestAnimationFrame(() => { ta.current?.focus(); ta.current?.setSelectionRange(pos, pos); setCaret(pos) })
  }

  const addFiles = (list: FileList | File[] | null) => {
    for (const file of Array.from(list || [])) {
      const key = ++seq.current
      setFiles((l) => [...l, { key, file }])
      gcApi.upload(gid, file)
        .then((att) => setFiles((l) => l.map((f) => f.key === key ? { ...f, att } : f)))
        .catch((e) => { toastError(e); setFiles((l) => l.map((f) => f.key === key ? { ...f, error: true } : f)) })
    }
  }
  const uploading = files.some((f) => !f.att && !f.error)
  const canSend = !sending && !uploading && (!!text.trim() || files.some((f) => f.att))

  const submit = async () => {
    if (!canSend) return
    setSending(true)
    try {
      await gcApi.send(gid, text.trim(), files.filter((f) => f.att).map((f) => f.att!.id))
      setText(''); setFiles([])
    } catch (e) { toastError(e) } finally { setSending(false) }
  }
  const onKey = (e: KeyboardEvent) => {
    if (sugg.length) {
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') { e.preventDefault(); setSel((i) => (i + (e.key === 'ArrowDown' ? 1 : sugg.length - 1)) % sugg.length); return }
      if (e.key === 'Enter' || e.key === 'Tab') { e.preventDefault(); pickMention(sugg[Math.min(sel, sugg.length - 1)]); return }
    }
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing && matchMedia('(hover: hover)').matches) { e.preventDefault(); submit() }
  }
  const track = (e: Event) => setCaret((e.target as HTMLTextAreaElement).selectionStart || 0)

  return (
    <div class="composer-wrap" onDragOver={(e) => e.preventDefault()} onDrop={(e) => { e.preventDefault(); addFiles(e.dataTransfer?.files || null) }}>
      {sugg.length > 0 && (
        <div class="slash-pop pop gc-mentions">
          {sugg.map((m, i) => (
            <button key={m.id} class={i === sel ? 'on' : ''} onMouseDown={(e) => { e.preventDefault(); pickMention(m) }}>
              <MemberAvatar m={m} size={20} /> {memberName(m)}
            </button>
          ))}
        </div>
      )}
      <div class={`composer ${busy ? 'busy' : ''}`}>
        {files.length > 0 && (
          <div class="att-strip">
            {files.map((f) => (
              <div key={f.key} class={`att-chip pop ${f.error ? 'err' : ''}`}>
                <span class="att-icon"><IconFile width={18} height={18} /></span>
                <span class="att-meta">
                  <span class="att-name">{f.file.name}</span>
                  <span class="att-size">{f.error ? 'Failed' : f.att ? fmtBytes(f.att.size) : 'Uploading'}</span>
                </span>
                <button class="att-x" aria-label="Remove" onClick={() => setFiles((l) => l.filter((x) => x.key !== f.key))}>×</button>
              </div>
            ))}
          </div>
        )}
        <textarea ref={ta} rows={1} value={text} enterkeyhint="enter" placeholder={busy ? 'Message (sent after the current replies)' : 'Message, @ to mention'}
          onInput={(e) => { setText((e.target as HTMLTextAreaElement).value); track(e); setSel(0) }}
          onKeyDown={onKey} onKeyUp={track} onClick={track}
          onPaste={(e) => { const f = e.clipboardData?.files; if (f && f.length) { e.preventDefault(); addFiles(f) } }} />
        <div class="composer-bar">
          <button class="icon-btn" aria-label="Attach" onClick={() => fileIn.current?.click()}><IconPaperclip /></button>
          <span style={{ flex: 1 }} />
          {busy && <button class="send-btn stop pop" aria-label="Stop everyone" onClick={onStop}><IconStop /></button>}
          <button class={`send-btn ${canSend ? 'ready' : ''}`} aria-label="Send" disabled={!canSend} onClick={submit}><IconSend /></button>
        </div>
      </div>
      <input ref={fileIn} type="file" multiple hidden onChange={(e) => { addFiles((e.target as HTMLInputElement).files); (e.target as HTMLInputElement).value = '' }} />
    </div>
  )
}
