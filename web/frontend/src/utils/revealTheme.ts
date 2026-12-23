import { flushSync } from 'react-dom'

let current: ViewTransition | undefined

// 仅用户主动切换主题时触发一次圆形/扇形扩散；读入偏好或减少动效时直接切换。
export function revealTheme(button: HTMLElement, apply: () => void, shape: 'fan' | 'semicircle' = 'semicircle') {
  if (!document.startViewTransition
    || window.matchMedia('(prefers-reduced-motion: reduce)').matches
    || button.getAttribute('aria-checked') === 'true') {
    apply()
    return
  }
  const rect = button.getBoundingClientRect()
  const x = rect.left + rect.width / 2
  const y = rect.top + rect.height / 2
  const edgeX = x > innerWidth / 2 ? innerWidth : 0
  const edgeY = shape === 'fan' ? 0 : y
  const radius = Math.hypot(innerWidth, Math.max(edgeY, innerHeight - edgeY))
  const root = document.documentElement
  root.dataset.themeReveal = ''
  root.style.setProperty('--theme-origin', `${x}px ${y}px`)
  root.style.setProperty('--theme-edge', `${edgeX}px ${edgeY}px`)
  root.style.setProperty('--theme-radius', `${radius}px`)
  const transition = document.startViewTransition(() => flushSync(apply))
  current = transition
  const cleanup = () => {
    if (current !== transition) return
    current = undefined
    delete root.dataset.themeReveal
    root.style.removeProperty('--theme-origin')
    root.style.removeProperty('--theme-edge')
    root.style.removeProperty('--theme-radius')
  }
  void transition.finished.then(cleanup, cleanup)
  void transition.ready.catch(() => {})
}
