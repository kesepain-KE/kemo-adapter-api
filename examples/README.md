# Kemo Gateway 样例

本目录收录可直接安装和修改的 Kemo Gateway 高级插件样例。每个样例都是独立插件包，用于演示 Provider 进程、模型注册、流式输出、配置界面与网关插件的协作方式。

完整开发说明见 [高级插件 SDK](../agent/_doc/plugins-sdk.md)，安装与配置流程见 [高级插件操作手册](../agent/_doc/advanced-plugins.md)。

## 样例列表

| 样例 | 用途 | 运行条件 |
| --- | --- | --- |
| [本地文本处理](advanced_plugins/local_text/) | 离线执行 Unicode 文本转换，演示 Provider、流式输出、配置界面与热更新 | 无需模型、密钥或网络 |
| [Codex CLI Bridge](advanced_plugins/codex_cli/) | 通过本机已授权的 Codex CLI 调用模型，演示进程插件与显式能力探测 | 需要本机 Codex CLI 和已完成授权的 `CODEX_HOME` |

## 插件结构

以 `advanced_plugins/local_text/` 为例：

```text
local_text/
├── plugin.yaml          # 插件清单、权限、配置 schema 与界面入口
├── backend/main.py      # Provider 进程入口
├── module/panel.json    # 无独立界面时的配置面板
└── ui/                  # 本地文本样例的独立配置界面
```

`codex_cli/` 使用相同的清单和进程入口结构，并额外声明 CLI 执行、账号状态读取与网络访问权限。

## 安装样例

1. 在网关管理网页打开「高级插件」，选择安装本地 ZIP。
2. 将目标样例目录压缩为 ZIP，使 `plugin.yaml` 位于 ZIP 根目录。例如安装本地文本样例时，ZIP 内应是 `plugin.yaml`、`backend/`、`module/` 和 `ui/`，不能再套一层 `local_text/`。
3. 上传 ZIP 后按提示检查并确认权限。安装不会自动启用，也不会自动发起模型调用。
4. 启用插件，按 `plugin.yaml` 的配置项填写必要参数。
5. 需要验证实际调用时，在已授权范围内执行能力探测或测试请求。

Codex CLI 样例需要填写 Codex 可执行文件的绝对路径、已授权的 `CODEX_HOME` 和模型 ID。该样例使用只读沙箱、禁用网络搜索和工具执行，不继承用户 Codex 配置；它仍会调用你配置的 CLI 与模型服务，并可能产生相应账号费用。

## 安全边界

- 插件运行在独立进程中，但不是恶意代码沙箱。只安装你信任的来源提供的插件。
- 安装前检查 `plugin.yaml` 中的 `permissions.requested`，只授予任务需要的权限。
- 不要把真实密钥、Token、密码或授权目录内容写进样例、插件包或提交记录。
- 本目录中的代码是开发和验证样例，不代表对应模型、账号或 CLI 的可用性承诺。

## 修改与验证

修改插件后重新压缩并安装同 ID 更新包。运行中的网关会检查已启用插件的文件摘要；不要直接修改安装目录中的文件来绕过更新流程。

本地回归可运行：

```sh
python -m tests --suite gateway -q
```

涉及插件打包、安装或权限边界的改动，应同时覆盖 `tests/gateway/test_advanced_plugins.py` 中的对应合同。
