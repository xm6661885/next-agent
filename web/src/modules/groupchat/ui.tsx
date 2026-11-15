// Small GroupChat pieces shared by its pages.

import { AvatarBy } from '../../components/crab'
import type { Member } from './api'

export const MemberAvatar = ({ m, size = 36, busy }: { m?: Pick<Member, 'avatar' | 'avatar_url'>; size?: number; busy?: boolean }) =>
  <AvatarBy avatar={m?.avatar || 'crab:gray'} url={m?.avatar_url} size={size} busy={busy} />

/** Overlapping member avatars (first `max`, then a +N chip). */
export function AvatarStack({ members, size = 28, max = 3 }: { members: Member[]; size?: number; max?: number }) {
  const shown = members.slice(0, max)
  return (
    <span class="gc-stack" style={{ '--s': `${size}px` }}>
      {shown.map((m) => <MemberAvatar key={m.id} m={m} size={size} />)}
      {members.length > max && <span class="gc-stack-more">+{members.length - max}</span>}
    </span>
  )
}
