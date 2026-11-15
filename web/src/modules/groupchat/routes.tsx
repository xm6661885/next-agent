// GroupChat pages (More tab). Mirrors docs/protocol-groupchat.md.

import type { Route } from '../../lib/router'
import { GroupList } from './Home'
import { GroupChatPage } from './Chat'
import { GroupSettings } from './GroupSettings'

export function GroupchatRoute(r: Route) {
  switch (r.name) {
    case 'groupchats': return <GroupList />
    case 'groupchat': return <GroupChatPage key={r.gid} gid={r.gid} />
    case 'groupchat-settings': return <GroupSettings key={r.gid} gid={r.gid} />
    case 'new-groupchat': return <GroupSettings key="new" />
  }
  return null
}
