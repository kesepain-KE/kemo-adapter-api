import { useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { useConsole } from '../console'
import { usePopoverMotion } from '../hooks/useTransitionPresence'
import { t } from '../i18n'
import {
  densityLabels,
  fontSizeLabels,
  setDensity,
  setFontSize,
  setTheme,
  useAppearance,
  type Density,
  type FontSize,
} from '../store/appearance'
import { revealTheme } from '../utils/revealTheme'
import { ExitFrame } from './ExitFrame'
import { KemoIcon } from './KemoIcon'
import { ScaleControl } from './ScaleControl'
import { useToast } from './UI'

const TITLES: Record<string, string> = {
  '/': '总览',
  '/upstreams': '上游服务',
  '/models': '模型管理',
  '/advanced-plugins': '高级插件',
  '/routing': '路由策略',
  '/keys': '下游密钥',
  '/logs': '调用记录',
  '/adapters': '协议适配器',
  '/templates': '提供商模板',
  '/diagnostics': '运行诊断',
  '/settings': '设置',
}
const PHASES: Record<string, string> = { running: '运行中', starting: '启动中', draining: '排空中', stopping: '停止中' }

export function TopBar({ onToggleSidebar }: { onToggleSidebar: () => void }) {
  const { pathname } = useLocation()
  const title = TITLES[pathname] ?? '总览'
  const { data } = useConsole()
  const toast = useToast()
  const appearance = useAppearance()
  const [copied, setCopied] = useState(false)
  const [scaleOpen, setScaleOpen] = useState(false)
  const scaleRef = useRef<HTMLDivElement>(null)
  const scalePopup = usePopoverMotion<HTMLDivElement>(scaleOpen, 'top-right')
  const copyTimer = useRef<number | undefined>(undefined)
  useEffect(() => () => window.clearTimeout(copyTimer.current), [])

  useEffect(() => {
    if (!scaleOpen) return
    const outside = (event: PointerEvent) => {
      if (!scaleRef.current?.contains(event.target as Node)) setScaleOpen(false)
    }
    const escape = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setScaleOpen(false)
    }
    document.addEventListener('pointerdown', outside, true)
    document.addEventListener('keydown', escape, true)
    return () => {
      document.removeEventListener('pointerdown', outside, true)
      document.removeEventListener('keydown', escape, true)
    }
  }, [scaleOpen])

  const configured = data!.startup.base_url.trim()
  const address = new URL(configured || window.location.origin)
  if (['0.0.0.0', '[::]', '::'].includes(address.hostname)) address.hostname = window.location.hostname
  const endpoint = address.href.replace(/\/+$/, '')
  const phase = data!.runtime.phase
  const phaseColor = phase === 'running' ? 'green' : phase === 'stopping' ? 'gray' : 'amber'

  async function copyAddress() {
    try {
      if (navigator.clipboard) await navigator.clipboard.writeText(endpoint)
      else {
        const input = document.createElement('textarea')
        input.value = endpoint
        input.className = 'clipboard-input'
        document.body.appendChild(input)
        try {
          input.select()
          if (!document.execCommand('copy')) throw new Error(t('浏览器拒绝访问剪贴板'))
        } finally { input.remove() }
      }
      setCopied(true)
      window.clearTimeout(copyTimer.current)
      copyTimer.current = window.setTimeout(() => setCopied(false), 2000)
      toast(t('Kemo 地址已复制'))
    } catch { toast(t('浏览器拒绝访问剪贴板')) }
  }

  const nextTheme = appearance.theme === 'dark' ? 'light' : 'dark'

  return (
    <header className="topbar">
      <button type="button" className="icon-btn round menu-toggle" onClick={onToggleSidebar} aria-label={t('折叠侧栏')} title={t('折叠侧栏')}>
        <KemoIcon name="panelLeft" size={16} />
      </button>
      <div className="crumbs">
        <span className="crumb">Kemo Gateway</span>
        <span className="crumb-sep">/</span>
        <span key={pathname} className="crumb is-last">{t(title)}</span>
      </div>
      <div className="top-actions">
        <button type="button" className={`gateway-address${copied ? ' copied' : ''}`}
          onClick={() => { void copyAddress() }} title={`${t('复制 Kemo 地址')} · ${endpoint}`}
          aria-label={`${t('复制 Kemo 地址')} ${endpoint}`}>
          <span className="address-label">Kemo</span><span className="mono address-value">{endpoint}</span>
          <KemoIcon name={copied ? 'check' : 'copy'} size={13} className={copied ? 'copy-feedback' : undefined} />
        </button>
        <span className={`runtime-status ${phaseColor}`} role="status">
          <span className={`dot dot-${phaseColor}`} />
          <span className="runtime-phase">{t(PHASES[phase] ?? phase)}</span>
          <span className="runtime-active" title={t('在途')}>{data!.runtime.active_executions} <span>{t('在途')}</span></span>
        </span>
        <div className="topbar-divider" aria-hidden="true" />
        <div className="topbar-popover-anchor" ref={scaleRef}>
          <button
            type="button"
            className="icon-btn round"
            aria-label={t('调整界面比例')}
            title={t('界面比例')}
            aria-expanded={scaleOpen}
            onClick={() => setScaleOpen(value => !value)}
          >
            <KemoIcon name="type" size={15} />
          </button>
          {scalePopup && (
            <div {...scalePopup} className="topbar-popover" role="group" aria-label={t('界面比例')}>
              <ExitFrame exiting={!scaleOpen}>
                <ScaleControl<FontSize>
                  label={t('界面字号')}
                  icon="type"
                  choices={['small', 'medium', 'large']}
                  value={appearance.fontSize}
                  describe={value => t(fontSizeLabels[value])}
                  onSelect={setFontSize}
                />
                <ScaleControl<Density>
                  label={t('界面密度')}
                  icon="dotMatrix"
                  choices={['comfortable', 'compact', 'dense']}
                  value={appearance.density}
                  describe={value => t(densityLabels[value])}
                  onSelect={setDensity}
                />
              </ExitFrame>
            </div>
          )}
        </div>
        <button
          type="button"
          className="icon-btn round"
          onClick={event => revealTheme(event.currentTarget, () => setTheme(nextTheme), 'fan')}
          aria-label={appearance.theme === 'dark' ? t('切换为高级白主题') : t('切换为高级黑主题')}
          title={t('切换主题')}
        >
          <span className="theme-orbit" aria-hidden="true">
            <span><KemoIcon name="sun" size={15} /></span>
            <span><KemoIcon name="moon" size={15} /></span>
          </span>
        </button>
      </div>
    </header>
  )
}
