"""Configuracao do listener Discord para sinais externos."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from discord_signal_policy import StakeLimitRule


@dataclass(frozen=True)
class DiscordReactionSettings:
    """Configuracoes imutaveis do bot Discord."""

    enabled: bool
    bot_token: str | None
    user_token: str | None
    guild_id: int | None
    channel_id: int | None
    admin_user_id: int | None
    destination_tipster_name: str
    sqlite_path: Path
    log_level: str
    queue_batch_size: int
    retry_max_seconds: int
    poll_interval_seconds: int
    notify_on_success: bool
    notify_chat_id: str | None
    notify_dm_on_success: bool
    bookmaker_aliases: dict[str, str]
    # Cotacao fixa USD->BRL para respostas de stake em dolar sem cotacao no
    # sinal. Vazio = consulta online (AwesomeAPI) com cache.
    usd_brl_rate: float | None = None
    # Stake: "fixo" (R$ do sinal), "percentual" (% do sinal x banca do
    # usuario) ou "multiplicador" (R$ do sinal x DISCORD_STAKE_MULTIPLIER).
    stake_mode: str = "fixo"
    stake_multiplier: float = 1.0
    # Filtros opcionais. Vazio/None = desligado.
    allowed_bookmakers: tuple[str, ...] = ()
    min_ev_percent: float | None = None
    # "avisar" (planilha e avisa na DM) ou "bloquear" (nao planilha).
    filter_mode: str = "avisar"
    # Canal de sinais EV+ do webhook SelentyAPP: 👍/❤️ do admin planilha igual
    # ao canal do PeixeEsperto. None = desligado.
    selenty_channel_id: int | None = None
    # Opcional: exige este servidor. None = qualquer servidor (o ID do canal ja e unico).
    selenty_guild_id: int | None = None
    # Autores aceitos (ID do webhook). Vazio = qualquer autor do canal.
    selenty_webhook_ids: tuple[int, ...] = ()
    # Tipster no Bet-Analytix para os sinais desse canal.
    selenty_tipster_name: str | None = "Selenty"
    # Stake quando o sinal nao traz "Stake sugerida" (% da banca).
    selenty_fallback_stake_percent: float = 0.5
    # Teto do ¼ Kelly calculado pelo bot quando o sinal nao sugere stake.
    selenty_max_kelly_percent: float = 1.0
    # Banca (R$) usada nas stakes em % (SelentyAPP e modo percentual).
    # None = capital atual da banca no Bet-Analytix.
    stake_bankroll: float | None = None
    # Banca propria por casa (R$), ex.: {"Bet25": 1000}. Casa fora da lista
    # usa `stake_bankroll`. Nomes comparados sem maiusculas/pontuacao.
    stake_bankroll_by_bookmaker: dict[str, float] = field(default_factory=dict)
    # Limites maximos de stake por casa/faixa de odd (ex.: superodd 99play).
    stake_limits: tuple[StakeLimitRule, ...] = ()
    # Canal de sinais do Lemos (Telegram -> webhook do redirecionador).
    lemos_channel_id: int | None = None
    lemos_guild_id: int | None = None
    # Autores aceitos (webhook do redirecionador). Vazio = qualquer autor.
    lemos_webhook_ids: tuple[int, ...] = ()
    lemos_tipster_name: str = "Lemos"
    # Valor de 1u: % da banca da stake (padrao 1%) ou R$ fixo, se definido.
    lemos_unit_percent: float = 1.0
    lemos_unit_brl: float | None = None


# Canal e webhook dos sinais SelentyAPP, ativos por padrao em todos os perfis.
DEFAULT_SELENTY_CHANNEL_ID = 1535375051170513049
DEFAULT_SELENTY_WEBHOOK_ID = 1577301804142563369
DEFAULT_SELENTY_TIPSTER_NAME = "Selenty"
# Canal do Lemos no Discord e webhook do redirecionador que publica nele.
DEFAULT_LEMOS_CHANNEL_ID = 1586881948532609054
DEFAULT_LEMOS_WEBHOOK_ID = 1586883062158074056
DEFAULT_LEMOS_TIPSTER_NAME = "Lemos"
# Banca fixa padrao para stakes em % da banca.
DEFAULT_STAKE_BANKROLL = 10000.0
# Casas com banca propria (o resto usa DEFAULT_STAKE_BANKROLL).
DEFAULT_STAKE_BANKROLL_BY_BOOKMAKER: dict[str, float] = {"Bet25": 1000.0}
# Superodd da 99play com odd de 1,5 a 1,8 sempre tem limite de R$50.
DEFAULT_STAKE_LIMITS: tuple[StakeLimitRule, ...] = (
    StakeLimitRule(bookmaker="99play", limit=50.0, odd_min=1.5, odd_max=1.8, superodd_only=True),
)
_DISABLED_VALUES = {"0", "off", "false", "nao", "não", "n", "no", "desligado", "disabled", "none"}
_ANY_VALUES = {"*", "any", "qualquer", "todos"}


def load_discord_reaction_settings(env_path: str | Path = ".env") -> DiscordReactionSettings:
    """Carrega variaveis `DISCORD_*` do `.env`."""

    load_dotenv(env_path)
    return DiscordReactionSettings(
        enabled=_get_bool("DISCORD_REACTION_BOT_ENABLED", False),
        bot_token=_get_optional_str("DISCORD_BOT_TOKEN"),
        user_token=_get_optional_str("DISCORD_USER_TOKEN"),
        guild_id=_get_optional_int("DISCORD_GUILD_ID"),
        channel_id=_get_optional_int("DISCORD_CHANNEL_ID"),
        admin_user_id=_get_optional_int("DISCORD_ADMIN_USER_ID"),
        destination_tipster_name=_get_str("DISCORD_BET_ANALYTIX_TIPSTER_NAME", "PeixeEsperto"),
        sqlite_path=Path(_get_str("DISCORD_SQLITE_PATH", "data/discord_signals.sqlite3")),
        log_level=_get_str("DISCORD_LOG_LEVEL", _get_str("LOG_LEVEL", "INFO")).upper(),
        queue_batch_size=_get_int("DISCORD_QUEUE_BATCH_SIZE", 5),
        retry_max_seconds=_get_int("DISCORD_RETRY_MAX_SECONDS", 900),
        poll_interval_seconds=_get_int("DISCORD_POLL_INTERVAL_SECONDS", 5),
        notify_on_success=_get_bool("DISCORD_NOTIFY_ON_SUCCESS", True),
        notify_chat_id=_get_optional_str("DISCORD_NOTIFY_CHAT_ID") or _get_optional_str("TELEGRAM_ADMIN_USER_ID"),
        notify_dm_on_success=_get_bool("DISCORD_NOTIFY_DM_ON_SUCCESS", True),
        bookmaker_aliases=_load_string_map("DISCORD_BOOKMAKER_ALIASES_JSON"),
        usd_brl_rate=_get_float("DISCORD_USD_BRL_RATE", 0.0) or None,
        stake_mode=_get_choice("DISCORD_STAKE_MODE", "fixo", {"fixo", "percentual", "multiplicador"}),
        stake_multiplier=_get_float("DISCORD_STAKE_MULTIPLIER", 1.0),
        allowed_bookmakers=tuple(
            name.strip()
            for name in (_get_optional_str("DISCORD_ALLOWED_BOOKMAKERS") or "").split(",")
            if name.strip()
        ),
        min_ev_percent=(
            _get_float("DISCORD_MIN_EV_PERCENT", 0.0)
            if _get_optional_str("DISCORD_MIN_EV_PERCENT") is not None
            else None
        ),
        filter_mode=_get_choice("DISCORD_FILTER_MODE", "avisar", {"avisar", "bloquear"}),
        selenty_channel_id=_get_switchable_id("DISCORD_SELENTY_CHANNEL_ID", DEFAULT_SELENTY_CHANNEL_ID),
        selenty_guild_id=_get_optional_int("DISCORD_SELENTY_GUILD_ID"),
        selenty_webhook_ids=_get_id_list("DISCORD_SELENTY_WEBHOOK_IDS", (DEFAULT_SELENTY_WEBHOOK_ID,)),
        selenty_tipster_name=_get_str("DISCORD_SELENTY_TIPSTER_NAME", DEFAULT_SELENTY_TIPSTER_NAME),
        selenty_fallback_stake_percent=_get_float("DISCORD_SELENTY_FALLBACK_STAKE_PERCENT", 0.5),
        selenty_max_kelly_percent=_get_float("DISCORD_SELENTY_MAX_KELLY_PERCENT", 1.0),
        stake_bankroll=_get_stake_bankroll("DISCORD_STAKE_BANKROLL", DEFAULT_STAKE_BANKROLL),
        stake_bankroll_by_bookmaker=_get_bankroll_map(
            "DISCORD_STAKE_BANKROLL_BY_BOOKMAKER_JSON",
            DEFAULT_STAKE_BANKROLL_BY_BOOKMAKER,
        ),
        stake_limits=_get_stake_limits("DISCORD_STAKE_LIMITS_JSON", DEFAULT_STAKE_LIMITS),
        lemos_channel_id=_get_switchable_id("DISCORD_LEMOS_CHANNEL_ID", DEFAULT_LEMOS_CHANNEL_ID),
        lemos_guild_id=_get_optional_int("DISCORD_LEMOS_GUILD_ID"),
        lemos_webhook_ids=_get_id_list("DISCORD_LEMOS_WEBHOOK_IDS", (DEFAULT_LEMOS_WEBHOOK_ID,)),
        lemos_tipster_name=_get_str("DISCORD_LEMOS_TIPSTER_NAME", DEFAULT_LEMOS_TIPSTER_NAME),
        lemos_unit_percent=_get_float("DISCORD_LEMOS_UNIT_PERCENT", 1.0),
        lemos_unit_brl=(
            _parse_bankroll_value("DISCORD_LEMOS_UNIT_BRL", _get_optional_str("DISCORD_LEMOS_UNIT_BRL") or "")
            if _get_optional_str("DISCORD_LEMOS_UNIT_BRL")
            else None
        ),
    )


def _get_stake_limits(name: str, default: tuple[StakeLimitRule, ...]) -> tuple[StakeLimitRule, ...]:
    """JSON: [{"casa": "99play", "limite": 50, "odd_min": 1.5, "odd_max": 1.8, "superodd": true}].

    Ausente = padrao; "[]" = sem limites.
    """

    raw = _get_optional_str(name)
    if raw is None:
        return default
    try:
        data: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{name} precisa ser JSON valido. Erro: {exc.msg}") from exc
    if not isinstance(data, list):
        raise RuntimeError(f"{name} precisa ser uma lista JSON de regras.")
    rules: list[StakeLimitRule] = []
    for item in data:
        if not isinstance(item, dict):
            raise RuntimeError(f"{name}: cada regra precisa ser um objeto JSON.")
        bookmaker = str(item.get("casa") or item.get("bookmaker") or "").strip()
        limit = _parse_bankroll_value(name, str(item.get("limite", item.get("limit", ""))))
        if not bookmaker or not limit:
            raise RuntimeError(f"{name}: cada regra precisa de 'casa' e 'limite' (> 0). Regra: {item}")

        def optional_float(key: str) -> float | None:
            value = item.get(key)
            if value in (None, ""):
                return None
            try:
                return float(str(value).replace(",", "."))
            except ValueError as exc:
                raise RuntimeError(f"{name}: '{key}' precisa ser numero. Regra: {item}") from exc

        rules.append(
            StakeLimitRule(
                bookmaker=bookmaker,
                limit=limit,
                odd_min=optional_float("odd_min"),
                odd_max=optional_float("odd_max"),
                superodd_only=bool(item.get("superodd", False)),
            )
        )
    return tuple(rules)


def _get_bankroll_map(name: str, default: dict[str, float]) -> dict[str, float]:
    """JSON {"Casa": valor}; ausente = padrao, "{}" = nenhuma casa com banca propria."""

    if _get_optional_str(name) is None:
        return dict(default)
    result: dict[str, float] = {}
    for bookmaker, raw_value in _load_string_map(name).items():
        value = _parse_bankroll_value(name, raw_value)
        if value:
            result[bookmaker.strip()] = value
    return result


def _get_stake_bankroll(name: str, default: float) -> float | None:
    """Banca fixa em R$; "atual"/"off"/"0" usa o capital atual do Bet-Analytix."""

    value = _get_optional_str(name)
    if value is None:
        return default
    return _parse_bankroll_value(name, value)


def _parse_bankroll_value(name: str, value: str) -> float | None:
    """'10000', '10.000', 'R$ 10.000,00' -> 10000.0; 'atual'/'off' -> None."""

    if value.strip().casefold() in _DISABLED_VALUES | {"atual", "capital", "dinamica", "dinâmica"}:
        return None
    cleaned = value.replace("R$", "").replace(" ", "").strip()
    if "," in cleaned:
        # Formato brasileiro: 10.000,00
        cleaned = cleaned.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", cleaned):
        # "10.000" = dez mil (ponto de milhar), nao 10.
        cleaned = cleaned.replace(".", "")
    try:
        parsed = float(cleaned)
    except ValueError as exc:
        raise RuntimeError(f"Variavel {name} precisa ser um valor em reais (ex.: 10000) ou 'atual'. Valor: {value}") from exc
    return parsed if parsed > 0 else None


def _get_switchable_id(name: str, default: int) -> int | None:
    """ID com padrao embutido; "off"/"0"/"false" desliga."""

    value = _get_optional_str(name)
    if value is None:
        return default
    if value.casefold() in _DISABLED_VALUES:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"Variavel {name} precisa ser um ID numerico ou 'off'. Valor recebido: {value}") from exc


def _get_id_list(name: str, default: tuple[int, ...]) -> tuple[int, ...]:
    """Lista de IDs separados por virgula; "*" aceita qualquer autor."""

    value = _get_optional_str(name)
    if value is None:
        return default
    if value.casefold() in _ANY_VALUES:
        return ()
    ids: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.append(int(part))
        except ValueError as exc:
            raise RuntimeError(f"Variavel {name} precisa ter IDs numericos separados por virgula. Valor: {value}") from exc
    return tuple(ids)


def _get_choice(name: str, default: str, choices: set[str]) -> str:
    value = (_get_optional_str(name) or default).strip().lower()
    if value not in choices:
        raise RuntimeError(f"Variavel {name} invalida: {value}. Use uma de: {', '.join(sorted(choices))}")
    return value


def validate_discord_reaction_settings(settings: DiscordReactionSettings) -> None:
    """Valida configuracoes obrigatorias quando o bot Discord esta ativo."""

    if not settings.enabled:
        return

    missing: list[str] = []
    if not settings.bot_token and not settings.user_token:
        missing.append("DISCORD_BOT_TOKEN")
    if settings.channel_id is None:
        missing.append("DISCORD_CHANNEL_ID")
    if settings.admin_user_id is None:
        missing.append("DISCORD_ADMIN_USER_ID")
    if settings.notify_on_success and not settings.notify_chat_id:
        missing.append("DISCORD_NOTIFY_CHAT_ID ou TELEGRAM_ADMIN_USER_ID")
    if missing:
        raise RuntimeError("Variaveis obrigatorias ausentes para DISCORD_REACTION_BOT_ENABLED=true: " + ", ".join(missing))


def _get_str(name: str, default: str) -> str:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip()


def _get_optional_str(name: str) -> str | None:
    value = os.getenv(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def _get_int(name: str, default: int) -> int:
    value = _get_optional_str(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"Variavel {name} precisa ser um inteiro. Valor recebido: {value}") from exc


def _get_optional_int(name: str) -> int | None:
    value = _get_optional_str(name)
    if value is None:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"Variavel {name} precisa ser um inteiro. Valor recebido: {value}") from exc


def _get_bool(name: str, default: bool) -> bool:
    value = _get_optional_str(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "t", "yes", "y", "sim", "s"}


def _load_string_map(name: str) -> dict[str, str]:
    raw = _get_optional_str(name)
    if raw is None:
        return {}
    try:
        data: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{name} precisa ser JSON valido. Erro: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(f"{name} precisa ser um objeto JSON.")
    return {str(key): str(value) for key, value in data.items()}


@dataclass(frozen=True)
class BankrollSettings:
    """Configuracoes do modulo de controle de bankroll."""

    enabled: bool
    report_dm_on: bool
    report_time_utc: str
    command_prefix: str
    currency_symbol: str
    pending_bets_max_pages: int
    green_cutoff_utc: str | None


def load_bankroll_settings(env_path: str | Path = ".env") -> BankrollSettings:
    """Carrega variaveis `BANKROLL_*` do `.env`."""

    load_dotenv(env_path)
    return BankrollSettings(
        enabled=_get_bool("BANKROLL_MODULE_ENABLED", False),
        report_dm_on=_get_bool("BANKROLL_REPORT_DM_ON", True),
        report_time_utc=_get_str("BANKROLL_REPORT_TIME_UTC", "03:00"),
        command_prefix=_get_str("BANKROLL_COMMAND_PREFIX", "!b"),
        currency_symbol=_get_str("BANKROLL_CURRENCY_SYMBOL", "R$"),
        pending_bets_max_pages=_get_int("BANKROLL_PENDING_BETS_MAX_PAGES", 10),
        green_cutoff_utc=_get_optional_str("BANKROLL_GREEN_CUTOFF_UTC"),
    )


@dataclass(frozen=True)
class PeixeEspertoSettings:
    """Configuracoes da sincronizacao de resultados PeixeEsperto."""

    enabled: bool
    group_slug: str
    sync_interval_seconds: int
    sync_max_age_hours: int
    sync_per_page: int
    sync_max_pages: int
    timezone_name: str


def load_peixeesperto_settings(env_path: str | Path = ".env") -> PeixeEspertoSettings:
    """Carrega variaveis `PEIXEESPERTO_*` do `.env`."""

    load_dotenv(env_path)
    return PeixeEspertoSettings(
        enabled=_get_bool("PEIXEESPERTO_RESULT_SYNC_ENABLED", False),
        group_slug=_get_str("PEIXEESPERTO_GROUP_SLUG", "aguas-profundas"),
        sync_interval_seconds=_get_int("PEIXEESPERTO_SYNC_INTERVAL_SECONDS", 300),
        sync_max_age_hours=_get_int("PEIXEESPERTO_SYNC_MAX_AGE_HOURS", 72),
        sync_per_page=_get_int("PEIXEESPERTO_SYNC_PER_PAGE", 50),
        sync_max_pages=_get_int("PEIXEESPERTO_SYNC_MAX_PAGES", 10),
        timezone_name=_get_str("APP_TIMEZONE", "America/Sao_Paulo"),
    )


def _get_float(name: str, default: float) -> float:
    value = _get_optional_str(name)
    if value is None:
        return default
    try:
        return float(value.replace(",", "."))
    except ValueError as exc:
        raise RuntimeError(f"Variavel {name} precisa ser um numero decimal. Valor recebido: {value}") from exc
