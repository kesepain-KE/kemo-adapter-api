import { NavLink, useLocation } from 'react-router-dom'
import { useConsole } from '../console'
import { useIconReplay } from '../hooks/useIconReplay'
import { t } from '../i18n'
import { KemoIcon } from './KemoIcon'
import { SelectionPill } from './SelectionPill'
import { useRailHint } from './useRailHint'

type Item = { to: string; label: string; icon: string; badge?: string }
const logo = new URL('../../../../llm-adapter-kemo.ico', import.meta.url).href

const primary: Item[] = [
  { to: '/', label: '总览', icon: 'dashboard' },
  { to: '/upstreams', label: '上游服务', icon: 'upstreams' },
  { to: '/models', label: '模型管理', icon: 'models' },
  { to: '/advanced-plugins', label: '高级插件', icon: 'advancedPlugins' },
  { to: '/routing', label: '路由策略', icon: 'routing' },
  { to: '/keys', label: '下游密钥', icon: 'keys' },
  { to: '/logs', label: '调用记录', icon: 'logs' },
]

const manage: Item[] = [
  { to: '/adapters', label: '协议适配器', icon: 'adapters' },
  { to: '/templates', label: '提供商模板', icon: 'templates' },
  { to: '/diagnostics', label: '运行诊断', icon: 'diagnostics' },
  { to: '/settings', label: '设置', icon: 'settings' },
]

function SidebarNavItem({
  item,
  compact,
  onNavigate,
}: {
  item: Item
  compact: boolean
  onNavigate: () => void
}) {
  const { iconKey, playing, replay } = useIconReplay()
  const { trigger, hint } = useRailHint(compact, t(item.label), item.badge)

  return (
    <NavLink
      to={item.to}
      end={item.to === '/'}
      aria-label={t(item.label)}
      {...trigger}
      className={({ isActive }) => `nav-item${isActive ? ' active' : ''}`}
      data-icon-playing={playing || undefined}
      onClick={event => {
        if (
          !event.defaultPrevented
          && event.button === 0
          && !event.metaKey
          && !event.ctrlKey
          && !event.shiftKey
          && !event.altKey
        ) {
          replay()
        }
        onNavigate()
      }}
    >
      <KemoIcon key={iconKey} name={item.icon} size={16} />
      <span className="label">{t(item.label)}</span>
      {item.badge ? <span className="nav-badge">{item.badge}</span> : null}
      {hint}
    </NavLink>
  )
}

export function Sidebar({
  compact,
  onToggle,
  mobileOpen,
  onNavigate,
}: {
  compact: boolean
  onToggle: () => void
  mobileOpen: boolean
  onNavigate: () => void
}) {
  const { data } = useConsole()
  const { pathname } = useLocation()
  const expandHint = useRailHint(compact, t('展开侧边栏'))

  return (
    <aside className={`sidebar${compact ? ' compact' : ''}${mobileOpen ? ' open' : ''}`}>
      <div className="brand">
        <button
          type="button"
          className="brand-icon"
          onClick={onToggle}
          title={compact ? undefined : t('折叠侧栏')}
          aria-label={t(compact ? '展开侧边栏' : '折叠侧栏')}
          {...expandHint.trigger}
        >
          <img src={logo} alt="Kemo Gateway" width="36" height="36" />
        </button>
        {expandHint.hint}
        <div className="brand-info">
          <span className="brand-name">Kemo Gateway</span>
          <span className="brand-version">v{data!.version.version} <span>· Kemo 2.0</span></span>
        </div>
        <button
          type="button"
          className="brand-collapse"
          onClick={onToggle}
          title={t('折叠侧栏')}
          aria-label={t('折叠侧栏')}
        >
          <KemoIcon name="panelLeft" size={15} />
        </button>
      </div>

      <div className="sidebar-body pill-host">
        <SelectionPill value={`${pathname}:${compact}`} selector=".nav-item.active" />
        <nav className="nav" aria-label={t('主导航')}>
          {primary.map(item => (
            <SidebarNavItem key={item.to} item={item} compact={compact} onNavigate={onNavigate} />
          ))}
        </nav>

        <div className="sidebar-sep" />

        <div className="nav-group" role="group" aria-label={t('系统管理')}>
          {manage.map(item => (
            <SidebarNavItem key={item.to} item={item} compact={compact} onNavigate={onNavigate} />
          ))}
        </div>
      </div>
    </aside>
  )
}
