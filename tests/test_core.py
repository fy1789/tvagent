"""Unit tests for the pure helpers that drive version and command decisions.

Run inside the container (the image carries the dependencies)::

    docker cp tests tvagent:/tmp/tests
    docker exec -w /app -e PYTHONPATH=/app tvagent python -m unittest discover -s /tmp/tests
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adblink.client import AdbClient
from app.adblink.errors import CommandForbidden
from app.adblink.safe import quote_arg, valid_component, valid_package
from app.api import _normalize_spec
from app.domains.observe import _section
from app.domains.updates import has_update, parse_version, pick_asset, same_version

ASSETS = [
    {"name": "SmartTube_stable_32.80_arm64-v8a.apk"},
    {"name": "SmartTube_stable_32.80_armeabi-v7a.apk"},
    {"name": "SmartTube_stable_32.80_universal.apk"},
]


class VersionTests(unittest.TestCase):
    def test_parse_tags_used_by_this_tv(self) -> None:
        self.assertEqual(parse_version("32.71s"), (32, 71))
        self.assertEqual(parse_version("v1.88"), (1, 88))
        self.assertEqual(parse_version("1.18.2"), (1, 18, 2))
        self.assertEqual(parse_version("32.80s"), (32, 80))

    def test_prerelease_sorts_below_final(self) -> None:
        self.assertEqual(parse_version("3.2.1-rc2"), (3, 2, 1, -1, 2))
        self.assertTrue(has_update("3.2.1", "3.2.1-rc2"))
        self.assertFalse(has_update("3.2.1-rc2", "3.2.1"))
        self.assertTrue(has_update("3.2.1-rc3", "3.2.1-rc2"))
        # Stage order: dev < alpha < beta < pre < rc < final
        self.assertTrue(has_update("AfuseKtV-4.0.0-rc", "AfuseKtV-4.0.0-beta6"))
        self.assertFalse(has_update("AfuseKtV-4.0.0-beta6", "AfuseKtV-4.0.0-rc"))
        self.assertTrue(has_update("4.0.0-beta1", "4.0.0-alpha9"))
        self.assertTrue(has_update("4.0.0-alpha1", "4.0.0-dev9"))
        self.assertTrue(has_update("4.0.0-rc", "4.0.0-pre5"))
        self.assertTrue(has_update("4.0.0", "4.0.0-rc"))

    def test_segment_wise_comparison(self) -> None:
        self.assertTrue(has_update("32.71s", "32.68"))
        self.assertTrue(has_update("1.18", "1.8"))
        self.assertFalse(has_update("v1.88", "1.88"))
        self.assertFalse(has_update("", "1.88"))
        self.assertTrue(has_update("1.88", None))

    def test_non_numeric_falls_back_to_difference(self) -> None:
        self.assertTrue(has_update("etag-a", "etag-b"))
        self.assertFalse(has_update("etag-a", "etag-a"))

    def test_same_version_tolerates_trailing_zero(self) -> None:
        self.assertTrue(same_version("2.13", "2.13.0"))
        self.assertTrue(same_version("v2.13", "2.13"))
        self.assertFalse(same_version("2.13", "2.14"))
        self.assertFalse(same_version("2.13", None))


class AssetPickTests(unittest.TestCase):
    def test_abi_match_beats_order(self) -> None:
        asset, ambiguous = pick_asset(ASSETS, "", ["arm64-v8a", "armeabi-v7a"])
        self.assertFalse(ambiguous)
        self.assertEqual(asset["name"], ASSETS[0]["name"])

    def test_arm64v8_spelling_matches(self) -> None:
        assets = [{"name": "LocalSend-1.18.2-android-arm64v8.apk"}]
        asset, ambiguous = pick_asset(assets, "", ["arm64-v8a"])
        self.assertFalse(ambiguous)
        self.assertEqual(asset["name"], assets[0]["name"])

    def test_explicit_pattern_wins(self) -> None:
        variants = [{"name": "aerial-standard.apk"}, {"name": "aerial-guard.apk"}]
        asset, ambiguous = pick_asset(variants, "guard", ["arm64-v8a"])
        self.assertFalse(ambiguous)
        self.assertEqual(asset["name"], "aerial-guard.apk")

    def test_ambiguous_variants_are_reported(self) -> None:
        variants = [{"name": "aerial-standard.apk"}, {"name": "aerial-guard.apk"}]
        asset, ambiguous = pick_asset(variants, "", ["arm64-v8a"])
        self.assertTrue(ambiguous)
        self.assertEqual(asset["name"], "aerial-standard.apk")

    def test_no_apk(self) -> None:
        asset, ambiguous = pick_asset([{"name": "notes.txt"}], "", [])
        self.assertIsNone(asset)
        self.assertFalse(ambiguous)


class SnapshotSectionTests(unittest.TestCase):
    RAW = (
        "@@FOCUS\n"
        "mCurrentFocus=Window{1 u0 com.hgtv.star/com.hgtv.star.tv.MainActivity}\n"
        "@@WAKE\n"
        "mWakefulness=Awake\n"
        "@@BRIGHT\n"
        "255\n"
        "@@END\n"
    )

    def test_sections_do_not_bleed(self) -> None:
        self.assertTrue(_section(self.RAW, "FOCUS").startswith("mCurrentFocus="))
        self.assertEqual(_section(self.RAW, "WAKE"), "mWakefulness=Awake")
        self.assertEqual(_section(self.RAW, "BRIGHT"), "255")

    def test_missing_section_is_empty(self) -> None:
        self.assertEqual(_section(self.RAW, "THERMAL"), "")


class CommandSafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.client = AdbClient(None)  # check() does not touch settings

    def test_connection_destroying_verbs_are_refused(self) -> None:
        for args in (["kill-server"], ["tcpip", "5555"], ["connect", "1.2.3.4"]):
            with self.assertRaises(CommandForbidden):
                self.client.check(args)

    def test_shell_prefixes_are_refused(self) -> None:
        for args in (
            ["shell", "reboot"],
            ["shell", "setprop service.adb.tcp.port 5555"],
            ["shell", "stop adbd"],
        ):
            with self.assertRaises(CommandForbidden):
                self.client.check(args)

    def test_allowed_command_passes(self) -> None:
        self.client.check(["shell", "pm list packages"])
        self.client.check(["install", "-r", "x.apk"])

    def test_quote_arg_neutralises_metacharacters(self) -> None:
        self.assertEqual(quote_arg("com.example.app"), "com.example.app")
        self.assertEqual(quote_arg("a; reboot"), "'a; reboot'")
        self.assertEqual(quote_arg('x"y'), "'x\"y'")

    def test_package_validation(self) -> None:
        self.assertEqual(valid_package("com.example.app"), "com.example.app")
        for bad in ("com.example.app; reboot", "com", "com..app", ""):
            with self.assertRaises(ValueError):
                valid_package(bad)

    def test_component_validation(self) -> None:
        self.assertEqual(valid_component("a.b/.Main"), "a.b/.Main")
        for bad in ("a.b/c;reboot", "a.b", "a b/c"):
            with self.assertRaises(ValueError):
                valid_component(bad)


class SpecNormalisationTests(unittest.TestCase):
    def test_release_url_becomes_owner_repo(self) -> None:
        self.assertEqual(
            _normalize_spec("github", "https://github.com/yuliskov/SmartTube/releases"),
            "yuliskov/SmartTube",
        )
        self.assertEqual(
            _normalize_spec("github", "github.com/pengchujin/aerial-tv.git"),
            "pengchujin/aerial-tv",
        )

    def test_plain_spec_is_untouched(self) -> None:
        self.assertEqual(_normalize_spec("github", " owner/repo "), "owner/repo")
        self.assertEqual(_normalize_spec("url", "https://x/y.apk"), "https://x/y.apk")


if __name__ == "__main__":
    unittest.main()
