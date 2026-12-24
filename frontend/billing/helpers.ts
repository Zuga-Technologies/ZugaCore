export const txTypeLabel: Record<string, string> = {
  spend: 'Used',
  purchase: 'Purchased',
  welcome_grant: 'Welcome Bonus',
  subscription: 'Subscription',
  grant: 'Bonus',
  expire: 'Expired',
  refund: 'Refund',
}

export function formatDate(iso: string | null): string {
  if (!iso) return ''
  const d = new Date(iso)
  const now = new Date()
  const isToday = d.toDateString() === now.toDateString()
  if (isToday) return 'Today'
  const yesterday = new Date(now)
  yesterday.setDate(yesterday.getDate() - 1)
  if (d.toDateString() === yesterday.toDateString()) return 'Yesterday'
  return d.toLocaleDateString('en-US', { month: 'short', day: 'numeric' })
}

export function formatReason(reason: string | null): string {
  if (!reason) return ''
  return reason.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase())
}
