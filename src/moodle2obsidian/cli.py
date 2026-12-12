"""m2o — command line interface."""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlsplit

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from . import notify
from . import schedule as scheduler
from .auth import Tokens, private_token_key, token_key
from .auth.password import password_login
from .auth.sso import sso_login
from .auth.store import get_secret, set_secret
from .config import Settings, data_dir, default_config_path, load_settings, log_dir, save_settings, state_path
from .errors import M2OError
from .extract.runner import extract_pending
from .fetch.collect import Collector, available_functions, course_skip_reason, fetch_courses
from .fsutil import exclusive_lock
from .log import redact, setup_logging
from .media.transcribe import TranscribeReport, transcribe_pending
from .moodle.client import MoodleClient, fetch_public_config, normalize_site_url
from .moodle.doctor import EXTERNAL_TOOLS, check_functions, check_tools
from .notes.summarize import SummaryReport, estimate_tokens, pending_jobs, summarize
from .state import State
from .vault.writer import VaultReport, VaultWriter

# pretty exceptions are off: they print local variables, which may hold tokens
app = typer.Typer(
    help="Moodle → Obsidian knowledge graph.",
    no_args_is_help=True,
    pretty_exceptions_enable=False,
    add_completion=False,
)
console = Console()
log = logging.getLogger("moodle2obsidian")


def run() -> None:
    # Windows pipes/scheduled tasks default to a legacy codepage that can't print Cyrillic or ✓/✗
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        app()
    except M2OError as exc:
        console.print(Text("✗ " + redact(str(exc)), style="red"))
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception:
        log.debug("unexpected error", exc_info=True)  # redacted traceback goes to the log file
        console.print(Text(f"✗ Непредвиденная ошибка / Unexpected error. Лог / log: {log_dir()}", style="red"))
        sys.exit(1)


@app.callback()
def main(
    ctx: typer.Context,
    config: Annotated[
        Path | None, typer.Option("--config", "-c", help="Path to config.yaml", envvar="M2O_CONFIG")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug output")] = False,
) -> None:
    setup_logging(log_dir(), verbose)
    ctx.obj = config or default_config_path()


@app.command()
def init(ctx: typer.Context) -> None:
    """Мастер настройки / Interactive setup."""
    path: Path = ctx.obj
    if path.exists() and not typer.confirm(f"{path} уже существует. Перезаписать? / Overwrite?", default=False):
        raise typer.Exit()

    url = normalize_site_url(typer.prompt("Адрес Moodle / Moodle URL"))
    with console.status("Проверяю сайт… / Checking site…"):
        public = fetch_public_config(url)
    wwwroot = normalize_site_url(str(public.get("wwwroot") or url))
    if urlsplit(wwwroot).hostname != urlsplit(url).hostname:
        raise M2OError(
            f"Сайт сообщает другой адрес: {wwwroot}. Укажите его.",
            f"The site reports a different address: {wwwroot}. Use that one.",
        )
    console.print(f"Сайт / site: [bold]{escape(str(public.get('sitename', '')))}[/bold] ({wwwroot})")
    providers = [str(p.get("name")) for p in public.get("identityproviders") or [] if isinstance(p, dict)]
    if providers:
        console.print(f"Вход через / sign-in via: {escape(', '.join(providers))} → `m2o login` откроет браузер")
    if not public.get("enablemobilewebservice"):
        console.print("[yellow]Мобильный веб-сервис выключен — будет режим cookies.[/yellow]")

    vault = Path(typer.prompt("Путь к Obsidian vault / vault path")).expanduser()
    if not vault.is_dir():
        raise M2OError(f"Папка не найдена: {vault}", f"Folder not found: {vault}")
    if not (vault / ".obsidian").is_dir():
        console.print("[yellow]В папке нет .obsidian — это точно vault?[/yellow]")

    language = _choose("Язык конспектов / notes language", ["uk", "en"])
    llm = _choose("LLM backend", ["claude_code", "anthropic"])
    transcription = _choose("Транскрибация / transcription", ["groq", "local"])
    device = _choose("Устройство / device", ["auto", "cpu", "cuda"]) if transcription == "local" else "auto"

    # model_validate (not Settings(...)) so env overrides are not baked into the saved file
    settings = Settings.model_validate(
        {
            "moodle": {"url": wwwroot},
            "vault": {"path": str(vault)},
            "language": language,
            "llm": {"backend": llm},
            "transcription": {"backend": transcription, "device": device},
        }
    )
    save_settings(settings, path)
    console.print(
        f"[green]✓[/green] Конфиг сохранён / saved: {escape(str(path))}\nДальше / next: [bold]m2o login[/bold]"
    )


def _choose(prompt: str, options: list[str]) -> str:
    """Prompt until one of `options` is entered; the first option is the default."""
    while True:
        value = str(typer.prompt(f"{prompt} [{'/'.join(options)}]", default=options[0])).strip()
        if value in options:
            return value
        console.print(f"[yellow]Выберите одно из / choose one of: {', '.join(options)}[/yellow]")


class LoginMethod(StrEnum):
    auto = "auto"
    sso = "sso"
    password = "password"  # noqa: S105 — enum label, not a credential
    token = "token"  # noqa: S105 — enum label, not a credential


@app.command()
def login(
    ctx: typer.Context,
    method: Annotated[
        LoginMethod,
        typer.Option("--method", "-m", help="auto | sso (Google и др.) | password | token (вставить вручную)"),
    ] = LoginMethod.auto,
) -> None:
    """Получить токен Moodle и сохранить в keyring / Get a Moodle token."""
    settings = load_settings(ctx.obj)
    cfg = settings.moodle
    if method is LoginMethod.auto:
        try:
            public = fetch_public_config(cfg.url, cfg.timeout_sec)
        except M2OError:
            public = {}
        method = LoginMethod.sso if public.get("identityproviders") else LoginMethod.password

    if method is LoginMethod.token:
        tokens = Tokens(typer.prompt("Токен (ввод скрыт) / token (hidden)", hide_input=True).strip())
    elif method is LoginMethod.password:
        username = typer.prompt("Логин / username")
        password = typer.prompt("Пароль / password", hide_input=True)
        tokens = password_login(cfg, username, password)
    else:
        console.print(
            "Откроется браузер: войдите (Google, 2FA). Если Moodle спросит про приложение — подтвердите.\n"
            "A browser opens: sign in (Google, 2FA). Confirm if Moodle asks about opening the app."
        )
        result = sso_login(cfg, data_dir() / "cookies.json")
        if result is None:
            console.print(
                "[yellow]Токен не выдан, но сессия сохранена (cookies) — синк пойдёт через скрапер.\n"
                "No token, but the session (cookies) was saved — sync will use the scraper.[/yellow]"
            )
            return
        tokens = result

    with MoodleClient(cfg, tokens.token) as client:
        info: dict[str, Any] = client.call("core_webservice_get_site_info")  # verify before storing
    where = set_secret(token_key(cfg.host), tokens.token)
    if tokens.privatetoken:
        set_secret(private_token_key(cfg.host), tokens.privatetoken)
    console.print(
        f"[green]✓[/green] {escape(str(info.get('fullname', '')))} @ {escape(str(info.get('sitename', '')))}\n"
        f"Токен сохранён / token stored: {escape(where)}"
    )


class KeyName(StrEnum):
    anthropic = "anthropic"
    groq = "groq"
    telegram = "telegram"


@app.command("set-key")
def set_key(service: Annotated[KeyName, typer.Argument(help="anthropic | groq | telegram")]) -> None:
    """Сохранить API-ключ в системный keyring / Store an API key in the system keyring."""
    value = typer.prompt(f"{service.value} API key (ввод скрыт / hidden)", hide_input=True).strip()
    if not value:
        raise M2OError("Пустой ключ — ничего не сохранено.", "Empty key — nothing stored.")
    where = set_secret(f"{service.value}_api_key", value)
    console.print(f"[green]✓[/green] Ключ {service.value} сохранён / stored: {escape(where)}")


@app.command()
def doctor(ctx: typer.Context) -> None:
    """Проверить доступ и доступные функции API / Check access and API functions."""
    settings = load_settings(ctx.obj)
    with _client(settings) as client:
        info: dict[str, Any] = client.call("core_webservice_get_site_info")

    console.print(
        f"Сайт / site: [bold]{escape(str(info.get('sitename', '')))}[/bold]  "
        f"Moodle {escape(str(info.get('release', '?')))}  "
        f"пользователь / user: {escape(str(info.get('fullname', '')))}"
    )
    if not info.get("downloadfiles"):
        console.print("[yellow]Сайт запрещает скачивание файлов через API / file download disabled.[/yellow]")

    checks = check_functions(info)
    table = Table(title="Moodle Web Services API")
    table.add_column("Функция / function", no_wrap=True)
    table.add_column("Для чего / purpose")
    table.add_column("Статус / status")
    for check in checks:
        if check.available:
            status = "[green]✓[/green]"
        elif check.required:
            status = "[red]✗ обязательна / required[/red]"
        else:
            status = "[yellow]✗ будет пропущена / skipped[/yellow]"
        table.add_row(check.name, check.purpose, status)
    console.print(table)

    tools = Table(title="Внешние программы / external tools")
    tools.add_column("Программа / tool")
    tools.add_column("Для чего / purpose")
    tools.add_column("Путь / path")
    for name, found in check_tools().items():
        tools.add_row(name, EXTERNAL_TOOLS[name], escape(found) if found else "[yellow]не найдено / not found[/yellow]")
    console.print(tools)

    vault = settings.vault.path
    console.print(
        f"Vault: {escape(str(vault))} "
        + ("[green]✓[/green]" if vault.is_dir() else "[red]✗ не найден / not found[/red]")
    )
    if any(c.required and not c.available for c in checks):
        raise typer.Exit(1)


def _client(settings: Settings) -> MoodleClient:
    host = settings.moodle.host
    token = get_secret(token_key(host))
    if not token:
        raise M2OError(f"Нет токена для {host}. Выполните `m2o login`.", f"No token for {host}. Run `m2o login`.")
    return MoodleClient(settings.moodle, token)


@app.command()
def courses(ctx: typer.Context) -> None:
    """Список курсов и что будет синхронизировано / List courses and what will be synced."""
    settings = load_settings(ctx.obj)
    with _client(settings) as client:
        _, items = fetch_courses(client)
    now = time.time()
    table = Table(title="Курсы / courses")
    table.add_column("ID", justify="right")
    table.add_column("Короткое имя / short", no_wrap=True)
    table.add_column("Название / name")
    table.add_column("Синк / sync")
    for course in items:
        reason = course_skip_reason(course, settings.courses, now)
        table.add_row(
            str(course.get("id")),
            escape(str(course.get("shortname", ""))),
            escape(str(course.get("fullname", ""))),
            "[green]✓[/green]" if reason is None else f"[dim]— {escape(reason)}[/dim]",
        )
    console.print(table)


@app.command()
def sync(
    ctx: typer.Context,
    course: Annotated[
        list[int] | None, typer.Option("--course", help="Только эти ID курсов / only these course IDs")
    ] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Показать, что будет скачано / plan only")] = False,
    no_video: Annotated[bool, typer.Option("--no-video", help="Без видео / skip videos")] = False,
    no_llm: Annotated[bool, typer.Option("--no-llm", help="Без LLM-конспектов / skip LLM summaries")] = False,
) -> None:
    """Скачать новые и изменённые материалы / Fetch new and changed materials."""
    settings = load_settings(ctx.obj)
    with exclusive_lock(data_dir() / "sync.lock"), _client(settings) as client, State(state_path()) as state:
        info, items = fetch_courses(client)
        now = time.time()
        if course:
            selected = [c for c in items if int(c["id"]) in course]
        else:
            selected = [c for c in items if course_skip_reason(c, settings.courses, now) is None]
        collector = Collector(
            client,
            state,
            settings.fetch,
            settings.downloads_dir,
            available_functions(info),
            dry_run=dry_run,
            no_video=no_video,
            on_event=lambda message: console.print(Text(message)),
        )
        with console.status(f"Синхронизация {len(selected)} курсов… / syncing…"):
            report = collector.run(selected)
        extracted = None
        summaries = None
        transcripts = None
        video_on = settings.transcription.enabled and not no_video
        if dry_run and not no_llm:
            planned = pending_jobs(state, settings)
            console.print(
                f"LLM ({settings.llm.backend}, {settings.llm.model}): тем к обработке / topics to summarise: "
                f"{len(planned)}, ~{estimate_tokens(planned):,} входных токенов / input tokens"
            )
        if not dry_run:
            with console.status("Извлечение текста… / extracting text…"):
                extracted = extract_pending(
                    state, settings.extracted_dir, settings.extract, on_event=lambda m: console.print(Text(m))
                )
            if video_on:
                with console.status("Расшифровка видео… / transcribing videos…"):
                    transcripts = transcribe_pending(state, settings, on_event=lambda m: console.print(Text(m)))
            if not no_llm:
                with console.status(f"Конспекты ({settings.llm.backend})… / summarising topics…"):
                    summaries = summarize(state, settings, on_event=lambda m: console.print(Text(m)))
            with console.status("Запись в Obsidian… / writing the vault…"):
                notes = VaultWriter(state, settings).write_all()

    if dry_run:
        for label in report.planned:
            console.print(Text(f"  + {label}"))
    console.print(
        f"Курсов / courses: {report.courses}  модулей / modules: {report.modules} "
        f"(изменено / changed: {report.changed_modules})\n"
        f"Скачано / downloaded: {report.downloaded} ({report.bytes / 1_048_576:.1f} MB)  "
        f"дубли / duplicates: {report.deduplicated}  без изменений / unchanged: {report.unchanged}  "
        f"пропущено / skipped: {report.skipped}"
        + (f"  к скачиванию / planned: {len(report.planned)}" if dry_run else "")
    )
    if extracted is not None:
        console.print(
            f"Текст извлечён / text extracted: {extracted.extracted}  "
            f"не поддерживается / unsupported: {extracted.unsupported}  "
            f"картинки и медиа / images & media: {extracted.skipped}"
        )
        if transcripts is not None:
            _print_transcripts(transcripts)
        if summaries is not None:
            _print_summaries(summaries)
        _print_vault(notes, settings)
        if settings.notify.telegram:
            _notify(settings, report.downloaded, transcripts, summaries, notes)
    console.print(f"Папка / folder: {escape(str(settings.downloads_dir))}")
    failed = report.failed + (extracted.failed if extracted else []) + (summaries.failed if summaries else [])
    # a video that cannot be transcribed (private, deleted) is reported but does not fail the sync
    for label, reason in transcripts.failed if transcripts else []:
        console.print(Text(f"  · видео / video «{label}»: {reason}", style="dim"))
    if failed:
        console.print(f"[red]Ошибки / failed: {len(failed)}[/red]")
        for label, reason in failed:
            console.print(Text(f"  ✗ {label}: {reason}", style="red"))
        raise typer.Exit(1)


def _notify(
    settings: Settings,
    downloaded: int,
    transcripts: TranscribeReport | None,
    summaries: SummaryReport | None,
    notes: VaultReport,
) -> None:
    uk = settings.language == "uk"
    stats = [f"{'Завантажено файлів' if uk else 'Files downloaded'}: {downloaded}"]
    if transcripts is not None:
        stats.append(f"{'Розшифровано відео' if uk else 'Videos transcribed'}: {transcripts.done}")
    if summaries is not None:
        stats.append(f"{'Нових конспектів' if uk else 'New summaries'}: {summaries.done}")
    text = notify.report_text(stats, notes.new_this_week, notes.upcoming, settings.language)
    try:
        if not settings.notify.telegram_chat_id:
            raise M2OError("Нет chat id — выполните m2o notify-test", "No chat id — run m2o notify-test")
        notify.send(settings.notify.telegram_chat_id, text)
        console.print("Telegram: [green]✓[/green]")
    except M2OError as exc:  # a failed notification must not fail the sync
        console.print(Text(f"  ! Telegram: {exc.ru} / {exc.en}", style="yellow"))


@app.command("notify-test")
def notify_test(ctx: typer.Context) -> None:
    """Проверить Telegram и запомнить chat id / Test Telegram and remember the chat id."""
    path = ctx.obj or default_config_path()
    settings = load_settings(ctx.obj)
    if not settings.notify.telegram_chat_id:
        settings.notify.telegram_chat_id = notify.detect_chat_id()
    settings.notify.telegram = True
    notify.send(settings.notify.telegram_chat_id, "✓ moodle2obsidian: Telegram OK")
    save_settings(settings, path)
    console.print("[green]✓[/green] Telegram: сообщение отправлено, уведомления включены / sent, notifications on")


schedule_app = typer.Typer(help="Еженедельный sync / weekly sync", no_args_is_help=True)
app.add_typer(schedule_app, name="schedule")


@schedule_app.command("install")
def schedule_install(
    day: Annotated[str, typer.Option("--day", help="MON..SUN")] = "MON",
    at: Annotated[str, typer.Option("--time", help="HH:MM")] = "09:00",
) -> None:
    """Запускать sync раз в неделю / Run sync weekly."""
    where = scheduler.install(day, at)
    console.print(f"[green]✓[/green] {escape(where)} — {day} {at}: {escape(' '.join(scheduler.sync_command()))}")


@schedule_app.command("status")
def schedule_status() -> None:
    """Показать расписание / Show the schedule."""
    info = scheduler.status()
    console.print(Text(info) if info else "Расписание не установлено / no schedule installed")


@schedule_app.command("remove")
def schedule_remove() -> None:
    """Удалить расписание / Remove the schedule."""
    removed = scheduler.remove()
    console.print("[green]✓[/green] удалено / removed" if removed else "Расписания не было / nothing to remove")


def _print_transcripts(report: TranscribeReport) -> None:
    console.print(
        f"Видео / videos: расшифровано / transcribed {report.done} (субтитры / captions {report.from_captions}, "
        f"аудио / audio {report.from_audio})  готово ранее / cached {report.cached}  "
        f"осталось / left {report.pending_left}  не удалось / failed {len(report.failed)}"
    )
    if report.audio_blocked:
        console.print(Text(f"  ! {report.audio_blocked}", style="yellow"))


def _print_summaries(report: SummaryReport) -> None:
    cost = f"  ~${report.cost_usd:.2f}" if report.cost_usd else ""
    console.print(
        f"Конспекты / summaries: новых / new {report.done}  актуальных / up to date {report.cached}  "
        f"осталось / left {report.pending_left}  токены / tokens: {report.input_tokens:,} in, "
        f"{report.output_tokens:,} out{cost}"
    )
    if report.stopped:
        console.print(Text(f"  ! LLM остановлен / stopped: {report.stopped}", style="yellow"))


def _print_vault(report: VaultReport, settings: Settings) -> None:
    console.print(
        f"Obsidian: создано / created {report.created}  обновлено / updated {report.updated}  "
        f"без изменений / unchanged {report.unchanged}  удалено устаревших / stale removed {report.removed}  "
        f"вложений / attachments {report.attachments}\n"
        f"Vault: {escape(str(settings.vault.path / settings.vault.subdir))}"
    )
    for path in report.kept_stale:
        console.print(
            Text(f"  · {path}: устарела, но вы её правили — оставлена / stale but edited by you — kept", style="dim")
        )
    for path in report.conflicts:
        console.print(
            Text(
                f"  ! {path}: вы правили сгенерированный блок — новая версия рядом в *.m2o-new.md / "
                "you edited the generated block — new version saved next to it",
                style="yellow",
            )
        )


@app.command("mcp")
def mcp_server(
    ctx: typer.Context,
    allow_sync: Annotated[bool, typer.Option("--allow-sync", help="Разрешить инструмент run_sync")] = False,
) -> None:
    """MCP-сервер (stdio, только чтение) / MCP server (stdio, read-only)."""
    from .mcp_server import build_server  # imported lazily: the MCP SDK is only needed here

    build_server(load_settings(ctx.obj), allow_sync=allow_sync).run("stdio")


@app.command("rebuild-notes")
def rebuild_notes(ctx: typer.Context) -> None:
    """Пересобрать заметки из локальных данных, без сети / Rebuild notes from local data, offline."""
    settings = load_settings(ctx.obj)
    with exclusive_lock(data_dir() / "sync.lock"), State(state_path()) as state:
        report = VaultWriter(state, settings).write_all()
    _print_vault(report, settings)


@app.command()
def status(ctx: typer.Context) -> None:
    """Что уже скачано / What has been synced so far."""
    settings = load_settings(ctx.obj)
    path = state_path()
    if not path.exists():
        console.print("Синхронизаций ещё не было — запустите `m2o sync` / no sync yet.")
        return
    with State(path, readonly=True) as state:
        stats = state.stats()
    last = datetime.fromtimestamp(stats["last_sync"]).strftime("%Y-%m-%d %H:%M") if stats["last_sync"] else "—"
    console.print(
        f"Курсов / courses: {stats['courses']}  модулей / modules: {stats['modules']}  "
        f"файлов / files: {stats['files']} ({stats['bytes'] / 1_048_576:.1f} MB)  "
        f"с текстом / with text: {stats['extracted']}  конспектов тем / topic summaries: {stats['summarized']}\n"
        f"Последний синк / last sync: {last}\n"
        f"Загрузки / downloads: {escape(str(settings.downloads_dir))}\n"
        f"Данные / data: {escape(str(data_dir()))}  конфиг / config: {escape(str(default_config_path()))}"
    )
