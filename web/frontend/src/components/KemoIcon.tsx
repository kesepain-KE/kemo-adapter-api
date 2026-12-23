import { useMemo } from 'react'
import { iconDefinition } from './icons'

interface KemoIconProps {
  name: string
  size?: number
  className?: string
  label?: string
  filled?: boolean
}

export function KemoIcon({ name, size = 16, className, label, filled }: KemoIconProps) {
  const { body, motion } = iconDefinition(name)
  // 保留 SVG 内部 DOM 稳定，避免父级刷新时中断正在播放的图标动效。
  const markup = useMemo(() => ({ __html: body }), [body])
  return <svg
    className={['ki-icon', motion, className].filter(Boolean).join(' ')}
    width={size}
    height={size}
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="var(--icon-stroke)"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden={label ? undefined : true}
    role={label ? 'img' : undefined}
    aria-label={label}
    data-icon-filled={filled || undefined}
    dangerouslySetInnerHTML={markup}
  />
}
