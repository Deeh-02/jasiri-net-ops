"""The CCR2116's Network Health scripts (router/nh/*.rsc): they follow the
uplink instead of a fixed port, keep the exact log lines the Frankfurt
shipper parses, and write nothing but p-gw's netwatch host. Run:
  venv/bin/python -m unittest tests.test_nh_router_scripts -v
"""
import re
import unittest
from pathlib import Path

NH = Path(__file__).resolve().parent.parent / "router" / "nh"
SCRIPTS = {p.stem: p.read_text() for p in sorted(NH.glob("*.rsc"))}
ACTIVE_ROUTE = "/ip route find where dst-address=0.0.0.0/0 && routing-table=main && active"


def code(text):
    """The script without comment lines and string literals."""
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', "\n".join(lines))


class NetworkHealthScripts(unittest.TestCase):
    def test_all_three_are_here(self):
        self.assertEqual(set(SCRIPTS), {"probe-log", "link-log", "speed-log"})

    def test_no_fixed_uplink_port_or_gateway(self):
        for name, text in SCRIPTS.items():
            with self.subTest(script=name):
                self.assertNotIn("sfp-sfpplus", code(text))
                self.assertNotIn("102.0.27", text.split("\n# Install")[-1])
                self.assertIn(ACTIVE_ROUTE, text)
                self.assertIn("/interface vlan get ($vl->0) interface", text)    # a VLAN's port is measured

    def test_the_log_lines_the_shipper_parses_are_unchanged(self):
        probe = SCRIPTS["probe-log"]
        self.assertIn('("PROBE down_mbps=" . $rx . " up_mbps=" . $tx . " ppp=" . $ppp . " cpu=" . $cpu . " conns=" . $ct)', probe)
        self.assertIn('$c . "_rtt=" . [/tool netwatch get $n rtt-avg] . " " . $c . "_jit="', probe)
        link = SCRIPTS["link-log"]
        for field in ("LINK rx_dbm=", " tx_dbm=", " temp=", " link_downs=", " rx_fcs=", " rx_err_events=",
                      " rx_overflow=", " tx_drop="):
            self.assertIn(f'"{field}', link)
        self.assertIn('("SPEED single_stream status=" . ($r->"status") . " duration=" . ($r->"duration") '
                      '. " load_before_mbps=" . $rx)', SCRIPTS["speed-log"])

    def test_p_gw_follows_the_active_routes_gateway(self):
        probe = SCRIPTS["probe-log"]
        self.assertIn('/tool netwatch find where comment="p-gw"', probe)
        self.assertIn("/tool netwatch set $n host=$upGw", probe)

    def test_the_only_write_is_p_gws_host(self):
        # Menu commands that change something (":set" on a variable is fine).
        menu_write = re.compile(r"/(?:[a-z][\w-]* )+(add|set|remove|enable|disable|reset|reboot|import|export|upgrade)\b")
        for name, text in SCRIPTS.items():
            with self.subTest(script=name):
                found = [m.group(0) for m in menu_write.finditer(code(text))]
                self.assertEqual(found, ["/tool netwatch set"] if name == "probe-log" else [])


if __name__ == "__main__":
    unittest.main()
