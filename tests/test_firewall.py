"""The firewall rule is added through an elevated ``cmd /c`` with nested quotes, which is easy
to get wrong and hard to notice.  These tests run the very same command line with a stand-in
for netsh that only prints the arguments it received, so nothing on the system changes.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
            commands = firewall.rule_commands(PROGRAM, browser=True)
            self.assertEqual(commands.count(f'"{self.netsh}"'), 3)
            commands = commands.replace(f'"{self.netsh}"', f'"{sys.executable}" "{stand_in}"')
            done = subprocess.run(f'"{os.path.join(self.system32, "cmd.exe")}" /c "{commands}"',
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(done.stderr, "")
        delete, add, ipad = (json.loads(line) for line in done.stdout.splitlines())
        self.assertEqual(delete, ["advfirewall", "firewall", "delete", "rule", "name=all",
                                  f"program={PROGRAM}"])
        self.assertEqual(add, ["advfirewall", "firewall", "add", "rule", f"name={firewall.RULE_NAME}",
                               "dir=in", "action=allow", f"program={PROGRAM}", "protocol=udp",
                               "remoteip=localsubnet", "profile=any", "enable=yes"])
        self.assertEqual(ipad, ["advfirewall", "firewall", "add", "rule", f"name={firewall.IPAD_RULE_NAME}",
                                "dir=in", "action=allow", f"program={PROGRAM}", "protocol=tcp",
                                "localport=47800-47801", "remoteip=localsubnet", "profile=any",
                                "enable=yes"])


class SafariPage(unittest.TestCase):
    def test_its_ports_stay_closed_unless_it_is_on(self):
        commands = firewall.rule_commands(PROGRAM)
        self.assertNotIn("protocol=tcp", commands)
        self.assertEqual(commands.count(" & "), 1 + PROGRAM.count(" & ") * 2)

    def test_the_settings_decide_when_nobody_says(self):
        for enabled in (True, False):
            with mock.patch.object(firewall, "_browser_enabled", return_value=enabled), \
                    mock.patch.object(firewall, "run_elevated", return_value=0) as elevated, \
                    mock.patch.object(firewall, "rule_exists", return_value=True) as exists:
                self.assertTrue(firewall.allow_through_firewall())
            self.assertEqual("protocol=tcp" in elevated.call_args[0][1], enabled)
            self.assertEqual(exists.call_count, 1 + enabled)

    def test_declined(self):
        with mock.patch.object(firewall, "run_elevated", return_value=None):
            self.assertFalse(firewall.allow_through_firewall(browser=True))


class StoredRules(unittest.TestCase):
    RULE = "v2.33|Action={}|Active=TRUE|Dir=In|Protocol={}|{}App=" + PROGRAM + "|Name=x|"

    def test_a_tcp_rule_counts_and_a_udp_rule_does_not(self):
        rules = [self.RULE.format("Allow", 17, ""), self.RULE.format("Allow", 6, "Profile=Private|")]
        self.assertEqual(firewall.inbound_tcp(rules, PROGRAM.upper()), ({"Private"}, set()))

    def test_other_programs_and_ports_are_ignored(self):
        rules = [self.RULE.format("Allow", 6, ""), self.RULE.format("Allow", 6, "LPort=80|")]
        self.assertEqual(firewall.inbound_tcp(rules, r"C:\other.exe"), (set(), set()))
        self.assertEqual(firewall.inbound_tcp(rules[1:], PROGRAM), (set(), set()))

    def test_a_block_left_by_a_dismissed_prompt_is_seen(self):
        rules = [self.RULE.format("Block", 6, "Profile=Public|")]
        self.assertEqual(firewall.inbound_tcp(rules, PROGRAM), (set(), {"Public"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
