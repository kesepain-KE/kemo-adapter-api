import { t } from '../i18n'
import { KemoIcon } from './KemoIcon'

export function CopyLabel({ copied, label = '复制', copiedLabel = '已复制', size = 13 }: {
  copied: boolean
  label?: string
  copiedLabel?: string
  size?: number
}) {
  return <>
    <KemoIcon name={copied ? 'check' : 'copy'} size={size} className={copied ? 'copy-feedback' : undefined} />
    <span className="copy-roll" aria-hidden="true" data-copied={copied}
      data-other={copied ? t(label) : t(copiedLabel)}>
      <span>{copied ? t(copiedLabel) : t(label)}</span>
    </span>
  </>
}
