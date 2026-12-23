import { useSyncExternalStore } from 'react'

export type Theme = 'light' | 'dark'
export type FontSize = 'small' | 'medium' | 'large'
export type Density = 'comfortable' | 'compact' | 'dense'

export const fontSizeLabels: Record<FontSize, string> = {
  small: '小',
  medium: '中',
  large: '大',
}

export const densityLabels: Record<Density, string> = {
  comfortable: '舒适',
  compact: '紧凑',
  dense: '高密度',
}

interface AppearanceState {
  theme: Theme
  fontSize: FontSize
  density: Density
}

const KEYS = {
  theme: 'kemo.gateway.theme',
  fontSize: 'kemo.gateway.fontSize',
  density: 'kemo.gateway.density',
} as const

function readAllowed<T extends string>(key: string, allowed: readonly T[], fallback: T): T {
  try {
    const value = localStorage.getItem(key) as T | null
    return value && allowed.includes(value) ? value : fallback
  } catch {
    return fallback
  }
}

function initialTheme(): Theme {
  try {
    const saved = localStorage.getItem(KEYS.theme)
    if (saved === 'light' || saved === 'dark') return saved
  } catch { /* ignore */ }
  return 'light'
}

let state: AppearanceState = {
  theme: initialTheme(),
  fontSize: readAllowed(KEYS.fontSize, ['small', 'medium', 'large'], 'medium'),
  density: readAllowed(KEYS.density, ['comfortable', 'compact', 'dense'], 'comfortable'),
}

function applyToDocument(next: AppearanceState) {
  const root = document.documentElement
  root.dataset.theme = next.theme
  root.dataset.fontsize = next.fontSize === 'small' ? 'compact' : next.fontSize === 'large' ? 'large' : 'default'
  root.dataset.density = next.density
}

applyToDocument(state)

const listeners = new Set<() => void>()

function emit(next: AppearanceState) {
  state = next
  applyToDocument(state)
  listeners.forEach(listener => listener())
}

export function getAppearance() {
  return state
}

export function setTheme(theme: Theme) {
  try { localStorage.setItem(KEYS.theme, theme) } catch { /* ignore */ }
  emit({ ...state, theme })
}

export function setFontSize(fontSize: FontSize) {
  try { localStorage.setItem(KEYS.fontSize, fontSize) } catch { /* ignore */ }
  emit({ ...state, fontSize })
}

export function setDensity(density: Density) {
  try { localStorage.setItem(KEYS.density, density) } catch { /* ignore */ }
  emit({ ...state, density })
}

const subscribe = (listener: () => void) => {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function useAppearance() {
  return useSyncExternalStore(subscribe, getAppearance)
}
