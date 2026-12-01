# 基金问答 Agent 评测

在 Windows x64 的 DeepSeek Harness Desktop 里导入基金问答 Agent 的 JSONL 轨迹、运行六项评测、查看逐题结果和失败归因。工作台和后台任务都在安装者电脑上运行。

## 在 DSH 中搜索安装

1. 打开「插件 → 发现 → 管理索引源 → 添加索引源」，粘贴本 GitHub 仓库的地址。索引文件路径和分支留空即可。若没有「发现」选项卡，先在插件页启用插件市场。
2. 选择该索引，搜索「基金问答 Agent 评测」或 `dsh-fund-agent-eval`，点击「安装」，完成后选择「立即启用」。
3. 打开一个会话，展开右侧面板，点击新标签引导页里的「基金问答 Agent 评测」。入口收起时可在「更多工具」里找到。
4. 在 DSH 登录 DeepSeek 账户，在批次页导入 JSONL，点击「开始评测」。插件默认通过 DSH 账户的 Flash 模型评分和归因，使用该账户额度。实际使用的模型会记录在本轮评测结果中。

本次发布版本为 **1.0**（插件清单为 `1.0.0`），包含透明齿轮和此前的修复。若已安装此前的 `1.0.0` 或更高版本，想换成本次发布的副本，请先卸载插件，再从本仓库索引安装。从本索引安装的 `0.1.0` 可在「插件 → 发现」刷新后点「更新」。

要使用其他服务，请在「模型设置」选择「自定义 API」，填写支持 `deepseek-v4.1-flash` 的 HTTPS 基础地址及 API Key，然后保存。基础地址由服务提供方给出，程序会追加 `/chat/completions`。账户额度不足时会提示原因，由用户决定是否切换。升级自 0.1.0 后默认使用 DSH 账户，以前保存的自定义配置仍可选回。

也可以在「插件 → 添加插件」直接填写 GitHub 仓库地址进行安装。私有仓库需要安装者对该仓库有读取权限。

## 本地运行

本版面向配备 Python 3.12 和 Node 的 Windows x64 DSH Desktop，以 `0.2.2-rc.5` 的宿主接口为适配基线。首次打开会用 DSH 自带的解释器解包仓库内的离线依赖，之后复用缓存。无需手工配置 Python、Node 或执行 pip。安装插件时需要访问仓库。

服务只监听本机回环地址，使用系统分配的端口。关闭面板后评测继续，停用插件或退出 DSH 会关闭服务。轨迹和结果位于 `%LOCALAPPDATA%\dsh-fund-agent-eval\data`。DSH 管理账户登录凭证，自定义 API Key 使用当前 Windows 用户的 DPAPI 加密后保存。评分或归因会将所需的问答及证据发送给选定的模型服务。

同一数据目录同时由一个 DSH 实例处理评测队列。同一实例中的多个面板可以一起使用。若另一个实例已打开工作台，请回到原实例，或关闭原实例后再打开。

## 发布到 GitHub

将本目录的内容作为仓库根目录上传，包括 `.github/workflows/plugin-index.yml` 和 `wheels/`。建议仓库名为 `dsh-fund-agent-eval`。首次推送到默认分支后，GitHub Actions 使用实际仓库名和提交 SHA 生成根目录的 `index.json` 并提交。等 **Update DSH plugin index** 成功后，即可把仓库地址交给导师作为索引源。

若仓库禁用 Actions 或分支保护禁止机器人写入，可在已提交插件代码且已配置 GitHub origin 的仓库根目录运行 `node scripts/update-index.mjs`，将生成的 `index.json` 提交并推送。后续发布请递增 `package.json` 的 version，让已安装的用户能看到新版本。

[DSH 插件市场文档](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/client/ui-plugin-market/README.md)
