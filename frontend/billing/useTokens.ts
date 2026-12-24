import { ref, computed } from 'vue'
import { defineStore } from 'pinia'
import { api } from '../api/client'
import type { TokenBalance, Transaction, SubscriptionInfo, Pack, Tier, UsageSummary, HistoryFilter, SpendingCap, AutotopupSettings } from './types'

/** The server's own words when it sent some, else plain ones. Never "Failed to fetch". */
function errorText(e: any, fallback: string): string {
  const detail = e?.body?.detail
  return typeof detail === 'string' && detail ? detail : fallback
}

export const useTokenStore = defineStore('zugatokens', () => {
  // ── State ────────────────────────────────────────────────────────
  const balance = ref<TokenBalance | null>(null)
  const transactions = ref<Transaction[]>([])
  const subscription = ref<SubscriptionInfo>({ subscribed: false })
  const packs = ref<Pack[]>([])
  const tiers = ref<Tier[]>([])
  const loading = ref(false)
  const purchaseLoading = ref<string | null>(null)
  const purchaseError = ref<string | null>(null)
  const cancelError = ref<string | null>(null)
  const usage = ref<UsageSummary | null>(null)
  const historyFilter = ref<HistoryFilter>({ type: null, days: null })
  const spendingCap = ref<SpendingCap | null>(null)
  const autotopup = ref<AutotopupSettings>({ available: false })

  // ── Computed ─────────────────────────────────────────────────────
  const balancePercent = computed(() => {
    if (!balance.value || balance.value.total === 0) return { free: 0, sub: 0, purchased: 0 }
    const t = balance.value.total
    return {
      free: (balance.value.free / t) * 100,
      sub: (balance.value.subscription / t) * 100,
      purchased: (balance.value.purchased / t) * 100,
    }
  })

  const hasBalance = computed(() => {
    if (!balance.value) return false
    return balance.value.is_unlimited || balance.value.total > 0
  })

  // ── Actions ──────────────────────────────────────────────────────
  function _notify() {
    window.dispatchEvent(new CustomEvent('zugatokens-updated'))
  }

  async function fetchBalance() {
    try {
      balance.value = await api.get<TokenBalance>('/api/tokens/balance')
    } catch (e) {
      console.error('Failed to fetch token balance:', e)
    }
  }

  async function fetchAll() {
    loading.value = true
    try {
      const [bal, txHistory, sub] = await Promise.all([
        api.get<TokenBalance>('/api/tokens/balance'),
        api.get<{ transactions: Transaction[] }>('/api/tokens/history?limit=30'),
        api.get<SubscriptionInfo>('/api/tokens/subscription'),
      ])
      balance.value = bal
      transactions.value = txHistory.transactions
      subscription.value = sub
    } catch (e) {
      console.error('Failed to load token data:', e)
    } finally {
      loading.value = false
    }
    // Usage breakdown + cap + auto top-up are non-blocking — load after core data.
    fetchUsage(usage.value?.period_days || 30)
    fetchCap()
    fetchAutotopup()
  }

  async function fetchUsage(days = 30) {
    try {
      usage.value = await api.get<UsageSummary>(`/api/tokens/usage?days=${days}`)
    } catch (e) {
      console.error('Failed to load token usage:', e)
    }
  }

  /** Re-fetch the transaction list honoring the current historyFilter. */
  async function fetchHistory(filter?: Partial<HistoryFilter>) {
    if (filter) historyFilter.value = { ...historyFilter.value, ...filter }
    const params = new URLSearchParams({ limit: '200' })
    if (historyFilter.value.type) params.set('type', historyFilter.value.type)
    if (historyFilter.value.days) params.set('days', String(historyFilter.value.days))
    try {
      const data = await api.get<{ transactions: Transaction[] }>(`/api/tokens/history?${params}`)
      transactions.value = data.transactions
    } catch (e) {
      console.error('Failed to load history:', e)
    }
  }

  async function fetchCap() {
    try {
      spendingCap.value = await api.get<SpendingCap>('/api/tokens/spending-cap')
    } catch (e) {
      console.error('Failed to load spending cap:', e)
    }
  }

  /** Set (number) or clear (null) the monthly spending cap. */
  async function setCap(capTokens: number | null) {
    try {
      spendingCap.value = await api.post<SpendingCap>('/api/tokens/spending-cap', { cap_tokens: capTokens })
      _notify()
    } catch (e) {
      console.error('Failed to set spending cap:', e)
      throw e
    }
  }

  async function fetchAutotopup() {
    try {
      autotopup.value = await api.get<AutotopupSettings>('/api/tokens/autotopup')
    } catch (e) {
      console.error('Failed to load auto top-up:', e)
      autotopup.value = { available: false }
    }
  }

  async function setAutotopup(patch: { enabled?: boolean; threshold?: number | null; pack?: string | null }) {
    autotopup.value = await api.post<AutotopupSettings>('/api/tokens/autotopup', patch)
    _notify()
  }

  /** Create a SetupIntent for saving a card. Returns the client_secret. */
  async function createSetupIntent(): Promise<{ client_secret: string }> {
    return api.post<{ client_secret: string }>('/api/tokens/setup-intent')
  }

  async function loadPacks() {
    try {
      const data = await api.get<{ topup_packs: Pack[]; subscription_tiers: Tier[] }>('/api/tokens/packs')
      packs.value = data.topup_packs
      tiers.value = data.subscription_tiers
    } catch (e) {
      console.error('Failed to load packs:', e)
    }
  }

  async function buyPack(packId: string) {
    purchaseLoading.value = packId
    purchaseError.value = null
    try {
      const { checkout_url } = await api.post<{ checkout_url: string }>('/api/tokens/purchase', { pack: packId })
      window.location.href = checkout_url
    } catch (e: any) {
      console.error('Purchase failed:', e)
      purchaseError.value = errorText(e, 'We could not start the checkout. Nothing was charged. Please try again.')
      purchaseLoading.value = null
    }
  }

  async function subscribeTier(tierId: string) {
    purchaseLoading.value = tierId
    purchaseError.value = null
    try {
      const { checkout_url } = await api.post<{ checkout_url: string }>('/api/tokens/subscribe', { tier: tierId })
      window.location.href = checkout_url
    } catch (e: any) {
      console.error('Subscribe failed:', e)
      purchaseError.value = errorText(e, 'We could not start the checkout. Nothing was charged. Please try again.')
      purchaseLoading.value = null
    }
  }

  async function cancelSubscription() {
    if (!confirm('Cancel your subscription? You\'ll keep remaining tokens until the end of your billing period.')) return
    cancelError.value = null
    try {
      await api.post('/api/tokens/cancel-subscription')
      await fetchAll()
      _notify()
    } catch (e) {
      console.error('Cancel failed:', e)
      // The request may have died after the server acted, so don't claim either way.
      cancelError.value = `${errorText(e, 'Something went wrong.')} We could not confirm the cancellation, so your plan may still renew. Try again, or cancel from Manage billing.`
    }
  }

  async function openBillingPortal() {
    // CA ARL: redirect to Stripe Customer Portal — the canonical
    // online-cancellation surface. Returns user to /account/billing.
    try {
      const { portal_url } = await api.post<{ portal_url: string }>('/api/tokens/portal')
      window.location.href = portal_url
    } catch (e: any) {
      console.error('Open billing portal failed:', e)
      alert(e?.body?.detail || 'Could not open billing portal. Try again or contact support.')
    }
  }

  async function refresh() {
    await fetchAll()
    _notify()
  }

  return {
    // State
    balance,
    transactions,
    subscription,
    packs,
    tiers,
    loading,
    purchaseLoading,
    purchaseError,
    cancelError,
    usage,
    historyFilter,
    spendingCap,
    autotopup,
    // Computed
    balancePercent,
    hasBalance,
    // Actions
    fetchBalance,
    fetchAll,
    fetchUsage,
    fetchHistory,
    fetchCap,
    setCap,
    fetchAutotopup,
    setAutotopup,
    createSetupIntent,
    loadPacks,
    buyPack,
    subscribeTier,
    cancelSubscription,
    openBillingPortal,
    refresh,
  }
})
