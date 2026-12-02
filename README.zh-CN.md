# Newspaper

[English](README.md)

Newspaper 是可自托管的新闻生产和发布系统。在 Linux 服务器上配置主题、来源和出刊时间，即可发布中英双语静态网站，并提供 RSS、Markdown 和 JSON 下载。也可通过邮件和 Telegram 推送刊物。

## 一期新闻怎样出刊

三个一级板块并行。程序抓取配置中的 RSS 和网站，对候选原文逐篇使用 low 推理的一次性请求，保存结构化来源卡片。每个板块只开一个 high 推理 DSH 版主会话，阅读卡片、主动补搜、选稿并复核一次中文稿。版主逐篇启动独立的 low 推理翻译。程序校验双语稿，返回稿件编号或具体修改意见。

当日全部到期刊物交稿后统一构建，待公开版本确认后投递。采编共用 50 分钟，生产至投递的总时限为一小时。实际模型请求连续三次出错将终止整轮工作并告警。

## 快速开始

安装带 `venv` 的 Python 3.11 或更新版本、GNU Make，以及 [.node-version](.node-version) 中指定的 Node.js。命令 `make install` 从锁文件安装 Python 和 Node.js 依赖。

```bash
git clone https://github.com/GuZhengSVT/Newspaper.git
cd Newspaper
make install

umask 077
cp config.example.toml config.local.toml
cp project.example.toml project.local.toml
cp accounts.example.toml accounts.local.toml
cp .env.example credentials.env
```

在 `config.local.toml` 设置 `model.base_url` 和 `model.id`。接口须支持 OpenAI 兼容的流式 Chat Completions 和 DeepSeek 思考参数，模型 ID 须与服务商一致。在 `credentials.env` 填入 `NEWSPAPER_API_KEY`，或使用 `model.api_key_env` 指定的变量。在 `project.local.toml` 中换成自己的板块和来源。

示例配置为 `deepseek-v4.1-flash`，上下文 1,048,576 token，最大输出 8,192 token。请按服务商的额度填写两项上限。`model.reasoning_effort` 有四档，`off`（关闭）、`low`、`high`、`max`，默认使用 `high`。

```bash
export NEWSPAPER_CONFIG="$PWD/config.local.toml"
export NEWSPAPER_CREDENTIALS="$PWD/credentials.env"
.venv/bin/python -m newspaper.cli schedule --manual
mkdir -p private
.venv/bin/python -m newspaper.cli preview --manual --output private/first-preview
.venv/bin/python -m http.server --bind localhost --directory private/first-preview/web/current 8000
```

浏览器打开 <http://localhost:8000>。预览会发起真实的搜索和模型请求，结果写入新的私有目录，使用独立数据库和本地站点，不会发送通知。只预览其中一个任务时，从 `schedule --manual` 查找 ID，再给预览命令加上 `--task TASK_ID`。每次预览都应选用新的输出目录。

## 配置自己的刊物

| 文件 | 配置内容 |
| --- | --- |
| [config.example.toml](config.example.toml) | 模型接口与额度、搜索引擎、数据及网站路径、发布方式、通知渠道 |
| [project.example.toml](project.example.toml) | 一级板块和子板块、新闻来源、关键词、采编要求、首页和排期 |
| [accounts.example.toml](accounts.example.toml) | 私有收件账号、板块订阅和双语偏好 |
| [.env.example](.env.example) | 模型密钥及可选的搜索、邮件、Telegram 和 Pages 凭据 |

实际配置、密钥和生成的新闻请存放在 Git 之外。`base_url` 填读者访问的网站地址，RSS 和通知链接都使用这个地址。

排期从项目继承到一级板块，再继承到子板块。日报、周报、月报及固定天数间隔均按项目时区运行，每期覆盖上一周期。停机恢复后会补做最近一期到期刊物。同一个一级板块与同一排期的刊物归入同一个通知任务。

启用推送时需要配置 SMTP 或 Telegram 机器人，并打开相应渠道。账号模式下，管理员在私有账号文件中设置订阅板块和语言偏好。`status` 可查看发布和投递状态，`accounts` 显示生效订阅，不输出收件地址。

## 部署到 Linux VPS

1. 在 Git 工作区运行 `make release REF=main` 打包已提交源码。将压缩包解压到 `/opt` 下，在解压后的目录运行 `make install`。确保 systemd 服务能通过 `PATH`（`/usr/local/bin:/usr/bin:/bin`）找到指定版本的 Node.js。
2. 在解压目录运行 `sudo bash scripts/install-vps.sh init`，安装服务用户、私有配置和 systemd 单元。按需编辑 `/etc/newspaper` 下的 `config.toml`、`project.local.toml`、`credentials.env` 和 `accounts.local.toml`。升级时先停止 Newspaper 定时器并等待正在执行的任务结束，再用 `upgrade` 安装新版本，沿用原有配置和数据。
3. `local` 模式下，使用静态 Web 服务提供 `/srv/newspaper/current`。使用 GitHub Pages 时，可以选择 Actions 工作流发布（`pages`），也可以同步到现有站点分支（`pages_branch`）。具体设置见 [网站发布与推送](docs/publication.zh-CN.md)。
4. 标准安装用下面的命令启用生产和通知定时器，生产开始时清理过期文件。使用 Pages 时，按发布文档启用确认定时器和所需的分支同步服务。

```bash
sudo systemctl enable --now newspaper.timer newspaper-notify.timer
```

SQLite 和工作文件默认位于 `/var/lib/newspaper`。网站通过原子切换 `current` 符号链接更新，新闻按项目时区保留 7 个日历日。Pages 模式下，推送等待公网确认发布成功。服务日志可通过 `journalctl -u newspaper.service` 查看。

## 许可证

Newspaper 采用 [MIT 许可证](LICENSE)。DeepSeek Harness 及其插件使用各自的许可证。
