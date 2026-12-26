"""Every language is complete, in the Windows app and in the iPad app, and its texts fit where they go."""
import contextlib
import importlib.util
import io
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from airbridge import text  # noqa: E402

LANGUAGES = ["de", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt-BR", "zh-Hans"]
IPAD = ROOT / "ipad-app"
SAME_EVERYWHERE = {"AirBridge"}
VALUE = re.compile(r"%(?:(\d)\$)?(@|lld|d)")


def catalog(name: str) -> dict:
    return json.loads((IPAD / "AirBridge" / f"{name}.xcstrings").read_text(encoding="utf-8"))["strings"]


def said(entry: dict, code: str) -> str:
    return entry.get("localizations", {}).get(code, {}).get("stringUnit", {}).get("value", "")


def texts_of(code: str) -> dict:
    return json.loads((ROOT / "airbridge" / "locales" / f"{code}.json").read_text(encoding="utf-8"))


class Complete(unittest.TestCase):
    def test_windows_app(self):
        spec = importlib.util.spec_from_file_location("extract_texts", ROOT / "scripts" / "extract_texts.py")
        extract = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(extract)
        texts, problems = extract.collect(ROOT / "airbridge")
        self.assertEqual(problems, [])
        self.assertEqual([code for code in text.languages() if code != "en"], sorted(LANGUAGES))
        for code in LANGUAGES:
            translation = texts_of(code)
            self.assertEqual(sorted(translation), texts, code)
            self.assertEqual([key for key, value in translation.items() if not value.strip()], [], code)
            self.assertEqual(extract.problems_of(translation), [], code)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(extract.main(["--check"]), 0)

    def test_ipad_app(self):
        for name in ("Localizable", "InfoPlist"):
            for key, entry in catalog(name).items():
                if key in SAME_EVERYWHERE:
                    continue
                wanted = VALUE.findall(said(entry, "en") or key)
                for code in LANGUAGES:
                    value = said(entry, code)
                    self.assertTrue(value.strip(), f"{code}: {key}")
                    found = VALUE.findall(value)
                    self.assertEqual([kind for _, kind in found], [kind for _, kind in wanted], f"{code}: {key}")
                    if len(found) > 1:                   # another order needs the numbers
                        self.assertEqual(sorted(number for number, _ in found),
                                         [str(n + 1) for n in range(len(found))], f"{code}: {key}")

    def test_the_catalog_has_what_the_ipad_app_says(self):
        known = catalog("Localizable")
        code = "\n".join(path.read_text(encoding="utf-8") for path in (IPAD / "AirBridge").rglob("*.swift"))
        plain = re.compile(r'(?:String\(localized: |\bText\(|\bButton\(|\bToggle\(|\bSection\()"((?:[^"\\]|\\")+)"')
        used = {found.replace('\\"', '"') for found in plain.findall(code)}
        self.assertGreater(len(used), 60)
        self.assertEqual({key for key in used if re.search(r"[A-Za-z]{2}", key)} - set(known), set())

    def test_the_ipad_app_offers_them(self):
        project = (IPAD / "AirBridge.xcodeproj" / "project.pbxproj").read_text(encoding="utf-8")
        regions = re.search(r"knownRegions = \((.*?)\)", project, re.S)[1].replace('"', "")
        self.assertEqual({part.strip() for part in regions.split(",") if part.strip()}, {"en", "Base", *LANGUAGES})

    def test_a_quoted_name_is_the_name(self):
        """"Turn on X in the app" has to call X what the app calls it, also across the two apps."""
        ipad = catalog("Localizable")
        for code in LANGUAGES:
            windows = texts_of(code)
            self.assertIn(said(ipad["Clipboard and files"], code),
                          windows['Turn on "Clipboard and files" in the AirBridge app on the iPad.'], code)
            self.assertIn(windows["Clipboard and files from this iPad"],
                          said(ipad['To send things, turn on "Clipboard and files from this iPad" in AirBridge on the PC.'],
                               code), code)


class Choosing(unittest.TestCase):
    def tearDown(self):
        text.set_language("en")

    def test_what_windows_says(self):
        for windows, chosen in (("zh-CN", "zh-Hans"), ("zh-SG", "zh-Hans"), ("zh-TW", "en"), ("zh-HK", "en"),
                                ("pt-BR", "pt-BR"), ("pt-PT", "pt-BR"), ("ja-JP", "ja"), ("ko_KR", "ko"),
                                ("it-CH", "it"), ("nl-BE", "nl"), ("pl-PL", "pl"), ("zh-Hans", "zh-Hans"),
                                ("cs-CZ", "en")):
            with mock.patch.object(text, "windows_language", return_value=windows):
                self.assertEqual(text.set_language(), chosen, windows)


if __name__ == "__main__":
    unittest.main()
