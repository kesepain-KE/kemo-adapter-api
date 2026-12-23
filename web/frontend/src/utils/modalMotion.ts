export interface CapturedOrigin {
  element: HTMLElement | null
  rect: DOMRect
  pathname: string
  timestamp: number
}

const ORIGIN_SELECTOR = 'button, a[href], [role="button"], summary, tr.clickable, tr[tabindex], [tabindex="0"]'
const ORIGIN_TTL_MS = 30_000

let installed = false
let lastOrigin: CapturedOrigin | null = null

function captureTarget(target: EventTarget | null) {
  if (!(target instanceof Element)) return
  const candidate = target.closest(ORIGIN_SELECTOR)
  if (!(candidate instanceof HTMLElement)) return
  if (candidate.matches(':disabled, [aria-disabled="true"]')) return
  // 弹窗自身的关闭按钮仅用于退出，不应覆盖打开弹窗时的触发锚点。
  if (candidate.closest('.modal-head')) return
  const rect = candidate.getBoundingClientRect()
  if (!rect.width || !rect.height) return
  lastOrigin = {
    element: candidate,
    rect,
    pathname: window.location.pathname,
    timestamp: performance.now(),
  }
}

export function installModalOriginTracker() {
  if (installed || typeof window === 'undefined') return
  installed = true
  window.addEventListener('pointerdown', event => captureTarget(event.target), true)
  window.addEventListener('click', event => captureTarget(event.target), true)
  window.addEventListener('keydown', event => {
    if (event.key === 'Enter' || event.key === ' ') captureTarget(event.target)
  }, true)
}

export function readModalOrigin(): CapturedOrigin | undefined {
  if (!lastOrigin) return undefined
  if (lastOrigin.pathname !== window.location.pathname) return undefined
  if (performance.now() - lastOrigin.timestamp > ORIGIN_TTL_MS) return undefined
  return lastOrigin
}

export function resolveOriginRect(origin: CapturedOrigin | undefined): DOMRect | undefined {
  if (!origin) return undefined
  if (origin.element?.isConnected) {
    const live = origin.element.getBoundingClientRect()
    if (live.width > 0 && live.height > 0) return live
  }
  return origin.rect
}

// 对齐 kemo-agent panelMotion / useSpatialPanel：从触发按钮的实时几何轮廓展开，退出时收缩回原位。
export function panelMotion(
  panel: HTMLElement,
  originRect: DOMRect | undefined,
  growing: boolean,
  previous?: Animation | null,
): Animation | undefined {
  if (!panel.animate || window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) {
    previous?.cancel()
    return undefined
  }
  const currentBox = panel.getBoundingClientRect()
  const interrupted = previous?.playState === 'running'
  previous?.cancel()
  const restingBox = panel.getBoundingClientRect()
  if (!restingBox.width || !restingBox.height) return undefined

  const fit = (box: DOMRect) => {
    const dx = box.left - restingBox.left + (box.width - restingBox.width) / 2
    const dy = box.top - restingBox.top + (box.height - restingBox.height) / 2
    return `translate(${dx}px, ${dy}px) scale(${box.width / restingBox.width}, ${box.height / restingBox.height})`
  }

  const originTransform = originRect?.width && originRect.height
    ? fit(originRect)
    : 'translateY(14px) scale(.95)'

  if (growing) {
    const startTransform = interrupted && currentBox.width ? fit(currentBox) : originTransform
    const frames: Keyframe[] = interrupted
      ? [{ transform: startTransform }, { transform: 'none', opacity: 1 }]
      : [{ transform: startTransform, opacity: originRect ? 0.55 : 0.25 }, { transform: 'none', opacity: 1 }]
    return panel.animate(frames, {
      duration: 380,
      easing: 'cubic-bezier(.22, 1, .36, 1)',
      fill: 'none',
    })
  }

  const startTransform = interrupted && currentBox.width ? fit(currentBox) : 'none'
  const frames: Keyframe[] = interrupted
    ? [{ transform: startTransform }, { transform: originTransform, opacity: 0 }]
    : [{ transform: 'none', opacity: 1 }, { transform: originTransform, opacity: 0 }]
  return panel.animate(frames, {
    duration: 220,
    easing: 'cubic-bezier(.42, 0, .35, 1)',
    fill: 'forwards',
  })
}
