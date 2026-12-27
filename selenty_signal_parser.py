"""Parser dos sinais EV+ publicados pelo webhook SelentyAPP no Discord.

Layout de referencia (blocos podem mudar de ordem, ganhar ou perder linhas):

    Duelbits · Pesquisa direta                         <- casa · perfil
    ATUALIZADO · ⚽ Energie Cottbus x Holstein Kiel     <- [status ·] esporte evento (pode ser link)
    🎯 under 9.5                                       <- selecao
    Total corners                                      <- mercado
    👥 Perfis: ... | 🧩 ... | 🧪 Exploratório — ...     <- opcionais
    💰 Odd               2,49 | bruta/liquida | sem turbo | (era x)
    ⚖️ Odd justa         2,41 ou —
    📈 EV estimado | EV líquido | Sinal indicativo
    🏦 Stake sugerida (¼ Kelly)   0,6% da banca
    🔎 Odd justa por referência   linhas ✅ ▫️ ⚖️ ⚠️ ...
    🟡 Pinnacle · Grau B · Direta
    ⏰ 18/12 14:30 BRT · Δt <1s · ⚠️ avisos

Os blocos sao reconhecidos pelo rotulo de linhas que comecam com emoji
(Odd, Odd justa, EV, Stake...) e nao pela posicao: uma casa nova na lista de
referencias, um campo extra ou um emoji trocado nao quebram a leitura.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo


SOURCE_NAME = "SelentyAPP"
DEFAULT_TIMEZONE = "America/Sao_Paulo"
# Observacao do Bet-Analytix: as primeiras linhas (odd justa, EV, stake e o
# bloco de referencias) sao as importantes; o resto e cortado se passar disso.
NOTE_MAX_LENGTH = 1500


class SelentySignalParseError(ValueError):
    """Mensagem do canal nao tem os campos minimos de um sinal."""


SPORT_BY_EMOJI: dict[str, str] = {
    "\u26bd": "Futebol",  # ⚽
    "\U0001f3c0": "Basquete",  # 🏀
    "\U0001f3be": "Tênis",  # 🎾
    "\U0001f3d2": "Hóquei no Gelo",  # 🏒
    "\U0001f3d1": "Hóquei na Grama",  # 🏑
    "\U0001f3c8": "Futebol Americano",  # 🏈
    "\u26be": "Beisebol",  # ⚾
    "\U0001f3d0": "Vôlei",  # 🏐
    "\U0001f93e": "Handebol",  # 🤾
    "\U0001f3d3": "Tênis de Mesa",  # 🏓
    "\U0001f3f8": "Badminton",  # 🏸
    "\U0001f94a": "Boxe",  # 🥊
    "\U0001f94b": "MMA",  # 🥋
    "\U0001f3ae": "eSports",  # 🎮
    "\U0001f579": "eSports",  # 🕹
    "\U0001f3c9": "Rugby",  # 🏉
    "\U0001f3cf": "Críquete",  # 🏏
    "\u26f3": "Golfe",  # ⛳
    "\U0001f3cc": "Golfe",  # 🏌
    "\U0001f3b1": "Sinuca",  # 🎱
    "\U0001f3ce": "Automobilismo",  # 🏎
    "\U0001f6b4": "Ciclismo",  # 🚴
    "\U0001f93d": "Polo Aquático",  # 🤽
    "\U0001f94d": "Lacrosse",  # 🥍
}

PICK_MARKERS = {"\U0001f3af"}  # 🎯
COMBO_MARKERS = {"\U0001f9e9"}  # 🧩
EXPLORATORY_MARKERS = {"\U0001f9ea"}  # 🧪
TIME_MARKERS = {"\u23f0", "\u231a", "\u23f1", "\u23f2", "\U0001f552", "\U0001f553", "\U0001f4c5", "\U0001f4c6", "\U0001f5d3"}
REFERENCE_MARKERS = {"\u2705", "\u25ab", "\u25aa", "\u25fb", "\u25fd", "\u2611", "\u2714", "\u274c", "\u2716", "\u26d4", "\U0001f6ab", "\u2022"}
WARNING_MARKER = "\u26a0"  # ⚠
CUSTOM_EMOJI_PLACEHOLDER = "\u25c6"  # ◆ (emoji customizado do Discord)
VARIATION_SELECTOR = "\ufe0f"
ZERO_WIDTH_JOINER = "\u200d"

_MARKER_CATEGORIES = {"So", "Sk", "Mn", "Me", "Cf"}
_NUMBER = r"\d+(?:[.,]\d+)?"
_NUMBER_PATTERN = re.compile(_NUMBER)
_PERCENT_PATTERN = re.compile(rf"(?P<sign>[+\-\u2212\u2013])?\s?(?P<value>{_NUMBER})\s*%")
_LINK_PATTERN = re.compile(r"\[(?P<text>[^\]]+)\]\(\s*<?(?P<url>https?://[^)\s>]+)>?\s*\)")
_CUSTOM_EMOJI_PATTERN = re.compile(r"<a?:\w+:\d+>")
_COPY_ARTIFACT_PATTERN = re.compile(
    r"^\S.{0,60}?\s+[\u2014\u2013-]\s+"
    r"(?:(?:today|hoje|yesterday|ontem)\s+(?:at|[àa]s)\s+)?"
    r"\d{1,2}:\d{2}(?:\s*[AaPp]\.?\s?[Mm]\.?)?$",
    re.IGNORECASE,
)
_VERSUS_PATTERN = re.compile(r"\s(?:x|vs\.?|v\.?|@)\s", re.IGNORECASE)
_VERSUS_NORMALIZE = re.compile(r"\s+(?:vs\.?|v\.)\s+", re.IGNORECASE)
_SECTION_SEPARATOR = re.compile(r"\s+[·•|]\s+")
_TIME_PATTERN = re.compile(
    r"(?:(?P<day>\d{1,2})/(?P<month>\d{1,2})(?:/(?P<year>\d{2,4}))?\s+(?:[àa]s\s+)?)?"
    r"(?P<hour>\d{1,2})\s*[:h]\s*(?P<minute>\d{2})"
    r"(?:\s*(?P<tz>BRT|BRST|UTC|GMT))?",
    re.IGNORECASE,
)

# Rotulos dos blocos, comparados com o texto ja sem acento e em minusculas.
# O rotulo precisa terminar a palavra (fim, espaco, ":" ou "("): "Stake.com"
# ou o time "Odd" em "⚽ Odd x Brann" nao viram blocos.
_LABEL_END = r"(?=$|[\s:(\-\u2013\u2014])"
_LABELS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "reference",
        re.compile(
            r"^(?:odds?\s+justas?\s+(?:por|das?)\s+refer\w*|refer\w*\s+da\s+odd\s+justa|refer\w*s?)"
            + _LABEL_END
        ),
    ),
    ("fair", re.compile(r"^(?:odds?\s+justas?|fair\s+odds?|justa)(?!\s+usada)" + _LABEL_END)),
    (
        "edge",
        re.compile(r"^(?:edge|vantagem)(?:\s+(?:calibrad[oa]|historic[oa]|ajustad[oa]|real))?" + _LABEL_END),
    ),
    ("odd", re.compile(r"^(?:odds?|cotac\w*|preco)" + _LABEL_END)),
    (
        "ev",
        re.compile(
            r"^(?:ev(?:\s+(?:estimado|liquido|bruto|esperado|calculado))?|valor\s+esperado|"
            r"sinal\s+indicativo)"
            + _LABEL_END
        ),
    ),
    (
        "stake",
        re.compile(
            r"^(?:stake|aposta\s+sugerida|tamanho\s+da\s+aposta)(?:\s+sugerida)?(?:\s*\([^)]*\))?"
            + _LABEL_END
        ),
    ),
    ("profiles", re.compile(r"^perfis?\s*:")),
)


@dataclass
class _Section:
    kind: str
    label: str
    values: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class SelentySignal:
    """Sinal do canal SelentyAPP normalizado."""

    bookmaker: str
    bookmaker_display: str
    profile: str | None
    status: str | None
    event: str
    sport: str
    sport_detected: bool
    selection: str
    market: str | None
    odd: float
    odd_gross: float | None
    odd_net: float | None
    commission_percent: float | None
    odd_previous: float | None
    odd_without_boost: float | None
    odd_lines: tuple[str, ...]
    fair_odd: float | None
    fair_odd_text: str | None
    ev_label: str | None
    ev_lines: tuple[str, ...]
    ev_percent: float | None
    ev_gross_percent: float | None
    indicative: bool
    edge_label: str | None
    edge_lines: tuple[str, ...]
    edge_percent: float | None
    stake_label: str | None
    stake_lines: tuple[str, ...]
    stake_percent: float | None
    reference_lines: tuple[str, ...]
    grade: str | None
    profiles: str | None
    combo: str | None
    exploratory: str | None
    extra_lines: tuple[str, ...]
    time_text: str | None
    event_datetime: datetime | None
    started: bool
    footer_warnings: tuple[str, ...]
    link: str | None
    raw_text: str

    @property
    def pick(self) -> str:
        """Selecao com o mercado, no estilo "Selecao - Mercado"."""

        if self.market:
            return f"{self.selection} - {self.market}"
        return self.selection

    @property
    def source_name(self) -> str:
        """Origem usada como "ADM" no relatorio de EV (por perfil)."""

        if self.profile:
            return f"{SOURCE_NAME} · {self.profile}"
        return SOURCE_NAME

    @property
    def fair_odd_note_value(self) -> str | None:
        if self.fair_odd is None:
            return None
        return (self.fair_odd_text or f"{self.fair_odd:g}").replace(",", ".")

    @property
    def computed_ev_percent(self) -> float | None:
        """EV pela odd planilhada x odd justa (independe do texto do sinal)."""

        if self.fair_odd is None or self.fair_odd <= 1:
            return None
        return (self.odd / self.fair_odd - 1) * 100

    @property
    def monetary_ev_percent(self) -> float | None:
        """EV monetario informado; None quando o sinal e so indicativo."""

        if self.indicative:
            return None
        return self.ev_percent

    @property
    def has_commission(self) -> bool:
        return self.odd_net is not None and self.odd_gross is not None

    def note(self) -> str:
        """Observacao para o Bet-Analytix: odd justa, EV, stake e referencias."""

        lines: list[str] = []
        fair = self.fair_odd_note_value
        lines.append(f"Odd justa: {fair}" if fair else "Odd justa: — (sem referência)")
        if self.ev_label:
            lines.append(f"{self.ev_label}: {' · '.join(self.ev_lines) or '—'}")
        elif self.computed_ev_percent is not None:
            lines.append(f"EV calculado: {_format_percent(self.computed_ev_percent)}")
        if self.edge_label:
            lines.append(f"{self.edge_label}: {' · '.join(self.edge_lines) or '—'}")
        if self.stake_label:
            lines.append(f"{self.stake_label}: {' · '.join(self.stake_lines[:1]) or '—'}")
        if self.reference_lines:
            lines.append("Odd justa por referência:")
            lines.extend(self.reference_lines)
        if self.grade:
            lines.append(f"Referência: {self.grade}")
        if len(self.odd_lines) > 1 or any(not _is_plain_number(line) for line in self.odd_lines):
            lines.append(f"Odd: {' · '.join(self.odd_lines)}")
            if self.has_commission:
                lines.append("Planilhada com a odd líquida.")
        if self.status:
            lines.append(f"Status no canal: {self.status}")
        if self.exploratory:
            lines.append(self.exploratory)
        if self.footer_warnings:
            lines.append("Avisos: " + "; ".join(self.footer_warnings))
        origin = f"Sinal: {SOURCE_NAME} · {self.bookmaker_display}"
        if self.profile:
            origin += f" · {self.profile}"
        lines.append(origin)
        if self.link:
            lines.append(self.link)

        cleaned = [_sanitize_note_line(line) for line in lines]
        note = "\n".join(line for line in cleaned if line)
        if len(note) > NOTE_MAX_LENGTH:
            note = note[: NOTE_MAX_LENGTH - 1].rstrip() + "…"
        return note


@dataclass(frozen=True)
class SelentyStakePlan:
    """Percentual da banca a apostar e de onde ele veio."""

    percent: float
    origin: str  # "sinal" | "kelly" | "padrao"
    description: str


def plan_stake_percent(
    signal: SelentySignal,
    fallback_percent: float = 0.5,
    max_kelly_percent: float = 1.0,
) -> SelentyStakePlan:
    """Stake em % da banca.

    1. Stake sugerida no sinal (¼ Kelly do proprio canal);
    2. sem sugestao mas com EV monetario positivo: ¼ Kelly calculado com a
       mesma formula do canal (EV ÷ (odd − 1) ÷ 4), limitado a `max_kelly_percent`;
    3. demais casos (fora dos filtros, sem referencia, EV negativo, sinal so
       indicativo): `fallback_percent`, sempre avisado na DM.
    """

    if signal.stake_percent is not None and signal.stake_percent > 0:
        return SelentyStakePlan(
            signal.stake_percent,
            "sinal",
            f"{_format_number(signal.stake_percent)}% da banca (stake sugerida no sinal)",
        )

    # Como o canal: o Kelly usa o edge calibrado/historico quando ele vem no
    # sinal; sem ele, o EV monetario mostrado.
    basis_label = "edge calibrado"
    ev = signal.edge_percent
    if ev is None:
        basis_label = "EV"
        ev = signal.monetary_ev_percent
        if ev is None and not signal.indicative and signal.ev_label is None:
            ev = signal.computed_ev_percent
    if ev is not None and ev > 0 and signal.odd > 1:
        kelly = ev / (signal.odd - 1) / 4
        percent = min(max_kelly_percent, max(0.1, round(kelly, 1)))
        return SelentyStakePlan(
            percent,
            "kelly",
            f"{_format_number(percent)}% da banca (¼ Kelly calculado pelo bot: "
            f"{basis_label} {_format_percent(ev)} ÷ ({_format_number(signal.odd)} − 1) ÷ 4)",
        )

    return SelentyStakePlan(
        fallback_percent,
        "padrao",
        f"{_format_number(fallback_percent)}% da banca (padrão: o sinal não traz stake sugerida)",
    )


def stake_from_percent(percent: float, bankroll_capital: float) -> float:
    return round(bankroll_capital * percent / 100, 2)


def is_selenty_signal(message_text: str) -> bool:
    try:
        parse_selenty_signal(message_text)
    except SelentySignalParseError:
        return False
    return True


def message_text_from_parts(content: str | None, embeds: Iterable[Any] = ()) -> str:
    """Texto do sinal a partir do conteudo e dos embeds de uma mensagem Discord.

    Webhooks costumam publicar em embed: autor, titulo (com link), descricao,
    campos (nome + valor) e rodape. Tudo vira linhas na ordem em que o
    Discord exibe, para o parser tratar igual ao texto copiado.
    """

    parts: list[str] = []
    if content and str(content).strip():
        parts.append(str(content))
    for embed in embeds or ():
        author = getattr(getattr(embed, "author", None), "name", None)
        if author:
            parts.append(str(author))
        title = getattr(embed, "title", None)
        url = getattr(embed, "url", None)
        if title:
            parts.append(f"[{title}]({url})" if url else str(title))
        description = getattr(embed, "description", None)
        if description:
            parts.append(str(description))
        for embed_field in getattr(embed, "fields", None) or ():
            name = getattr(embed_field, "name", None)
            value = getattr(embed_field, "value", None)
            if name and str(name).strip() not in {"\u200b", ""}:
                parts.append(str(name))
            if value and str(value).strip() not in {"\u200b", ""}:
                parts.append(str(value))
        footer = getattr(getattr(embed, "footer", None), "text", None)
        if footer:
            parts.append(str(footer))
    return "\n".join(parts)


def parse_selenty_signal(
    message_text: str,
    received_at: datetime | None = None,
    bookmaker_aliases: dict[str, str] | None = None,
    timezone_name: str = DEFAULT_TIMEZONE,
) -> SelentySignal:
    """Le um sinal do canal. Falha so sem casa, evento, selecao ou odd."""

    lines, links = _prepare_lines(message_text)
    if not lines:
        raise SelentySignalParseError("Mensagem vazia.")

    pick_index = next((i for i, line in enumerate(lines) if _marker_has(line, PICK_MARKERS)), None)
    first_value_index = next(
        (
            i
            for i, line in enumerate(lines)
            if _classify(line)[0] in {"odd", "fair", "ev", "edge", "stake", "reference"}
            and not _VERSUS_PATTERN.search(_event_core(line))
        ),
        None,
    )
    if first_value_index is None:
        raise SelentySignalParseError("Bloco de odd ausente: nao parece um sinal.")
    limit = pick_index if pick_index is not None and pick_index < first_value_index else first_value_index
    event_index = _find_event_index(lines, limit)
    if event_index is None:
        raise SelentySignalParseError("Evento (Time A x Time B) nao encontrado.")
    if event_index == 0:
        raise SelentySignalParseError("Linha da casa de aposta ausente antes do evento.")

    bookmaker_display, profile = _parse_header(lines[event_index - 1])
    bookmaker = _clean_bookmaker(bookmaker_display)
    bookmaker = _resolve_alias(bookmaker, bookmaker_display, bookmaker_aliases or {})
    status, sport, sport_detected, event = _parse_event_line(lines[event_index])
    if not bookmaker:
        raise SelentySignalParseError("Casa de aposta vazia.")
    if not event:
        raise SelentySignalParseError("Evento vazio.")

    sections: dict[str, _Section] = {}
    extra_lines: list[str] = []
    pick_section: _Section | None = None
    current: _Section | None = None
    for line in lines[event_index + 1 :]:
        kind, label, remainder = _classify(line)
        if kind is None:
            if current is not None:
                current.values.append(line)
            elif pick_section is None:
                # Sem 🎯: a primeira linha depois do evento e a selecao.
                pick_section = current = _Section("pick", "", [line])
            else:
                extra_lines.append(line)
            continue
        if kind == "refline" or (kind == "other" and current is not None and current.kind == "reference"):
            reference = sections.get("reference")
            if reference is None:
                reference = sections["reference"] = _Section("reference", "")
            reference.values.append(_strip_markdown_line(line))
            current = reference
            continue
        if kind == "other":
            extra_lines.append(line)
            current = _Section("other", "")
            continue
        section = _Section(kind, label, [remainder] if remainder else [])
        if kind == "pick":
            if pick_section is None:
                pick_section = section
            current = section
            continue
        sections.setdefault(kind, section)
        current = section

    if pick_section is None or not pick_section.values:
        raise SelentySignalParseError("Selecao (🎯) ausente.")
    selection = _clean_value(pick_section.values[0])
    market_lines = [_clean_value(value) for value in pick_section.values[1:] if _clean_value(value)]
    market = " - ".join(market_lines) or None
    if not selection:
        raise SelentySignalParseError("Selecao vazia.")

    odd_section = sections.get("odd")
    if odd_section is None:
        raise SelentySignalParseError("Odd ausente.")
    odd_info = _parse_odd_values(odd_section.values)
    odd = odd_info["net"] or odd_info["main"] or odd_info["gross"]
    if odd is None or odd <= 1:
        raise SelentySignalParseError(f"Odd invalida: {odd_section.values!r}")

    fair_odd, fair_text = _parse_fair(sections.get("fair"))
    ev_label, ev_lines, ev_percent, ev_gross, indicative = _parse_ev(sections.get("ev"))
    edge_label, edge_lines, edge_percent = _parse_edge(sections.get("edge"))
    stake_label, stake_lines, stake_percent = _parse_stake(sections.get("stake"))
    time_text, event_datetime, started, warnings = _parse_time(
        sections.get("time"), received_at, timezone_name
    )

    return SelentySignal(
        bookmaker=bookmaker,
        bookmaker_display=bookmaker_display,
        profile=profile,
        status=status,
        event=event,
        sport=sport,
        sport_detected=sport_detected,
        selection=selection,
        market=market,
        odd=odd,
        odd_gross=odd_info["gross"],
        odd_net=odd_info["net"],
        commission_percent=odd_info["commission"],
        odd_previous=odd_info["previous"],
        odd_without_boost=odd_info["without_boost"],
        odd_lines=tuple(_clean_value(value) for value in odd_section.values if _clean_value(value)),
        fair_odd=fair_odd,
        fair_odd_text=fair_text,
        ev_label=ev_label,
        ev_lines=ev_lines,
        ev_percent=ev_percent,
        ev_gross_percent=ev_gross,
        indicative=indicative,
        edge_label=edge_label,
        edge_lines=edge_lines,
        edge_percent=edge_percent,
        stake_label=stake_label,
        stake_lines=stake_lines,
        stake_percent=stake_percent,
        reference_lines=tuple(sections["reference"].values) if "reference" in sections else (),
        grade=_section_text(sections.get("grade")),
        profiles=_profiles_text(sections.get("profiles")),
        combo=_section_text(sections.get("combo")),
        exploratory=_section_text(sections.get("exploratory")),
        extra_lines=tuple(extra_lines),
        time_text=time_text,
        event_datetime=event_datetime,
        started=started,
        footer_warnings=warnings,
        link=links.get(event_index),
        raw_text="\n".join(lines),
    )


# --------------------------------------------------------------------------
# Preparacao das linhas


def _prepare_lines(message_text: str) -> tuple[list[str], dict[int, str]]:
    raw_lines = str(message_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    lines: list[str] = []
    links: dict[int, str] = {}
    for raw in raw_lines:
        line = _CUSTOM_EMOJI_PATTERN.sub(CUSTOM_EMOJI_PLACEHOLDER, raw)
        line = re.sub(r"^\s*(?:>>>|>|-#|#{1,3})\s+", "", line)
        line = line.replace("**", "").replace("__", "").replace("~~", "").replace("||", "").replace("`", "")
        url = None
        link = _LINK_PATTERN.search(line)
        if link:
            url = link.group("url")
            line = _LINK_PATTERN.sub(lambda match: match.group("text"), line)
        line = " ".join(line.split())
        if not line or _COPY_ARTIFACT_PATTERN.fullmatch(line):
            continue
        if url:
            links[len(lines)] = url
        lines.append(line)
    return lines, links


def _split_marker(line: str) -> tuple[str, str]:
    index = 0
    while index < len(line) and (
        line[index].isspace() or unicodedata.category(line[index]) in _MARKER_CATEGORIES
    ):
        index += 1
    return line[:index].strip(), line[index:].strip()


def _marker_chars(marker: str) -> set[str]:
    return {char for char in marker if char not in {VARIATION_SELECTOR, ZERO_WIDTH_JOINER} and not char.isspace()}


def _marker_has(line: str, markers: set[str]) -> bool:
    marker, _ = _split_marker(line)
    return bool(_marker_chars(marker) & markers)


def _fold(value: str) -> str:
    """Minusculas sem acento, preservando o tamanho (indices batem com o original)."""

    folded: list[str] = []
    for char in value:
        base = unicodedata.normalize("NFKD", char)[:1] or char
        lowered = base.lower()
        folded.append(lowered[:1] if lowered else base)
    return "".join(folded)


def _classify(line: str) -> tuple[str | None, str, str]:
    """(tipo, rotulo, resto). Tipo None = continuacao do bloco anterior."""

    marker, rest = _split_marker(line)
    if not marker:
        return None, "", ""
    chars = _marker_chars(marker)
    folded = _fold(rest)
    if chars & PICK_MARKERS:
        return "pick", "", rest
    if chars & COMBO_MARKERS:
        return "combo", "", rest
    if chars & TIME_MARKERS:
        return "time", "", rest
    for kind, pattern in _LABELS:
        match = pattern.match(folded)
        if match:
            label = rest[: match.end()].strip()
            remainder = rest[match.end() :].strip(" :-\u2013\u2014\t")
            if kind == "profiles":
                return kind, label, rest
            return kind, label, remainder
    if chars & REFERENCE_MARKERS or folded.startswith("justa usada"):
        return "refline", "", rest
    if re.search(r"\bgrau\b", folded):
        return "grade", "", rest
    if chars & EXPLORATORY_MARKERS or re.match(r"^explorat\w*\s*[\u2014\u2013-]", folded):
        return "exploratory", "", rest
    if _TIME_PATTERN.search(rest) and re.search(r"\b(?:brt|brst|utc|iniciado)\b|\u03b4t", folded):
        return "time", "", rest
    return "other", "", rest


# --------------------------------------------------------------------------
# Casa, evento, selecao


def _find_event_index(lines: list[str], limit: int) -> int | None:
    for index in range(min(limit, len(lines)) - 1, -1, -1):
        if _VERSUS_PATTERN.search(_event_core(lines[index])):
            return index
    if 1 <= limit - 1 < len(lines):
        return limit - 1
    return None


def _event_core(line: str) -> str:
    parts = _SECTION_SEPARATOR.split(line)
    return " ".join(_split_marker(part)[1] for part in parts)


def _parse_header(line: str) -> tuple[str, str | None]:
    _, rest = _split_marker(line)
    parts = [part.strip() for part in re.split(r"\s+[·•|]\s+", rest) if part.strip()]
    if not parts:
        return "", None
    profile = " · ".join(parts[1:]) or None
    return parts[0], profile


def _clean_bookmaker(display: str) -> str:
    cleaned = re.sub(r"\s*\([^)]*\)\s*", " ", display)
    cleaned = " ".join(cleaned.split())
    return cleaned or display.strip()


def _resolve_alias(bookmaker: str, display: str, aliases: dict[str, str]) -> str:
    keys = {_alias_key(bookmaker), _alias_key(display)}
    for original, mapped in aliases.items():
        if _alias_key(original) in keys:
            return mapped
    return bookmaker


def _alias_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", str(value).casefold())
    return "".join(char for char in normalized if char.isalnum())


def _parse_event_line(line: str) -> tuple[str | None, str, bool, str]:
    parts = [part for part in _SECTION_SEPARATOR.split(line) if part.strip()]
    event_position = next(
        (i for i, part in enumerate(parts) if _VERSUS_PATTERN.search(_split_marker(part)[1])),
        len(parts) - 1,
    )
    status_parts = [_split_marker(part)[1] for part in parts[:event_position]]
    status_parts += [
        _split_marker(part)[1]
        for part in parts[event_position + 1 :]
        if _split_marker(part)[1] and _split_marker(part)[1].upper() == _split_marker(part)[1]
    ]
    marker, event = _split_marker(parts[event_position]) if parts else ("", "")
    sport = None
    for char in _marker_chars(marker):
        if char in SPORT_BY_EMOJI:
            sport = SPORT_BY_EMOJI[char]
            break
    event = _VERSUS_NORMALIZE.sub(" x ", event).strip()
    status = " · ".join(part for part in status_parts if part) or None
    return status, sport or "Futebol", sport is not None, event


def _clean_value(value: str) -> str:
    return " ".join(_strip_markdown_line(value).split())


def _strip_markdown_line(value: str) -> str:
    return " ".join(str(value).split())


def _section_text(section: _Section | None) -> str | None:
    if section is None:
        return None
    text = " ".join(value for value in section.values if value)
    return text or None


def _profiles_text(section: _Section | None) -> str | None:
    text = _section_text(section)
    if not text:
        return None
    return re.sub(r"^perfis?\s*:\s*", "", text, flags=re.IGNORECASE) or None


# --------------------------------------------------------------------------
# Odd, odd justa, EV, stake e horario


def _parse_decimal(value: str) -> float | None:
    try:
        return float(value.replace(",", "."))
    except (TypeError, ValueError):
        return None


def _parse_odd_values(values: list[str]) -> dict[str, float | None]:
    info: dict[str, float | None] = {
        "main": None,
        "gross": None,
        "net": None,
        "commission": None,
        "previous": None,
        "without_boost": None,
    }
    for value in values:
        folded = _fold(value).strip()
        previous = re.search(rf"\((?:era|antes)\s*:?\s*({_NUMBER})\)", folded)
        if previous and info["previous"] is None:
            info["previous"] = _parse_decimal(previous.group(1))
        commission = re.search(rf"comiss\w*\s*:?\s*({_NUMBER})\s*%", folded)
        if commission and info["commission"] is None:
            info["commission"] = _parse_decimal(commission.group(1))
        match = re.match(rf"^bruta\s*:?\s*({_NUMBER})", folded)
        if match:
            info["gross"] = info["gross"] or _parse_decimal(match.group(1))
            continue
        match = re.match(rf"^liquida\s*:?\s*({_NUMBER})", folded)
        if match:
            info["net"] = info["net"] or _parse_decimal(match.group(1))
            continue
        match = re.match(rf"^sem\s+(?:turbo|boost|aumento)\s*:?\s*({_NUMBER})", folded)
        if match:
            info["without_boost"] = info["without_boost"] or _parse_decimal(match.group(1))
            continue
        match = re.match(rf"^(?:(?:com\s+)?(?:turbo|boost)\s*:?\s*)?({_NUMBER})", folded)
        if match and info["main"] is None:
            info["main"] = _parse_decimal(match.group(1))
    return info


def _parse_fair(section: _Section | None) -> tuple[float | None, str | None]:
    if section is None:
        return None, None
    for value in section.values:
        match = _NUMBER_PATTERN.search(value)
        if match:
            parsed = _parse_decimal(match.group(0))
            if parsed is not None and parsed > 1:
                return parsed, match.group(0)
        if value.strip():
            break
    return None, None


def _percent_value(text: str) -> float | None:
    match = _PERCENT_PATTERN.search(text)
    if not match:
        return None
    value = _parse_decimal(match.group("value"))
    if value is None:
        return None
    if match.group("sign") in {"-", "\u2212", "\u2013"}:
        value = -value
    return value


def _parse_ev(
    section: _Section | None,
) -> tuple[str | None, tuple[str, ...], float | None, float | None, bool]:
    if section is None:
        return None, (), None, None, False
    label = section.label or "EV"
    folded_label = _fold(label)
    lines = tuple(_clean_value(value) for value in section.values if _clean_value(value))
    indicative = "indicativo" in folded_label
    ev_percent = None
    ev_gross = None
    for line in lines:
        folded = _fold(line)
        if "sem ev monetario" in folded:
            indicative = True
            continue
        if folded.startswith("bruto"):
            ev_gross = _percent_value(line)
            continue
        if ev_percent is None:
            ev_percent = _percent_value(line)
    return label, lines, ev_percent, ev_gross, indicative


def _parse_edge(section: _Section | None) -> tuple[str | None, tuple[str, ...], float | None]:
    if section is None:
        return None, (), None
    lines = tuple(_clean_value(value) for value in section.values if _clean_value(value))
    percent = next((value for value in (_percent_value(line) for line in lines) if value is not None), None)
    return section.label or "Edge", lines, percent


def _parse_stake(section: _Section | None) -> tuple[str | None, tuple[str, ...], float | None]:
    """% da banca da stake sugerida (¼ Kelly).

    Linha de valor: "0,8% da banca" ou "0,8% da banca · opção ½ Kelly: 1,6%"
    (vale o primeiro %, o ¼ Kelly). A linha da formula ("EV estimado +3,4% ÷
    (2,49 − 1) ÷ 4" ou "edge histórico +2,1% ... ÷ 4") e ignorada.
    """

    if section is None:
        return None, (), None
    lines = tuple(_clean_value(value) for value in section.values if _clean_value(value))
    percent = None
    for line in lines:
        folded = _fold(line)
        if "\u00f7" in line or re.match(r"^(?:ev|edge)\b", folded):
            continue
        # Opcoes alternativas ("opção ½ Kelly: 1,6%") ficam fora: vale o % antes delas.
        main_part = re.split(r"\bop[cç][aã]o\b|\bopcao\b|\bou\b", line, maxsplit=1, flags=re.IGNORECASE)[0]
        value = _percent_value(main_part)
        if value is not None:
            percent = value
            break
    return section.label or "Stake sugerida", lines, percent


def _parse_time(
    section: _Section | None,
    received_at: datetime | None,
    timezone_name: str,
) -> tuple[str | None, datetime | None, bool, tuple[str, ...]]:
    if section is None:
        return None, None, False, ()
    text = " · ".join(value for value in section.values if value)
    folded = _fold(text)
    started = "iniciado" in folded or "ao vivo" in folded
    warnings: tuple[str, ...] = ()
    if WARNING_MARKER in text:
        after = text.split(WARNING_MARKER, 1)[1].lstrip(VARIATION_SELECTOR).strip()
        warnings = tuple(
            part.strip(" " + VARIATION_SELECTOR + WARNING_MARKER)
            for part in _SECTION_SEPARATOR.split(after)
            if part.strip(" " + VARIATION_SELECTOR + WARNING_MARKER)
        )
    match = _TIME_PATTERN.search(text)
    if not match:
        return text, None, started, warnings
    tz_token = (match.group("tz") or "BRT").upper()
    try:
        local_tz = ZoneInfo(timezone_name) if tz_token in {"BRT", "BRST"} else timezone.utc
    except Exception:
        local_tz = ZoneInfo(DEFAULT_TIMEZONE)
    reference = received_at or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    reference_local = reference.astimezone(local_tz)
    hour = int(match.group("hour"))
    minute = int(match.group("minute"))
    if hour > 23 or minute > 59:
        return text, None, started, warnings
    try:
        if match.group("day"):
            day = int(match.group("day"))
            month = int(match.group("month"))
            if match.group("year"):
                year = int(match.group("year"))
                year = year + 2000 if year < 100 else year
                candidates = [datetime(year, month, day, hour, minute, tzinfo=local_tz)]
            else:
                candidates = []
                for year in (reference_local.year - 1, reference_local.year, reference_local.year + 1):
                    try:
                        candidates.append(datetime(year, month, day, hour, minute, tzinfo=local_tz))
                    except ValueError:
                        continue
            if not candidates:
                return text, None, started, warnings
            event_datetime = min(candidates, key=lambda value: abs(value - reference_local))
        else:
            event_datetime = reference_local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            if event_datetime - reference_local > timedelta(hours=12):
                event_datetime -= timedelta(days=1)
            elif reference_local - event_datetime > timedelta(hours=12):
                event_datetime += timedelta(days=1)
    except ValueError:
        return text, None, started, warnings
    return text, event_datetime, started, warnings


# --------------------------------------------------------------------------
# Formatacao


def _is_plain_number(value: str) -> bool:
    return bool(re.fullmatch(_NUMBER, value.strip()))


def _format_number(value: float) -> str:
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text.replace(".", ",")


def _format_percent(value: float) -> str:
    return f"{value:+.1f}%".replace(".", ",")


def _sanitize_note_line(line: str) -> str:
    """Remove emojis fora do plano basico (4 bytes) para nao quebrar a API."""

    kept = "".join(char for char in line if ord(char) <= 0xFFFF)
    kept = kept.lstrip(VARIATION_SELECTOR + ZERO_WIDTH_JOINER)
    return " ".join(kept.split())
