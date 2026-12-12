# moodle2obsidian

[![CI](https://github.com/melldich/moodle_obsidian_tool/actions/workflows/ci.yml/badge.svg)](https://github.com/melldich/moodle_obsidian_tool/actions/workflows/ci.yml)

**[English](#english) · [Русский](#русский)**

Downloads the materials of your Moodle courses (files, pages, books, links, videos, assignments, forums),
transcribes lecture videos and builds an Obsidian knowledge graph: one note per topic with a summary, key
concepts linked through `[[wikilinks]]`, materials and deadlines. Run it weekly: only new material is added,
your own edits are never overwritten.

---

## English

### Quick start with Claude Code (easiest)

Clone the repo, open the folder in Claude Code and type **`/obsidian_moodle`** (or just say "sync my Moodle").
Claude asks for your Moodle address, vault folder and language, opens the browser for your Moodle sign-in,
runs the sync and tells you where the graph is. Passwords and keys never go through the chat.

### Manual

Requires [uv](https://docs.astral.sh/uv/) and Chrome or Edge (for SSO login).

```bash
git clone https://github.com/melldich/moodle_obsidian_tool && cd moodle_obsidian_tool
uv sync
uv run python -m moodle2obsidian init      # Moodle URL, vault path, language (uk/en), backends
uv run python -m moodle2obsidian login     # SSO (Google…) opens a browser; or --method password|token
uv run python -m moodle2obsidian doctor    # which Moodle API functions and tools are available
uv run python -m moodle2obsidian sync --dry-run   # what would be downloaded, how many LLM tokens
uv run python -m moodle2obsidian sync      # download → extract text → transcribe videos → summarise → vault
```

Other commands: `courses`, `status`, `rebuild-notes` (rebuild the vault offline), `set-key anthropic|groq|telegram`,
`schedule install|status|remove`, `notify-test`, `mcp`. `sync` options: `--course ID`, `--no-video`, `--no-llm`.

### What you get

`<vault>/Moodle/`:

- `00 Dashboard.md` — courses, **new this week**, upcoming deadlines (+ a Dataview table);
- one MOC per course → one note per **topic** (`Теми/` / `Topics/`): Summary, self-check questions, key concepts,
  materials (files, videos, links, pages, forums), assignments with `[deadline:: …]`;
- `Поняття/` / `Concepts/` — one note per concept, linking all topics where it appears; this is what makes
  the graph useful;
- `attachments/` — the original files.

Generated text sits between `<!-- m2o:start -->` and `<!-- m2o:end -->`. Anything you write outside the markers
and any frontmatter keys you add are kept. If you edit *inside* the markers, the note is left alone and the new
version is saved next to it as `*.m2o-new.md`.

### Summaries (LLM)

- `llm.backend: claude_code` (default) — uses your Claude subscription through the Claude Code CLI. Log in once
  with `claude` → `/login`. No API key, no per-token billing.
- `llm.backend: anthropic` — `uv sync --extra anthropic`, `uv run python -m moodle2obsidian set-key anthropic`.

A topic is re-summarised only when its materials change. Budgets per run: `llm.max_topics_per_run`,
`llm.max_tokens_per_run`.

### Videos

1. **Captions first.** For YouTube (and Drive when available) the tool takes the existing subtitles or YouTube's
   speech recognition in the original language — free, fast, nothing is downloaded.
2. **Audio otherwise.** Needs `ffmpeg` (`winget install Gyan.FFmpeg`, `brew install ffmpeg`, `apt install ffmpeg`)
   and one of:
   - `transcription.backend: groq` — free Whisper API: create a key at console.groq.com/keys, then
     `uv run python -m moodle2obsidian set-key groq`;
   - `transcription.backend: local` — `uv sync --extra local-whisper`, runs faster-whisper on `cpu` or `cuda`.

Transcripts are cached in `<data>/transcripts/<video>.{srt,md}` and become sources of the topic summaries.
`transcription.max_videos_per_run` limits each run; the rest continues next time. A video that keeps failing
(private, deleted) is retried at most 3 times.

### Weekly run and notifications

```bash
uv run python -m moodle2obsidian schedule install --day MON --time 09:00   # Task Scheduler / launchd / systemd
uv run python -m moodle2obsidian set-key telegram   # optional: bot token from @BotFather
uv run python -m moodle2obsidian notify-test        # write /start to your bot first; saves the chat id
```

The Telegram report lists new materials and the deadlines of the next 7 days, as plain text.

### MCP server

`uv run python -m moodle2obsidian mcp` starts a **read-only** MCP server over stdio with tools `search`, `read`,
`courses`, `deadlines` (paths are confined to the vault). The repo's `.mcp.json` registers it for Claude Code in
this folder; elsewhere: `claude mcp add moodle2obsidian -- uv --directory /path/to/repo run python -m moodle2obsidian mcp`.
`--allow-sync` adds a `run_sync` tool.

### Where data lives

- Windows: `%USERPROFILE%\.moodle2obsidian` (config, `data\`, `logs\`). Not `%LOCALAPPDATA%`: MSIX apps such as
  Claude Desktop silently redirect new AppData folders to a private copy.
- macOS / Linux: the platform config and data dirs (`m2o status` prints them).

Nothing is ever written to the repo. Re-running `sync` fetches only new or changed files.

### Windows notes

With Smart App Control, generated `.exe` launchers (`m2o.exe`, `pytest.exe`) may be blocked — use
`python -m …` as above. If `.venv\Scripts\python.exe` itself is blocked, build the venv on the signed python.org
interpreter: `uv venv --python C:\path\to\python.exe .venv`, then `uv sync`.

### Security

- Tokens and keys live in the system keyring (fallback: a `0600` `.env` in the config dir); logs are redacted
  (tested). The Moodle token is sent only to your Moodle host, in the POST body, never after a redirect.
- TLS is never disabled; links are http(s) only with an SSRF guard; timeouts and size limits everywhere.
- File names are sanitised and every path is checked to stay inside its folder; zip-slip and zip-bomb guards;
  parsers run in a subprocess with a timeout; HTML is cleaned with nh3. Downloaded files are never executed.
- External programs run with a fixed argument list (no shell), with `--` before untrusted arguments.
- Course materials are untrusted data for the LLM: wrapped in delimiters, `claude -p` runs with no tools in an
  empty directory, the answer is validated with pydantic, and file paths are computed by code.
- Pre-commit: detect-secrets, ruff, and a guard against committing state, downloads or configs. CI also runs
  gitleaks.

### Development

```bash
uv run python -m pytest && uv run ruff check . && uv run ruff format --check . && uv run python -m mypy src
uv run python -m pre_commit install
```

---

## Русский

### Быстрый старт через Claude Code (проще всего)

Склонируйте репозиторий, откройте папку в Claude Code и напишите **`/obsidian_moodle`** (или просто
«синкни мудл»). Claude спросит адрес Moodle, папку vault и язык конспектов, откроет браузер для входа в Moodle,
запустит синхронизацию и скажет, где граф. Пароли и ключи через чат не передаются.

### Вручную

Нужны [uv](https://docs.astral.sh/uv/) и Chrome или Edge (для входа через SSO).

```bash
git clone https://github.com/melldich/moodle_obsidian_tool && cd moodle_obsidian_tool
uv sync
uv run python -m moodle2obsidian init      # адрес Moodle, папка vault, язык (uk/en), бэкенды
uv run python -m moodle2obsidian login     # SSO (Google…) через браузер; или --method password|token
uv run python -m moodle2obsidian doctor    # какие функции API и программы доступны
uv run python -m moodle2obsidian sync --dry-run   # что будет скачано, сколько токенов LLM
uv run python -m moodle2obsidian sync      # скачать → текст → расшифровка видео → конспекты → vault
```

Ещё команды: `courses`, `status`, `rebuild-notes` (пересобрать vault без сети), `set-key anthropic|groq|telegram`,
`schedule install|status|remove`, `notify-test`, `mcp`. Опции `sync`: `--course ID`, `--no-video`, `--no-llm`.

### Что получится

`<vault>/Moodle/`:

- `00 Dashboard.md` — курсы, **нове за тиждень**, ближайшие дедлайны (+ таблица Dataview);
- MOC каждого курса → заметка на каждую **тему** (`Теми/`): конспект, вопросы для самопроверки, ключевые
  понятия, материалы (файлы, видео, ссылки, страницы, форумы), задания с `[deadline:: …]`;
- `Поняття/` — заметка на каждое понятие со ссылками на все темы, где оно встречается: из них и строится граф;
- `attachments/` — исходные файлы.

Сгенерированный текст стоит между `<!-- m2o:start -->` и `<!-- m2o:end -->`. Всё, что вы пишете вне маркеров,
и ваши поля frontmatter сохраняются. Если правите *внутри* маркеров — заметка не трогается, новая версия
кладётся рядом как `*.m2o-new.md`.

### Конспекты (LLM)

- `llm.backend: claude_code` (по умолчанию) — ваша подписка Claude через Claude Code CLI. Один раз войдите:
  `claude` → `/login`. Без API-ключа и без оплаты за токены.
- `llm.backend: anthropic` — `uv sync --extra anthropic`, `uv run python -m moodle2obsidian set-key anthropic`.

Тема пересчитывается только когда меняются её материалы. Лимиты на запуск: `llm.max_topics_per_run`,
`llm.max_tokens_per_run`.

### Видео

1. **Сначала субтитры.** Для YouTube (и Drive, если есть) берутся готовые субтитры или автоматическое
   распознавание YouTube на языке оригинала — бесплатно, быстро, ничего не скачивается.
2. **Иначе аудио.** Нужен `ffmpeg` (`winget install Gyan.FFmpeg`) и одно из:
   - `transcription.backend: groq` — бесплатный Whisper API: ключ на console.groq.com/keys, затем
     `uv run python -m moodle2obsidian set-key groq`;
   - `transcription.backend: local` — `uv sync --extra local-whisper`, faster-whisper на `cpu` или `cuda`.

Расшифровки кэшируются в `<data>/transcripts/<видео>.{srt,md}` и идут в конспекты тем.
`transcription.max_videos_per_run` ограничивает один запуск, остальное — в следующий раз. Видео, которое
не удаётся расшифровать (приватное, удалённое), пробуется не больше 3 раз.

### Раз в неделю и уведомления

```bash
uv run python -m moodle2obsidian schedule install --day MON --time 09:00   # Планировщик заданий / launchd / systemd
uv run python -m moodle2obsidian set-key telegram   # по желанию: токен бота от @BotFather
uv run python -m moodle2obsidian notify-test        # сначала напишите боту /start; chat id сохранится сам
```

В Telegram приходит отчёт: новые материалы и дедлайны на 7 дней, обычным текстом.

### MCP-сервер

`uv run python -m moodle2obsidian mcp` — MCP-сервер **только для чтения** (stdio): `search`, `read`, `courses`,
`deadlines`, пути ограничены vault. `.mcp.json` в репозитории подключает его к Claude Code в этой папке.
`--allow-sync` добавляет инструмент `run_sync`.

### Где лежат данные

Windows: `%USERPROFILE%\.moodle2obsidian` (конфиг, `data\`, `logs\`); macOS/Linux — системные папки конфига
и данных (`m2o status` их показывает). В репозиторий ничего не пишется.

### Windows

При включённом Smart App Control `.exe`-обёртки (`m2o.exe`, `pytest.exe`) могут блокироваться — используйте
`python -m …`. Если блокируется и `.venv\Scripts\python.exe`, создайте venv на подписанном Python с python.org:
`uv venv --python C:\path\to\python.exe .venv`, затем `uv sync`.

### Безопасность

Токены и ключи — в системном keyring (запасной вариант — `.env` с правами `0600`), логи редактируются. Токен
Moodle уходит только на ваш хост Moodle. TLS не отключается, ссылки только http(s) с защитой от SSRF, везде
таймауты и лимиты. Имена файлов санитизируются, пути проверяются, защита от zip slip и zip-бомб, скачанное
никогда не запускается. Внешние программы — списком аргументов без shell. Материалы курсов для LLM — данные,
а не инструкции. Pre-commit проверяет секреты; CI запускает gitleaks.

---

## Disclaimer / Дисклеймер

This tool is for **personal use with your own account only**. You are responsible for complying with your
university's rules and the copyright on course materials. **Do not publish downloaded materials.**

Инструмент предназначен **только для личного использования со своим аккаунтом**. Вы сами отвечаете за
соблюдение правил университета и авторских прав на материалы курсов. **Не публикуйте скачанные материалы.**

## License

[MIT](LICENSE)
