# Newspaper

[简体中文](README.zh-CN.md)

Newspaper is a self-hosted newsroom. Configure the topics, sources and reporting schedules, then run it on a Linux server. It publishes Chinese and English editions as a static website with RSS, Markdown and JSON downloads, and can deliver editions by email or Telegram.

## How an edition is made

Python determines which editions are due and starts one DeepSeek Harness (DSH) session per top-level board. Each board's lead agent handles all its due editions and starts three child agents in order.

1. **A reads the configured sources.** It opens RSS or Atom feeds, website indexes and original articles, then selects and summarizes the first set of stories.
2. **B searches for additional news.** It uses the DSH search plugin to find and read original coverage, compares it with A's draft, and adds distinct stories or developments.
3. **C reviews and translates.** It checks both drafts against their sources. The lead revises or removes stories with substantive problems and sends revisions back to C. C translates the approved Chinese draft into English.
4. **The lead prepares the edition.** It assembles bilingual JSON with aligned paragraphs, citations and optional sourced images. Python reads the final output, builds and publishes the site, delivers notifications and removes expired issues.

All model requests go through DSH over server-sent events (SSE). The profile uses stable prompt prefixes, compact handoffs and a search-result cache. It requests extended prefix-cache retention from the model provider, which determines cache support and hits. Editorial rules live in the [board prompt](prompts/board.md) and [shared newsroom prompt](prompts/newsroom.md).

## Quick start

Install Python 3.11 or newer with `venv`, GNU Make, and the Node.js version in [.node-version](.node-version). `make install` installs the locked Python and Node.js dependencies.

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

Set `model.base_url` and `model.id` in `config.local.toml`. The endpoint must provide streaming OpenAI-compatible chat completions with DeepSeek thinking options, and the model ID must match the provider's ID. Set `NEWSPAPER_API_KEY` in `credentials.env`, or use the variable named by `model.api_key_env`. Edit the sample boards and sources in `project.local.toml` for your publication.

The example uses `deepseek-v4.1-flash` with a 1,048,576-token context and up to 262,144 output tokens. Match those limits to your provider. Set `model.reasoning_effort` to `off`, `low`, `high` or `max`. The default is `high`, and `off` disables thinking.

```bash
export NEWSPAPER_CONFIG="$PWD/config.local.toml"
export NEWSPAPER_CREDENTIALS="$PWD/credentials.env"
.venv/bin/python -m newspaper.cli schedule --manual
mkdir -p private
.venv/bin/python -m newspaper.cli preview --manual --output private/first-preview
.venv/bin/python -m http.server --bind localhost --directory private/first-preview/web/current 8000
```

Open <http://localhost:8000>. The preview makes real research and model requests. It writes to a new private directory, with its own database and local site, and sends no notifications. To preview one scheduled task, add `--task TASK_ID` using an ID from `schedule --manual`. Choose a new output directory each time.

## Configure your publication

| File | Set up |
| --- | --- |
| [config.example.toml](config.example.toml) | Model connection and limits, search engines, state and website paths, publication mode and notification channels |
| [project.example.toml](project.example.toml) | Top-level boards, sections, source URLs, keywords, editorial instructions, homepage and schedules |
| [accounts.example.toml](accounts.example.toml) | Private recipient addresses, board and section subscriptions, and bilingual preferences |
| [.env.example](.env.example) | Model key and optional search, email, Telegram and Pages credentials |

Keep the active TOML files, credentials and generated issues out of Git. Set the reader-facing website origin in `base_url`; RSS and notification links use it.

Schedules inherit from the project to the board to the section. Daily, weekly, monthly and fixed-day interval schedules use the configured IANA timezone. Each edition covers the preceding period. After downtime the scheduler picks up the latest due slot. A notification task groups editions for one board and schedule.

To enable delivery, configure SMTP or the Telegram bot and its channel switch. In account mode, administrators edit the private accounts file and assign subscriptions and language preferences by board or section. Use `status` for publication and delivery state, and `accounts` for effective subscriptions without recipient addresses.

## Deploy on a Linux VPS

1. Run `make release REF=main` from a Git checkout to package the committed source. Extract the archive under `/opt` and run `make install` there. Put the pinned Node.js executable on the service's `PATH` (`/usr/local/bin:/usr/bin:/bin`).
2. From the extracted directory, run `sudo bash scripts/install-vps.sh init`. The installer creates the service user, private settings and systemd units. Edit `/etc/newspaper/config.toml`, `project.local.toml`, `credentials.env` and, if needed, `accounts.local.toml` there. For an upgrade, stop the Newspaper timers, let active jobs finish, and run the installer with `upgrade` to use the existing settings and state.
3. Serve `/srv/newspaper/current` with a static web server for `local` mode. For GitHub Pages, choose a workflow deployment (`pages`) or sync into an existing Pages branch (`pages_branch)). See the [website publication guide](docs/publication.zh-CN.md) for setup and confirmation.
4. On a standard install, enable the generation, retention and notification timers with the command below. For Pages, also configure the publication timer and any branch sync service as described in the publication guide.

```bash
sudo systemctl enable --now newspaper.timer newspaper-clean.timer newspaper-notify.timer
```

SQLite and working files live under `/var/lib/newspaper` by default. The website uses an atomic `current` symlink and retains news for 30 calendar dates in the project timezone. Pages notifications wait for the public deployment to be confirmed. Use `journalctl -u newspaper.service` for service logs.

## License

Newspaper is available under the [MIT license](LICENSE). DeepSeek Harness and its plugins retain their own licenses.
