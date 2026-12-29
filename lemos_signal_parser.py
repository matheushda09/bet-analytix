"""Parser dos sinais do canal do Lemos (Telegram -> webhook do Discord).

Tipos de mensagem do canal:

- Card completo::

    🏠 Giro Certo · Futamina                  <- casas (a primeira e a usada)
    🏀 Miami Heat x Charlotte Hornets         <- esporte + jogo
    ⏰ Aberto até às 20:00 | Aberto até 30/12 às 00:00
    👤 INDIVIDUAL | 👥 MÚLTIPLA
    Dennis Schroder Mais de 7.5 Assistências ...   <- selecao(oes)
    🎯 @1,76  |  💰 2u
    🚧 Limite R$ 50                            <- opcional
    🔗 links / 👑 Admin: ruan gavião

- Curto (sem odd, jogo, esporte nem horario no texto; a odd so esta na foto)::

    Harden +1.5 Cestas de 3
    3u ou limite 50          | 1,5u na Dupla | 2u >>> 3u | 3u ou limite 50 Dólares
    <https://99play.io/...>  <- a casa sai do dominio do link

- Ajuste de stake, em resposta a um sinal: "Add +1u, totalizando 3u".
- Conversa ("Opa bateu outra", "Tentem passar aí"...): nao e sinal.

As mensagens chegam pelo webhook do redirecionador: links entre <>, links de
casa em markdown e, nas respostas, a linha "-# ↪️ em resposta a <link>".
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from selenty_signal_parser import SPORT_BY_EMOJI
from selenty_signal_parser import _fold as fold
from selenty_signal_parser import _marker_chars as marker_chars
from selenty_signal_parser import _sanitize_note_line as sanitize_note_line
from selenty_signal_parser import _split_marker as split_marker


SOURCE_NAME = "Lemos"
DEFAULT_TIMEZONE = "America/Sao_Paulo"
USD = "USD"
BRL = "BRL"

HOUSE_MARKERS = {"\U0001f3e0"}  # 🏠
TIME_MARKERS = {"\u23f0"}  # ⏰
SINGLE_MARKERS = {"\U0001f464"}  # 👤
MULTIPLE_MARKERS = {"\U0001f465"}  # 👥
ODD_MARKERS = {"\U0001f3af"}  # 🎯
LIMIT_MARKERS = {"\U0001f6a7"}  # 🚧
ADMIN_MARKERS = {"\U0001f451"}  # 👑

_NUMBER = r"\d+(?:[.,]\d+)?"
_URL_PATTERN = re.compile(r"https?://[^\s<>()\[\]]+")
_MARKDOWN_LINK = re.compile(r"\[(?P<text>[^\]]+)\]\(\s*<?(?P<url>https?://[^\s)>]+)>?\s*\)")
_REPLY_PREFIX = re.compile(
    r"^\s*-#\s*\S*\s*em resposta a\s*<?https?://(?:\w+\.)?discord(?:app)?\.com/channels/"
    r"(?P<guild>\d+|@me)/(?P<channel>\d+)/(?P<message>\d+)>?\s*$",
    re.IGNORECASE,
)
_VERSUS = re.compile(r"\s(?:x|vs\.?|v\.?|@)\s", re.IGNORECASE)
_VERSUS_NORMALIZE = re.compile(r"\s+(?:vs\.?|v\.)\s+", re.IGNORECASE)
_ODD = re.compile(rf"@\s*(?P<odd>{_NUMBER})")
# "2u", "1,5u", "2u >>> 3u" (vale a ultima): numero colado ou nao no "u".
_UNITS = re.compile(rf"(?P<units>{_NUMBER})\s*u\b", re.IGNORECASE)
_UNITS_LINE = re.compile(rf"^\s*{_NUMBER}\s*u\b", re.IGNORECASE)
_LIMIT = re.compile(
    rf"limite\s*(?:de\s*)?(?P<currency>R\$|US\$|U\$|\$)?\s*(?P<amount>{_NUMBER})\s*(?P<suffix>d[oó]lar(?:es)?|usd|reais|brl)?",
    re.IGNORECASE,
)
_TOTAL_UNITS = re.compile(rf"totaliz\w*\s*(?P<units>{_NUMBER})\s*u\b", re.IGNORECASE)
_ADD_UNITS = re.compile(rf"\badd\w*\s*\+?\s*(?P<units>{_NUMBER})\s*u\b", re.IGNORECASE)
_CLOSES = re.compile(
    r"(?:(?P<day>\d{1,2})/(?P<month>\d{1,2})(?:/(?P<year>\d{2,4}))?\s*)?(?:[àa]s\s*)?(?P<hour>\d{1,2})\s*[:h]\s*(?P<minute>\d{2})",
    re.IGNORECASE,
)
_MULTIPLE_WORDS = re.compile(r"\b(m[uú]ltipla|dupla|tripla|combinada|criar aposta)\b", re.IGNORECASE)

# Esporte dos sinais curtos (o texto nao traz emoji nem jogo).
_BASKETBALL_HINTS = re.compile(
    r"\b(rebotes?|reb|pontos?|pts|assist\w*|ast|cestas?|triplos?|bolas de 3|pra|pr|pa|ar|tocos?|roubos?|"
    r"double[- ]double|triple[- ]double)\b",
    re.IGNORECASE,
)
_AMERICAN_FOOTBALL_HINTS = re.compile(r"\b(jardas|touchdowns?|td|recep\w*|corridas do jogador)\b", re.IGNORECASE)
_FOOTBALL_HINTS = re.compile(
    r"\b(gols?|escanteios?|cart[õo]es|cart[aã]o|ambas|btts|finaliza\w*|chutes?|impedimentos?)\b",
    re.IGNORECASE,
)

# Dominio do link -> nome da casa no Bet-Analytix (o resto vira o proprio dominio).
_DOMAIN_BOOKMAKERS = {
    "cldbt": "Cloudbet",
    "cloudbet": "Cloudbet",
    "girocerto": "Giro Certo",
    "futamina": "Futamina",
    "betarobet": "Betaro",
    "betaro": "Betaro",
    "velvetspin": "VelvetSpin",
    "br365": "BR365",
    "99play": "99play",
    "stake": "Stake",
}
_TWO_LEVEL_SUFFIXES = {("com", "br"), ("bet", "br"), ("net", "br"), ("co", "uk"), ("com", "ar")}


class LemosSignalParseError(ValueError):
    """Mensagem que parece sinal mas nao tem o minimo para planilhar."""


class LemosNotASignal(LemosSignalParseError):
    """Conversa do canal (nao e sinal nem ajuste de stake)."""


@dataclass(frozen=True)
class DiscordMessageRef:
    guild_id: int | None
    channel_id: int
    message_id: int


@dataclass(frozen=True)
class LemosSignal:
    kind: str  # "card" | "curto"
    bookmaker: str
    bookmakers: tuple[str, ...]
    event: str
    sport: str
    sport_detected: bool
    bet_type: str | None
    selections: tuple[str, ...]
    odd: float | None
    units: float
    units_text: str
    limit_amount: float | None
    limit_currency: str | None
    closes_at: datetime | None
    closes_text: str | None
    admin: str | None
    links: tuple[str, ...]
    reply_to: DiscordMessageRef | None
    raw_text: str

    @property
    def is_accumulator(self) -> bool:
        if self.bet_type and _MULTIPLE_WORDS.search(self.bet_type):
            return True
        return self.kind == "curto" and bool(_MULTIPLE_WORDS.search(self.units_text))

    @property
    def pick(self) -> str:
        return " / ".join(self.selections)

    @property
    def source_name(self) -> str:
        return f"{SOURCE_NAME} · {self.admin}" if self.admin else SOURCE_NAME

    def limit_text(self) -> str | None:
        if self.limit_amount is None:
            return None
        amount = _format_number(self.limit_amount)
        return f"US$ {amount}" if self.limit_currency == USD else f"R$ {amount}"

    def note(self, odd_from_dm: bool = False) -> str:
        """Observacao do Bet-Analytix (o canal nao traz odd justa nem EV)."""

        lines = [f"Unidades: {self.units_text}"]
        if self.limit_amount is not None:
            lines.append(f"Limite: {self.limit_text()}")
        if odd_from_dm:
            lines.append("Odd informada na DM (o sinal não traz a odd no texto).")
        if self.bet_type:
            lines.append(f"Tipo: {self.bet_type}")
        if self.closes_text:
            lines.append(self.closes_text)
        if len(self.bookmakers) > 1:
            lines.append("Casas: " + " · ".join(self.bookmakers))
        lines.append(f"Sinal: {self.source_name}")
        if self.links:
            lines.append(self.links[0])
        return "\n".join(line for line in (sanitize_note_line(item) for item in lines) if line)


@dataclass(frozen=True)
class LemosStakeUpdate:
    """Resposta a um sinal mudando a stake: "Add +1u, totalizando 3u"."""

    total_units: float | None
    added_units: float | None
    reply_to: DiscordMessageRef | None
    raw_text: str


@dataclass(frozen=True)
class LemosStake:
    stake: float
    note: str
    capped: bool


def compute_lemos_stake(
    units: float,
    unit_value: float,
    unit_label: str,
    limit_brl: float | None = None,
    limit_label: str | None = None,
) -> LemosStake:
    """Stake = unidades x valor da unidade, limitada pelo limite do sinal."""

    raw = round(units * unit_value, 2)
    note = f"{_format_number(units)}u × {_brl(unit_value)} ({unit_label}) = {_brl(raw)}"
    if limit_brl is not None and limit_brl > 0 and raw > limit_brl:
        stake = round(limit_brl, 2)
        note += f" → limite do sinal {limit_label or _brl(limit_brl)} = {_brl(stake)}"
        return LemosStake(stake, note, True)
    return LemosStake(raw, note, False)


def parse_lemos_message(
    message_text: str,
    received_at: datetime | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> LemosSignal | LemosStakeUpdate:
    lines, links, reply_to = _prepare(message_text)
    if not lines:
        raise LemosNotASignal("Mensagem vazia.")

    house_index = next((i for i, line in enumerate(lines) if _marker_in(line, HOUSE_MARKERS)), None)
    if house_index is not None:
        return _parse_card(lines, links, reply_to, house_index, message_text, received_at, timezone_name)

    joined = "\n".join(lines)
    if reply_to is not None and (_TOTAL_UNITS.search(joined) or _ADD_UNITS.search(joined)):
        total = _TOTAL_UNITS.search(joined)
        added = _ADD_UNITS.search(joined)
        return LemosStakeUpdate(
            total_units=_decimal(total.group("units")) if total else None,
            added_units=_decimal(added.group("units")) if added else None,
            reply_to=reply_to,
            raw_text=message_text,
        )

    units_index = next((i for i, line in enumerate(lines) if _UNITS_LINE.match(line)), None)
    if units_index is not None and units_index > 0 and links:
        return _parse_short(lines, links, reply_to, units_index, message_text)

    raise LemosNotASignal("Mensagem do canal sem sinal (conversa).")


# ---------------------------------------------------------------------------


def _parse_card(
    lines: list[str],
    links: list[str],
    reply_to: DiscordMessageRef | None,
    house_index: int,
    raw_text: str,
    received_at: datetime | None,
    timezone_name: str,
) -> LemosSignal:
    _, house_rest = split_marker(lines[house_index])
    bookmakers = tuple(part for part in (_clean_house(p) for p in re.split(r"\s+[·•|/]\s+", house_rest)) if part)
    if not bookmakers:
        raise LemosSignalParseError("Casa (🏠) vazia.")

    event = ""
    sport = None
    closes_text = None
    closes_at = None
    bet_type = None
    selections: list[str] = []
    odd = None
    units = None
    units_text = ""
    limit_amount = None
    limit_currency = None
    admin = None
    in_selections = False

    for line in lines[house_index + 1 :]:
        marker, rest = split_marker(line)
        chars = marker_chars(marker)
        folded = fold(rest)
        if not event and _VERSUS.search(rest) and not chars & (ODD_MARKERS | TIME_MARKERS):
            event = sanitize_note_line(_VERSUS_NORMALIZE.sub(" x ", rest))
            sport = next((SPORT_BY_EMOJI[char] for char in chars if char in SPORT_BY_EMOJI), None)
            continue
        if chars & TIME_MARKERS:
            closes_text = rest
            closes_at = _closing_datetime(rest, received_at, timezone_name)
            continue
        if chars & (SINGLE_MARKERS | MULTIPLE_MARKERS) or re.fullmatch(
            r"(individual|simples|m[uú]ltipla|multipla|dupla|tripla|combinada)", folded.strip()
        ):
            bet_type = rest.strip().upper() or None
            in_selections = True
            continue
        if chars & ODD_MARKERS or (_ODD.search(rest) and _UNITS.search(rest)):
            odd_match = _ODD.search(rest)
            if odd_match:
                odd = _decimal(odd_match.group("odd"))
            unit_matches = list(_UNITS.finditer(rest))
            if unit_matches:
                units = _decimal(unit_matches[-1].group("units"))
                units_text = _units_text(rest)
            in_selections = False
            continue
        if chars & LIMIT_MARKERS or folded.startswith("limite"):
            limit_amount, limit_currency = _parse_limit(rest)
            continue
        if chars & ADMIN_MARKERS or folded.startswith("admin"):
            admin = re.sub(r"^admin\s*:?\s*", "", rest, flags=re.IGNORECASE).strip() or None
            continue
        if in_selections and not marker:
            selections.append(sanitize_note_line(rest))
            continue
        if units is None and _UNITS.search(rest) and "💰" in line:
            units = _decimal(list(_UNITS.finditer(rest))[-1].group("units"))
            units_text = _units_text(rest)

    if not selections:
        raise LemosSignalParseError("Card sem seleção.")
    if units is None:
        units, units_text = 1.0, "1u (o sinal não informa)"

    return LemosSignal(
        kind="card",
        bookmaker=bookmakers[0],
        bookmakers=bookmakers,
        event=event,
        sport=sport or "Outro esporte",
        sport_detected=sport is not None,
        bet_type=bet_type,
        selections=tuple(selections),
        odd=odd,
        units=units,
        units_text=units_text,
        limit_amount=limit_amount,
        limit_currency=limit_currency,
        closes_at=closes_at,
        closes_text=closes_text,
        admin=admin,
        links=tuple(links),
        reply_to=reply_to,
        raw_text=raw_text,
    )


def _parse_short(
    lines: list[str],
    links: list[str],
    reply_to: DiscordMessageRef | None,
    units_index: int,
    raw_text: str,
) -> LemosSignal:
    selection_text = sanitize_note_line(" ".join(lines[:units_index]))
    units_line = lines[units_index]
    unit_matches = list(_UNITS.finditer(units_line))
    units = _decimal(unit_matches[-1].group("units")) if unit_matches else 1.0
    limit_amount, limit_currency = _parse_limit(units_line)
    if limit_amount is None:
        for line in lines[units_index + 1 :]:
            limit_amount, limit_currency = _parse_limit(line)
            if limit_amount is not None:
                break
    odd_match = _ODD.search("\n".join(lines))
    sport, detected = _guess_sport(selection_text)
    selections = (selection_text,)
    bookmakers = tuple(dict.fromkeys(_bookmaker_from_url(url) for url in links))
    return LemosSignal(
        kind="curto",
        bookmaker=bookmakers[0],
        bookmakers=bookmakers,
        event="",
        sport=sport,
        sport_detected=detected,
        bet_type="DUPLA" if re.search(r"\bdupla\b", units_line, re.IGNORECASE) else None,
        selections=selections,
        odd=_decimal(odd_match.group("odd")) if odd_match else None,
        units=units,
        units_text=_units_text(units_line),
        limit_amount=limit_amount,
        limit_currency=limit_currency,
        closes_at=None,
        closes_text=None,
        admin=None,
        links=tuple(links),
        reply_to=reply_to,
        raw_text=raw_text,
    )


def _prepare(message_text: str) -> tuple[list[str], list[str], DiscordMessageRef | None]:
    reply_to = None
    links: list[str] = []
    lines: list[str] = []
    for raw in str(message_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        reply = _REPLY_PREFIX.match(raw)
        if reply:
            guild = reply.group("guild")
            reply_to = DiscordMessageRef(
                guild_id=None if guild == "@me" else int(guild),
                channel_id=int(reply.group("channel")),
                message_id=int(reply.group("message")),
            )
            continue
        line = raw.replace("**", "").replace("__", "").replace("~~", "").replace("`", "")
        line = re.sub(r"^\s*(?:>>>|>|-#)\s+", "", line)

        def keep_markdown_text(match: re.Match[str]) -> str:
            links.append(match.group("url"))
            return match.group("text")

        line = _MARKDOWN_LINK.sub(keep_markdown_text, line)
        for url in _URL_PATTERN.findall(line):
            links.append(url.rstrip(".,;"))
        line = _URL_PATTERN.sub("", line)
        line = re.sub(r"<\s*>", "", line)  # sobra do <link>; ">>>" do texto fica
        line = re.sub(r"\(\s*\)", "", line)
        line = " ".join(line.split())
        if not line or not any(char.isalnum() for char in line) and not split_marker(line)[0]:
            continue
        # Linha so com 🔗 ou ➕ (os links ja foram guardados).
        marker, rest = split_marker(line)
        if marker and not re.sub(r"[\s·•|]", "", rest):
            continue
        lines.append(line)
    links = [url for url in dict.fromkeys(links) if "discord.com" not in url and "discordapp.com" not in url]
    return lines, links, reply_to


def _marker_in(line: str, markers: set[str]) -> bool:
    marker, _ = split_marker(line)
    return bool(marker_chars(marker) & markers)


def _clean_house(value: str) -> str:
    cleaned = re.sub(r"\s*\([^)]*\)\s*", " ", value)
    return " ".join(cleaned.split())


def _units_text(value: str) -> str:
    """Trecho das unidades sem a odd: "2u", "2u >>> 3u", "3u ou limite 50"."""

    text = re.sub(rf"^.*?@\s*{_NUMBER}\s*\|?\s*", "", value).strip()
    text = text.replace("💰", "").strip()
    return " ".join(text.split()) or value.strip()


def _parse_limit(value: str) -> tuple[float | None, str | None]:
    match = _LIMIT.search(value)
    if not match:
        return None, None
    amount = _decimal(match.group("amount"))
    currency_token = (match.group("currency") or "").upper()
    suffix = fold(match.group("suffix") or "")
    is_usd = currency_token in {"US$", "U$", "$"} or suffix.startswith(("dolar", "usd"))
    return amount, (USD if is_usd else BRL)


def _closing_datetime(value: str, received_at: datetime | None, timezone_name: str) -> datetime | None:
    match = _CLOSES.search(value)
    if not match:
        return None
    try:
        local_tz = ZoneInfo(timezone_name)
    except Exception:
        local_tz = ZoneInfo(DEFAULT_TIMEZONE)
    reference = received_at or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    reference_local = reference.astimezone(local_tz)
    hour, minute = int(match.group("hour")), int(match.group("minute"))
    if hour > 23 or minute > 59:
        return None
    try:
        if match.group("day"):
            day, month = int(match.group("day")), int(match.group("month"))
            if match.group("year"):
                year = int(match.group("year"))
                year = year + 2000 if year < 100 else year
                return datetime(year, month, day, hour, minute, tzinfo=local_tz)
            candidates = []
            for year in (reference_local.year - 1, reference_local.year, reference_local.year + 1):
                try:
                    candidates.append(datetime(year, month, day, hour, minute, tzinfo=local_tz))
                except ValueError:
                    continue
            return min(candidates, key=lambda item: abs(item - reference_local)) if candidates else None
        closes_at = reference_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        # "Aberto até às 00:00" mandado as 23h e do dia seguinte.
        if reference_local - closes_at > timedelta(hours=12):
            closes_at += timedelta(days=1)
        return closes_at
    except ValueError:
        return None


def _guess_sport(text: str) -> tuple[str, bool]:
    if _AMERICAN_FOOTBALL_HINTS.search(text):
        return "Futebol Americano", True
    if _BASKETBALL_HINTS.search(text):
        return "Basquete", True
    if _FOOTBALL_HINTS.search(text):
        return "Futebol", True
    return "Outro esporte", False


def _bookmaker_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    parts = [part for part in host.split(".") if part and part != "www"]
    if len(parts) >= 3 and tuple(parts[-2:]) in _TWO_LEVEL_SUFFIXES:
        label = parts[-3]
    elif len(parts) >= 2:
        label = parts[-2]
    else:
        label = parts[0] if parts else url
    return _DOMAIN_BOOKMAKERS.get(label, label)


def _decimal(value: str) -> float:
    return float(value.replace(",", "."))


def _format_number(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def _brl(value: float) -> str:
    formatted = f"{float(value):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"R${formatted}"


def normalize_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", str(value).casefold())
    return "".join(char for char in normalized if char.isalnum())
