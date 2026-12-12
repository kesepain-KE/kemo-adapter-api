import { createContext, useCallback, useContext, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { useLocation } from 'react-router-dom'
import { t } from './i18n'

export type Entity = Record<string, any>
export interface ConsoleData {
  revision: string; key_revision: string
  version: Entity; protocol_version: string; runtime: Entity; health: Record<string, number>; startup: Entity
  resources: { running: Record<string, Entity>; restart_required: boolean }
  credential_health: Record<string, Record<string, Entity>>
  upstreams: Entity[]; models: Entity[]; deployments: Entity[]; keys: Entity[]
  plugin_models: Entity[]
  adapters: Entity[]; templates: Entity[]; attempts: Entity[]; settings: Entity
  cost_exchange_rates: { date: string; base: string; rates: Record<string, number> }
  model_vendors: Record<string, string>
  tokenizers: { id: string; label: string }[]
  retired_generations: number
  authentication: { required: boolean }
  permissions: { can_restart: boolean; can_manage_keys: boolean; can_manage_extensions: boolean }
}

let csrfToken = ''
export function setCsrf(value: string) { csrfToken = value }
export class ApiError extends Error {
  constructor(public status: number, message: string, public field = '', public code = '') { super(message) }
}
export async function api<T = any>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  if (init.body && !(init.body instanceof FormData)) headers.set('Content-Type', 'application/json')
  if (csrfToken) headers.set('X-CSRF-Token', csrfToken)
  const response = await fetch(`/admin/api${path}`, { ...init, headers, credentials: 'same-origin' })
  const result = await response.json()
  if (!response.ok) {
    const detail = result.detail ?? result.error?.message
    throw new ApiError(response.status,
      typeof detail === 'string' ? detail : detail?.message || t('请求失败') + ` (${response.status})`,
      detail?.field || '', detail?.code || '')
  }
  return result
}

interface ConsoleState {
  data: ConsoleData | null; error: Error | null
  dashboardPoll: number
  refresh: () => Promise<void>
  mutate: (path: string, method: string, value?: Entity, key?: boolean, expectedRevision?: string) => Promise<any>
}
type CatalogWrite = { revision: string | null; snapshot?: ConsoleData }

function writesCatalogList(path: string, method: string) {
  if (method === 'POST') return ['/upstreams', '/models', '/deployments'].includes(path)
    || /^\/upstreams\/[^/]+\/register$/.test(path)
  return (method === 'PATCH' || method === 'DELETE') && /^\/(upstreams|models|deployments)\//.test(path)
}

const Context = createContext<ConsoleState>(null!)
export function ConsoleProvider({ children }: { children: ReactNode }) {
  const { pathname } = useLocation()
  const dashboard = pathname === '/'
  const refreshInterval = dashboard ? 60_000 : 15_000
  const [data, setData] = useState<ConsoleData | null>(null)
  const [error, setError] = useState<Error | null>(null)
  const [dashboardPoll, setDashboardPoll] = useState(0)
  const [notice, setNotice] = useState('')
  const activeWrite = useRef<CatalogWrite | null>(null)
  const readId = useRef(0)
  const refresh = useCallback(async () => {
    const id = ++readId.current
    try {
      const next = await api<ConsoleData>('/console?include_attempts=false', { cache: 'no-store' })
      if (next.authentication.required && !csrfToken) {
        const session = await api('/auth/session')
        setCsrf(session.csrf_token)
      }
      if (id !== readId.current) return
      // Only a read started after the receipt can release the write gate.
      if (activeWrite.current?.revision) activeWrite.current.snapshot = next
      setData(next); setError(null)
    } catch (cause) {
      if (id === readId.current) setError(cause as Error)
      throw cause
    }
  }, [])
  useEffect(() => {
    if (data && activeWrite.current?.snapshot === data) {
      activeWrite.current = null
      setNotice('')
    }
  }, [data])
  useEffect(() => {
    void refresh().catch(() => {})
  }, [refresh])
  useEffect(() => {
    let active = true
    let timer = window.setTimeout(poll, refreshInterval)
    async function poll() {
      if (!document.hidden) {
        await refresh().catch(() => {})
        if (active && dashboard && !document.hidden) setDashboardPoll(count => count + 1)
      }
      if (active) timer = window.setTimeout(poll, refreshInterval)
    }
    return () => { active = false; window.clearTimeout(timer) }
  }, [dashboard, refresh, refreshInterval])
  const mutate = async (path: string, method: string, value: Entity = {}, key = false, expectedRevision?: string) => {
    if (!data) throw new Error(t('正在加载'))
    if (activeWrite.current) throw new Error(t('正在同步'))
    const write = () => api(path, { method, body: JSON.stringify({
      expected_revision: expectedRevision ?? (key ? data.key_revision : data.revision), value,
    }) })
    if (writesCatalogList(path, method)) {
      const pending: CatalogWrite = { revision: null }
      activeWrite.current = pending
      setNotice(t(method === 'DELETE' ? '删除中' : path.endsWith('/register') ? '检测并登记中' : '正在保存并热加载…'))
      try {
        const result = await write()
        pending.revision = result.revision
        setNotice(`${t('已完成')} · ${t('正在同步')}`)
        void refresh().catch(() => {})
        return result
      } catch (cause) {
        activeWrite.current = null
        setNotice('')
        throw cause
      }
    }
    const result = await write()
    // A successful write may contain the only copy of a newly created key.
    // refresh already exposes its error through the console state.
    await refresh().catch(() => {})
    return result
  }
  return <Context.Provider value={{ data, error, dashboardPoll, refresh, mutate }}>
    {children}
    {notice && <div className="toast-wrap" role="status"><span className="toast">{notice}</span></div>}
  </Context.Provider>
}
export const useConsole = () => useContext(Context)

export function useAction() {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function run<T,>(action: () => Promise<T>): Promise<{ result: T } | undefined> {
    setBusy(true); setError('')
    try { return { result: await action() } }
    catch (cause) { setError((cause as Error).message); return undefined }
    finally { setBusy(false) }
  }
  return { busy, error, run, clearError: () => setError('') }
}
