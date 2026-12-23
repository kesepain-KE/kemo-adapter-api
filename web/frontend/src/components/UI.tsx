import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { AlertCircle, Check, Sparkles, X } from 'lucide-react'
import type { Health, Verification } from '../data/types'
import { useTransitionPresence } from '../hooks/useTransitionPresence'
import { t } from '../i18n'
import {
  installModalOriginTracker,
  panelMotion,
  readModalOrigin,
  resolveOriginRect,
  type CapturedOrigin,
} from '../utils/modalMotion'
import { showToast, subscribeToasts, type ToastOptions, type ToastRecord } from '../utils/refreshFeedback'
import { ExitFrame } from './ExitFrame'

installModalOriginTracker()

/* ------------------------------ toasts ------------------------------ */

type ToastFn = (text: string, options?: ToastOptions) => void

const ToastContext = createContext<ToastFn>((text, options) => showToast(text, options))

export function ToastProvider({ children }: { children: ReactNode }) {
  const [items, setItems] = useState<ToastRecord[]>([])

  useEffect(() => subscribeToasts(setItems), [])

  return (
    <ToastContext.Provider value={showToast}>
      {children}
      <div className="toast-stack" aria-live="polite">
        {items.map((item) => (
          <div
            className={`toast is-${item.kind}${item.leaving ? ' is-leaving' : ''}`}
            data-slot={item.slot}
            key={item.id}
          >
            {item.slot === 'refresh-egg'
              ? <Sparkles size={14} strokeWidth={2.2} />
              : item.kind === 'error'
                ? <AlertCircle size={14} strokeWidth={2.2} />
                : <Check size={14} strokeWidth={2.4} />}
            <span>{item.text}</span>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  )
}

export function useToast(): ToastFn {
  return useContext(ToastContext)
}

/* ------------------------------ page header ------------------------------ */

export function PageHeader({
  title,
  desc,
  actions,
  meta,
}: {
  title: string
  desc?: string
  actions?: ReactNode
  meta?: ReactNode
}) {
  return (
    <header className="page-head">
      <div>
        <h1 className="page-title">{t(title)}</h1>
        {desc ? <p className="page-desc">{t(desc)}</p> : null}
        {meta ? <div className="page-meta">{meta}</div> : null}
      </div>
      {actions ? <div className="page-actions">{actions}</div> : null}
    </header>
  )
}

/* ------------------------------ status ------------------------------ */

const HEALTH_LABEL: Record<Health, string> = {
  healthy: '正常',
  cooldown: '冷却中',
  exhausted: '已耗尽',
  disabled: '已禁用',
}

const HEALTH_DOT: Record<Health, string> = {
  healthy: 'dot-green',
  cooldown: 'dot-amber',
  exhausted: 'dot-red',
  disabled: 'dot-gray',
}

export function HealthDot({ status }: { status: Health }) {
  return <span className={`dot ${HEALTH_DOT[status]}`} />
}

export function HealthStatus({ status }: { status: Health }) {
  return (
    <span className="status">
      <HealthDot status={status} />
      {t(HEALTH_LABEL[status])}
    </span>
  )
}

const VERIFY_LABEL: Record<Verification, string> = {
  verified: '已验证',
  declared: '已声明',
  unknown: '未知',
  unsupported: '不支持',
}

const VERIFY_CLASS: Record<Verification, string> = {
  verified: 'green',
  declared: 'amber',
  unknown: '',
  unsupported: 'red',
}

export function VerifyBadge({ status }: { status: Verification }) {
  return <span className={`tag ${VERIFY_CLASS[status]}`}>{t(VERIFY_LABEL[status])}</span>
}

/* ------------------------------ toggle ------------------------------ */

export function Toggle({
  checked,
  onChange,
  disabled,
  label,
}: {
  checked: boolean
  onChange: (value: boolean) => void
  disabled?: boolean
  label?: string
}) {
  const control = (
    <button
      type="button"
      className={`toggle${checked ? ' on' : ''}`}
      aria-pressed={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(!checked)}
    />
  )
  if (!label) return control
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
      {control}
      <span style={{ fontSize: 11.5, color: 'var(--text-tertiary)' }}>{label}</span>
    </span>
  )
}

/* ------------------------------ modal ------------------------------ */

export function Modal({
  open,
  onClose,
  title,
  subtitle,
  children,
  footer,
  width,
}: {
  open: boolean
  onClose: () => void
  title: string
  subtitle?: string
  children: ReactNode
  footer?: ReactNode
  width?: number
}) {
  const [closing, setClosing] = useState(false)
  const overlayRef = useRef<HTMLDivElement>(null)
  const modalRef = useRef<HTMLDivElement>(null)
  const originRef = useRef<CapturedOrigin | undefined>(undefined)
  const motionRef = useRef<Animation | undefined>(undefined)
  const wasActiveRef = useRef(false)

  const active = open && !closing
  const present = useTransitionPresence(active, overlayRef, 'opacity')

  useEffect(() => {
    if (!open && closing) setClosing(false)
  }, [open, closing])

  useEffect(() => {
    if (closing && !present && open) onClose()
  }, [closing, present, open, onClose])

  const dismiss = useCallback(() => {
    if (!open || closing) return
    setClosing(true)
  }, [open, closing])

  useLayoutEffect(() => {
    if (!present) {
      wasActiveRef.current = false
      originRef.current = undefined
      motionRef.current?.cancel()
      motionRef.current = undefined
      return
    }
    const modal = modalRef.current
    if (!modal) return
    if (active && !wasActiveRef.current) {
      wasActiveRef.current = true
      originRef.current = readModalOrigin()
      motionRef.current = panelMotion(modal, resolveOriginRect(originRef.current), true, motionRef.current)
    } else if (!active && wasActiveRef.current) {
      wasActiveRef.current = false
      motionRef.current = panelMotion(modal, resolveOriginRect(originRef.current), false, motionRef.current)
    }
  }, [active, present])

  useLayoutEffect(() => () => {
    motionRef.current?.cancel()
    motionRef.current = undefined
  }, [])

  useEffect(() => {
    if (!active) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') dismiss()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [active, dismiss])

  if (!present) return null
  return (
    <div
      ref={overlayRef}
      className="overlay"
      inert={!active}
      aria-hidden={!active}
      onMouseDown={(event) => { if (active && event.target === event.currentTarget) dismiss() }}
    >
      <div ref={modalRef} className="modal" style={width ? { maxWidth: width } : undefined} role="dialog" aria-modal="true" aria-label={title}>
        <ExitFrame exiting={!active && present}>
          <div className="modal-head">
            <div style={{ minWidth: 0 }}>
              <div className="modal-title">{t(title)}</div>
              {subtitle ? <div className="modal-sub">{t(subtitle)}</div> : null}
            </div>
            <button type="button" className="icon-btn" style={{ marginLeft: 'auto' }} onClick={dismiss} aria-label={t('关闭')}>
              <X size={15} />
            </button>
          </div>
          <div className="modal-body">{children}</div>
          {footer ? <div className="modal-foot">{footer}</div> : null}
        </ExitFrame>
      </div>
    </div>
  )
}

/* ------------------------------ misc ------------------------------ */

export function EmptyState({ title, desc, icon }: { title: string; desc?: string; icon?: ReactNode }) {
  return (
    <div className="empty">
      {icon ? <div className="empty-icon">{icon}</div> : null}
      <div className="empty-title">{title}</div>
      {desc ? <div className="empty-desc">{desc}</div> : null}
    </div>
  )
}

export function useDelayedBusy(): [boolean, (run: () => void, ms?: number) => void] {
  const [busy, setBusy] = useState(false)
  const run = useCallback((action: () => void, ms = 600) => {
    setBusy(true)
    window.setTimeout(() => {
      setBusy(false)
      action()
    }, ms)
  }, [])
  return [busy, run]
}

export function useNow(interval = 30_000): Date {
  const [now, setNow] = useState(() => new Date())
  useEffect(() => {
    const timer = window.setInterval(() => setNow(new Date()), interval)
    return () => window.clearInterval(timer)
  }, [interval])
  return now
}
