import { useLayoutEffect, useRef, useState, type RefObject } from 'react'

type TransitionProp = 'transform' | 'opacity' | 'height'

// 仅等待当前浮层自身的退出过渡；快速重开时自动取消旧回调并从当前帧反向过渡。
export function useTransitionPresence(
  open: boolean,
  panel: RefObject<HTMLElement | null>,
  property: TransitionProp | readonly TransitionProp[],
) {
  const [present, setPresent] = useState(open)
  useLayoutEffect(() => {
    if (open) { setPresent(true); return }
    if (!present) return
    const transitions = panel.current?.getAnimations?.().filter(animation =>
      'transitionProperty' in animation && (typeof property === 'string'
        ? animation.transitionProperty === property
        : property.some(name => animation.transitionProperty === name)),
    )
    if (!transitions?.length) { setPresent(false); return }
    let cancelled = false
    const release = () => { if (!cancelled) setPresent(false) }
    void Promise.allSettled(transitions.map(animation => animation.finished)).then(release)
    return () => { cancelled = true }
  }, [open, panel, present, property])
  return open || present
}

type Origin = `${'top' | 'bottom'}-${'left' | 'center' | 'right'}`

export function usePopoverMotion<T extends HTMLElement = HTMLDivElement>(
  open: boolean,
  origin: Origin,
  panel?: RefObject<T | null>,
) {
  const local = useRef<T>(null)
  const ref = panel ?? local
  const present = useTransitionPresence(open, ref, 'opacity')
  return present ? { ref, 'data-popover': origin, inert: !open, 'aria-hidden': !open } : null
}
