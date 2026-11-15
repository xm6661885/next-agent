// Group chat list (More tab): groups with stacked member avatars, mode, last message, unread and running state.

import { useEffect, useState } from 'preact/hooks'
import { back, navigate } from '../../lib/router'
import { groupchatVersion, toastError } from '../../lib/store'
import { relTime } from '../../lib/util'
import { Spark } from '../../components/crab'
import { BackButton, TopBar, useScrolled } from '../../components/ui'
import { IconPlus, IconUsers } from '../../components/icons'
import { gcApi, memberName, modeLabel, type Group } from './api'
import { AvatarStack } from './ui'

export function GroupList() {
  const { scrolled, onScroll, ref } = useScrolled()
  const [groups, setGroups] = useState<Group[] | null>(null)
  useEffect(() => { gcApi.list().then((r) => setGroups(r.groups)).catch(toastError) }, [groupchatVersion.value])

  const preview = (g: Group) => {
    const l = g.last_message
    if (!l) return 'No messages yet'
    const who = l.member ? memberName(g.members.find((m) => m.id === l.member), l.member) : 'You'
    return `${who}: ${l.text.replace(/\s+/g, ' ')}`
  }

  return (
    <div class="page">
      <TopBar scrolled={scrolled} left={<BackButton onClick={() => back({ name: 'more' })} />}
        right={<button class="icon-btn" aria-label="New group" onClick={() => navigate({ name: 'new-groupchat' })}><IconPlus /></button>}>
        {scrolled && <span class="fade-in">Group chat</span>}
      </TopBar>
      <div class="page-scroll" ref={ref} onScroll={onScroll}>
        <div class="container">
          <h1 class="large-title rise">Group chat</h1>
          {groups === null ? <div class="skeleton" style={{ height: '140px', borderRadius: '20px' }} />
            : !groups.length ? (
              <div class="gc-empty rise" style={{ '--i': 1 }}>
                <span class="more-icon"><IconUsers /></span>
                <p>Put agents and assistants in one conversation.</p>
                <button class="btn primary" onClick={() => navigate({ name: 'new-groupchat' })}><IconPlus width={16} height={16} /> New group</button>
              </div>
            ) : (
              <div class="group rise" style={{ '--i': 1 }}>
                {groups.map((g) => (
                  <button key={g.id} class={`row press gc-row ${g.enabled ? '' : 'off'}`} onClick={() => navigate({ name: 'groupchat', gid: g.id })}>
                    <AvatarStack members={g.members} />
                    <span class="label">
                      <span class={`session-title ${g.unread ? 'unread' : ''}`}>{g.running && <Spark size={14} />} {g.name}</span>
                      <span class="hint gc-preview">{preview(g)}</span>
                      <span class="hint">{modeLabel(g.mode)} · {g.members.length} member{g.members.length === 1 ? '' : 's'}{g.platform ? ` · ${g.platform === 'feishu' ? 'Feishu' : 'Telegram'}` : ''}{g.enabled ? '' : ' · Off'}</span>
                    </span>
                    <span class="session-meta">{g.unread && <span class="unread-dot" aria-label="Unread" />}{g.last_message ? relTime(g.last_message.ts) : ''}</span>
                  </button>
                ))}
              </div>
            )}
        </div>
      </div>
    </div>
  )
}
