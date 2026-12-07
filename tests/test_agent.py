"""Agent mode (db/agent.py): the query check, who gets the SQL tools, what a
query result looks like, and the situation overview. No database and no
network: the agent role's connection and the other tools are faked. Run
from the repo root:
  venv/bin/python -m unittest tests.test_agent -v
"""
import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest import mock

from psycopg2 import errors as pg_errors

from db import agent, assistant_tools

ADMIN = {"id": 1, "role": "admin", "role_id": None, "name": "Owner"}
TECHNICIAN = {"id": 2, "role": "technician", "role_id": 4, "name": "Tech"}
SQL_ON = {"AGENT_DATABASE_URL": "postgresql://jasiri_agent_ro:x@localhost/battery_tracker"}


def perms(*granted):
    return mock.patch("routers.permissions.user_has_permission",
                      side_effect=lambda user, section, action: (section, action) in granted)


class QueryCheck(unittest.TestCase):
    def test_plain_reads_pass(self):
        for sql in ("SELECT count(*) FROM inventory_transactions",
                    "  select name, updated_at from locations order by name;  ",
                    "WITH x AS (SELECT 1 AS n) SELECT n FROM x",
                    "SELECT * FROM notes WHERE body ILIKE '%delete me; then insert%'",
                    "SELECT created_at AT TIME ZONE 'UTC' FROM site_status_log OFFSET 5"):
            self.assertTrue(agent.check_sql(sql), sql)

    def test_anything_that_could_write_or_escape_is_refused(self):
        for sql in ("INSERT INTO locations(name) VALUES ('x')",
                    "WITH gone AS (DELETE FROM batteries RETURNING *) SELECT * FROM gone",
                    "SELECT 1; DROP TABLE users",
                    "SELECT * INTO copy_of_users FROM users",
                    "SELECT pg_sleep(60)",
                    "SELECT set_config('statement_timeout', '0', false)",
                    "SELECT pg_read_file('/etc/passwd')",
                    "SELECT 1 -- hidden",
                    "SELECT /* x */ 1",
                    "SELECT $$x$$",
                    "UPDATE batteries SET status = 'Lost'",
                    "EXPLAIN ANALYZE SELECT 1",
                    "",
                    None):
            with self.assertRaises(agent.SqlRejected, msg=sql):
                agent.check_sql(sql)

    def test_long_queries_are_refused(self):
        with self.assertRaises(agent.SqlRejected):
            agent.check_sql("SELECT " + "1," * 3000 + "1")


class WhoGetsWhat(unittest.TestCase):
    def names(self, user):
        return {t["function"]["name"] for t in assistant_tools.tools_for(user)}

    def test_sql_tools_are_hidden_until_the_role_is_set_up(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            names = self.names(ADMIN)
        self.assertIn("get_situation", names)
        self.assertFalse(names & {"describe_data", "query_data"})
        with mock.patch.dict("os.environ", SQL_ON):
            self.assertTrue({"describe_data", "query_data"} <= self.names(ADMIN))

    def test_staff_never_get_sql_whatever_their_permissions(self):
        everything = [(s, a) for rule in assistant_tools.ACCESS.values() if isinstance(rule, list) for s, a in rule]
        with mock.patch.dict("os.environ", SQL_ON), perms(*everything):
            names = self.names(TECHNICIAN)
            refused = assistant_tools.run_tool("query_data", json.dumps({"sql": "SELECT 1"}), TECHNICIAN)
        self.assertIn("get_situation", names)
        self.assertFalse(names & {"describe_data", "query_data"})
        self.assertEqual(json.loads(refused), {"error": "not authorized"})

    def test_situation_needs_one_of_its_sections(self):
        with perms():
            self.assertNotIn("get_situation", self.names(TECHNICIAN))
        with perms(("batteries", "view")):
            self.assertNotIn("get_situation", self.names(TECHNICIAN))
        with perms(("sites", "view_network")):
            self.assertIn("get_situation", self.names(TECHNICIAN))


class QueryResults(unittest.TestCase):
    def run_query(self, names, rows, sql="SELECT * FROM ppp_customers"):
        seen = []

        def fake_read(query, params=None):
            seen.append(query)
            return names, rows
        with mock.patch.dict("os.environ", SQL_ON), mock.patch.object(agent, "_read", side_effect=fake_read):
            raw = assistant_tools.run_tool("query_data", json.dumps({"sql": sql}), ADMIN)
        return json.loads(raw), seen

    def test_personal_columns_are_dropped_and_values_made_readable(self):
        result, seen = self.run_query(
            ["username", "phone", "plan", "expiry", "price", "gateway_ip"],
            [("JS45", "0712000000", "10Mbps", datetime(2026, 12, 7, 5, 0), Decimal("2500.00"), "10.0.0.1")])
        self.assertEqual(result["columns"], ["username", "plan", "expiry", "price"])
        self.assertEqual(result["rows"], [["JS45", "10Mbps", "2026-12-07 08:00", "2500.00"]])
        self.assertEqual(result["hidden_columns"], ["phone", "gateway_ip"])
        self.assertNotIn("0712000000", json.dumps(result))
        self.assertIn("LIMIT 51", seen[0])
        self.assertTrue(seen[0].startswith("SELECT * FROM (SELECT * FROM ppp_customers) AS agent_q"))

    def test_aware_times_are_shown_in_nairobi_time(self):
        result, _ = self.run_query(["at"], [(datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc),)])
        self.assertEqual(result["rows"], [["2026-12-08 00:30"]])

    def test_rows_over_the_limit_are_cut_and_flagged(self):
        result, _ = self.run_query(["n"], [(i,) for i in range(51)])
        self.assertEqual(result["row_count"], 50)
        self.assertTrue(result["more_rows"])
        self.assertIn("aggregate", result["note"])

    def test_a_refused_query_goes_back_to_the_model_as_an_error_it_can_fix(self):
        result, seen = self.run_query([], [], sql="DELETE FROM batteries")
        self.assertEqual(seen, [])
        self.assertIn("only SELECT", result["error"])

    def test_database_errors_are_explained_not_raised(self):
        for error, words in ((pg_errors.QueryCanceled("canceling statement"), "too long"),
                             (pg_errors.InsufficientPrivilege("permission denied for column phone"), "isn't available"),
                             (pg_errors.UndefinedColumn('column "nme" does not exist'), "does not exist")):
            with mock.patch.dict("os.environ", SQL_ON), mock.patch.object(agent, "_read", side_effect=error):
                result = json.loads(assistant_tools.run_tool("query_data", json.dumps({"sql": "SELECT 1"}), ADMIN))
            self.assertIn(words, result["error"], error)

    def test_an_unsafe_role_switches_the_tool_off(self):
        with mock.patch.dict("os.environ", SQL_ON), \
                mock.patch.object(agent, "_read", side_effect=agent.AgentRoleUnsafe()):
            result = json.loads(assistant_tools.run_tool("query_data", json.dumps({"sql": "SELECT 1"}), ADMIN))
        self.assertIn("switched off", result["error"])


class Situation(unittest.TestCase):
    def fake_tools(self, calls):
        replies = {
            "get_network_status": {"status": "ok", "links": [{"link": "Airtel", "up": True}]},
            "get_site_status": {"counts_by_state": {"online": 2, "offline": 1},
                                "sites": [{"site": "ACK", "state": "online"}, {"site": "Red Soil", "state": "offline"},
                                          {"site": "Hunters", "state": "online"}]},
            "get_onus": {"matching": 0, "onus": []},
            "get_pppoe_clients": {"matching": 1, "clients": [{"username": "JS12", "status": "expired"}]},
            "get_network_events": {"events": []},
            "get_alert_log": {"error": "lookup failed"},
            "get_stock": {"items": []},
            "get_revenue_summary": {"today": "KSh 4,200"},
        }

        def fake(name, args):
            calls.append((name, json.loads(args)))
            return json.dumps(replies[name])
        return {n: (lambda a, n=n: json.loads(fake(n, json.dumps(a))), *assistant_tools.TOOLS[n][1:])
                for n in replies}

    def situation(self, user, *granted):
        calls = []
        with mock.patch.dict(assistant_tools.TOOLS, self.fake_tools(calls)), perms(*granted):
            result = json.loads(assistant_tools.run_tool("get_situation", "{}", user))
        return result, calls

    def test_admin_sees_every_section_with_only_the_sites_that_need_attention(self):
        result, calls = self.situation(ADMIN)
        sections = result["sections"]
        self.assertEqual([s["site"] for s in sections["sites_not_online"]["sites"]], ["Red Soil"])
        self.assertEqual(sections["sites_not_online"]["counts_by_state"], {"online": 2, "offline": 1})
        self.assertEqual(sections["revenue"], {"today": "KSh 4,200"})
        self.assertEqual(result["could_not_check"], ["alerts_last_24h"])
        self.assertIn(("get_onus", {"status": "LOS"}), calls)
        self.assertIn(("get_pppoe_clients", {"status": "expired"}), calls)

    def test_staff_only_get_what_their_permissions_allow_and_never_revenue(self):
        result, calls = self.situation(TECHNICIAN, ("sites", "view_network"), ("sites", "view_revenue"))
        called = {name for name, _ in calls}
        self.assertEqual(called, {"get_network_status", "get_onus", "get_pppoe_clients", "get_network_events"})
        self.assertNotIn("revenue", result["sections"])
        self.assertNotIn("KSh", json.dumps(result))

    def test_big_sections_are_cut_to_fit(self):
        data = {"total": 500, "onus": [{"onu": f"ONU-{i:04d}", "status": "LOS"} for i in range(500)]}
        cut = agent._shrink(data, 2000)
        self.assertLessEqual(len(json.dumps(cut)), 2000)
        self.assertEqual(cut["total"], 500)
        self.assertEqual(len(cut["onus"]) + cut["onus_not_shown"], 500)


if __name__ == "__main__":
    unittest.main()
