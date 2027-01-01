"""Search uses the real command parser, event log and state, with HQTest's temporary home."""
import json
import os
from unittest.mock import patch

from test_hq import HQTest
from hq import cli, core, mcp, search, state


class Search(HQTest):
    def hits(self, query, *args):
        return self.as_json("orch", "search", query, *args)["results"]

    def test_history_and_closed_orchestrations_without_reading_mail(self):
        with self.agent("hub", "lead-s"):
            oid = self.as_json("orch", "start", "--title", "Café carts", "--description", "espresso")["id"]
            self.hq("progress", "10", "grind beans")
            self.hq("progress", "50", "pour")
            self.hq("status", "steaming milk")
            self.hq("status", "ready")
            self.hq("msg", "send", "studio", "receipt", "x" * 5000 + "\nOATMILK\x1b[2J " + "y" * 5000)
            self.hq("done", "delivered")
        core.append({"kind": "orch.closed", "orch": oid})
        with self.agent("studio", "owner"):
            self.hq("msg", "send", "hub", "outside", "unrelated")
            unread = self.unread_seqs()
            self.assertEqual(len(unread), 1)
            with patch.object(state, "state", side_effect=AssertionError("rendered board")):
                for term in ("CAFÉ", "espresso", "beans", "steaming", "receipt", "oatmilk", "delivered"):
                    with self.subTest(term=term):
                        hit, = self.hits(term)
                        self.assertEqual(hit["id"], oid)
                        self.assertEqual(hit["health"], "finished")
                        self.assertIn(term.casefold(), hit["snippet"].casefold())
                        self.assertLessEqual(len(hit["snippet"]), 162)
                        self.assertNotIn("\x1b", hit["snippet"])
                self.assertEqual(self.hits("unrelated"), [])
            self.assertEqual(self.unread_seqs(), unread)

    def test_filter_intersection_inclusive_start_days_and_member_projects(self):
        os.environ["HQ_NOW"] = str(core.parse_iso("2026-12-31T23:59:59Z"))
        first = self.start_orch(title="CSV export")
        with self.agent("hub", "lead-s"):
            self.hq("orch", "add", "studio", "--session", "cf-s")
            self.hq("ask", "Ship?", "--blocking")
        os.environ["HQ_NOW"] = str(core.parse_iso("2027-01-01T00:00:00Z"))
        second = self.start_orch("studio", "other", "CSV export")
        day = ("--since", "2026-12-31", "--until", "2026-12-31")
        self.assertEqual([r["id"] for r in self.hits("csv", "--project", "studio")], [second, first])
        self.assertEqual(self.hits("csv", "--project", "hub")[0]["id"], first)
        self.assertEqual(self.hits("csv", "--project", "studio", "--health", "needs you", *day)[0]["id"], first)
        self.assertFalse(self.hits("csv", "--health", "active", *day))
        self.assertFalse(self.hits("csv", "--project", "hub", "--since", "2027-01-01"))
        self.assertFalse(self.hits("csv", "--project", "stu"))

    def test_exact_title_beats_review_and_repeated_timeline_mentions(self):
        original = self.start_orch(title="Worker selection")
        self.start_orch("api", "review", "Review worker-selection")
        with self.agent("api", "review"):
            self.hq("status", "worker selection " * 50)
        hits = self.hits("WORKER_selection")
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["id"], original)

    def test_bm25_rewards_rare_terms_and_frequency_and_normalizes_length(self):
        docs = {"a": ["red red"], "b": ["red blue"], "c": ["red " + "blue " * 100], "d": ["gold"]}
        scores = search._rank(docs, {"red", "gold"})
        self.assertEqual(sorted(scores, key=lambda k: -scores[k][0]), ["d", "a", "b", "c"])
        self.assertLess(scores["a"][0], 2 * scores["b"][0])

    def test_bounded_result_count_and_title_length(self):
        for i in range(12):
            self.start_orch(f"project{i}", f"s{i}", "x " * 500 + "needle")
        data = self.as_json("orch", "search", "needle")
        self.assertEqual(data["total"], 12)
        self.assertEqual(len(data["results"]), 10)
        text = self.hq("orch", "search", "needle", "--limit", "1")
        self.assertIn("Showing 1 of 12", text)
        self.assertEqual(text.count("needle"), 1)
        self.assertLess(len(text), 400)
        self.assertIn("No matching", self.hq("orch", "search", "haystack"))

    def test_invalid_arguments(self):
        for args in [("???",), ("x", "--since", "2026-02-29"), ("x", "--until", "20261212"),
                     ("x", "--since", "2026-02-02", "--until", "2026-02-01"),
                     ("x", "--limit", "0"), ("x", "--limit", "51")]:
            with self.subTest(args=args):
                self.hq("orch", "search", *args, code=1)
        self.hq("orch", "search", "x", "--health", "unknown", code=2)

    def test_mcp_discovery_and_call_match_cli(self):
        oid = self.start_orch()
        parser = cli.build_parser()
        tool = next(t for t in mcp.tools(parser) if t["name"] == "orch_search")
        self.assertEqual(tool["inputSchema"]["required"], ["query"])
        self.assertEqual(tool["inputSchema"]["properties"]["limit"]["type"], "integer")
        output, error, _ = mcp.call(parser, "orch_search", dict(query="button", project="hub", health="active",
                                                             since="2000-01-01", until="2099-01-01", limit=1, json=True))
        self.assertFalse(error, output)
        self.assertEqual(json.loads(output), self.as_json("orch", "search", "button"))
        self.assertEqual(json.loads(output)["results"][0]["id"], oid)
