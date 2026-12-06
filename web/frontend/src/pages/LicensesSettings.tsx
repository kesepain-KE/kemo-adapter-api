import { useEffect, useState } from 'react'
import { ChevronRight, Download, FileText } from 'lucide-react'
import { Modal } from '../components/UI'
import { t } from '../i18n'
import { otherBundledEntries, projectLicense, readBrowserLicenses, requirementsUrl, tokenizerEntries } from '../data/licenses'
import type { LicenseDocument, LicenseEntry } from '../data/licenses'
import { InfoCard, InfoLink } from './SettingsInfo'

function downloadText(filename: string, text: string) {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }))
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function DocumentActions({ doc, onRead }: { doc: LicenseDocument; onRead: () => void }) {
  const label = t('查看正文')
  const download = t('下载原文')
  return <div className="row-actions settings-license-actions">
    {'url' in doc && doc.filename.endsWith('.pdf') ?
      <a className="btn btn-outline" href={doc.url} target="_blank" rel="noopener noreferrer" aria-label={`${label} · ${doc.filename}`}>
        <FileText size={14} aria-hidden="true" />{label} (PDF)
      </a> :
      <button className="btn btn-outline" type="button" onClick={onRead} aria-label={`${label} · ${doc.filename}`}>
        <FileText size={14} aria-hidden="true" />{label}
      </button>}
    {'url' in doc ?
      <a className="btn btn-outline" href={doc.url} download={doc.filename} aria-label={`${download} · ${doc.filename}`}>
        <Download size={14} aria-hidden="true" />{download}
      </a> :
      <button className="btn btn-outline" type="button" onClick={() => downloadText(doc.filename, doc.text)}
        aria-label={`${download} · ${doc.filename}`}><Download size={14} aria-hidden="true" />{download}</button>}
  </div>
}

function LicensePreview({ doc, onClose }: { doc: LicenseDocument; onClose: () => void }) {
  const [text, setText] = useState('text' in doc ? doc.text : null)
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    if ('text' in doc) return
    const controller = new AbortController()
    void fetch(doc.url, { signal: controller.signal }).then(response => {
      if (!response.ok) throw new Error('License document unavailable')
      return response.text()
    }).then(setText).catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [doc])
  return <Modal open title={doc.filename} onClose={onClose} width={880}>
    {failed ? <p className="hint-bar error-bar" role="alert">{t('无法读取许可正文。')}</p> :
      text === null ? <p role="status">{t('正在加载')}</p> :
        <pre className="settings-license-text" tabIndex={0}>{text}</pre>}
  </Modal>
}

function LicenseList({ entries, onRead }: { entries: LicenseEntry[]; onRead: (doc: LicenseDocument) => void }) {
  return <ul className="settings-license-list">{entries.map(entry =>
    <li key={`${entry.name}@${entry.version ?? ''}`}>
      <div className="settings-license-name">
        <strong>{entry.name}</strong>
        {entry.version && <span className="mono muted">{entry.version}</span>}
        {entry.license && <span className="tag">{entry.license}</span>}
        {entry.source && <InfoLink href={entry.source}>{t('上游来源')}</InfoLink>}
      </div>
      {entry.files && <p className="hint wrap-code"><code>{entry.files.join(' · ')}</code></p>}
      {entry.review && <p className="hint">{t(entry.review)}</p>}
      {entry.documents.map(doc => <div className="settings-license-document" key={doc.filename}>
        <code>{doc.filename}</code><DocumentActions doc={doc} onRead={() => onRead(doc)} />
      </div>)}
    </li>
  )}</ul>
}

function LicenseGroup({ label, entries, onRead }: {
  label: string; entries: LicenseEntry[]; onRead: (doc: LicenseDocument) => void
}) {
  return <details className="settings-license-group">
    <summary><ChevronRight size={14} aria-hidden="true" /><strong>{t(label)}</strong><span className="tag">{entries.length}</span></summary>
    <LicenseList entries={entries} onRead={onRead} />
  </details>
}

export default function LicensesSettings() {
  const [browser, setBrowser] = useState<LicenseEntry[] | null>(null)
  const [failed, setFailed] = useState(false)
  const [document, setDocument] = useState<LicenseDocument | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    void readBrowserLicenses(controller.signal).then(setBrowser)
      .catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [])
  const pending = [...tokenizerEntries, ...otherBundledEntries, ...(browser ?? [])].filter(entry => entry.review)
  return <>
    <InfoCard title="项目许可">
      <div className="panel-body settings-info-copy">
        <p>{t('Kemo Gateway 项目以 Apache License 2.0 发布。第三方组件遵循各自的许可条款。')}</p>
        <DocumentActions doc={projectLicense} onRead={() => setDocument(projectLicense)} />
      </div>
    </InfoCard>
    <InfoCard title="已核实的第三方组件">
      <div className="panel-body settings-info-copy">
        <p>{t('控制台依赖按锁文件构建，以实际打包结果为准；随包词表按固定来源核对。')}</p>
        {browser ? <LicenseGroup label="控制台打包组件" entries={browser.filter(entry => !entry.review)} onRead={setDocument} /> :
          failed ? <p className="hint-bar error-bar" role="alert">{t('无法读取控制台许可清单。')}</p> :
            <p className="hint" role="status">{t('正在加载')}</p>}
        <LicenseGroup label="随包分词资源" entries={tokenizerEntries.filter(entry => !entry.review)} onRead={setDocument} />
        <p className="hint">{t('Python 运行依赖按清单在安装时获取；用户自装扩展不在本页统计范围内。')}{' '}
          <a className="settings-info-link" href={requirementsUrl} download="requirements.txt"><code>requirements.txt</code><Download size={13} aria-hidden="true" /></a>
        </p>
      </div>
    </InfoCard>
    <InfoCard title="待复核">
      <div className="panel-body settings-info-copy">
        <p>{t('这些随包条目的许可依据尚不完整，不计入已核实清单。')}</p>
        <LicenseGroup label="查看待复核条目" entries={pending} onRead={setDocument} />
      </div>
    </InfoCard>
    {document && <LicensePreview key={document.filename} doc={document} onClose={() => setDocument(null)} />}
  </>
}
