# 网站发布与推送

`build` 生成可读的完整站点，并以一次符号链接切换更新 `web_dir/current`。站点根目录包含 `site-manifest.json`（文件路径列表）和 `site-version.txt`（构建编号）。`status` 的 `publication` 给出本地版本、确认的公网版本和当前状态。

## Caddy 直供

使用 `[publication] mode = "local"`，将 Caddy 的站点根目录指向 `web_dir/current`，将顶层 `base_url` 设为读者实际打开的根域名。程序以本地站点的原子切换作为投递条件。该模式适合 VPS 直接对外服务的安装。

## GitHub Pages

Pages 的构建任务从 HTTPS 源站下载本次清单中的文件，部署整站产物。需要两处独立地址：源站由 Caddy 提供当前公开目录；读者使用绑定到 Pages 的域名。源站只开放生成的静态目录。模板采用从网站根目录开始的链接，Pages 应使用自定义根域名或账户根站点。

1. 将本项目的 `deploy/github/publish-pages.yml` 安装到目标仓库默认分支的 `.github/workflows/publish-pages.yml`，并加入 `scripts/fetch-pages-artifact.py`。在仓库的 Pages 设置中选择 GitHub Actions，在 Actions 仓库变量中设置 `NEWSPAPER_ORIGIN`，值为源站的完整 HTTPS origin。
2. 在 VPS 的私有 `credentials.env` 配置 `NEWSPAPER_PAGES_TOKEN`。凭据需要能够对该仓库派发 Actions 工作流。令牌只随请求发送给 GitHub API。
3. 在运行配置中填写读者域名和目标仓库。若部署分支不同，填写 `ref`，并确保相应分支包含上述两个文件。

   ```toml
   base_url = "https://news.example.com"

   [publication]
   mode = "pages"
   repository = "owner/site"
   ref = "main"
   ```

4. 从 Git 分支同步方案迁移时，安排切换窗口，停用 `newspaper-pages.timer`（旧安装使用 `newspaper-pages.path`）和分支同步服务，再按新的发布包安装步骤启用 `newspaper-publish.timer`。首次升级先执行 `build` 生成清单。也可以使用 `publish-site` 单独检查或触发发布。
5. Pages 工作流把内容版本和本次请求编号写入 `site-deployment.json`。VPS 在读者域名读回两者才确认成功；即使更正后恢复了旧内容，也会等对应的发布完成。下一轮推送只发送已经随该构建发布的刊物。域名尚未生效、工作流失败或取回文件时源站版本变化，都可以等下一轮继续，无需重新采编。工作流已派发后，程序按分钟检查公网，15 分钟仍未确认可重新派发。相同且已确认的版本在本地直接返回。

工作流将上传产物保留期设为一天。新闻下架由包含删除结果的新部署生效，远端不可用期间可能仍显示上一次成功版本。既有仓库的提交历史由站点所有者管理。有关部署环境和所需的工作流权限，参见 [GitHub Pages 自定义工作流](https://docs.github.com/en/pages/getting-started-with-github-pages/using-custom-workflows-with-github-pages)。

## 从已有的 Pages 分支发布

对于已经由 GitHub Pages 从分支根目录发布的站点，可保留该分支和自定义域名。在运行配置中填写读者使用的 HTTPS `base_url`，将 `publication.mode` 设为 `"pages_branch"`，填写站点仓库 `repository` 和分支 `ref`。

发布机需要 Git、rsync 和站点仓库的推送权限。将已有站点仓库根目录设为 `newspaper-pages.service` 的工作目录，运行 `/安装目录/.venv/bin/python /安装目录/scripts/sync-pages-branch.py --branch main --daily`，并启用 `deploy/newspaper-pages.timer`。旧安装需停用 `newspaper-pages.path`。

分支同步将过期的生成文件移入该服务用户的系统垃圾桶。若服务使用 `ProtectHome=read-only`，将垃圾桶目录加入 `ReadWritePaths`。

生产定时器每天北京时间 12:00 启动。生产开始时统一将超过七个日历日的工作文件移入系统垃圾桶。三个版主并行工作，程序逐篇摘要和翻译，等待所有到期刊物的双语稿校验通过后只构建一次。每个来源从时间窗内优先取前三条不同链接。每个版主可补搜到期栏目数加两次（上限 12 次），补读原文额度是每栏三次、每板块至少六次。分支同步按日期检查远端提交，重试时复用已有提交。分支同步服务使用分钟定时器重试，设置 `Restart=no`、`TimeoutStartSec=5min` 和 `OnFailure=newspaper-alert@%n.service`，每次同步失败均可触发告警。

启用 `newspaper-publish.timer`，由程序从读者域名读取这次发布的回执。通知任务会等待回执。暂停通知期间通过 `run --no-notify` 生产的刊物仍然跳过投递。

## 排查

运行 `.venv/bin/python -m newspaper.model_status` 可按需检查模型连接。生产直接统计摘要、翻译和三个 DSH 会话真实模型请求的连续失败次数，任一成功响应清零，连续三次错误即停止当轮并通知管理员。状态与各阶段 token 数分别见 `daily-cycle.json` 和 `tmp/YYYY-MM-DD/usage.json`。网络或发布平台延误会触发一小时超时告警。修复后用 `run --daily-clean --retry-failed` 继续当天任务，已验收稿件和相同输入的逐篇模型结果会复用。

| 现象 | 查看 |
| --- | --- |
| `unbuilt` | 首次建站、渲染错误或清理时的过期下架。检查 `build` 或清理服务的日志。 |
| `awaiting_publication` | 对比 `status` 和读者域名的 `site-version.txt`；检查 `newspaper-publish.service`、仓库 Actions 以及源站地址。 |
| `live` 但双语订阅仍在等待 | 检查该账号实际订阅的子板块。每个刊期的中英稿随同一次发布上线。 |
| 公网版本正确，某一收件人仍无消息 | 查看 `status` 的投递状态、渠道开关和该账号绑定。结果不确定的投递继续沿用人工核实规则。 |
