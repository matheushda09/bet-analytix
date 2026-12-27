from __future__ import annotations

import os
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import config
from bet_analytix_writer import BetAnalytixWriter
from selenty_signal_parser import SPORT_BY_EMOJI
from userbot_signal_parser import ODD_CHANGED_MARKER_PATTERN, parse_external_signal


FIXTURE = Path(__file__).parent / "fixtures" / "peixe_other_sports.txt"
PRODUCTION_SPORT_NAMES = '{"1":"Futebol","2":"Tênis","3":"Basquete","26":"MMA"}'


def _writer(sport_names_json: str = PRODUCTION_SPORT_NAMES) -> BetAnalytixWriter:
    with mock.patch.dict(os.environ, {"SPORT_NAMES_JSON": sport_names_json}):
        sport_names = config._load_sport_names()
    writer = object.__new__(BetAnalytixWriter)
    writer._settings = SimpleNamespace(sport_names=sport_names)
    return writer


class SportMappingTests(unittest.TestCase):
    def test_peixe_signals_of_other_sports_keep_their_sport(self) -> None:
        writer = _writer()
        expected = (("Vôlei", 6), ("E-sports", 21), ("MMA", 26))
        messages = FIXTURE.read_text(encoding="utf-8").split("\n=====\n")
        for text, (sport, sport_id) in zip(messages, expected):
            with self.subTest(sport=sport):
                signal = parse_external_signal(text, signal_marker_pattern=ODD_CHANGED_MARKER_PATTERN)
                self.assertEqual(signal.sport, sport)
                self.assertEqual(writer._resolve_sport_id(signal.sport), sport_id)

    def test_common_names_and_synonyms(self) -> None:
        writer = _writer()
        for name, sport_id in (
            ("Futebol", 1),
            ("Tênis", 2),
            ("Basquete", 3),
            ("Handebol", 5),
            ("Voleibol", 6),
            ("Volleyball", 6),
            ("Hóquei", 7),
            ("Hockey", 7),
            ("Futebol Americano", 8),
            ("Beisebol", 9),
            ("Tênis de Mesa", 18),
            ("eSports", 21),
            ("Counter-Strike", 21),
            ("Dota 2", 21),
            ("Críquete", 25),
            ("Futsal", 27),
            ("Vôlei de Praia", 43),
        ):
            with self.subTest(name=name):
                self.assertEqual(writer._resolve_sport_id(name), sport_id)

    def test_every_catalog_name_resolves_to_its_own_id(self) -> None:
        writer = _writer()
        for sport_id, name in config.DEFAULT_SPORT_NAMES.items():
            with self.subTest(name=name):
                self.assertEqual(writer._resolve_sport_id(name), sport_id)

    def test_every_selenty_emoji_sport_has_a_real_id(self) -> None:
        writer = _writer()
        for emoji, name in SPORT_BY_EMOJI.items():
            with self.subTest(sport=name):
                self.assertNotEqual(writer._resolve_sport_id(name), config.OTHER_SPORT_ID)

    def test_unknown_sport_goes_to_other_sport_not_football(self) -> None:
        self.assertEqual(_writer()._resolve_sport_id("Quadribol"), config.OTHER_SPORT_ID)


if __name__ == "__main__":
    unittest.main()
