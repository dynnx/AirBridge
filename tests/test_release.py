"""The files around the code: links, workflows, scripts and version numbers.  No network."""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_release  # noqa: E402
from airbridge import __version__, updater  # noqa: E402

PAGES = [*ROOT.glob("*.md"), *(p for p in (ROOT / "docs").glob("*.md") if p.name not in build_release.NOT_SHIPPED)]


def anchors(page: Path) -> set:
    """The #names GitHub gives to a page's headings."""
    found = set()
    for heading in re.findall(r"^#+ +(.+?)\s*$", page.read_text("utf-8"), re.M):
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).lower()
        found.add(re.sub(r"[^\w\- ]", "", text).replace(" ", "-"))
    return found


class Links(unittest.TestCase):
    def test_links_lead_somewhere(self):
        for page in PAGES:
            text = re.sub(r"```.*?```", "", page.read_text("utf-8"), flags=re.S)
            targets = re.findall(r"\]\(([^)\s]+)\)", text) + re.findall(r'<img src="([^"]+)"', text)
            for target in targets:
                if re.match(r"[a-z]+:", target):
                    continue
                with self.subTest(page=page.name, link=target):
                    name, _, anchor = target.partition("#")
                    file = (page.parent / name) if name else page
                    self.assertTrue(file.exists(), f"{target} does not exist")
                    if anchor and file.suffix == ".md":
                        self.assertIn(anchor, anchors(file))


class Release(unittest.TestCase):
    def test_changelog_has_this_version(self):
        self.assertRegex((ROOT / "CHANGELOG.md").read_text("utf-8"), rf"(?m)^## {re.escape(__version__)}\b")

    def test_the_program_file_says_its_version(self):
        """Read the way PyInstaller reads it."""
        kinds = ("VSVersionInfo", "FixedFileInfo", "StringFileInfo", "StringTable", "StringStruct", "VarFileInfo", "VarStruct")
        made = []
        names = {kind: (lambda *a, _kind=kind, **k: made.append((_kind, a, k))) for kind in kinds}
        for version, numbers in (("2.2.0.1", (2, 2, 0, 1)), ("2.3.0", (2, 3, 0, 0)), ("2.3.0-beta.4", (2, 3, 0, 0))):
            with self.subTest(version):
                made.clear()
                eval(build_release.version_resource(version), names)  # noqa: S307
                fixed = next(k for kind, _, k in made if kind == "FixedFileInfo")
                self.assertEqual((fixed["filevers"], fixed["prodvers"]), (numbers, numbers))
                strings = dict(a for kind, a, _ in made if kind == "StringStruct")
                self.assertEqual((strings["FileVersion"], strings["ProductVersion"]), (version, version))

    def test_this_version_is_an_update_for_the_ones_before(self):
        """Also for 2.2.0.1, which was never published but is in use."""
        for before in ("1.1.0", "2.2.0", "2.2.0.1"):
            self.assertTrue(updater.newer(f"v{__version__}", before), before)
            self.assertFalse(updater.newer(f"v{before}", __version__), before)
        self.assertFalse(updater.newer(f"v{__version__}", __version__))

    def test_no_private_paths(self):
        for page in PAGES:
            self.assertNotRegex(page.read_text("utf-8"), r"(?i)[a-z]:[\\/]+users[\\/]+\w", page.name)

    def test_sums_are_in_sha256sum_format(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(build_release, "DIST", Path(folder)):
            file = Path(folder) / "a.zip"
            file.write_bytes(b"abc")
            sums = build_release.write_sums([file]).read_bytes()
        self.assertEqual(sums, b"ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad  a.zip\n")

    def test_the_scripts_refuse_to_empty_a_shared_folder(self):
        """Somebody who unpacked the zip into Downloads must not lose the rest of Downloads."""
        for name in ("install.ps1", "uninstall.ps1"):
            with self.subTest(name):
                text = (ROOT / name).read_text("utf-8")
                refusal = text.index("$shared = @([IO.Path]::GetPathRoot($installDir), $env:USERPROFILE")
                self.assertLess(refusal, text.index("Remove-Item"))
                self.assertIn("'Downloads'", text[refusal:text.index("throw", refusal)])

    @unittest.skipUnless(sys.platform == "win32", "needs PowerShell")
    def test_the_uninstaller_leaves_downloads_alone(self):
        with tempfile.TemporaryDirectory() as home:
            downloads = Path(home) / "Downloads"
            downloads.mkdir()
            for name in ("AirBridge.exe", "holiday.jpg"):
                (downloads / name).write_bytes(b"")
            surroundings = {**os.environ, "USERPROFILE": home, "AIRBRIDGE_INSTALL_DIR": str(downloads) + "\\",
                            "LOCALAPPDATA": str(Path(home) / "Local"), "AIRBRIDGE_KEEP_DATA": "1"}
            done = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                   str(ROOT / "uninstall.ps1")], env=surroundings, capture_output=True, text=True)
            self.assertNotEqual(done.returncode, 0)
            self.assertTrue((downloads / "holiday.jpg").exists(), done.stdout + done.stderr)

    def test_powershell_scripts_parse(self):
        names = ["install.ps1", "uninstall.ps1", *(f"scripts/{p.name}" for p in (ROOT / "scripts").glob("*.ps1")),
                 "native/build.ps1"]
        command = ("$bad = 0; foreach ($f in '" + "','".join(names) + "') { $e = $null; "
                   "[void][Management.Automation.Language.Parser]::ParseFile((Resolve-Path $f), [ref]$null, [ref]$e); "
                   "$e | ForEach-Object { $bad = 1; \"${f}: $_\" } }; exit $bad")
        done = subprocess.run(["powershell", "-NoProfile", "-Command", command], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


if __name__ == "__main__":
    unittest.main()
