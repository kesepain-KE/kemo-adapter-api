import { useLayoutEffect, useRef } from 'react'

// 真值始终参与布局与朗读；仅首次出现有效数值时做立方缓动滚数，后续轮询直接更新。
export function CountUp({ value, label }: { value: number | null | undefined; label?: string }) {
  const ref = useRef<HTMLSpanElement>(null)
  const started = useRef(false)

  useLayoutEffect(() => {
    const node = ref.current
    if (!node || started.current || value == null || !Number.isFinite(value) || value <= 0
      || !window.matchMedia?.('(prefers-reduced-motion: no-preference)').matches) return
    const begin = performance.now() + 60
    const fmt = new Intl.NumberFormat(document.documentElement.lang || 'zh-CN')
    let frame = 0
    const isPercent = typeof label === 'string' && label.endsWith('%')
    const tick = (now: number) => {
      started.current = true
      const t = Math.max(0, (now - begin) / 460)
      if (t >= 1) { delete node.dataset.counting; return }
      const eased = 1 - (1 - t) ** 3
      node.dataset.counting = isPercent
        ? `${(value * eased).toFixed(1)}%`
        : fmt.format(Math.round(value * eased))
      frame = requestAnimationFrame(tick)
    }
    node.dataset.counting = isPercent ? '0.0%' : '0'
    frame = requestAnimationFrame(tick)
    return () => { cancelAnimationFrame(frame); delete node.dataset.counting }
  }, [value, label])

  if (value == null || !Number.isFinite(value)) return <>{label ?? '—'}</>
  return <span ref={ref} className="count-up">{label ?? value}</span>
}
