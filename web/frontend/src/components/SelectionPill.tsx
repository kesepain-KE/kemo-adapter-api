import { useLayoutEffect, useRef } from 'react'

// 共享高亮胶囊：在同一坐标系内做 WAAPI 弹性飞跃与 ResizeObserver 落点校准。
export function SelectionPill({
  value,
  elastic = false,
  selector = '.nav-item.active, button[aria-selected="true"], button[aria-current="page"], .provider-item.selected, .plugin-list-item.selected, .provider-tab.active, .key-model-provider.active',
}: {
  value: string
  elastic?: boolean
  selector?: string
}) {
  const ref = useRef<HTMLSpanElement>(null)
  useLayoutEffect(() => {
    const pill = ref.current
    if (!pill) return
    const host = pill.parentElement
    if (!host) return
    const target = host.querySelector<HTMLElement>(selector)
    if (!target) { pill.hidden = true; return }
    const before = pill.hidden || !pill.style.width ? null : pill.getBoundingClientRect()
    pill.hidden = false
    const place = () => {
      let left = 0
      let top = 0
      for (let el: HTMLElement | null = target; el && el !== host; el = el.offsetParent as HTMLElement | null) {
        left += el.offsetLeft
        top += el.offsetTop
      }
      Object.assign(pill.style, {
        left: `${left}px`,
        top: `${top}px`,
        width: `${target.offsetWidth}px`,
        height: `${target.offsetHeight}px`,
      })
    }
    pill.getAnimations?.().forEach(animation => animation.cancel())
    place()
    if (before?.width && pill.animate && !window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      const after = pill.getBoundingClientRect()
      const dx = before.left - after.left + (before.width - after.width) / 2
      const dy = before.top - after.top + (before.height - after.height) / 2
      if (after.width && after.height && Math.hypot(dx, dy) > 1) {
        const vertical = Math.abs(dy) > Math.abs(dx)
        const distance = Math.hypot(dx, dy)
        const stretch = 1 + Math.min(.65, distance / 300)
        if (elastic) {
          const overshoot = Math.min(.055, 6 / distance)
          const length = 1 + Math.min(.34, distance / 530)
          const frame = (offset: number, remaining: number, x: number, y: number, easing: string) => ({
            offset,
            easing,
            transform: `translate(${dx * remaining}px, ${dy * remaining}px) scale(${x}, ${y})`,
          })
          pill.animate([
            frame(0, 1, before.width / after.width, before.height / after.height, 'cubic-bezier(.32,0,.64,.6)'),
            frame(.32, .46, vertical ? .94 : length, vertical ? length : .94, 'cubic-bezier(.22,.52,.5,1)'),
            frame(.61, -overshoot, vertical ? 1.035 : .95, vertical ? .95 : 1.035, 'ease-in-out'),
            frame(.82, overshoot * .24, 1.012, .994, 'ease-in-out'),
            frame(1, 0, 1, 1, 'linear'),
          ], { duration: 425 + Math.min(85, distance / 5) })
        } else {
          pill.animate([
            { transform: `translate(${dx}px, ${dy}px) scale(${before.width / after.width}, ${before.height / after.height})` },
            { transform: `translate(${dx * .42}px, ${dy * .42}px) scale(${vertical ? .97 : stretch}, ${vertical ? stretch : .97})`, offset: .42 },
            { transform: 'scale(1)' },
          ], { duration: 365, easing: 'cubic-bezier(.25,.85,.42,1.15)' })
        }
      }
    }
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(place) : null
    observer?.observe(host)
    host.querySelectorAll(':scope > :not(.selection-pill)').forEach(item => observer?.observe(item))
    observer?.observe(target)
    window.addEventListener('resize', place)
    return () => {
      observer?.disconnect()
      window.removeEventListener('resize', place)
    }
  }, [value, elastic, selector])

  return <span ref={ref} className="selection-pill" aria-hidden="true" />
}
