from __future__ import annotations

import os
import re
import shlex
import tomllib
from dataclasses import dataclass, field, replace
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
TZ = ZoneInfo("Asia/Shanghai")
CONFIG_VERSION = 1
PROMPT_STAGES = {"collect", "compress", "edit", "editorial", "plan", "repair", "review", "select"}
DEFAULT_SEARCH_ENGINES = ["bing", "keenable", "exa"]
SEARCH_ENGINES = {"ddg", "bing", "exa", "tavily", "firecrawl", "parallel", "keenable", "anysearch"}
DEFAULT_CONTEXT_WINDOW = 1_048_576
DEFAULT_MAX_TOKENS = 8192
DEFAULT_COLLECTION_TIMEOUT = 3000
DEFAULT_REASONING_EFFORT = "high"
REASONING_EFFORTS = {"off": None, "low": "low", "high": "high", "max": "max"}
MODEL_LIMITS = {"timeout_seconds": (180, 1, 3600),
                "context_window": (DEFAULT_CONTEXT_WINDOW, 1, 10_000_000),
                "max_tokens": (DEFAULT_MAX_TOKENS, 1, 1_000_000)}


class ConfigError(ValueError):
    """Validation error whose message is safe to show without configuration values."""


def release_info() -> dict:
    manifest = ROOT / "release.toml"
    if manifest.is_file():
        return tomllib.loads(manifest.read_text(encoding="utf-8"))
    pyproject = ROOT / "pyproject.toml"
    if pyproject.is_file():
        project = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        return {"version": project["project"]["version"], "commit": None}
    try:
        return {"version": version("newspaper-daily"), "commit": None}
    except PackageNotFoundError:
        return {"version": "unknown", "commit": None}


def read_config(path: Path, description: str) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError:
        raise ConfigError(f"Cannot read {description}") from None
    except UnicodeError:
        raise ConfigError(f"{description} must be UTF-8") from None
    except tomllib.TOMLDecodeError as exc:
        location = re.search(r" \(at (?:line \d+, column \d+|end of document)\)$", str(exc))
        raise ConfigError(f"Invalid TOML in {description}{location[0] if location else ''}") from None


def check_url(value, name: str) -> str:
    try:
        if not isinstance(value, str) or re.search(r"[\s\\]", value):
            raise ValueError
        url = urlsplit(value)
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username is not None
                or url.query or url.fragment or url.port == 0):
            raise ValueError
    except ValueError:
        raise ConfigError(f"{name} must be an HTTP(S) URL without credentials, query or fragment") from None
    return value.rstrip("/")


def validate_limits(table: str, values: dict, limits: dict) -> None:
    for name, (default, minimum, maximum) in limits.items():
        value = values.get(name, default)
        if type(value) is not int or not minimum <= value <= maximum:
            raise ConfigError(f"{table}.{name} must be an integer from {minimum} to {maximum}")


def validate_choice(table: str, values: dict, name: str, choices: tuple[str, ...]) -> None:
    if values.get(name, choices[0]) not in choices:
        raise ConfigError(f"{table}.{name} must be one of {', '.join(choices)}")


def load_credentials(path: Path) -> None:
    """Read literal KEY=value pairs; never execute shell expressions."""
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        raise ConfigError("Cannot read the credentials file as UTF-8") from None
    for lineno, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ConfigError(f"Invalid credentials file entry on line {lineno}")
        try:
            parsed = shlex.split(value, comments=True)
        except ValueError:
            raise ConfigError(f"Invalid quoting in the credentials file on line {lineno}") from None
        os.environ.setdefault(key, " ".join(parsed))


@dataclass(frozen=True)
class Settings:
    values: dict
    data: Path
    web: Path
    base_url: str
    _prompts: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def load(cls, path: str | None = None) -> "Settings":
        config_path = Path(path or os.environ.get("NEWSPAPER_CONFIG", "/etc/newspaper/config.toml"))
        values = read_config(config_path, "runtime configuration")
        allowed = {"config_version", "project_file", "accounts_file", "data_dir", "web_dir", "base_url",
                   "retention_days", "publication", "model", "search", "notifications",
                   "project", "editions", "sections", "schedule", "homepage", "prompts",
                   "publication_timezones"}
        if values.keys() - allowed:
            raise ConfigError("Unknown setting at the root of the runtime configuration")
        if type(values.get("config_version", CONFIG_VERSION)) is not int or values.get(
            "config_version", CONFIG_VERSION
        ) != CONFIG_VERSION:
            raise ConfigError(f"config_version must be {CONFIG_VERSION}")
        for key in ("project_file", "accounts_file", "data_dir", "web_dir"):
            if key in values and (not isinstance(values[key], str) or not values[key].strip()):
                raise ConfigError(f"{key} must be a nonempty path")
        values["_project_dir"] = str(config_path.resolve().parent)
        project_path = values.get('project_file')
        if project_path:
            project_path = (config_path.parent / project_path).resolve()
            project = read_config(project_path, "project configuration")
            allowed = {'project','groups','sections','schedule','homepage','prompts','publication_timezones'}
            if project.keys() - allowed:
                raise ConfigError("Unknown setting at the root of the project configuration")
            values.update({k:v for k,v in project.items() if k != 'groups'})
            values['editions'] = project.get('groups', [])
            values['_project_dir'] = str(project_path.parent)
        load_credentials(Path(os.environ.get("NEWSPAPER_CREDENTIALS", "/etc/newspaper/credentials.env")))
        if values.get('accounts_file'):
            account_path = (config_path.parent / values['accounts_file']).resolve()
            account_config = read_config(account_path, "accounts configuration")
            if account_config.keys() - {"accounts"}:
                raise ConfigError("Unknown setting in accounts configuration")
            values['_accounts'] = account_config.get('accounts', [])
        data = Path(os.environ.get("NEWSPAPER_DATA", values.get("data_dir", "/var/lib/newspaper"))).resolve()
        web = Path(os.environ.get("NEWSPAPER_WEB", values.get("web_dir", "/srv/newspaper"))).resolve()
        if data == web or data in web.parents or web in data.parents:
            raise ConfigError("News data and published website must be separate directories")
        url = check_url(values.get("base_url", "http://localhost"), "base_url")
        if values.get("retention_days", 7) not in (7, 30):
            raise ConfigError("retention_days must be 7")
        # Migrate configurations from the fixed 30-day policy.
        values["retention_days"] = 7
        result = cls(values, data, web, url)
        result.validate()
        model = values.get("model", {})
        if result.sections:
            required = {"id", "base_url"}
            if missing := required - model.keys():
                raise ConfigError(f"Missing model fields: {', '.join(sorted(missing))}")
        result._prompts.update(result.read_prompts())
        return result

    @property
    def timezone(self):
        return ZoneInfo(self.values.get('project',{}).get('timezone',TZ.key))

    @property
    def sections(self) -> list[dict]:
        disabled={sid for g in self.values.get('editions',[]) if not g.get('enabled',True) for sid in g['sections']}
        sections = [s for s in self.values.get("sections", []) if s.get("enabled", True) and s['id'] not in disabled]
        ids = [s["id"] for s in sections]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate section id")
        return sections

    @property
    def editions(self) -> list[dict]:
        raw = self.values.get('editions', [])
        known={s['id'] for s in self.values.get('sections',[])}
        if any(set(g['sections'])-known for g in raw):raise ValueError('Unknown section in group')
        enabled={s['id'] for s in self.sections}
        configured = [{**g,'sections':[sid for sid in g['sections'] if sid in enabled]} for g in raw if g.get('enabled',True)]
        if raw and not configured and not self.sections:return []
        if not configured:
            return [{"id": "", "name": "日报", "sections": [s["id"] for s in self.sections]}]
        ids = [e["id"] for e in configured]
        if len(ids) != len(set(ids)) or any(not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", i) for i in ids):
            raise ValueError("Invalid or duplicate edition id")
        section_ids = {s["id"] for s in self.sections}
        assigned = [i for e in configured for i in e["sections"]]
        if len(set(assigned)) != len(assigned) or set(assigned) != section_ids:
            raise ValueError("Each enabled section must belong to exactly one edition")
        return configured

    def for_preview(self, output: Path) -> "Settings":
        if output.is_symlink():
            raise ConfigError("Preview output must be a new directory")
        output = output.resolve()
        for production in (self.data, self.web):
            if output == production or production in output.parents or output in production.parents:
                raise ConfigError("Preview output must be separate from production data and website directories")
        try:
            output.mkdir(mode=0o700)
        except FileExistsError:
            raise ConfigError("Preview output must be a new directory") from None
        except FileNotFoundError:
            raise ConfigError("Preview output parent directory must exist") from None
        return replace(self, values={**self.values, "publication": {"mode": "local"}, "_accounts": [],
                                     "notifications": {"mode": "legacy", "email": {"enabled": False},
                                                       "telegram": {"enabled": False}}},
                       data=output / "data", web=output / "web", base_url="http://localhost:8000")

    def effective(self) -> dict:
        model = self.values.get("model", {})
        search = self.values.get("search", {})
        notifications = self.values.get("notifications", {})
        publication = self.values.get("publication", {})
        return {
            "release": release_info(),
            "config_version": CONFIG_VERSION,
            "timezone": self.timezone.key,
            "groups": len(self.editions),
            "sections": len(self.sections),
            "publication": {"mode": publication.get("mode", "local"),
                            "pages_target_configured": bool(publication.get("repository")),
                            "pages_credentials_configured": bool(os.environ.get("NEWSPAPER_PAGES_TOKEN"))},
            "workflow": "parallel_boards",
            "retention_days": 7,
            "summary": {"stage": "per_source", "reasoning_effort": "low"},
            "model": {"reasoning_effort": model.get("reasoning_effort", DEFAULT_REASONING_EFFORT),
                      "reasoning_efforts": list(REASONING_EFFORTS),
                      "transport": "sse",
                      "credentials_configured": bool(os.environ.get(model.get("api_key_env", "NEWSPAPER_API_KEY"))),
                      **{key: model.get(key, spec[0]) for key, spec in MODEL_LIMITS.items()}},
            "search": {"engines": search.get("engines", DEFAULT_SEARCH_ENGINES),
                       "collection_timeout_seconds": search.get("collection_timeout_seconds", DEFAULT_COLLECTION_TIMEOUT)},
            "translation": {"stage": "per_article", "reasoning_effort": "low", "publish": "together"},
            "notifications": {"mode": notifications.get("mode", "legacy"),
                              "email_enabled": notifications.get("email", {}).get("enabled", False),
                              "telegram_enabled": notifications.get("telegram", {}).get("enabled", False),
                              "failure_alerts_enabled": "failure_alerts" in notifications},
        }

    def validate(self) -> None:
        from .schedule import validate_schedule
        from .accounts import accounts, account_mode
        for name in ("project", "schedule", "homepage", "prompts", "model",
                     "search", "notifications", "publication", "publication_timezones"):
            if not isinstance(self.values.get(name, {}), dict):
                raise ConfigError(f"{name} must be a table")
        for name in ("sections", "editions"):
            items = self.values.get(name, [])
            if not isinstance(items, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("id"), str)
                or type(item.get("enabled", True)) is not bool
                or type(item.get("notify", True)) is not bool
                for item in items
            ):
                raise ConfigError(f"{name} must be tables with string ids and boolean switches")
        if any(not isinstance(item.get("sections"), list) or any(not isinstance(sid, str) for sid in item["sections"])
               for item in self.values.get("editions", [])):
            raise ConfigError("Each group must list its section ids")
        for channel in ("email", "telegram"):
            cfg = self.values.get("notifications", {}).get(channel, {})
            if not isinstance(cfg, dict) or type(cfg.get("enabled", False)) is not bool:
                raise ConfigError(f"notifications.{channel}.enabled must be boolean")
        if self.values.get('notifications',{}).get('mode','legacy') not in {'legacy','accounts'}:
            raise ValueError('Invalid notification mode')
        accounts(self)
        alerts = self.values.get('notifications', {}).get('failure_alerts')
        if alerts is not None:
            if (not isinstance(alerts, dict) or set(alerts) != {'account_id'}
                or not isinstance(alerts['account_id'], str)
                or alerts['account_id'] not in {a['id'] for a in self.values.get('_accounts', [])}):
                raise ValueError('Failure alerts require one known account_id')
        if account_mode(self) and not (self.values.get('project') or 'schedule' in self.values):
            raise ValueError('Account notifications require a project or schedule')
        try:
            self.timezone
        except (KeyError, ValueError, TypeError):
            raise ConfigError("project.timezone must be a valid IANA time zone") from None
        if len(self.editions) > 3:
            raise ConfigError("The newsroom supports up to three parallel boards")
        model = self.values.get('model', {})
        if model.keys() - (MODEL_LIMITS.keys() | {"provider", "id", "base_url", "api_key_env", "reasoning_effort"}):
            raise ConfigError("Unknown model setting")
        validate_choice("model", model, "reasoning_effort", tuple(REASONING_EFFORTS))
        validate_limits("model", model, MODEL_LIMITS)
        if "base_url" in model:
            check_url(model["base_url"], "model.base_url")
        for name in ("provider", "id"):
            if name in model and (not isinstance(model[name], str) or not model[name].strip()):
                raise ConfigError(f"model.{name} must be a nonempty string")
        key_env = model.get("api_key_env", "NEWSPAPER_API_KEY")
        if not isinstance(key_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key_env):
            raise ConfigError("model.api_key_env must be an environment variable name")
        search = self.values.get("search", {})
        if search.keys() - {"engines", "collection_timeout_seconds"}:
            raise ConfigError("Unknown search setting")
        validate_limits("search", search, {"collection_timeout_seconds": (DEFAULT_COLLECTION_TIMEOUT, 1, 3000)})
        engines = search.get("engines", DEFAULT_SEARCH_ENGINES)
        if not isinstance(engines, list) or not engines or any(
            not isinstance(engine, str) or engine not in SEARCH_ENGINES for engine in engines
        ) or len(set(engines)) != len(engines):
            raise ConfigError("search.engines must list distinct supported engines")
        publication = self.values.get("publication", {})
        if publication.keys() - {"mode", "repository", "ref"}:
            raise ConfigError("Unknown publication setting")
        validate_choice("publication", publication, "mode", ("local", "pages", "pages_branch"))
        if publication.get("mode") in {"pages", "pages_branch"}:
            repository = publication.get("repository")
            if not isinstance(repository, str) or not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", repository):
                raise ConfigError("publication.repository must be a GitHub owner/repository pair")
            ref = publication.get("ref", "main")
            if (not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", ref)
                    or ".." in ref or any(part.startswith(".") or part.endswith((".", ".lock")) or not part
                                          for part in ref.split("/"))):
                raise ConfigError("publication.ref must be a GitHub branch or tag")
            origin = urlsplit(self.base_url)
            if origin.scheme != "https" or origin.path:
                raise ConfigError("Pages publication requires an HTTPS website root as base_url")
        validate_schedule(self.values.get('schedule', {}))
        for group in self.editions:validate_schedule({**self.values.get('schedule',{}), **group.get('schedule',{})})
        for section in self.sections:
            if not re.fullmatch(r'[a-z][a-z0-9-]{0,40}', section['id']):raise ValueError('Invalid section id')
            parent=next((g for g in self.editions if section['id'] in g['sections']),{})
            validate_schedule({**self.values.get('schedule',{}), **parent.get('schedule',{}), **section.get('schedule',{})})
            fmt=section.get('format',{})
            if set(fmt)-{'max_characters','max_major_characters','max_paragraphs','max_major_paragraphs'}:raise ValueError('Unknown section format')
            if any(type(v) is not int or not 1<=v<=(12 if 'paragraphs' in k else 10000) for k,v in fmt.items()):raise ValueError('Invalid section format bounds')
            search=section.get('search',{})
            if type(search.get('query_count',2)) is not int or not 1<=search.get('query_count',2)<=8:raise ValueError('Invalid query count')
            if not isinstance(search.get('queries',[]),list) or any(not isinstance(q,str) or not q.strip() or len(q)>220 for q in search.get('queries',[])):raise ValueError('Invalid fixed query')
            if not isinstance(search.get('domains',[]),list) or any(not isinstance(d,str) or not re.fullmatch(r'[a-zA-Z0-9.-]+',d) for d in search.get('domains',[])):raise ValueError('Invalid search domain')
            rules=section.get('filter',{})
            if set(rules)-{'importance','reliability','exclude_keywords','require_primary'}:raise ValueError('Unknown section filter')
            if not set(rules.get('importance',['重大','重要'])) <= {'重大','重要'}:raise ValueError('Invalid importance filter')
            if not set(rules.get('reliability',['A','B'])) <= {'A','B'}:raise ValueError('Invalid reliability filter')
            for source in section.get('sources',[]):
                url = urlsplit(source["url"])
                if url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None:
                    raise ConfigError("Section source needs an HTTPS URL without credentials")
                if source.get('kind','index') not in {'index','rss','page'}:raise ValueError('Invalid source kind')
                if type(source.get('enabled',True)) is not bool:raise ValueError('Source enabled must be boolean')
                if type(source.get("required", False)) is not bool:
                    raise ConfigError("Section source required must be boolean")
                if source.get('link_pattern'):
                    if not isinstance(source['link_pattern'],str) or len(source['link_pattern'])>500:raise ValueError('Invalid source link pattern')
                    re.compile(source['link_pattern'])
            instructions = section.get("prompts", {})
            if (not isinstance(instructions, dict)
                    or instructions.keys() - {"plan", "select", "edit", "review", "repair", "compress", "collect"}
                    or any(not isinstance(value, str) for value in instructions.values())):
                raise ConfigError("Invalid section prompt")
        home=self.values.get('homepage',{})
        if home.get('mode','groups') not in {'groups','sections','index'}:raise ValueError('Invalid homepage mode')
        if home.get('layout','tabs') not in {'tabs','columns'}:raise ValueError('Invalid homepage layout')
        if type(home.get('layout_switch',True)) is not bool:raise ValueError('Homepage layout_switch must be boolean')
        if not set(home.get('groups',[e['id'] for e in self.editions])) <= {e['id'] for e in self.values.get('editions',self.editions)}:raise ValueError('Unknown homepage group')
        if not set(home.get('sections',[])) <= {s['id'] for s in self.values.get('sections',[])}:raise ValueError('Unknown homepage section')

    def read_prompts(self) -> dict:
        cfg = self.values.get("prompts", {})
        if cfg.keys() - (PROMPT_STAGES | {stage + "_file" for stage in PROMPT_STAGES}):
            raise ConfigError("Unknown project prompt stage")
        if any(not isinstance(value, str) for value in cfg.values()):
            raise ConfigError("Project prompts and prompt paths must be strings")
        result = {}
        for stage in sorted(PROMPT_STAGES):
            text = cfg.get(stage, "")
            file = cfg.get(stage + "_file")
            if file:
                try:
                    text += "\n" + (Path(self.values.get("_project_dir", ".")) / file).read_text(encoding="utf-8")
                except (OSError, UnicodeError, ValueError):
                    raise ConfigError(f"Cannot read prompts.{stage}_file as UTF-8") from None
            if text:
                result[stage] = text
        return result

    def editorial_prompts(self) -> dict:
        return self._prompts or self.read_prompts()

    def prepare(self) -> None:
        for path in [self.data, self.data / "editions", self.data / "tmp", self.web, self.web / "releases"]:
            path.mkdir(parents=True, exist_ok=True)
