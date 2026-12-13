"""The firewall rule is added through an elevated ``cmd /c`` with nested quotes, which is easy
to get wrong and hard to notice.  These tests run the very same command line with a stand-in
for netsh that only prints the arguments it received, so nothing on the system changes.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from airbridge import firewall  # noqa: E402

# a deliberately awkward but legal Windows path
PROGRAM = r"C:\Users\J. Smith & Co (PC)\AppData\Local\Programs\AirBridge\AirBridge.exe"


@unittest.skipUnless(sys.platform == "win32", "Windows only")
class RuleCommand(unittest.TestCase):
    def setUp(self):
        self.system32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
        self.netsh = os.path.join(self.system32, "netsh.exe")

    def test_arguments_survive_the_nested_quoting(self):
        with tempfile.TemporaryDirectory() as folder:
            stand_in = Path(folder) / "print_args.py"
            stand_in.write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8")
            commands = firewall.rule_commands(PROGRAM)
            self.assertEqual(commands.count(f'"{self.netsh}"'), 2)
            commands = commands.replace(f'"{self.netsh}"', f'"{sys.executable}" "{stand_in}"')
            done = subprocess.run(f'"{os.path.join(self.system32, "cmd.exe")}" /c "{commands}"',
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(done.stderr, "")
        delete, add = (json.loads(line) for line in done.stdout.splitlines())
        self.assertEqual(delete, ["advfirewall", "firewall", "delete", "rule", "name=all",
                                  f"program={PROGRAM}"])
        self.assertEqual(add, ["advfirewall", "firewall", "add", "rule", f"name={firewall.RULE_NAME}",
                               "dir=in", "action=allow", f"program={PROGRAM}", "protocol=udp",
                               "remoteip=localsubnet", "profile=any", "enable=yes"])

    def test_the_installer_adds_exactly_the_same_rule(self):
        script = (ROOT / "install.ps1").read_text(encoding="utf-8")
        templates = re.findall(r"\$(?:delete|add) = '(.+?)' -f \$netsh, \$exe", script)
        self.assertEqual(len(templates), 2)
        commands = " & ".join(t.replace("{0}", self.netsh).replace("{1}", PROGRAM) for t in templates)
        self.assertEqual(commands, firewall.rule_commands(PROGRAM))
        self.assertIn("""('/c "{0} & {1}"' -f $delete, $add)""", script)


if __name__ == "__main__":
    unittest.main(verbosity=2)
