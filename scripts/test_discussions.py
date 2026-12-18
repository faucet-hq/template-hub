"""Tests for scripts/discussions.py and the trust merge in scripts/index.py (#685).

    python3 -m unittest discover -s scripts
"""

import datetime as dt
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))

import index  # noqa: E402
import discussions  # noqa: E402

NOW = dt.datetime(2026, 9, 24, tzinfo=dt.timezone.utc)
OLD = "2020-01-01T00:00:00Z"

INDEX = {
    "sources": [
        {"id": "faucet-hq/example-csv", "name": "example-csv", "owner": "faucet-hq", "file": "source-templates/faucet-hq/example-csv.yaml",
         "description": "Two CSV files", "stable": 1,
         "versions": [{"version": 1, "commit": "a", "date": "2026-09-01T10:00:00+00:00"},
                      {"version": 2, "commit": "b", "date": "2026-09-10T10:00:00+00:00"}]},
        {"id": "octo/netsuite", "name": "netsuite", "owner": "octo"},
    ],
    "sinks": [{"id": "faucet-hq/jsonl", "name": "jsonl", "owner": "faucet-hq"}],
    "matrix": [
        {"source": "faucet-hq/example-csv", "sink": "faucet-hq/jsonl", "compatible": True},
        {"source": "octo/netsuite", "sink": "faucet-hq/jsonl", "compatible": False},
    ],
}

SNAPSHOT = {
    "discussions": {
        "faucet-hq/example-csv": {"url": "https://github.com/x/discussions/1", "posts": 3},
        "octo/netsuite": {"url": "https://github.com/x/discussions/2", "posts": 0},
    },
    "open_issues": {"faucet-hq/example-csv": 2},
    "accounts": {"faucet-hq": "2024-09-24T00:00:00Z", "octo": OLD},
}


class Pure(unittest.TestCase):
    def test_marker_survives_edits_and_ignores_unmarked(self):
        self.assertEqual(discussions.marker_id("hi\n<!-- faucet-template: acme/hr -->"), "acme/hr")
        self.assertEqual(discussions.marker_id("<!--faucet-template:x-->"), "x")
        self.assertIsNone(discussions.marker_id("no marker"))
        self.assertIsNone(discussions.marker_id(None))

    def test_post_count_includes_replies_on_every_page(self):
        first = {"nodes": [{"id": "a", "replies": {"totalCount": 2}}],
                 "pageInfo": {"hasNextPage": True, "endCursor": "next"}}
        second = {"nodes": [{"id": "a", "replies": {"totalCount": 2}},
                            {"id": "b", "replies": {"totalCount": 1}}],
                  "pageInfo": {"hasNextPage": False}}
        with patch.object(discussions, "gql", return_value={"node": {"comments": second}}) as gql:
            self.assertEqual(discussions.count_posts({"id": "thread", "comments": first}), 5)
        self.assertEqual(gql.call_args.kwargs, {"id": "thread", "a": "next"})

    def test_upvotes_and_reactions_do_not_count_as_posts(self):
        node = {"comments": {"nodes": [], "pageInfo": {"hasNextPage": False}},
                "upvoteCount": 10, "reactions": {"totalCount": 20}}
        self.assertEqual(discussions.count_posts(node), 0)

    def test_labels_respect_githubs_length_limit(self):
        self.assertEqual(discussions.label_for("acme/hr"), "template:acme/hr")
        self.assertIsNone(discussions.label_for("a" * 39 + "/" + "b" * 20))
        self.assertIsNone(discussions.namespace("bare"))
        self.assertEqual(discussions.namespace("acme/hr"), "acme")

    def test_discussion_title_is_the_bare_template_id(self):
        self.assertEqual(discussions.discussion_title({"id": "faucet-hq/example-csv"}), "faucet-hq/example-csv")

    def test_discussion_body_carries_the_marker(self):
        body = discussions.discussion_body(INDEX["sources"][0], "source")
        self.assertEqual(discussions.marker_id(body), "faucet-hq/example-csv")
        self.assertIn("Questions and feedback welcome below", body)
        self.assertNotIn("👍", body)
        self.assertIn("template:faucet-hq/example-csv", body)
        self.assertIn("a sink template", discussions.discussion_body({"id": "a/b"}, "sink"))

    def test_collect_builds_discussions_json(self):
        out = discussions.collect(INDEX, SNAPSHOT, NOW)
        t = out["templates"]
        self.assertEqual(set(out), {"templates"})
        self.assertEqual(t["faucet-hq/example-csv"],
                         {"posts": 3, "discussion_url": "https://github.com/x/discussions/1",
                          "open_issues": 2, "publisher_account_age_days": 730})
        self.assertEqual(t["octo/netsuite"]["posts"], 0)
        self.assertNotIn("posts", t["faucet-hq/jsonl"])  # no discussion yet
        self.assertEqual(t["faucet-hq/jsonl"]["publisher_account_age_days"], 730)


class TrustMerge(unittest.TestCase):
    def test_apply_trust_combines_history_matrix_and_discussions(self):
        idx = json.loads(json.dumps(INDEX))
        s = discussions.collect(INDEX, SNAPSHOT, NOW)
        index.apply_trust(idx, s)
        csv = idx["sources"][0]["trust"]
        self.assertEqual(csv["posts"], 3)
        self.assertEqual(csv["updated"], "2026-09-10")
        self.assertEqual(csv["stable_since"], "2026-09-01")
        self.assertEqual(csv["compatible_sinks"], 1)
        self.assertEqual(csv["open_issues"], 2)
        self.assertEqual(csv["publisher"], {"templates": 2, "account_age_days": 730})
        ns = idx["sources"][1]["trust"]
        self.assertEqual(ns["compatible_sinks"], 0)
        self.assertNotIn("updated", ns)
        self.assertNotIn("compatible_sinks", idx["sinks"][0]["trust"])

    def test_legacy_stats_keep_the_link_without_reporting_stars_as_posts(self):
        idx = json.loads(json.dumps(INDEX))
        url = "https://github.com/x/discussions/1"
        index.apply_trust(idx, {"templates": {"faucet-hq/example-csv": {"stars": 35, "star_url": url}}})
        trust = idx["sources"][0]["trust"]
        self.assertEqual(trust["discussion_url"], url)
        self.assertNotIn("posts", trust)
        self.assertNotIn("stars", trust)

    def test_no_discussions_file_still_yields_history_signals_and_drops_empty_blocks(self):
        idx = {"sources": [], "sinks": [{"id": "bare", "name": "bare", "trust": {"stale": 1}}], "matrix": []}
        index.apply_trust(idx, {})
        self.assertNotIn("trust", idx["sinks"][0])
        self.assertEqual(index.load_discussions("/definitely/missing.json"), {})
        self.assertIsNone(index._day(None))


class EndToEnd(unittest.TestCase):
    def test_fixture_run_writes_discussions_json(self):
        with tempfile.TemporaryDirectory() as d:
            ip, fp, op = (Path(d) / n for n in ("index.json", "snap.json", "discussions.json"))
            ip.write_text(json.dumps(INDEX))
            fp.write_text(json.dumps(SNAPSHOT))
            res = discussions.main(["--fixture", str(fp), "--index", str(ip), "--out", str(op), "--now", "2026-09-24T00:00:00Z"])
            self.assertEqual(json.loads(op.read_text()), res)
            self.assertIn("faucet-hq/example-csv", res["templates"])


if __name__ == "__main__":
    unittest.main()
