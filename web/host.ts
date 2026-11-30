import type { Component } from 'vue'

/** What the Foxran WebUI exposes to extension bundles on window.Foxran. */
type FoxranHost = {
  registerPlugin(plugin: unknown): void
  api: {
    get<T = any>(url: string, config?: unknown): Promise<{ data: T }>
    post<T = any>(url: string, body?: unknown): Promise<{ data: T }>
    delete<T = any>(url: string): Promise<{ data: T }>
  }
  ui: {
    AdapterFormSection: Component
    toast?: { success(message: string): void; error(message: string): void; info?(message: string): void }
    confirm?: (message: string, title?: string) => Promise<boolean>
  }
}

export const host = (window as any).Foxran as FoxranHost
export const { AdapterFormSection } = host.ui
export const PREFIX = '/v1/plugins/terminal'

export function errorText(err: any): string {
  return err?.response?.data?.detail || err?.message || String(err)
}

/** Short-lived token for WebSockets (the browser cannot set headers on them); same cache as the chat page. */
export async function wsToken(): Promise<string> {
  const cached = localStorage.getItem('ws_token') || ''
  const exp = Number(localStorage.getItem('ws_token_exp') || 0)
  if (cached && exp - Date.now() / 1000 > 10) return cached
  const res = await host.api.get('/v1/auth/ws-token')
  const token = res.data?.token || ''
  if (token) {
    localStorage.setItem('ws_token', token)
    if (res.data?.expires_at) localStorage.setItem('ws_token_exp', String(res.data.expires_at))
  }
  return token
}

/**
 * ws(s)://host of the API, computed the way the WebUI computes it for its own chat socket
 * (services/api.ts getApiOrigin): the saved API address may lack a scheme or be relative.
 * Anything that does not yield a host falls back to this page's host: an empty host turned
 * ``wss:///api/...`` into a connection to a machine called "api".
 */
export function wsOrigin(): string {
  const pageSecure = location.protocol === 'https:'
  const fallback = `${pageSecure ? 'wss' : 'ws'}://${location.host}`
  let raw = (localStorage.getItem('api_base_url') || '').trim()
  if (!raw || raw.startsWith('/')) return fallback
  if (!/^https?:\/\//i.test(raw)) raw = `${pageSecure ? 'https' : 'http'}://${raw}`
  try {
    const url = new URL(raw)
    if (!url.host) return fallback
    const secure = url.protocol === 'https:' || pageSecure
    return `${secure ? 'wss' : 'ws'}://${url.host}`
  } catch {
    return fallback
  }
}

export function wsProtocol(token: string): string {
  const b64 = btoa(unescape(encodeURIComponent(token)))
  return `foxran.wst.${b64.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/g, '')}`
}

export type TerminalInfo = {
  id: string
  argv: string[]
  cwd: string
  cols: number
  rows: number
  title: string
  created_at: number
  last_change_at: number
  last_input_at: number
  alt_screen: boolean
  exited: boolean
  exit_code: number | null
  meta: Record<string, any>
}
