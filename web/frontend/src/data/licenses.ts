import { parse } from 'yaml'
import projectLicenseText from '../../../../LICENSE?raw'
import requirementsUrl from '../../../../requirements.txt?url&no-inline'
import protocol from '../../../../vendor/kemo-protocol.lock.json'
import catalog from '../../../../gateway/tokenizers/catalog.yaml?raw'
import sources from '../../../../gateway/tokenizers/sources.yaml?raw'
import tokenizerLicenses from './tokenizer-licenses.yaml?raw'
import viteLicenseUrl from '../../node_modules/vite/LICENSE.md?url&no-inline'

export type LicenseDocument = { filename: string } & ({ url: string } | { text: string })
export type LicenseEntry = {
  name: string
  version?: string
  license?: string
  files?: string[]
  documents: LicenseDocument[]
  source?: string
  review?: string
}

export const projectLicense: LicenseDocument = { filename: 'Kemo-Gateway-LICENSE.txt', text: projectLicenseText }
export { requirementsUrl }

const paths = import.meta.glob<string>([
  '../../../../gateway/tokenizers/*.LICENSE',
  '../../../../gateway/tokenizers/notices/*LICENSE*',
  '../../../../gateway/tokenizers/notices/*.THIRD_PARTY_NOTICES.md',
], { eager: true, import: 'default', query: '?url&no-inline' })
const vocabularies = parse(catalog) as Record<string, { label: string; file?: string }>
const origins = parse(sources) as Record<string, { url: string }>
const terms = parse(tokenizerLicenses) as Record<string, {
  license: string; documents?: string[]; modelCard?: string; review?: string
}>

export const tokenizerEntries: LicenseEntry[] = Object.entries(vocabularies).map(([id, entry]) => {
  const term = terms[id]
  const files = entry.file ? [entry.file] : ['cl100k_base.tiktoken', 'o200k_base.tiktoken', 'openai.yaml']
  const documents = term?.documents ?? []
  return {
    name: entry.label,
    license: term?.license,
    files,
    source: origins[term?.modelCard ?? (term?.review ? files[0] : (documents[0] ?? files[0]))]?.url,
    documents: documents.map(name => {
      const url = paths['../../../../gateway/tokenizers/' + name]
      if (!url) throw new Error('Missing license document: ' + name)
      return { filename: name.split('/').at(-1)!, url }
    }),
    review: term?.review ?? (term?.modelCard ? '仅有模型卡的许可标注，缺少该版本的许可正文。' :
      !documents.length ? '缺少可核对的许可原文。' : undefined),
  }
})

export const otherBundledEntries: LicenseEntry[] = [{
  name: 'Kemo Protocol',
  version: protocol.protocol_version,
  files: [protocol.artifact],
  documents: [],
  review: '协议制品已锁定版本和摘要，包内未附许可正文。',
}, {
  name: 'kesepain-avatar.jpg',
  source: 'https://avatars.githubusercontent.com/u/157551852?v=4',
  documents: [],
  review: '缺少可核对的许可原文。',
}]

export async function readBrowserLicenses(signal: AbortSignal): Promise<LicenseEntry[]> {
  const response = await fetch(import.meta.env.BASE_URL + 'assets/browser-licenses.json', { signal, cache: 'no-cache' })
  if (!response.ok || !response.headers.get('content-type')?.startsWith('application/json')) {
    throw new Error('Browser license inventory unavailable')
  }
  const bundled: { name: string; version: string; identifier?: string; text?: string }[] = await response.json()
  return [
    // The Vite notice is also picked up as a package import; list it once with its runtime helpers.
    ...bundled.filter(({ name }) => name !== 'vite').map(({ name, version, identifier, text }) => ({
      name, version, license: identifier,
      documents: text ? [{ filename: `${name.replace('/', '-')}-${version}-LICENSE.txt`, text }] : [],
      review: !identifier || !text ? '缺少可核对的许可原文。' : undefined,
    })),
    {
      name: 'Vite / CommonJS',
      version: KEMO_VITE_VERSION,
      license: 'MIT',
      documents: [{ filename: 'Vite-LICENSE.md', url: viteLicenseUrl }],
      files: ['modulepreload', 'CommonJS interop'],
    },
  ]
}
