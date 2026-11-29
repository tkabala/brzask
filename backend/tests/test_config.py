from datetime import time
from decimal import Decimal
from ipaddress import ip_network
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pydantic import HttpUrl, ValidationError
from pydantic_settings import SettingsError

from brzask.config import Settings, reference
from brzask.config.env_example import render
from brzask.config.settings import (
    GROUPS,
    AuthSettings,
    BudgetSettings,
    DatabaseSettings,
    EmbeddingSettings,
    ExtractorSettings,
    FetchSettings,
    LLMSettings,
    LoggingSettings,
    NotificationSettings,
    Schedule,
    SchedulerSettings,
    ServerSettings,
    WebSearchSettings,
    env_name,
)

ARGON2_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdHNhbHQ$aGFzaGhhc2hoYXNoaGFzaA"
SESSION_SECRET = "s" * 32


# --- Sources: defaults, environment, files -------------------------------------


def test_defaults_apply_when_nothing_is_set() -> None:
    llm = LLMSettings()

    assert llm.base_url == HttpUrl("https://openrouter.ai/api/v1")
    assert llm.model == "deepseek/deepseek-v4-flash"
    assert llm.api_key is None


def test_environment_overrides_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "llama3.2")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:11434/v1")

    llm = LLMSettings()

    assert llm.model == "llama3.2"
    assert str(llm.base_url) == "http://localhost:11434/v1"


def test_empty_secret_counts_as_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_API_KEY", "")

    assert LLMSettings().api_key is None


def test_secret_is_read_from_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    secret = tmp_path / "db_password"
    secret.write_text("from-file\n")
    monkeypatch.setenv("DB_PASSWORD_FILE", str(secret))

    assert DatabaseSettings().password.get_secret_value() == "from-file"


def test_secret_and_secret_file_together_are_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = tmp_path / "key"
    secret.write_text("from-file")
    monkeypatch.setenv("LLM_API_KEY", "from-env")
    monkeypatch.setenv("LLM_API_KEY_FILE", str(secret))

    with pytest.raises(SettingsError, match="either LLM_API_KEY or LLM_API_KEY_FILE"):
        LLMSettings()


def test_secret_file_wins_over_an_empty_variable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = tmp_path / "key"
    secret.write_text("from-file")
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("LLM_API_KEY_FILE", str(secret))

    api_key = LLMSettings().api_key

    assert api_key is not None
    assert api_key.get_secret_value() == "from-file"


def test_missing_secret_file_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("DB_PASSWORD_FILE", str(tmp_path / "missing"))

    with pytest.raises(SettingsError, match="cannot read DB_PASSWORD_FILE"):
        DatabaseSettings()


def test_file_variables_only_apply_to_secrets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    model = tmp_path / "model"
    model.write_text("other-model")
    monkeypatch.setenv("LLM_MODEL_FILE", str(model))

    assert LLMSettings().model == "deepseek/deepseek-v4-flash"


def test_secrets_are_not_shown_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PASSWORD", "hunter2")

    assert "hunter2" not in repr(DatabaseSettings())


# --- Groups ---------------------------------------------------------------------


def test_groups_are_validated_only_when_used() -> None:
    settings = Settings()

    # No DB_PASSWORD and no auth settings are set; the LLM group still loads.
    assert settings.llm.model
    with pytest.raises(ValidationError, match="password"):
        _ = settings.database


def test_database_url_escapes_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PASSWORD", "p@ss:w/rd")
    monkeypatch.setenv("DB_HOST", "db")

    url = DatabaseSettings().url

    assert url == "postgresql+psycopg://brzask:p%40ss%3Aw%2Frd@db:5432/brzask"


def test_database_url_brackets_ipv6_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PASSWORD", "x")
    monkeypatch.setenv("DB_HOST", "::1")

    assert DatabaseSettings().url == "postgresql+psycopg://brzask:x@[::1]:5432/brzask"


def test_database_port_must_be_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DB_PASSWORD", "x")
    monkeypatch.setenv("DB_PORT", "70000")

    with pytest.raises(ValidationError, match="port"):
        DatabaseSettings()


def test_embedding_base_url_may_be_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EMBEDDING_BASE_URL", "")

    assert EmbeddingSettings().base_url is None


def test_server_serves_the_api_only_on_localhost_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("API_WEB_DIR", "")

    server = ServerSettings()

    assert (server.host, server.port, server.web_dir) == ("127.0.0.1", 8000, None)


def test_server_web_dir_is_a_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_WEB_DIR", "/app/web")

    assert ServerSettings().web_dir == Path("/app/web")


def test_extractors_are_read_as_a_comma_separated_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXTRACTORS", "trafilatura, feed")

    assert ExtractorSettings().extractors == ["trafilatura", "feed"]


def test_empty_extractors_leave_only_the_snippet_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXTRACTORS", "")

    assert ExtractorSettings().extractors == []


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"EXTRACTORS": "feed,unknown"}, "Input should be"),
        ({"EXTRACTORS": "feed,feed"}, "more than once"),
        ({"EXTRACTORS": "crawl4ai"}, "CRAWL4AI_BASE_URL"),
        ({"EXTRACTORS": "firecrawl"}, "FIRECRAWL_API_KEY"),
    ],
)
def test_invalid_extractor_settings_are_rejected(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], message: str
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(ValidationError, match=message):
        ExtractorSettings()


def test_self_hosted_firecrawl_needs_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXTRACTORS", "firecrawl")
    monkeypatch.setenv("FIRECRAWL_BASE_URL", "http://firecrawl:3002")

    assert ExtractorSettings().extractors == ["firecrawl"]


def test_web_search_is_off_by_default() -> None:
    assert WebSearchSettings().provider is None


@pytest.mark.parametrize(
    ("provider", "message"),
    [("searxng", "SEARXNG_URL"), ("brave", "BRAVE_API_KEY"), ("google", "Input should be")],
)
def test_web_search_provider_requirements(
    monkeypatch: pytest.MonkeyPatch, provider: str, message: str
) -> None:
    monkeypatch.setenv("WEB_SEARCH", provider)

    with pytest.raises(ValidationError, match=message):
        WebSearchSettings()


def test_llm_online_search_needs_only_the_llm_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WEB_SEARCH", "llm-online")

    assert WebSearchSettings().provider == "llm-online"


def test_password_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_PASSWORD_HASH", ARGON2_HASH)
    monkeypatch.setenv("AUTH_SESSION_SECRET", SESSION_SECRET)

    assert AuthSettings().mode == "password"


def test_password_mode_no_longer_requires_a_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_SESSION_SECRET", SESSION_SECRET)

    settings = AuthSettings()

    assert (settings.mode, settings.password_hash) == ("password", None)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        (
            {"AUTH_PASSWORD_HASH": "plain-text", "AUTH_SESSION_SECRET": SESSION_SECRET},
            "must be an argon2 hash",
        ),
        ({"AUTH_PASSWORD_HASH": ARGON2_HASH, "AUTH_SESSION_SECRET": "short"}, "32\\+ characters"),
        (
            {"AUTH_MODE": "header", "AUTH_SESSION_SECRET": SESSION_SECRET},
            "requires TRUSTED_PROXIES",
        ),
    ],
)
def test_invalid_auth_settings_are_rejected(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], message: str
) -> None:
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(ValidationError, match=message):
        AuthSettings()


def test_header_auth_reads_trusted_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "header")
    monkeypatch.setenv("AUTH_SESSION_SECRET", SESSION_SECRET)
    monkeypatch.setenv("TRUSTED_PROXIES", "172.18.0.0/16, 10.0.0.5, ::1")

    auth = AuthSettings()

    assert auth.trusted_proxies == [
        ip_network("172.18.0.0/16"),
        ip_network("10.0.0.5/32"),
        ip_network("::1/128"),
    ]


def test_no_auth_needs_nothing_else(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_MODE", "none")

    assert AuthSettings().mode == "none"


def test_schedule_defaults() -> None:
    scheduler = SchedulerSettings()

    assert scheduler.digest_at == Schedule(time(7, 0))
    assert scheduler.review_at == Schedule(time(7, 30), weekday=0)
    assert scheduler.timezone == ZoneInfo("UTC")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("06:15", Schedule(time(6, 15))),
        ("Sun 21:00", Schedule(time(21, 0), weekday=6)),
        ("off", None),
        ("", None),
    ],
)
def test_schedule_parsing(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: Schedule | None
) -> None:
    monkeypatch.setenv("DIGEST_AT", value)

    assert SchedulerSettings().digest_at == expected


@pytest.mark.parametrize("value", ["7", "25:00", "funday 07:00", "mon"])
def test_invalid_schedule_is_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("DIGEST_AT", value)

    with pytest.raises(ValidationError):
        SchedulerSettings()


def test_schedule_round_trips_through_text() -> None:
    for text in ["07:00", "mon 07:30"]:
        assert str(Schedule.parse(text)) == text


def test_time_zone_comes_from_tz(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Europe/Warsaw")

    assert SchedulerSettings().timezone == ZoneInfo("Europe/Warsaw")


def test_unknown_time_zone_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TZ", "Mars/Olympus")

    with pytest.raises(ValidationError, match="unknown time zone"):
        SchedulerSettings()


# --- .env.example ---------------------------------------------------------------


def test_env_example_is_up_to_date() -> None:
    path = Path(__file__).parents[2] / ".env.example"

    assert path.read_text() == render(), "stale .env.example: run `just env-example`"


def test_env_example_lists_every_setting() -> None:
    rendered = render()

    for group in GROUPS:
        for name in group.model_fields:
            assert f"{env_name(group, name)}=" in rendered


def test_configuration_reference_is_up_to_date() -> None:
    path = Path(__file__).parents[2] / "docs" / "configuration.md"

    assert path.read_text() == reference.render(), (
        "stale docs/configuration.md: run `just env-example`"
    )


def test_configuration_reference_lists_every_setting() -> None:
    rendered = reference.render()

    for group in GROUPS:
        for name in group.model_fields:
            assert f"| `{env_name(group, name)}` |" in rendered


def test_log_level_is_case_insensitive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "debug")

    assert LoggingSettings().level == "DEBUG"


# --- Spending limits -------------------------------------------------------------


def test_budget_is_off_by_default() -> None:
    budget = BudgetSettings()

    assert (budget.daily_usd, budget.monthly_usd) == (None, None)


def test_empty_budget_counts_as_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BUDGET_DAILY_USD", "")
    monkeypatch.setenv("LLM_BUDGET_MONTHLY_USD", "")

    assert BudgetSettings().daily_usd is None
    assert BudgetSettings().monthly_usd is None


def test_budget_reads_decimals(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_BUDGET_DAILY_USD", "0.05")
    monkeypatch.setenv("LLM_BUDGET_MONTHLY_USD", "1")

    assert BudgetSettings().daily_usd == Decimal("0.05")
    assert BudgetSettings().monthly_usd == Decimal("1")


@pytest.mark.parametrize("value", ["0", "-1"])
def test_budget_must_be_positive(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("LLM_BUDGET_DAILY_USD", value)

    with pytest.raises(ValidationError):
        BudgetSettings()


# --- Notifications ---------------------------------------------------------------


def test_notifications_are_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NOTIFY_URLS", "")

    assert NotificationSettings().targets == ()


def test_a_comma_inside_a_notify_url_stays_in_it(monkeypatch: pytest.MonkeyPatch) -> None:
    mail = "mailtos://u:p@example.com?to=a@example.com,b@example.com"
    monkeypatch.setenv("NOTIFY_URLS", f"{mail},ntfys://ntfy.sh/a ,json://localhost:9/x,")

    assert NotificationSettings().targets == (mail, "ntfys://ntfy.sh/a", "json://localhost:9/x")


def test_notify_urls_split_on_spaces_and_commas(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "NOTIFY_URLS", "ntfys://ntfy.sh/a, json://localhost:9/x\n mailtos://u:p@example.com"
    )

    assert NotificationSettings().targets == (
        "ntfys://ntfy.sh/a",
        "json://localhost:9/x",
        "mailtos://u:p@example.com",
    )


def test_bad_notify_url_names_its_position_not_its_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("NOTIFY_URLS", "ntfys://ntfy.sh/ok nope://secret-token-123")

    with caplog.at_level("DEBUG"), pytest.raises(ValidationError) as raised:
        NotificationSettings()

    assert "NOTIFY_URLS entry 2 is not a URL Apprise knows" in str(raised.value)
    assert "secret-token-123" not in str(raised.value)
    assert "secret" not in caplog.text


def test_notify_urls_from_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / "notify_urls"
    path.write_text("ntfys://ntfy.sh/from-file\n")
    monkeypatch.delenv("NOTIFY_URLS", raising=False)
    monkeypatch.setenv("NOTIFY_URLS_FILE", str(path))

    assert NotificationSettings().targets == ("ntfys://ntfy.sh/from-file",)


# --- BASE_URL --------------------------------------------------------------------


def test_base_url_is_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASE_URL", "")
    server = ServerSettings()

    assert server.base_url is None
    assert server.public_url is None
    assert server.root_path == ""


def test_base_url_gets_a_trailing_slash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BASE_URL", "https://home.example/brzask")
    server = ServerSettings()

    assert server.public_url == "https://home.example/brzask/"
    assert server.root_path == "/brzask"


@pytest.mark.parametrize(
    ("value", "public", "root"),
    [
        ("https://news.example", "https://news.example/", ""),
        ("https://news.example/", "https://news.example/", ""),
        ("HTTPS://News.Example:443/", "https://news.example/", ""),
        ("http://news.example:8080/a/b", "http://news.example:8080/a/b/", "/a/b"),
    ],
)
def test_base_url_is_normalised(
    monkeypatch: pytest.MonkeyPatch, value: str, public: str, root: str
) -> None:
    monkeypatch.setenv("BASE_URL", value)
    server = ServerSettings()

    assert server.public_url == public
    assert server.root_path == root


@pytest.mark.parametrize(
    "value",
    [
        "ftp://h.example/",
        "https://h.example/?a=1",
        "https://h.example/#x",
        "https://u:p@h.example/",
    ],
)
def test_base_url_rejects(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("BASE_URL", value)

    with pytest.raises(ValidationError):
        ServerSettings()


def test_base_url_env_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_BASE_URL", "https://h.example/x/")

    assert env_name(ServerSettings, "base_url") == "BASE_URL"
    assert ServerSettings().base_url is None


def test_allowed_private_networks_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_PRIVATE_NETWORKS", "192.168.1.0/24, 10.0.0.0/8")

    assert FetchSettings().allowed_private_networks == [
        ip_network("192.168.1.0/24"),
        ip_network("10.0.0.0/8"),
    ]


def test_allowed_private_networks_default_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_PRIVATE_NETWORKS", "")

    assert FetchSettings().allowed_private_networks == []


def test_allowed_private_networks_reject_nonsense(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOWED_PRIVATE_NETWORKS", "nonsense")

    with pytest.raises(ValidationError):
        FetchSettings()


def test_agent_runs_per_day(monkeypatch: pytest.MonkeyPatch) -> None:
    assert BudgetSettings().agent_runs_per_day == 10
    monkeypatch.setenv("AGENT_RUNS_PER_DAY", "-1")
    with pytest.raises(ValidationError):
        BudgetSettings()


def test_fetch_proxy_is_off_by_default() -> None:
    assert FetchSettings().proxy is None
    assert FetchSettings().proxy_target() is None


@pytest.mark.parametrize(
    "value",
    ["https://h:1", "http://h", "socks4://h:1080", "h:3128", "http://:3128"],
)
def test_fetch_proxy_rejects(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("FETCH_PROXY", value)

    with pytest.raises(ValidationError):
        FetchSettings()


def test_fetch_proxy_accepts_socks5(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FETCH_PROXY", "socks5://h:1080")

    target = FetchSettings().proxy_target()

    assert target is not None
    assert (target.scheme, target.host, target.port) == ("socks5", "h", 1080)


def test_fetch_proxy_is_a_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FETCH_PROXY", "http://user:hunter2@h:3128")

    settings = FetchSettings()

    assert "hunter2" not in repr(settings)
    target = settings.proxy_target()
    assert target is not None
    assert (target.username, target.password) == ("user", "hunter2")


def test_fetch_proxy_errors_do_not_quote_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FETCH_PROXY", "https://user:hunter2@h:3128")

    with pytest.raises(ValidationError) as error:
        FetchSettings()
    assert "hunter2" not in str(error.value)
