import { useEffect, useId, useState, type FocusEvent, type PointerEvent } from 'react'
import { createPortal } from 'react-dom'

export function useRailHint(enabled: boolean, label: string, count?: string | number) {
  const [anchor, setAnchor] = useState<DOMRect | null>(null)
  const id = useId()
  const close = () => setAnchor(null)

  useEffect(() => {
    if (!enabled) close()
    if (!enabled || !anchor) return
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') close() }
    window.addEventListener('resize', close)
    window.addEventListener('keydown', escape)
    return () => {
      window.removeEventListener('resize', close)
      window.removeEventListener('keydown', escape)
    }
  }, [anchor, enabled])

  const rect = enabled ? anchor : null
  return {
    trigger: enabled ? {
      title: rect ? undefined : label,
      'aria-describedby': rect ? id : undefined,
      onPointerEnter: (event: PointerEvent<HTMLElement>) => {
        if (event.pointerType === 'mouse') setAnchor(event.currentTarget.getBoundingClientRect())
      },
      onPointerLeave: close,
      onPointerDown: close,
      onFocus: (event: FocusEvent<HTMLElement>) => {
        if (event.currentTarget.matches(':focus-visible')) setAnchor(event.currentTarget.getBoundingClientRect())
      },
      onBlur: close,
    } : {},
    hint: rect && createPortal(
      <span id={id} className="rail-hint" role="tooltip"
        style={{ left: rect.right + 14, top: rect.top + rect.height / 2 }}>
        {label}{count != null ? <b>{count}</b> : null}
      </span>,
      document.body,
    ),
  }
}
