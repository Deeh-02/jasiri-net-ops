"""The Frankfurt allow-list sync (tools/frankfurt/jasiri_allow_sync.py): only
its pure parts; nothing here runs ufw or touches rsyslog. Run:
  venv/bin/python -m unittest tests.test_frankfurt_allow_sync -v
"""
import importlib.util
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "tools" / "frankfurt" / "jasiri_allow_sync.py"
spec = importlib.util.spec_from_file_location("jasiri_allow_sync", PATH)
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
AIRTEL, MPAPS = "102.0.27.188", "102.204.196.154"

# What the server showed on 2 Dec, plus one rule the tool added for an old IP.
UFW_NUMBERED = """Status: active

     To                         Action      From
     --                         ------      ----
[ 1] 22/tcp                     ALLOW IN    Anywhere
[ 2] 514/udp                    ALLOW IN    102.0.27.188
[ 3] 5201/tcp                   ALLOW IN    102.0.27.188
[ 4] 5201/udp                   ALLOW IN    102.0.27.188
[ 5] 80/tcp                     ALLOW IN    102.0.27.188
[ 6] 514/udp                    ALLOW IN    102.204.196.154
[ 7] 514/udp                    ALLOW IN    41.90.1.2                  # jasiri-sync
[ 8] 22/tcp (v6)                ALLOW IN    Anywhere (v6)
"""


class Pure(unittest.TestCase):
    def test_only_public_ipv4_counts(self):
        self.assertEqual(sync.public_ipv4(MPAPS), MPAPS)
        for bad in ("10.0.0.1", "192.168.99.1", "0.0.0.0", "::1", "2001:db8::1", "x", "", None):
            self.assertIsNone(sync.public_ipv4(bad), bad)

    def test_current_ips_from_ops(self):
        sources = {"routers": [{"public_ip": MPAPS, "current": True}, {"public_ip": AIRTEL, "current": False},
                               {"public_ip": "10.0.0.1", "current": True}, {"public_ip": MPAPS, "current": True}]}
        self.assertEqual(sync.current_ips(sources), [MPAPS])
        self.assertEqual(sync.current_ips({}), [])

    def test_state_remembers_for_keep_days_and_caps_the_list(self):
        old = (NOW - timedelta(days=31)).isoformat()
        recent = (NOW - timedelta(days=2)).isoformat()
        state = sync.next_state({"ips": {"41.90.1.2": old, AIRTEL: recent}}, [MPAPS], NOW, 30)
        self.assertEqual(set(state["ips"]), {AIRTEL, MPAPS})
        many = {f"41.90.0.{n}": (NOW - timedelta(hours=n)).isoformat() for n in range(1, 20)}
        self.assertEqual(len(sync.next_state({"ips": many}, [], NOW, 30)["ips"]), sync.MAX_IPS)

    def test_allowed_includes_static_ips_sorted(self):
        self.assertEqual(sync.allowed_ips({"ips": {MPAPS: NOW.isoformat()}}, [AIRTEL, "10.0.0.1"]), [AIRTEL, MPAPS])

    def test_ufw_plan_adds_only_whats_missing_and_removes_only_its_own(self):
        rules = sync.parse_ufw(UFW_NUMBERED)
        self.assertEqual(len(rules), 7)                       # the v6 line is skipped
        to_add, to_delete = sync.ufw_plan(rules, [AIRTEL, MPAPS])
        self.assertEqual(to_add, [(MPAPS, "5201", "tcp"), (MPAPS, "5201", "udp"), (MPAPS, "80", "tcp")])
        self.assertEqual(to_delete, [7])                       # the tool's own rule for an IP no longer allowed
        # A hand-made rule for an IP that isn't allowed any more is left alone.
        self.assertEqual(sync.ufw_plan(rules, [MPAPS])[1], [7])

    def test_the_rsyslog_file_matches_what_the_server_runs(self):
        text = sync.rsyslog_conf([AIRTEL, MPAPS])
        self.assertIn("if $fromhost-ip == '102.0.27.188' or $fromhost-ip == '102.204.196.154' then {", text)
        self.assertIn('string="%timegenerated:::date-rfc3339% %fromhost-ip% %msg%\\n")', text)
        self.assertIn('action(type="omfile" file="/var/log/jasiri/probe.log" template="jasiri")', text)
        self.assertTrue(text.rstrip().endswith("}"))


if __name__ == "__main__":
    unittest.main()
