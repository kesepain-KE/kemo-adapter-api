import { useConsole } from '../console'
import { t } from '../i18n'
import { InfoCard, InfoLink, InfoPortrait, InfoRow } from './SettingsInfo'

const logo = new URL('../../../../llm-adapter-kemo.ico', import.meta.url).href
const avatar = new URL('../assets/kesepain-avatar.jpg', import.meta.url).href
const github = 'https://github.com/kesepain-KE'
const repository = github + '/kemo-adapter-api'
const docs = 'https://kesepain-ke.github.io/kemo-agent-doc/'
const website = 'https://kesepain.com/'
const email = 'kesepain@kesepain.com'

export function AboutSettings() {
  const { data } = useConsole()
  return <>
    <InfoCard title="关于">
      <div className="panel-body settings-info-hero">
        <InfoPortrait src={logo} alt="Kemo Gateway" />
        <h3>Kemo Gateway</h3>
        <p>{t('为智能体统一接入模型服务。在同一个网关管理上游、模型、路由和调用密钥，以 Kemo 协议向客户端提供统一的模型能力。')}</p>
      </div>
      <dl className="settings-info-rows">
        <InfoRow label="网关版本"><span className="mono">v{data!.version.version}</span></InfoRow>
        <InfoRow label="协议版本"><span className="mono">Kemo {data!.protocol_version}</span></InfoRow>
      </dl>
    </InfoCard>
    <InfoCard title="项目入口">
      <dl className="settings-info-rows">
        <InfoRow label="项目仓库"><InfoLink href={repository}>GitHub · kemo-adapter-api</InfoLink></InfoRow>
        <InfoRow label="在线文档"><InfoLink href={docs}>kesepain-ke.github.io</InfoLink></InfoRow>
        <InfoRow label="智能体操作指南"><InfoLink href={repository + '/blob/HEAD/agent/_doc/README.md'}>agent/_doc</InfoLink></InfoRow>
        <InfoRow label="问题反馈"><InfoLink href={repository + '/issues'}>GitHub · Issues</InfoLink></InfoRow>
      </dl>
    </InfoCard>
  </>
}

export function DeveloperSettings() {
  return <>
    <InfoCard title="开发者介绍">
      <div className="panel-body settings-info-hero">
        <InfoPortrait src={avatar} alt="kesepain" avatar />
        <h3>kesepain</h3>
        <p>{t('开发者，技术极客与理想爱好者。关注个人智能体、嵌入式软硬件与本地优先的基础设施，持续建设 Kemo 生态。')}</p>
      </div>
    </InfoCard>
    <InfoCard title="公开链接">
      <dl className="settings-info-rows">
        <InfoRow label="GitHub"><InfoLink href={github}>github.com/kesepain-KE</InfoLink></InfoRow>
        <InfoRow label="个人网站"><InfoLink href={website}>kesepain.com</InfoLink></InfoRow>
        <InfoRow label="联系邮箱"><a className="settings-info-link" href={`mailto:${email}`}>{email}</a></InfoRow>
      </dl>
    </InfoCard>
  </>
}
