import type { ReactNode } from 'react'
import { ExternalLink } from 'lucide-react'
import { t } from '../i18n'

export function InfoCard({ title, children }: { title: string; children: ReactNode }) {
  return <section className="card settings-section-body">
    <div className="panel-head"><h2 className="panel-title">{t(title)}</h2></div>
    {children}
  </section>
}

export function InfoRow({ label, children }: { label: string; children: ReactNode }) {
  return <div className="settings-info-row"><dt>{t(label)}</dt><dd>{children}</dd></div>
}

export function InfoLink({ href, children }: { href: string; children: ReactNode }) {
  return <a className="settings-info-link" href={href} target="_blank" rel="noopener noreferrer">
    {children}<ExternalLink size={13} aria-hidden="true" />
  </a>
}

export function InfoPortrait({ src, alt, avatar = false }: { src: string; alt: string; avatar?: boolean }) {
  return <img className={avatar ? 'settings-info-portrait is-avatar' : 'settings-info-portrait'}
    src={src} alt={alt} width={126} height={126} />
}
