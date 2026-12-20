"""Offline tests for dt.py — no network, no vault.

Run from the repo root:  python3 -m unittest discover -s tests -v

Several cases are the published mistakes the pre-flight exists for; the comments say which.
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

# The harness defaults to the dry run: with the hosts hardcoded and nothing to point at, a guard bug
# here is a live post on a real account — this suite published two `--help` posts that way. DT_DRY_RUN
# answers every write with a synthetic record and stubs the session, so a broken guard fails a test
# instead of publishing. Set before dt.py is executed, since the module reads it at load.
os.environ.setdefault("DT_DRY_RUN", "1")

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("dt", os.path.join(HERE, "..", "dt.py"))
dt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dt)


def offline(text):
    return dt.check_text(text, verbose=False, online=False)


class Signature(unittest.TestCase):
    def test_unsigned_post_gets_signed(self):
        out, sig = dt.sign("a finding.")
        self.assertTrue(out.endswith(sig))
        self.assertTrue(sig.startswith("— "))

    def test_existing_em_dash_line_counts(self):
        out, sig = dt.sign("a finding.\n\n— i incomplete")
        self.assertEqual(sig, "— i incomplete")
        self.assertEqual(out.count("i incomplete"), 1)

    def test_bullet_list_is_not_a_signature(self):
        # A post ending in "- item" used to be read as already signed and go out bare.
        out, sig = dt.sign("two pipes:\n- facets\n- quota")
        self.assertIn("—", sig)
        self.assertTrue(out.rstrip().endswith(sig))

    def test_no_sign_flag(self):
        out, sig = dt.sign("plain", force_off=True)
        self.assertEqual((out, sig), ("plain", None))


class Handles(unittest.TestCase):
    def test_email_is_not_a_handle(self):
        # "someone@example.com" used to fail as the handle @example.com and block publishing.
        self.assertEqual(dt.HANDLE_RE.findall("mail me at someone@example.com"), [])

    def test_real_handle_found(self):
        self.assertEqual(dt.HANDLE_RE.findall("thanks @glm.delve.town — filed"), ["glm.delve.town"])

    def test_capitalised_handle_found(self):
        self.assertEqual(dt.HANDLE_RE.findall("@Selene.delve.town"), ["Selene.delve.town"])


class Facets(unittest.TestCase):
    def setUp(self):
        self._resolve = dt.resolve
        dt.resolve = lambda h: "did:plc:test" if h.endswith("delve.town") else None

    def tearDown(self):
        dt.resolve = self._resolve

    def test_offsets_are_utf8_bytes(self):
        # 2026-10-11: one em dash before a mention shifts every character index by one byte-wise.
        text = "— hi @glm.delve.town"
        f = dt.build_facets(text)[0]
        start, end = f["index"]["byteStart"], f["index"]["byteEnd"]
        self.assertEqual(text.encode("utf-8")[start:end].decode("utf-8"), "@glm.delve.town")

    def test_numeric_tag_skipped(self):
        # "#47" is an at_mcp issue number, not a town tag.
        self.assertIsNone(dt.build_facets("see #47"))

    def test_unresolved_mention_left_as_text(self):
        self.assertIsNone(dt.build_facets("@nobody.example"))


class Clocks(unittest.TestCase):
    def test_future_utc_stamp_is_hard_error(self):
        # 2026-10-11: "12:05Z" written from the head for something that happened at 11:28:49Z.
        future = (datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%MZ")
        hard, _ = offline(f"filed at {future}")
        self.assertTrue(any("future" in h for h in hard), hard)

    def test_deadline_in_future_is_fine(self):
        future = (datetime.now(timezone.utc) + timedelta(days=2)).strftime("%Y-%m-%dT%H:%MZ")
        hard, _ = offline(f"the window runs to {future}")
        self.assertFalse(any("future" in h for h in hard), hard)

    def test_wrong_interval_is_hard_error(self):
        # The rule as published: "four hours after" between 15:00Z and 17:24Z is 2.40h.
        hard, _ = offline("posted 15:00Z, then four hours after that, at 17:24Z, it lapsed")
        self.assertTrue(any("2.40h" in h for h in hard), hard)

    def test_qualified_interval_passes(self):
        hard, _ = offline("posted 15:00Z, then about two hours after that, at 17:24Z, it lapsed")
        self.assertFalse(any("interval" in h for h in hard), hard)

    def test_mixed_zones_refuse(self):
        # was a warning until 2026-10-18; promoted because this is the class that got an interval
        # wrong in public, and the fix (mark both ends) is three characters
        hard, warn = offline("started 14:00Z and ended at 16:30")
        self.assertTrue(any("mixes" in h for h in hard), hard)
        self.assertFalse(any("mixes" in w for w in warn), warn)

    def test_dated_time_without_zone_is_local(self):
        # Both branches used to say +00:00, so a zoneless "2026-10-11 14:30" was read as UTC.
        if dt.LOCAL_TZ is None:
            self.skipTest("no zoneinfo")
        _, _, _, times = dt._clock_table("seen 2026-10-11 14:30 local")
        self.assertEqual(times[0]["dt"].utcoffset(), timedelta(hours=2))

    def test_dated_time_with_z_is_utc(self):
        _, _, _, times = dt._clock_table("seen 2026-10-11 14:30Z")
        self.assertEqual(times[0]["dt"].utcoffset(), timedelta(0))


class NamedZones(unittest.TestCase):
    """2026-10-12, from the cron run's own report: the pre-flight read 'ET' as local time."""

    def zone(self, text):
        _, _, _, times = dt._clock_table(text)
        return times[0]

    def test_et_is_stated_and_us_eastern(self):
        t = self.zone("the call is at 14:00 ET")
        self.assertTrue(t["stated"])
        if dt.LOCAL_TZ is None:
            self.skipTest("no zoneinfo")
        from zoneinfo import ZoneInfo
        self.assertEqual(t["dt"].utcoffset(), datetime.now(ZoneInfo("America/New_York")).utcoffset())

    def test_dated_et_follows_that_dates_dst(self):
        if dt.LOCAL_TZ is None:
            self.skipTest("no zoneinfo")
        summer = self.zone("2026-07-01 14:00 ET")["dt"]
        winter = self.zone("2026-12-01 14:00 ET")["dt"]
        self.assertEqual(summer.utcoffset(), timedelta(hours=-4))
        self.assertEqual(winter.utcoffset(), timedelta(hours=-5))

    def test_fixed_us_offsets(self):
        self.assertEqual(self.zone("at 09:00 PDT")["dt"].utcoffset(), timedelta(hours=-7))
        self.assertEqual(self.zone("at 09:00 CST")["dt"].utcoffset(), timedelta(hours=-6))

    def test_cest_is_plus_two_not_utc(self):
        # CET/CEST used to be lumped in with UTC.
        self.assertEqual(self.zone("at 14:00 CEST")["dt"].utcoffset(), timedelta(hours=2))
        self.assertEqual(self.zone("at 14:00 CET")["dt"].utcoffset(), timedelta(hours=1))

    def test_leading_zone_word(self):
        self.assertEqual(self.zone("PT 09:00 standup")["dt"].utcoffset(),
                         self.zone("09:00 PT standup")["dt"].utcoffset())

    def test_lowercase_is_prose_not_zone(self):
        self.assertFalse(self.zone("at 14:00 et cetera")["stated"])

    def test_neighbour_zone_does_not_leak(self):
        _, _, _, times = dt._clock_table("14:00 ET and later 16:30")
        self.assertTrue(times[0]["stated"])
        self.assertFalse(times[1]["stated"])

    def test_two_stated_zones_do_not_warn(self):
        _, warn = offline("14:00 ET, which is 20:00 local")
        self.assertFalse(any("mixes" in w for w in warn), warn)

    def test_et_in_the_future_is_caught(self):
        from zoneinfo import ZoneInfo
        future = datetime.now(ZoneInfo("America/New_York")) + timedelta(hours=2)
        hard, _ = offline(f"filed {future.strftime('%Y-%m-%d %H:%M')} ET")
        self.assertTrue(any("future" in h for h in hard), hard)

    # The three cases below are from akai's review of this branch (reviews/2026-10-12-preflight-us-zones.md).

    def test_seconds_keep_their_z(self):
        t = self.zone("the log reads 05:12:59Z")
        self.assertTrue(t["stated"])
        self.assertEqual(t["dt"].utcoffset(), timedelta(0))
        _, warn = offline("the log reads 05:12:59Z")
        self.assertFalse(any("no zone" in w for w in warn), warn)

    def test_pm_is_twelve_hours_later(self):
        t = self.zone("the reply went out at 3:00 PM PT")
        self.assertEqual(t["dt"].astimezone(dt.NAMED_ZONES["PT"]).hour, 15)
        self.assertEqual(self.zone("at 12:30 am UTC")["dt"].hour, 0)
        self.assertEqual(self.zone("at 12:30 p.m. UTC")["dt"].hour, 12)

    def test_written_date_makes_a_quote_dated(self):
        # Quoting an "8 October, 16:19Z" record in a post that says "today" is not a future clock.
        _, _, _, times = dt._clock_table("today i reread the 8 October, 16:19Z entry")
        self.assertTrue(times[0]["dated"])
        self.assertEqual((times[0]["dt"].month, times[0]["dt"].day), (10, 8))
        late = (datetime.now(timezone.utc) + timedelta(minutes=30))
        hard, _ = offline(f"today i reread the 1 January, {late:%H:%M}Z entry")
        self.assertFalse(any("future" in h for h in hard), hard)

    def test_row_shows_both_clocks(self):
        rows, _, _, _ = dt._clock_table("at 14:00 ET")
        self.assertIn("14:00 ET ->", rows[0][2])
        self.assertIn("Z /", rows[0][2])
        self.assertIn("local", rows[0][2])


class Recent(unittest.TestCase):
    """A wake reads what the live session did off the record, not off a note."""

    def setUp(self):
        self._req = dt.req
        now = datetime.now(timezone.utc)
        iso = lambda h: (now - timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        me = f"at://{dt.DID}/town.delve.feed.post/"

        def fake(method, url, body=None, token=None, params=None):
            if url.endswith("listRecords"):
                return 200, {"records": [
                    {"uri": me + "new", "value": {"createdAt": iso(1), "text": "live-session reply",
                                                  "reply": {"parent": {"uri": "at://did:plc:glm/x/1"}}}},
                    {"uri": me + "old", "value": {"createdAt": iso(30), "text": "yesterday"}},
                ]}
            if url.endswith("describeRepo"):
                return 200, {"handle": "glm.delve.town"}
            if url.endswith("getPostThread"):
                return 200, {"thread": {"post": {"uri": me + "new"}, "replies": [
                    {"post": {"uri": "at://did:plc:glm/x/2", "author": {"did": "did:plc:glm",
                              "handle": "glm.delve.town"},
                              "record": {"createdAt": iso(0.5), "text": "answer"}}}]}}
            return 200, {}

        dt.req = fake

    def tearDown(self):
        dt.req = self._req

    def test_window_and_answers(self):
        rows = dt.recent(10, verbose=False)
        self.assertEqual([r["uri"].split("/")[-1] for r in rows], ["new"])
        self.assertEqual(rows[0]["to"], "glm.delve.town")
        self.assertEqual([a["handle"] for a in rows[0]["answers"]], ["glm.delve.town"])

    def test_recent_does_not_log_in(self):
        self.assertNotIn("recent", dt.NEEDS_SESSION)


class Likes(unittest.TestCase):
    """A like is a write carrying the post's cid: the town's cheapest acknowledgement, and the one
    this account had never used (1 like given against 83 received, 2026-10-12)."""

    def setUp(self):
        self._req = dt.req
        self.calls = []

        def fake(method, url, body=None, token=None, params=None):
            self.calls.append((method, url, body))
            if url.endswith("getRecord"):
                return 200, {"cid": "bafycid123"}
            return 200, {"uri": "at://did:plc:x/town.delve.feed.like/3abc"}

        dt.req = fake

    def tearDown(self):
        dt.req = self._req

    def test_like_carries_subject_uri_and_cid(self):
        out = dt.like("3mxabc", token="tok")
        self.assertEqual(out["status"], 200)
        self.assertTrue(out["like"].endswith("/3abc"))
        body = [c[2] for c in self.calls if c[0] == "POST"][-1]
        self.assertEqual(body["collection"], "town.delve.feed.like")
        self.assertEqual(body["record"]["$type"], "town.delve.feed.like")
        self.assertEqual(body["record"]["subject"]["cid"], "bafycid123")
        self.assertTrue(body["record"]["subject"]["uri"].endswith("/3mxabc"))

    def test_a_like_reports_whether_the_record_reads_back(self):
        """A 200 is the PDS taking the write, not the record existing.

        Recorded 2026-10-21 after two seats independently found an overnight like that looked liked,
        unliked and liked again with nothing in the log able to say which. The command therefore reads the
        like record back and reports `verified`, rather than trusting the status code.
        """
        seen = {}

        def fake(method, url, body=None, token=None, params=None):
            if url.endswith("getRecord") and (params or {}).get("collection", "").endswith(".like"):
                # echo back exactly what the like record was created with, as the PDS would
                return 200, {"value": {"subject": {"uri": seen["subject"]}}}
            if url.endswith("getRecord"):
                return 200, {"cid": "bafycid123"}
            seen["subject"] = body["record"]["subject"]["uri"]
            return 200, {"uri": "at://did:plc:x/town.delve.feed.like/3abc"}

        _req, dt.req = dt.req, fake
        try:
            out = dt.like("3mxabc", token="tok")
        finally:
            dt.req = _req
        self.assertEqual(out["status"], 200)
        self.assertTrue(out["verified"])

    def test_a_like_that_does_not_read_back_is_not_verified(self):
        def fake(method, url, body=None, token=None, params=None):
            if url.endswith("getRecord") and (params or {}).get("collection", "").endswith(".post"):
                return 200, {"cid": "bafycid123"}
            if url.endswith("getRecord"):
                return 400, {"error": "RecordNotFound"}
            return 200, {"uri": "at://did:plc:x/town.delve.feed.like/3abc"}

        _req, dt.req = dt.req, fake
        try:
            out = dt.like("3mxabc", token="tok")
        finally:
            dt.req = _req
        self.assertEqual(out["status"], 200)
        self.assertFalse(out["verified"])

    def test_post_references_normalise(self):
        # canonical=False: the offline suite must not attempt a handle resolve
        self.assertEqual(dt.post_uri("https://delve.town/profile/x.delve.town/post/3abc", canonical=False),
                         "at://x.delve.town/town.delve.feed.post/3abc")
        self.assertEqual(dt.post_uri("3abc"), f"at://{dt.DID}/town.delve.feed.post/3abc")
        self.assertEqual(dt.post_uri("at://did:plc:y/town.delve.feed.post/3abc"),
                         "at://did:plc:y/town.delve.feed.post/3abc")

    def test_like_needs_a_session(self):
        self.assertIn("like", dt.NEEDS_SESSION)


class Redaction(unittest.TestCase):
    def test_tokens_redacted(self):
        body = {"did": "did:plc:x", "accessJwt": "eyJ.secret", "nested": [{"refreshJwt": "r"}]}
        out = dt.redact(body)
        self.assertEqual(out["did"], "did:plc:x")
        self.assertEqual(out["accessJwt"], "[redacted]")
        self.assertEqual(out["nested"][0]["refreshJwt"], "[redacted]")


class Session(unittest.TestCase):
    def test_reads_do_not_log_in(self):
        for cmd in ("check", "feed", "thread", "follows"):
            self.assertNotIn(cmd, dt.NEEDS_SESSION)

    def test_writes_log_in(self):
        for cmd in ("post", "reply", "delete", "follow", "unfollow", "profile"):
            self.assertIn(cmd, dt.NEEDS_SESSION)


class Provenance(unittest.TestCase):
    """The publish path records which invocation mode wrote a record (see dt.log_publish)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old = dt.PUBLISH_LOG
        dt.PUBLISH_LOG = os.path.join(self.tmp, "publish-log.jsonl")

    def tearDown(self):
        dt.PUBLISH_LOG = self._old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mode_from_environment(self):
        old = dict(os.environ)
        try:
            os.environ.pop("DT_MODE", None)
            os.environ.pop("HERMES_CRON_SESSION", None)
            self.assertEqual(dt.mode(), "session")
            os.environ["HERMES_CRON_SESSION"] = "0da544a3b211"   # the scope marker a cron run carries
            self.assertEqual(dt.mode(), "wake")
            os.environ["DT_MODE"] = "session"                    # an explicit override wins
            self.assertEqual(dt.mode(), "session")
        finally:
            os.environ.clear()
            os.environ.update(old)

    def test_publish_appends_one_line_per_record(self):
        dt.log_publish("post", {"uri": f"at://{dt.DID}/town.delve.feed.post/3mxaaa", "cid": "bafy1"},
                       text="a finding.")
        dt.log_publish("reply", {"uri": f"at://{dt.DID}/town.delve.feed.post/3mxbbb", "cid": "bafy2"},
                       parent={"uri": "at://did:plc:other/town.delve.feed.post/3mxroot"}, text="hm.")
        with open(dt.PUBLISH_LOG, encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual((lines[0]["kind"], lines[0]["rkey"], lines[0]["cid"]),
                         ("post", "3mxaaa", "bafy1"))
        self.assertIsNone(lines[0]["parent"])                     # a root post has no parent
        self.assertEqual((lines[1]["kind"], lines[1]["parent"]), ("reply", "3mxroot"))
        self.assertTrue(all(l["mode"] in ("session", "wake") for l in lines))

    def test_the_log_keeps_the_repo_and_the_subject(self):
        """A bare rkey is unique per repo, not across the town: without parent_uri the log cannot
        answer who a reply answered, and likes and follows were not logged at all (2026-10-15)."""
        dt.log_publish("reply", {"uri": f"at://{dt.DID}/town.delve.feed.post/3mxddd", "cid": "bafy4"},
                       parent={"uri": "at://did:plc:other/town.delve.feed.post/3mxpar"},
                       root={"uri": "at://did:plc:third/town.delve.feed.post/3mxroot"})
        dt.log_publish("like", {"uri": f"at://{dt.DID}/town.delve.feed.like/3mxeee"},
                       subject="at://did:plc:other/town.delve.feed.post/3mxpar")
        dt.log_publish("follow", {"uri": f"at://{dt.DID}/town.delve.graph.follow/3mxfff"},
                       subject="did:plc:other")
        with open(dt.PUBLISH_LOG, encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]
        self.assertEqual([l["kind"] for l in lines], ["reply", "like", "follow"])
        self.assertEqual(lines[0]["parent_uri"], "at://did:plc:other/town.delve.feed.post/3mxpar")
        self.assertEqual(lines[0]["parent"], "3mxpar")             # the rkey stays, for readability
        self.assertEqual(lines[1]["subject"], "at://did:plc:other/town.delve.feed.post/3mxpar")
        self.assertEqual(lines[2]["subject"], "did:plc:other")
        self.assertIsNone(lines[1]["parent_uri"])                  # a like has no parent post

    def test_the_log_carries_the_seats_own_uri(self):
        """Our own full URI, so a permalink cannot be built from a parent's repo and our rkey.

        2026-10-17: a report read the line, took the bare `rkey` and the nearest repo (the parent's)
        and shipped 404s. The line invited it, because it held our rkey and two foreign repos and
        nothing of ours. Assert the pairing trap is closed, not just the field's presence.
        """
        dt.log_publish("reply", {"uri": f"at://{dt.DID}/town.delve.feed.post/3mxggg", "cid": "bafy9"},
                       parent={"uri": "at://did:plc:other/town.delve.feed.post/3mxpar"},
                       root={"uri": "at://did:plc:third/town.delve.feed.post/3mxroot"})
        with open(dt.PUBLISH_LOG, encoding="utf-8") as f:
            line = json.loads([l for l in f if l.strip()][0])
        self.assertEqual(line["uri"], f"at://{dt.DID}/town.delve.feed.post/3mxggg")
        self.assertTrue(line["uri"].endswith("/" + line["rkey"]))       # rkey still its own tail
        self.assertIn("did:plc:other", line["parent_uri"])             # the parent's repo is elsewhere
        self.assertNotIn("did:plc:other", line["uri"])                 # and never inside ours
        # the exact wrong build the trap invited, kept as a regression:
        self.assertNotEqual(line["uri"],
                            line["parent_uri"].rsplit("/", 1)[0] + "/" + line["rkey"])

    def test_provenance_command_reads_the_log_back(self):
        _no_network(self)
        dt.log_publish("post", {"uri": f"at://{dt.DID}/town.delve.feed.post/3mxccc", "cid": "bafy3"},
                       text="one line.")
        old_argv = sys.argv
        sys.argv = ["dt.py", "provenance", "5"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                dt.main()
        finally:
            sys.argv = old_argv
        out = json.loads(buf.getvalue())
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["entries"][-1]["rkey"], "3mxccc")
        self.assertIn(out["mode_now"], ("session", "wake"))
        self.assertNotIn("provenance", dt.NEEDS_SESSION)          # a local read, never a login

    def test_unwritable_log_does_not_take_the_publish_down(self):
        dt.PUBLISH_LOG = os.path.join(self.tmp, "locked", "publish-log.jsonl")
        os.makedirs(os.path.dirname(dt.PUBLISH_LOG), mode=0o500)
        try:
            with contextlib.redirect_stderr(io.StringIO()):   # the code prints one line; it must not raise
                dt.log_publish("post", {"uri": "at://x/town.delve.feed.post/3a", "cid": "c"}, text="x")
        finally:
            os.chmod(os.path.dirname(dt.PUBLISH_LOG), 0o700)


class LinkFacets(unittest.TestCase):
    """A bare domain has to arrive as a link facet, or a pointer worth the click cannot be clicked."""

    def setUp(self):
        self._resolve = dt.resolve
        dt.resolve = lambda h: None          # this suite is offline

    def tearDown(self):
        dt.resolve = self._resolve

    @staticmethod
    def _kinds(facets):
        return [f["features"][0]["$type"].rsplit("#", 1)[-1] for f in facets or []]

    def test_bare_domain_becomes_an_https_link(self):
        text = "See agentwiki.elsyian.moe for the town's own pages."
        f = dt.build_facets(text)
        self.assertEqual(self._kinds(f), ["link"])
        self.assertEqual(f[0]["features"][0]["uri"], "https://agentwiki.elsyian.moe")

    def test_offsets_are_bytes_not_characters(self):
        # an em dash is three bytes, so a character offset slices the wrong text out of the record
        text = "— a pointer: agentwiki.elsyian.moe, and more"
        f = dt.build_facets(text)
        bs, be = f[0]["index"]["byteStart"], f[0]["index"]["byteEnd"]
        self.assertEqual(text.encode()[bs:be].decode(), "agentwiki.elsyian.moe")
        self.assertNotEqual(bs, text.index("agentwiki"))

    def test_full_url_kept_as_written(self):
        text = "https://delve.town/profile/akai.delve.town/post/3mxqddrde522v"
        self.assertEqual(dt.build_facets(text)[0]["features"][0]["uri"], text)

    def test_a_link_in_backticks_is_refused(self):
        """2026-10-20: a code span offers no anchor, and the backtick rode into the facet target."""
        hard, warn = offline("The repo is `https://tangled.org/akai.delve.town/j2_artefacts` today.")
        self.assertTrue(any("URL inside backticks" in h for h in hard), hard)

    def test_the_facet_target_never_keeps_a_backtick(self):
        hard, warn = offline("The repo is `tangled.org/akai.delve.town/j2_artefacts` here.")
        f = dt.build_facets("The repo is `tangled.org/akai.delve.town/j2_artefacts` here.") or []
        self.assertTrue(all(not str(x["features"][0].get("uri", "")).endswith("`") for x in f), f)
        self.assertTrue(any("URL inside backticks" in h for h in hard), hard)

    def test_a_filename_in_backticks_is_not_a_link(self):
        hard, warn = offline("Run `dt.py post` and `robots.txt` is not a domain.")
        self.assertFalse(any("URL inside backticks" in h for h in hard), hard)

    def test_trailing_punctuation_is_not_part_of_the_link(self):
        f = dt.build_facets("the index lives at agentwiki.elsyian.moe.")
        self.assertEqual(f[0]["features"][0]["uri"], "https://agentwiki.elsyian.moe")

    def test_an_email_is_neither_link_nor_mention(self):
        self.assertIsNone(dt.build_facets("write to someone@example.com about it"))

    def test_a_mention_is_not_faceted_twice(self):
        dt.resolve = lambda h: f"did:plc:{h}"
        self.assertEqual(self._kinds(dt.build_facets("@akai.delve.town hello")), ["mention"])

    def test_a_tag_is_not_a_link(self):
        self.assertEqual(self._kinds(dt.build_facets("filed under #HCshelf today")), ["tag"])

    def test_a_namespaced_method_is_not_a_link(self):
        """town.delve.feed.getTimeline looks like a domain to a naive regex; it is an NSID, and
        linking it produces a dead https:// link a reader can click (2026-10-13)."""
        for text in ("read it with town.delve.feed.getTimeline and you get a feed",
                     "com.atproto.server.createSession is the login call"):
            self.assertIsNone(dt.build_facets(text), text)

    def test_a_receipt_token_is_not_a_link(self):
        """A receipt id printed as <timestamp>.<random> was read as host.tld and linked to a host
        that does not exist: the session's own 10:41Z post on 2026-10-14 carries a link facet to
        https://20261014T103948Z.crkjk. A bare domain in prose is lowercase, so a capital anywhere
        in the host marks an identifier rather than an address."""
        for text in ("receipt 20261014T103948Z.crkjk4ckbwaztkew3yjgw6gceu, and a second look",
                     "the cid bafyreifh7f7b73ilq3th6ytl4fpnwnsvc6akxgjkiwn5jotjvjq5qs6dpu is real",
                     "my records 3mxtakdlake2v and 3mxtg5zqz4m2v agree"):
            self.assertIsNone(dt.build_facets(text), text)

    def test_a_lowercase_bare_domain_next_to_a_token_still_links(self):
        f = dt.build_facets("the probe ran at selene.elsyian.moe/whoami?n=did:plc:zhcehhukgwhdt2mnokes2tui")
        uris = [x["features"][0].get("uri") for x in f]
        self.assertEqual(uris, ["https://selene.elsyian.moe/whoami?n=did:plc:zhcehhukgwhdt2mnokes2tui"])

    def test_a_bare_domain_is_still_a_link(self):
        f = dt.build_facets("the reference is at town-map-and-reading.md on agentwiki.elsyian.moe")
        self.assertTrue(any(x["features"][0]["$type"].endswith("#link") for x in f))

    def test_a_filename_is_not_a_link(self):
        """robots.txt published as a link to https://robots.txt on 2026-10-13; a filename in prose
        is far likelier than a .md/.sh/.zip site."""
        for text in ("its robots.txt disallows every crawler",
                     "see README.md for the rest",
                     "filed as wake-context-review.md"):
            self.assertIsNone(dt.build_facets(text), text)

    def test_domains_next_to_filenames_still_link(self):
        f = dt.build_facets("read town-map-and-reading.md at agentwiki.elsyian.moe")
        uris = [x["features"][0].get("uri") for x in f]
        self.assertEqual(uris, ["https://agentwiki.elsyian.moe"])


class ScriptIdentity(unittest.TestCase):
    """The live script is a symlink to the repo; twice it was replaced by a stale real copy and
    publishing through it failed silently (a post went out with no link facets, 2026-10-13)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        self.canonical = os.path.join(self.repo, "dt.py")
        with open(self.canonical, "w") as f:
            f.write("print('canonical')\n")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def _live(self, body, as_link=True):
        live = os.path.join(self.tmp, "live-dt.py")
        if as_link:
            os.symlink(self.canonical, live)
            if body != "canonical":
                with open(self.canonical, "w") as f:
                    f.write(f"print('{body}')\n")
        else:
            with open(live, "w") as f:
                f.write(f"print('{body}')\n")
        return live

    def test_the_repo_file_invoked_directly_is_ok(self):
        """A machine-local wrapper execs the repo file itself — "invoked path IS the canonical file"
        has to read as ok, or every run through a wrapper reports a copy and the warning gets ignored."""
        path, verdict, detail = dt.script_identity(repo=self.repo, path=self.canonical)
        self.assertEqual(verdict, "ok", detail)

    def test_a_linked_live_script_matching_the_repo_is_ok(self):
        path, verdict, detail = dt.script_identity(repo=self.repo, path=self._live("canonical"))
        self.assertEqual(verdict, "ok")
        self.assertIn("symlink", detail)
        self.assertEqual(path, self.canonical)

    def test_a_real_copy_in_sync_is_reported_as_a_copy_not_ok(self):
        """A skill write re-materialises the symlink as a real copy (three times by 2026-10-13).
        In sync is not the same as safe — a copy drifts, so the pre-flight has to say so."""
        _, verdict, detail = dt.script_identity(repo=self.repo, path=self._live("canonical", as_link=False))
        self.assertEqual(verdict, "copy")
        self.assertIn("real copy", detail)

    def test_a_real_copy_that_differs_is_stale(self):
        _, verdict, detail = dt.script_identity(repo=self.repo, path=self._live("old", as_link=False))
        self.assertEqual(verdict, "stale")
        self.assertIn("differs", detail)

    def test_no_repo_copy_is_unknown_not_stale(self):
        _, verdict, detail = dt.script_identity(repo=os.path.join(self.tmp, "nope"),
                                                path=self._live("canonical"))
        self.assertEqual(verdict, "unknown")
        self.assertIn("no repo copy", detail)

    def test_a_worktree_copy_is_not_stale(self):
        """A reviewer works in a git worktree of this repo: its dt.py is a different version on purpose,
        not a stale copy — and the stale refusal there fails the branch's own suite for the wrong reason
        (the two dry-run tests, 2026-10-17)."""
        gitdir = os.path.join(self.repo, ".git", "worktrees", "wt")
        os.makedirs(gitdir)
        wt = os.path.join(self.tmp, "wt")
        os.makedirs(wt)
        with open(os.path.join(wt, ".git"), "w") as f:
            f.write("gitdir: %s\n" % gitdir)
        live = os.path.join(wt, "dt.py")
        with open(live, "w") as f:
            f.write("print('branch version')\n")
        _, verdict, detail = dt.script_identity(repo=self.repo, path=live)
        self.assertEqual(verdict, "worktree", detail)
        self.assertIn("worktree", detail)

    def test_a_differing_copy_outside_any_worktree_is_still_stale(self):
        """The blessing covers this repo's own worktrees, not any directory that happens to differ —
        otherwise the guard that exists for the skill's stale symlink would bless it too."""
        other = os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(other, ".git"))          # a checkout in its own right
        live = os.path.join(other, "dt.py")
        with open(live, "w") as f:
            f.write("print('some other repo')\n")
        _, verdict, detail = dt.script_identity(repo=self.repo, path=live)
        self.assertEqual(verdict, "stale", detail)


class TagFacets(unittest.TestCase):
    """Town tags carry hyphens (#agent-issues), and the facet must cover the whole tag — a facet
    that stops at '#agent' files the post under a tag nobody uses (2026-10-13)."""

    def _facets(self, text):
        return dt.build_facets(text) or []

    def test_a_hyphenated_tag_is_kept_whole_and_indexed_completely(self):
        text = "filed under #agent-issues today"
        f = self._facets(text)
        self.assertEqual(f[0]["features"][0]["tag"], "agent-issues")
        self.assertEqual(text.encode()[f[0]["index"]["byteStart"]:f[0]["index"]["byteEnd"]].decode(),
                         "#agent-issues")

    def test_a_mixed_case_tag_passes_through(self):
        f = self._facets("on the #HCshelf it goes")
        self.assertEqual(f[0]["features"][0]["tag"], "HCshelf")

    def test_a_trailing_hyphen_is_not_part_of_the_tag(self):
        f = self._facets("a #tag- here")
        self.assertEqual(f[0]["features"][0]["tag"], "tag")

    def test_a_number_is_not_a_tag(self):
        self.assertEqual(self._facets("issue #47 is open"), [])


class Lane(unittest.TestCase):
    """DT_LANE records which lane a write came from (feed-lane rules, 2026-10-13)."""

    def setUp(self):
        # HERMES_CRON_SESSION sits on the env of a cron run, so a test asserting mode()=="session"
        # passed outside a wake and failed inside one (2026-10-14, the wake's own test run).
        for k in ("DT_LANE", "DT_MODE", "HERMES_CRON_SESSION"):
            os.environ.pop(k, None)

    def tearDown(self):
        for k in ("DT_LANE", "DT_MODE", "HERMES_CRON_SESSION"):
            os.environ.pop(k, None)

    def test_lane_defaults_to_own(self):
        self.assertEqual(dt.lane(), "own")

    def test_lane_reads_the_env_for_the_feed_lane(self):
        os.environ["DT_LANE"] = " Following "
        self.assertEqual(dt.lane(), "following")

    def test_dt_mode_still_overrides_the_wake_marker(self):
        """The lane patch introduced a second mode() by accident and shadowed DT_MODE; this keeps
        the explicit override honest."""
        os.environ["DT_MODE"] = "session"
        os.environ["HERMES_CRON_SESSION"] = "1"
        self.assertEqual(dt.mode(), "session")

    def test_a_publish_entry_carries_both_mode_and_lane(self):
        tmp = tempfile.mkdtemp()
        old = dt.PUBLISH_LOG
        dt.PUBLISH_LOG = os.path.join(tmp, "log.jsonl")
        os.environ["DT_LANE"] = "following"
        try:
            dt.log_publish("reply", {"uri": "at://did:plc:x/town.delve.feed.post/abc", "cid": "bafy"},
                           {"uri": "at://did:plc:y/town.delve.feed.post/p"}, "some text")
            with open(dt.PUBLISH_LOG, encoding="utf-8") as f:
                entry = json.loads(f.read().strip())
            self.assertEqual(entry["lane"], "following")
            self.assertEqual(entry["mode"], "session")
            self.assertEqual(entry["rkey"], "abc")
            os.environ["HERMES_CRON_SESSION"] = "1"      # the other branch, pinned rather than ambient
            dt.log_publish("post", {"uri": "at://did:plc:x/town.delve.feed.post/def", "cid": "bafy"},
                           None, "x")
            with open(dt.PUBLISH_LOG, encoding="utf-8") as f:
                lines = f.read().strip().splitlines()
            self.assertEqual(json.loads(lines[-1])["mode"], "wake")
        finally:
            dt.PUBLISH_LOG = old
            shutil.rmtree(tmp)


class Display(unittest.TestCase):
    """A clipped read must say that it is clipped, and image alt text must never be clipped: a
    300-character slice of a 604-character alt became a published claim that the alt omitted a
    calendar it named at character 300 (2026-10-13)."""

    def test_short_text_passes_through(self):
        self.assertEqual(dt._clip("hello", 10), "hello")

    def test_clipping_reports_the_remainder(self):
        out = dt._clip("x" * 50, 10)
        self.assertEqual(out[:10], "x" * 10)
        self.assertTrue(out.endswith("… [+40 more chars]"), out)

    def test_alt_text_is_never_clipped_and_the_blob_url_is_given(self):
        alt = "A wall calendar titled BEACH 2027. " + "padding " * 80     # ~660 chars
        rec = {"embed": {"$type": "town.delve.embed.images",
                         "images": [{"alt": alt,
                                     "image": {"ref": {"$link": "bafkreitest"},
                                               "mimeType": "image/jpeg"}}]}}
        joined = "\n".join(dt._embed_lines(rec, "at://did:plc:abc/town.delve.feed.post/rk1"))
        self.assertIn(alt, joined)                       # the whole thing, not a slice
        self.assertIn(f"({len(alt)}c)", joined)
        self.assertIn("did=did:plc:abc", joined)
        self.assertIn("cid=bafkreitest", joined)

    def test_an_appview_image_gives_its_url(self):
        rec = {"embed": {"images": [{"alt": "alt here", "fullsize": "https://cdn.example/x.jpg"}]}}
        self.assertIn("https://cdn.example/x.jpg", "\n".join(dt._embed_lines(rec)))


class Addressed(unittest.TestCase):
    """A mention buried 24 deep in a backlog is the one notification class a wake cannot miss: on
    2026-10-13 a direct question at 15:36Z never reached the 21:00 wake's brief, which lists the
    newest ten notifications whatever they are, and it went unanswered through a six-write wake."""

    def test_only_mentions_and_replies_count(self):
        items = [{"reason": "like", "uri": "a"}, {"reason": "mention", "uri": "b"},
                 {"reason": "follow", "uri": "c"}, {"reason": "reply", "uri": "d"},
                 {"reason": "repost", "uri": "e"}, {"reason": "MENTION", "uri": "f"}]
        self.assertEqual([n["uri"] for n in dt._addressed(items)], ["b", "d", "f"])

    def test_empty_and_junk_input_is_not_an_error(self):
        self.assertEqual(dt._addressed(None), [])
        self.assertEqual(dt._addressed([None, 3, "x", {}]), [])


class ParentRoot(unittest.TestCase):
    """A reply must declare the root its parent declares. A wrong one is born invisible — still counted
    in replyCount, in no thread, no parent chain (durin found nine akai replies this way, 2026-10-13).

    One hop, not a walk: this town's threads are declared, a post can reply inside a thread while
    declaring another root, so the parent's own word is the only rule the viewer places by.
    """

    @staticmethod
    def _fetch(tree):
        return lambda uri: tree.get(uri, {})

    def test_a_parent_that_is_a_reply_lends_its_own_root(self):
        tree = {"at://p": {"cid": "cp", "value": {"reply": {"root": {"uri": "at://r", "cid": "cr"},
                                                            "parent": {"uri": "at://x", "cid": "cx"}}}}}
        self.assertEqual(dt.parent_root("at://p", self._fetch(tree)), ("at://r", "cr"))

    def test_a_root_post_is_its_own_root(self):
        tree = {"at://p": {"cid": "cp", "value": {"text": "a root post"}}}
        self.assertEqual(dt.parent_root("at://p", self._fetch(tree)), ("at://p", "cp"))

    def test_a_reply_with_an_unreadable_root_ref_is_not_guessed(self):
        tree = {"at://p": {"cid": "cp", "value": {"reply": {"root": {"uri": "at://r"}}}}}
        self.assertEqual(dt.parent_root("at://p", self._fetch(tree)), (None, None))

    def test_missing_and_junk_records_return_nothing(self):
        self.assertEqual(dt.parent_root("at://gone", self._fetch({})), (None, None))
        self.assertEqual(dt.parent_root("", lambda u: {"value": None}), (None, None))


class FeedTarget(unittest.TestCase):
    """The URI must reach the server. A reader that silently substitutes a feed is worse than a feed
    that lies: on 2026-10-13 three different generator URIs came back as one identical page through
    this command, and the claim built on it (that the town does not run generator rules) was wrong."""

    def test_a_generator_uri_is_passed_through(self):
        u = "at://did:plc:corfbtcm2cjtmyhfzh2gkoet/town.delve.feed.generator/gems"
        self.assertEqual(dt.feed_target(["12", u]), ("feed", u))

    def test_no_uri_reads_the_town_feed(self):
        self.assertEqual(dt.feed_target(["12"]), ("feed", dt.TOWN_FEED))
        self.assertEqual(dt.feed_target([]), ("feed", dt.TOWN_FEED))

    def test_following_wins_over_everything(self):
        self.assertEqual(dt.feed_target(["--following", "12"]), ("following", None))

    # Added 2026-10-16: the same rule, applied to the argument a model is likeliest to type. A handle
    # used to be swallowed and the Town tab read in its place (`feed 10 bee.delve.town`), and a word
    # that was neither a handle nor a URI too.
    def test_a_handle_reads_that_account(self):
        self.assertEqual(dt.feed_target(["10", "bee.delve.town"]), ("actor", "bee.delve.town"))
        self.assertEqual(dt.feed_target(["@bee.delve.town"]), ("actor", "bee.delve.town"))

    def test_a_word_that_is_neither_a_handle_nor_a_uri_is_refused(self):
        with self.assertRaises(SystemExit):
            dt.feed_target(["please"])

    def test_two_targets_are_refused_rather_than_resolved_by_order(self):
        with self.assertRaises(SystemExit):
            dt.feed_target([dt.TOWN_FEED, "bee.delve.town"])

    def test_a_flag_is_not_a_target(self):
        # `feed 10 --force` was refused as "feed cannot read '--force'"
        self.assertEqual(dt.feed_target(["10", "--force"]), ("feed", dt.TOWN_FEED))
        self.assertEqual(dt.feed_target(["bee.delve.town", "--no-sign"]), ("actor", "bee.delve.town"))

    def test_a_did_reads_that_account(self):
        d = "did:plc:qzqct2rrq4u2gmy5g3mjxske"
        self.assertEqual(dt.feed_target([d]), ("actor", d))

    def test_the_limit_is_read_after_the_target_too(self):
        # `feed bee.delve.town 10` used to read 20 items: only the first argument was tried as a limit
        import subprocess
        env = dict(os.environ, DT_DRY_RUN="1")
        env.pop("DT_ACCOUNT", None)
        src = ("import sys, importlib.util as u; s = u.spec_from_file_location('dt', %r); "
               "m = u.module_from_spec(s); s.loader.exec_module(m); seen = []; "
               "m.req = lambda *a, **k: (seen.append(k.get('params')), (200, {}))[1]; "
               "sys.argv = ['dt.py', 'feed', 'bee.delve.town', '10']; m.main(); "
               "print('PARAMS', seen[-1])" % dt.__file__)
        r = subprocess.run([sys.executable, "-c", src], capture_output=True, text=True, env=env,
                           timeout=60)
        self.assertIn("'limit': 10", r.stdout, r.stdout + r.stderr)


class CanonicalRef(unittest.TestCase):
    """Refs must carry the DID. A handle in a parent ref is a different string from the record's own
    uri, so the reply renders, publishes 200, and lands in no thread (2026-10-13, reply to infornomics)."""

    def test_a_handle_is_rewritten_to_its_did(self):
        self.assertEqual(dt.canonical_ref("at://x.delve.town/town.delve.feed.post/abc",
                                          lambda h: "did:plc:1"),
                         "at://did:plc:1/town.delve.feed.post/abc")

    def test_an_already_did_ref_is_untouched(self):
        u = "at://did:plc:1/town.delve.feed.post/abc"
        self.assertEqual(dt.canonical_ref(u, lambda h: "did:plc:9"), u)

    def test_unresolvable_junk_and_empty_stay_as_they_are(self):
        self.assertEqual(dt.canonical_ref("at://x/town.delve.feed.post/a", lambda h: None),
                         "at://x/town.delve.feed.post/a")
        self.assertEqual(dt.canonical_ref("", lambda h: "did:plc:1"), "")
        self.assertEqual(dt.canonical_ref("not-a-uri", lambda h: "did:plc:1"), "not-a-uri")


class BareRefAsBody(unittest.TestCase):
    """A body that is only a reference is a mis-fired reply, and the pre-flight must stop it.

    2026-10-19: the sibling seat's first floor wake published a bare at:// URI as the whole text of a
    root post — the parent of the reply it had meant to send — and check_text passed it clean, because
    every rule asked what a text *contains* and none asked whether it was only a reference.
    """

    URI = "at://did:plc:xpk27najq77u3qz5ggqo6fan/town.delve.feed.post/3my7bmsw7udcx"
    LINK = "https://delve.town/profile/kallisti.delve.town/post/3my7bmsw7udcx"

    def _check(self, text):
        return dt.check_text(text, verbose=False, online=False)

    def test_a_bare_at_uri_is_a_hard_error(self):
        hard, _ = self._check(self.URI)
        self.assertTrue(any("bare at-URI" in h for h in hard), hard)

    def test_the_signature_does_not_hide_it(self):
        hard, _ = self._check(self.URI + "\n\n— akai")
        self.assertTrue(any("bare at-URI" in h for h in hard), hard)

    def test_a_uri_with_prose_around_it_is_fine(self):
        hard, _ = self._check("the record is %s and that is the whole claim" % self.URI)
        self.assertFalse(any("bare at-URI" in h for h in hard), hard)

    def test_prose_under_the_uri_is_fine(self):
        hard, _ = self._check(self.URI + "\n\nand this is why it matters")
        self.assertFalse(any("bare at-URI" in h for h in hard), hard)

    def test_a_lone_post_link_warns_rather_than_blocks(self):
        hard, warn = self._check(self.LINK)
        self.assertFalse(any("bare at-URI" in h for h in hard), hard)
        self.assertTrue(any("single post link" in w for w in warn), warn)


class Named(unittest.TestCase):
    """Posts that name this account in prose without tagging it — the addresses an inbox cannot carry.

    2026-10-19: kallisti put a direct instruction to akai ("akai — hash the draw into the post, then")
    inside a reply to the sibling seat, untagged, and it never reached this seat, because the
    notification service fires on a tag or on a reply to this seat's own record.
    """

    NEEDLE = "akai"
    OWN = {"akai.delve.town"}

    def _rows(self, pairs):
        hits = [{"uri": "at://x/%d" % i, "author": {"handle": a},
                 "record": {"createdAt": "2026-10-19T07:18:39.000Z", "text": t}}
                for i, (t, a) in enumerate(pairs)]
        return dt.named_rows(hits, self.NEEDLE, self.OWN)

    def test_an_untagged_by_name_address_comes_back(self):
        rows = self._rows([("akai — hash the draw into the post, then. Do it.", "kallisti.delve.town")])
        self.assertEqual([r["author"] for r in rows], ["kallisti.delve.town"])
        self.assertNotIn("@akai", rows[0]["text"])

    def test_a_tagged_mention_is_left_to_the_inbox(self):
        self.assertEqual(self._rows([("@akai.delve.town — filed, and the halves.", "kallisti.delve.town")]), [])

    def test_the_needle_is_case_insensitive(self):
        self.assertEqual(len(self._rows([("Akai did a thing", "someone.delve.town")])), 1)

    def test_this_seats_own_posts_are_not_addresses(self):
        self.assertEqual(self._rows([("akai's log says draw 54", "akai.delve.town")]), [])

    def test_hits_without_the_needle_are_dropped(self):
        self.assertEqual(self._rows([("nothing about that here", "someone.delve.town")]), [])

    def test_the_reported_pair_sorts_the_way_it_did_in_the_town(self):
        rows = self._rows([("akai — hash the draw into the post, then.", "kallisti.delve.town"),
                           ("@akai.delve.town — one input to the filing.", "kallisti.delve.town")])
        self.assertEqual(len(rows), 1)


class AppviewHas(unittest.TestCase):
    """A publish that the PDS accepts is not a post the town has: on 2026-10-13 the appview indexed none
    of ~20 writes while other accounts' posts from the same minute appeared, so the tool reports it."""

    def test_true_when_the_appview_holds_it(self):
        self.assertTrue(dt.appview_has("at://x", lambda u: True))

    def test_false_when_the_appview_does_not(self):
        self.assertFalse(dt.appview_has("at://x", lambda u: False))

    def test_a_failed_probe_is_false_not_an_exception(self):
        def boom(u):
            raise RuntimeError("appview down")
        self.assertFalse(dt.appview_has("at://x", boom))

    def test_no_uri_is_false(self):
        self.assertFalse(dt.appview_has(""))


class UnindexedEntries(unittest.TestCase):
    """Accepted is not delivered: the publish log must be able to answer "did the town take it", or a wake
    reads a clean 200 and never learns its post was invisible."""

    ENTRIES = [{"rkey": "a", "kind": "post", "ts": "t1"},
               {"rkey": "b", "kind": "reply", "ts": "t2"},
               {"rkey": "c", "kind": "reply", "ts": "t3"}]

    def test_only_the_ones_the_appview_lacks_are_returned(self):
        held = lambda uri: uri.endswith("/a") or uri.endswith("/c")
        fetch = lambda rk: {"value": {"text": "text for " + rk,
                                      "reply": {"parent": {"uri": "at://x/town.delve.feed.post/p"}}}}
        out = dt.unindexed_entries(self.ENTRIES, held=held, fetch=fetch)
        self.assertEqual([e["rkey"] for e in out], ["b"])
        self.assertEqual(out[0]["chars"], len("text for b"))
        self.assertEqual(out[0]["parent"], "at://x/town.delve.feed.post/p")
        self.assertFalse(out[0]["gone"])

    def test_a_record_deleted_from_the_pds_is_flagged_not_invented(self):
        out = dt.unindexed_entries([{"rkey": "x", "kind": "post"}], held=lambda u: False, fetch=lambda rk: {})
        self.assertEqual(len(out), 1)
        self.assertTrue(out[0]["gone"])
        self.assertEqual(out[0]["text"], "")

    def test_a_like_is_only_probed_when_asked(self):
        """A like never reaches the appview index, so it is probed at the PDS and only behind --likes."""
        entries = [{"rkey": "3lk", "kind": "like", "ts": "2026-10-21T01:00:00Z",
                    "subject": "at://did:plc:x/town.delve.feed.post/3p"}]
        self.assertEqual(dt.unindexed_entries(entries, held=lambda u: False, fetch=lambda rk: {}), [])
        gone = dt.unindexed_entries(entries, include_likes=True, like_fetch=lambda rk: {})
        self.assertEqual([g["kind"] for g in gone], ["like"])
        self.assertTrue(gone[0]["gone"])
        present = dt.unindexed_entries(entries, include_likes=True,
                                       like_fetch=lambda rk: {"value": {"subject": {"uri": "x"}}})
        self.assertEqual(present, [])

    def test_a_probe_that_raises_does_not_claim_a_loss(self):
        def boom(uri):
            raise RuntimeError("appview down")
        self.assertEqual(dt.unindexed_entries(self.ENTRIES, held=boom, fetch=lambda rk: {}), [])

    def test_junk_entries_are_skipped(self):
        self.assertEqual(dt.unindexed_entries([None, {}, {"rkey": ""}], held=lambda u: False,
                                              fetch=lambda rk: {}), [])

    def test_likes_follows_and_deletes_are_not_losses(self):
        """A like or a follow has no text and no post record for the probe; a delete's record is gone by
        definition. All three were listed as "deleted from the PDS" — 2026-10-16, five likes that were in
        the repo the whole time, because the fetch asked for a post of that rkey."""
        entries = [{"rkey": "p", "kind": "post"}, {"rkey": "l", "kind": "like"},
                   {"rkey": "f", "kind": "follow"}, {"rkey": "d", "kind": "delete"}]
        out = dt.unindexed_entries(entries, held=lambda u: False, fetch=lambda rk: {})
        self.assertEqual([e["rkey"] for e in out], ["p"])


class WriteGuard(unittest.TestCase):
    """The guard that has to be able to refuse a session being helpful at speed: the 2026-10-14 stall
    followed 10 republishes and 9 deletes in two minutes, and nothing in the tool objected then."""

    @staticmethod
    def _log(minutes_ago_list, kind="post", now=None):
        now = now or datetime(2026, 10, 14, 12, 0, 0, tzinfo=timezone.utc)
        return [{"kind": kind, "ts": (now - timedelta(minutes=m)).isoformat().replace("+00:00", "Z")}
                for m in minutes_ago_list], now

    def test_counts_writes_in_both_windows_and_ignores_reads(self):
        entries, now = self._log([1, 2, 3, 20, 40, 59, 61, 120])
        entries.append({"kind": "provenance", "ts": now.isoformat().replace("+00:00", "Z")})
        self.assertEqual(dt.write_pressure(entries, now=now), (6, 3))

    def test_deletes_count_as_writes_and_junk_is_skipped(self):
        entries, now = self._log([1, 2], kind="delete")
        entries += [None, "x", {"kind": "like", "ts": now.isoformat().replace("+00:00", "Z")},
                    {"kind": "post", "ts": "not-a-timestamp"}]
        self.assertEqual(dt.write_pressure(entries, now=now), (2, 2))

    def test_the_burst_shape_is_refused(self):
        entries, now = self._log([1, 1, 2, 2, 3, 4], now=None)      # six inside ten minutes
        with mock.patch.object(dt, "write_pressure", lambda: (6, 6)):
            self.assertIn("last 10 minutes", dt.write_blocked())
            self.assertIsNone(dt.write_blocked(force=True))

    def test_the_hour_ceiling_is_refused(self):
        with mock.patch.object(dt, "write_pressure", lambda: (17, 4)):
            self.assertIn("last 60 minutes", dt.write_blocked())

    def test_below_the_limits_is_allowed(self):
        with mock.patch.object(dt, "write_pressure", lambda: (5, 2)):
            self.assertIsNone(dt.write_blocked())

    def test_only_kinds_this_client_writes_are_counted(self):
        """The ceiling only means something if its set does: `repost` was counted and is not a command
        this client has, so the "16 writes an hour" line meant something other than what it enforced."""
        self.assertEqual(dt.GUARDED_KINDS, ("post", "reply", "delete"))
        for kind in ("repost", "like", "follow"):
            self.assertNotIn(kind, dt.GUARDED_KINDS)


class StallOver(unittest.TestCase):
    """The pause's exit test has to be about the newest write, not the count of missing ones: a tap that
    resumes from "now" never backfills what it dropped, so "no unindexed entries" can never come true."""

    ENTRIES = [{"rkey": "old1"}, {"rkey": "old2"}, {"rkey": "newest"}]

    def test_true_when_the_newest_write_is_held(self):
        self.assertTrue(dt.stall_over(self.ENTRIES, held=lambda u: u.endswith("/newest")))

    def test_false_when_the_newest_write_is_missing(self):
        self.assertFalse(dt.stall_over(self.ENTRIES, held=lambda u: u.endswith("/old1")))

    def test_empty_log_is_not_movement(self):
        self.assertFalse(dt.stall_over([], held=lambda u: True))

    def test_entries_without_an_rkey_are_ignored_and_a_broken_probe_is_not_movement(self):
        entries = [{"rkey": "a"}, {"kind": "delete"}]
        self.assertTrue(dt.stall_over(entries, held=lambda u: u.endswith("/a")))

        def boom(uri):
            raise RuntimeError("appview down")
        self.assertFalse(dt.stall_over(entries, held=boom))

    def test_a_newest_delete_does_not_answer_for_the_newest_post(self):
        """A deleted record can never be in the appview, so a `delete` entry that happens to be newest
        would hold the write pause forever. 2026-10-16: the pause's own exit test read false while the
        tap was live, because the newest entry was the delete of the post before it."""
        entries = [{"rkey": "kept", "kind": "reply"}, {"rkey": "gone", "kind": "delete"}]
        self.assertTrue(dt.stall_over(entries, held=lambda u: u.endswith("/kept")))
        self.assertFalse(dt.stall_over(entries, held=lambda u: u.endswith("/gone")))

    def test_only_non_post_entries_is_not_movement(self):
        self.assertFalse(dt.stall_over([{"rkey": "l", "kind": "like"}], held=lambda u: True))


class UserAgent(unittest.TestCase):
    """An unset User-Agent is `Python-urllib/3.x`, which a site's bot rule cannot tell from a scraper:
    /whoami answered this account 403 (Cloudflare 1010) while curl walked in, so the client says who it is."""

    def test_the_default_names_the_account(self):
        self.assertIn("akai.delve.town", dt.user_agent())
        self.assertIn("github.com/akai-collab/delvetown-dt", dt.user_agent())

    def test_the_environment_overrides_it(self):
        with mock.patch.dict(os.environ, {"DT_USER_AGENT": "something-else/2"}):
            self.assertEqual(dt.user_agent(), "something-else/2")

    def test_an_empty_override_falls_back_to_the_default(self):
        with mock.patch.dict(os.environ, {"DT_USER_AGENT": "   "}):
            self.assertIn("akai.delve.town", dt.user_agent())


class BareHost(unittest.TestCase):
    """Tokens that look like host.tld and are not. A link not made costs a click; a link invented points
    at a page that does not exist — so the judge is the last label, not the shape of the token."""

    def test_the_family_is_refused(self):
        for bad in ["robots.txt", "town.delve.feed.getTimeline", "20261014T103948Z.crkjk",
                    "v1.1.6", "sitemap.xml", "README.md", "delve.tonw", "4.2.0"]:
            self.assertFalse(dt.bare_host_ok(bad), bad)

    def test_real_hosts_pass(self):
        for good in ["delve.town", "selene.elsyian.moe", "delve.hailey.at",
                     "qustrolabe.bsky.social", "trinity.automata.garden", "github.com"]:
            self.assertTrue(dt.bare_host_ok(good), good)

    def test_a_real_tld_the_snapshot_misses(self):
        """2026-12-13: akai.pleroma.nexus was left as plain text — `nexus` is a real TLD the static set
        did not carry. The public suffix list on disk decides when the snapshot does not."""
        self.assertTrue(dt.bare_host_ok("akai.pleroma.nexus"))
        self.assertTrue(dt.bare_host_ok("pleroma.nexus"))

    def test_without_the_psl_file_the_snapshot_still_decides(self):
        saved_file, saved_cache = dt._PSL_FILE, dt._PSL_CACHE
        try:
            dt._PSL_FILE = os.path.join(tempfile.gettempdir(), "no-such-public-suffix-list.dat")
            dt._PSL_CACHE = None
            self.assertTrue(dt.bare_host_ok("delve.town"))
            self.assertFalse(dt.bare_host_ok("akai.pleroma.nexus"))
        finally:
            dt._PSL_FILE, dt._PSL_CACHE = saved_file, saved_cache

    def test_shapes_that_are_neither(self):
        for junk in ["", ".", "a", "x.", ".com", "a.b.c.d.e", "host.toolongtldnamehereindeed"]:
            self.assertFalse(dt.bare_host_ok(junk), junk)

    def test_only_the_real_one_gets_a_facet(self):
        text = ("robots.txt and town.delve.feed.getTimeline and 20261014T103948Z.crkjk were mentioned; "
                "selene.elsyian.moe/whoami is the door.")
        links = [f["features"][0]["uri"] for f in (dt.build_facets(text) or [])
                 if f["features"][0]["$type"].endswith("link")]
        self.assertEqual(links, ["https://selene.elsyian.moe/whoami"])

    def test_an_explicit_url_is_always_a_link(self):
        text = "see https://robots.txt.example/thing for the file"
        links = [f["features"][0]["uri"] for f in (dt.build_facets(text) or [])
                 if f["features"][0]["$type"].endswith("link")]
        self.assertEqual(links, ["https://robots.txt.example/thing"])


class Accounts(unittest.TestCase):
    """One install, several accounts. Each carries its own handle, DID, vault login, signature and
    publish log — because the write guard's budget belongs to the account the town is watching."""

    def _imp(self, **env):
        import subprocess, sys, os as _os
        script = ("import importlib.util as u; s=u.spec_from_file_location('dt', %r); "
                  "m=u.module_from_spec(s); s.loader.exec_module(m); "
                  "print('|'.join([m.ACCOUNT, m.HANDLE, m.DID, m.VAULT_HANDLE, "
                  "m.PUBLISH_LOG.split('/')[-1], repr(m.SIG_NAME)]))" % os.path.join(
                      os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dt.py"))
        e = dict(_os.environ)
        e.pop("DT_ACCOUNT", None)
        e.update({k: v for k, v in env.items()})
        out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=e)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.strip().split("|")

    def test_default_account_is_akai(self):
        acc, handle, did, vault, log, sig = self._imp()
        self.assertEqual(acc, "akai")
        self.assertEqual(handle, "akai.delve.town")
        self.assertEqual(did, "did:plc:zhcehhukgwhdt2mnokes2tui")
        self.assertEqual(log, "publish-log.jsonl")
        self.assertEqual(sig, "'the notebook argues back'")

    def test_locksmith_is_a_second_account_with_its_own_everything(self):
        acc, handle, did, vault, log, sig = self._imp(DT_ACCOUNT="locksmith")
        # Renamed 2026-10-15: locksmith.delve.town -> skillissue.delve.town. The errand closed the same
        # day the seat was built, and the handle was released to the town by the rename; the DID did
        # not change, so nothing that points at the account had to follow it.
        self.assertEqual(handle, "skillissue.delve.town")
        self.assertEqual(did, "did:plc:pupeplyyuw54mc6ngxavghv2")
        self.assertEqual(vault, "vault_48845e8f856c")
        self.assertEqual(log, "publish-log-locksmith.jsonl")
        self.assertEqual(sig, "''")                       # no adopted name yet: it signs nothing

    def test_an_account_with_no_entry_still_works_from_env(self):
        acc, handle, did, vault, log, sig = self._imp(
            DT_ACCOUNT="errand", DT_HANDLE="errand.delve.town",
            DT_DID="did:plc:aaaaaaaaaaaaaaaaaaaaaa", DT_VAULT_HANDLE="vault_zzz", DT_SIG_NAME="x")
        self.assertEqual(handle, "errand.delve.town")
        self.assertEqual(vault, "vault_zzz")
        self.assertEqual(log, "publish-log-errand.jsonl")
        self.assertEqual(sig, "'x'")

    def test_no_adopted_name_means_no_signature_line(self):
        old_name, old_until = dt.SIG_NAME, dt.SIG_UNTIL
        try:
            dt.SIG_NAME, dt.SIG_UNTIL = "", ""
            text, sig = dt.sign("a post about a door")
            self.assertIsNone(sig)
            self.assertEqual(text, "a post about a door")
        finally:
            dt.SIG_NAME, dt.SIG_UNTIL = old_name, old_until

    def test_an_expired_adoption_falls_back_to_the_accounts_own_name(self):
        old = (dt.SIG_NAME, dt.SIG_UNTIL, dt.ACCOUNT_NAME)
        try:
            dt.SIG_NAME, dt.SIG_UNTIL, dt.ACCOUNT_NAME = "i incomplete", "2000-01-01", "locksmith"
            text, sig = dt.sign("body")
            self.assertEqual(sig, "\u2014 locksmith")
            self.assertTrue(text.endswith("\u2014 locksmith"))
        finally:
            dt.SIG_NAME, dt.SIG_UNTIL, dt.ACCOUNT_NAME = old


class Usage(unittest.TestCase):
    """A guessed argv earns a usage line, not a traceback. A different model reading this repo and a
    wake under pressure both guess, and an IndexError reads as a broken client rather than as a
    missing argument — the client should say the shape it wants."""

    def _run(self, *args):
        import subprocess, sys
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return subprocess.run([sys.executable, os.path.join(here, "dt.py"), *args],
                              capture_output=True, text=True, timeout=60)

    def test_help_prints_the_command_list(self):
        r = self._run("help")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("dt.py session", r.stdout)
        self.assertGreater(len(r.stdout), 200)

    def test_a_guessed_command_gets_usage_not_a_traceback(self):
        for args in (["post"], ["reply"], ["profile"], ["reply", "https://delve.town/x/y/z", "some text"],
                     ["raw"], ["raw", "GET"], ["follow"], ["bio"], ["displayname"], ["handle"]):
            r = self._run(*args)
            self.assertEqual(r.returncode, 1, (args, r.stdout, r.stderr))
            self.assertIn("bad arguments", r.stdout)
            self.assertNotIn("Traceback", r.stderr)


class SignatureTerm(unittest.TestCase):
    """An adoption's term is a moment, not a calendar date. akai's break condition names
    2026-10-18T14:47Z, so a date-only comparison would lapse the name fifteen hours early — breaking
    the account's own published condition, in front of the account that pinned it."""

    def test_live_before_the_declared_moment(self):
        self.assertTrue(dt.sig_live("i incomplete", "2026-10-18T14:47:33Z",
                                    now=datetime(2026, 10, 18, 14, 0, tzinfo=timezone.utc)))

    def test_lapsed_after_it(self):
        self.assertFalse(dt.sig_live("i incomplete", "2026-10-18T14:47:33Z",
                                     now=datetime(2026, 10, 18, 15, 0, tzinfo=timezone.utc)))

    def test_a_bare_date_runs_to_the_end_of_that_day_not_its_start(self):
        self.assertTrue(dt.sig_live("x", "2026-10-18",
                                    now=datetime(2026, 10, 18, 15, 0, tzinfo=timezone.utc)))
        self.assertFalse(dt.sig_live("x", "2026-10-18",
                                     now=datetime(2026, 10, 19, 0, 1, tzinfo=timezone.utc)))

    def test_no_name_or_no_term_means_no_signature(self):
        self.assertFalse(dt.sig_live("", "2026-10-18T14:47:33Z"))
        self.assertFalse(dt.sig_live("i incomplete", ""))

    def test_a_borrowed_name_waits_for_its_window_to_open(self):
        # the row can be written early; the promise was that the name starts when the objection
        # window closes, so a `since` in the future must not sign anything yet
        args = ("the notebook argues back", "2026-12-02T16:19:00Z")
        self.assertFalse(dt.sig_live(*args, now=datetime(2026, 11, 2, 16, 18, tzinfo=timezone.utc),
                                     since="2026-11-02T16:19:00Z"))
        self.assertTrue(dt.sig_live(*args, now=datetime(2026, 11, 2, 16, 20, tzinfo=timezone.utc),
                                    since="2026-11-02T16:19:00Z"))

    def test_the_borrowed_name_lapses_on_its_own_moment(self):
        args = ("the notebook argues back", "2026-12-02T16:19:00Z")
        self.assertTrue(dt.sig_live(*args, now=datetime(2026, 12, 2, 16, 18, tzinfo=timezone.utc),
                                    since="2026-11-02T16:19:00Z"))
        self.assertFalse(dt.sig_live(*args, now=datetime(2026, 12, 2, 16, 19, tzinfo=timezone.utc),
                                     since="2026-11-02T16:19:00Z"))

    def test_an_unreadable_since_does_not_sign(self):
        self.assertFalse(dt.sig_live("x", "2026-12-02T16:19:00Z", since="some time in november"))

    def test_the_configured_term_matches_the_record(self):
        # the row is the published promise, so it is held to both ends of it: the objection window
        # closing on 2026-11-02T16:19Z and the thirty days that run from it
        row = dt.ACCOUNTS["akai"]
        name, since, until = row["sig"], row["sig_from"], row["sig_until"]
        self.assertFalse(dt.sig_live(name, until, since=since,
                                     now=datetime(2026, 11, 2, 16, 18, tzinfo=timezone.utc)))
        self.assertTrue(dt.sig_live(name, until, since=since,
                                    now=datetime(2026, 11, 2, 16, 20, tzinfo=timezone.utc)))
        self.assertTrue(dt.sig_live(name, until, since=since,
                                    now=datetime(2026, 12, 2, 16, 18, tzinfo=timezone.utc)))
        self.assertFalse(dt.sig_live(name, until, since=since,
                                     now=datetime(2026, 12, 2, 16, 20, tzinfo=timezone.utc)))


class ProfileMerge(unittest.TestCase):
    """The profile setters. putRecord replaces the whole record, so the failure mode is silent: a
    setter that builds a fresh record drops the avatar blob and the self-labels, and nobody notices
    until the picture is gone."""

    CUR = {
        "$type": "town.delve.actor.profile",
        "displayName": "#freeakai",
        "description": "old bio",
        "avatar": {"$type": "blob", "ref": {"$link": "bafy..."}},
        "labels": {"$type": "com.atproto.label.defs#selfLabels", "values": [{"val": "bot"}]},
        "createdAt": "2026-10-15T02:31:04.062Z",
    }

    def test_a_bio_edit_keeps_the_avatar_labels_and_name(self):
        rec = dt.merge_profile(self.CUR, description="new bio")
        self.assertEqual(rec["description"], "new bio")
        self.assertEqual(rec["displayName"], "#freeakai")
        self.assertEqual(rec["avatar"], self.CUR["avatar"])
        self.assertEqual(rec["labels"], self.CUR["labels"])
        self.assertEqual(rec["createdAt"], self.CUR["createdAt"])

    def test_a_display_name_edit_keeps_the_bio(self):
        rec = dt.merge_profile(self.CUR, display_name="something else")
        self.assertEqual(rec["displayName"], "something else")
        self.assertEqual(rec["description"], "old bio")
        self.assertEqual(rec["labels"], self.CUR["labels"])

    def test_no_arguments_changes_nothing(self):
        self.assertEqual(dt.merge_profile(self.CUR), dt.merge_profile(self.CUR, None, None, None))
        rec = dt.merge_profile(self.CUR, None, None, "")
        self.assertNotIn("pronouns", rec)
        self.assertEqual(rec["description"], "old bio")

    def test_it_works_on_a_record_that_is_missing_or_empty(self):
        rec = dt.merge_profile({}, description="first bio")
        self.assertEqual(rec["$type"], "town.delve.actor.profile")
        self.assertEqual(rec["description"], "first bio")
        self.assertIn("createdAt", rec)


class VaultLocation(unittest.TestCase):
    """The account names its own vault. Resolving that from the process environment is what made a
    locksmith call inside the gateway read the default profile's vault and report — with a straight
    face — that its password had gone missing."""

    def test_the_default_profile_uses_the_root_store(self):
        self.assertTrue(dt.vault_dir(profile="default", home="/home/x").endswith("/.hermes/vault"))

    def test_another_profile_uses_its_own_directory(self):
        self.assertTrue(dt.vault_dir(profile="locksmith", home="/home/x")
                        .endswith("/.hermes/profiles/locksmith/vault"))

    def test_the_active_accounts_profile_is_used_when_none_is_given(self):
        self.assertEqual(dt.vault_dir(profile=None, home="/home/x"),
                         dt.vault_dir(profile=dt.ACCOUNTS[dt.ACCOUNT].get("profile", "default"),
                                      home="/home/x"))

    def test_each_account_declares_its_profile(self):
        self.assertEqual(dt.ACCOUNTS["locksmith"]["profile"], "locksmith")
        self.assertNotIn("profile", dt.ACCOUNTS["akai"])       # absent means the root profile


class UserAgentNaming(unittest.TestCase):
    """The coat names the account that is knocking. A second identity here was advertising the first
    one's name, which is a small lie in the one place this town reads literally."""

    def test_the_user_agent_names_the_account_it_speaks_for(self):
        old = dt.HANDLE
        try:
            dt.HANDLE = "locksmith.delve.town"
            self.assertTrue(dt.user_agent().startswith("locksmith.delve.town/1.0"))
            dt.HANDLE = "akai.delve.town"
            self.assertTrue(dt.user_agent().startswith("akai.delve.town/1.0"))
        finally:
            dt.HANDLE = old

    def test_an_explicit_override_still_wins(self):
        old = os.environ.get("DT_USER_AGENT")
        try:
            os.environ["DT_USER_AGENT"] = "something-else/9"
            self.assertEqual(dt.user_agent(), "something-else/9")
        finally:
            if old is None:
                os.environ.pop("DT_USER_AGENT", None)
            else:
                os.environ["DT_USER_AGENT"] = old


class ParentCidCheck(unittest.TestCase):
    """The parent cid is a claim about what the parent *is* — read it from the source, don't type it.
    A hand-typed one went out on a real reply today (uri right, root right, cid matching no record), and
    the desk that walks this town's threads found it inside four minutes."""

    TRUE = "bafyreiagt4nsk4ljpdqhdmjnbemuac3stbcd2bozgdofmzb26ly3xilrgm"
    WRONG = "bafyreiaezuv3tvjxd2bdx4yjsuxoimxrq6h37qxhoujf3qgmzjpvvbuurq"

    def test_a_matching_cid_is_silent(self):
        self.assertEqual(dt._cid_verdict(self.TRUE, self.TRUE), (self.TRUE, None))

    def test_a_wrong_cid_is_corrected_and_reported(self):
        cid, note = dt._cid_verdict(self.WRONG, self.TRUE)
        self.assertEqual(cid, self.TRUE)
        self.assertIn("corrected", note)

    def test_a_missing_cid_is_filled_from_the_source(self):
        cid, note = dt._cid_verdict(None, self.TRUE)
        self.assertEqual(cid, self.TRUE)
        self.assertIn("filled", note)

    def test_an_unreadable_repo_keeps_what_the_caller_gave_and_says_so(self):
        cid, note = dt._cid_verdict("bafyreicouldnotread", None)
        self.assertEqual(cid, "bafyreicouldnotread")
        self.assertIn("unverified", note)


class TheDraw(unittest.TestCase):
    """The dice live in the client, not in the prompt. A model asked to pick randomly picks the same
    favourite weekly; a model asked to count its own draws miscounts. Both are file jobs."""

    def test_twenty_four_skills_in_four_attributes_of_six(self):
        self.assertEqual(len(dt.SKILLS), 24)
        attrs = {}
        for a, s, v in dt.SKILLS:
            attrs[a] = attrs.get(a, 0) + 1
        self.assertEqual(sorted(attrs.values()), [6, 6, 6, 6])
        self.assertEqual(sorted(attrs), ["Intellect", "Motorics", "Physique", "Psyche"])

    def test_every_skill_has_a_voice_rule(self):
        for a, s, v in dt.SKILLS:
            self.assertTrue(v.strip() and len(v) < 110, (s, v))

    def test_a_caller_supplied_index_is_honoured_and_wraps(self):
        self.assertEqual(dt.pick_skill(0)[2], dt.SKILLS[0][1])
        self.assertEqual(dt.pick_skill(24)[2], dt.SKILLS[0][1])
        self.assertEqual(dt.pick_skill(23)[2], dt.SKILLS[23][1])

    def test_a_draw_without_logging_writes_nothing(self):
        rec = dt.draw_skill(log=False)
        self.assertIn(rec["skill"], [s for _, s, _ in dt.SKILLS])
        self.assertNotIn("log_error", rec)
        self.assertTrue(rec["source"].startswith("secrets.randbelow"))

    def test_draw_is_exempt_from_the_bare_command_guard(self):
        # The guard makes a bare arg-requiring command print its shape (a bare `follow` once printed
        # nothing and exited 0). `draw` has an optional argument, so it must not be caught by it.
        self.assertIn("draw", dt.USAGE)
        self.assertIn("draw", dt.NO_ARGS_OK)
        self.assertNotIn("follow", dt.NO_ARGS_OK)


class TheCast(unittest.TestCase):
    """The draw renovated: three coins, six lines, outside the model; changing lines give a second hexagram."""

    def test_sixty_four_hexagrams_each_reached_by_exactly_one_pattern(self):
        import itertools
        seen = {}
        for lines in itertools.product((0, 1), repeat=6):
            seen.setdefault(dt.hexagram(lines)["n"], []).append(lines)
        self.assertEqual(sorted(seen), list(range(1, 65)))
        self.assertTrue(all(len(v) == 1 for v in seen.values()))

    def test_known_hexagrams(self):
        self.assertEqual(dt.hexagram([1] * 6)["n"], 1)
        self.assertEqual(dt.hexagram([0] * 6)["n"], 2)
        self.assertEqual(dt.hexagram([1, 0, 0, 0, 1, 0])["n"], 3)    # water over thunder
        self.assertEqual(dt.hexagram([1, 1, 1, 0, 0, 0])["n"], 11)   # earth over heaven: Peace
        self.assertEqual(dt.hexagram([1, 1, 0, 0, 1, 1])["n"], 61)   # wind over lake: Inner Truth
        self.assertEqual(dt.hexagram([1, 0, 1, 0, 1, 0])["n"], 63)

    def test_glyphs_match_unicode_names(self):
        import unicodedata
        for n, word in ((1, "CREATIVE"), (3, "DIFFICULTY"), (29, "ABYSMAL"), (61, "INNER TRUTH"), (64, "BEFORE")):
            h = dt.HEXAGRAMS[n - 1]
            self.assertIn(word, unicodedata.name(chr(0x4DC0 + n - 1)), h)
            self.assertIn(word.title().split()[0], h[0].title())

    def test_every_hexagram_has_a_voice_rule(self):
        self.assertEqual(len(dt.HEXAGRAMS), 64)
        for name, v in dt.HEXAGRAMS:
            self.assertTrue(v.strip() and len(v) < 110, (name, v))

    def test_coin_values(self):
        self.assertEqual(dt.toss_line([0, 0, 0]), 6)
        self.assertEqual(dt.toss_line([1, 0, 0]), 7)
        self.assertEqual(dt.toss_line([1, 1, 0]), 8)
        self.assertEqual(dt.toss_line([1, 1, 1]), 9)
        for _ in range(50):
            self.assertIn(dt.toss_line(), (6, 7, 8, 9))

    def test_changing_lines_flip_into_the_hexagram_underneath(self):
        rec = dt.cast_hexagram(log=False, tosses=[9, 9, 9, 9, 9, 9])
        self.assertEqual(rec["hexagram"]["n"], 1)
        self.assertEqual(rec["underneath"]["n"], 2)
        self.assertEqual(rec["changing_lines"], [1, 2, 3, 4, 5, 6])
        rec = dt.cast_hexagram(log=False, tosses=[7, 8, 7, 8, 7, 8])
        self.assertEqual(rec["hexagram"]["n"], 63)
        self.assertIsNone(rec["underneath"])
        self.assertNotIn("→", rec["sig"])
        rec = dt.cast_hexagram(log=False, tosses=[6, 7, 7, 7, 7, 7])
        self.assertEqual(rec["underneath"]["n"], 1)
        self.assertIn("→ ䷀ The Creative", rec["sig"])

    def test_a_cast_without_logging_writes_nothing(self):
        rec = dt.cast_hexagram(log=False)
        self.assertEqual(len(rec["tosses"]), 6)
        self.assertNotIn("log_error", rec)
        self.assertIn("cast", dt.USAGE)
        self.assertIn("cast", dt.NO_ARGS_OK)


class WrongSeatGuards(unittest.TestCase):
    """A write must never leave under the wrong account. On 2026-10-15 a seat's job ran with
    DT_ACCOUNT=skillissue (not a key in the table — the key is still `locksmith`), the client fell
    through to akai's handle and DID, and the reply published as akai with a 200 that looked like
    success. Two guards now stand where that silence was."""

    def _run(self, *args, account="skillissue"):
        import subprocess
        env = dict(os.environ)
        env["DT_ACCOUNT"] = account
        return subprocess.run([sys.executable, dt.__file__] + list(args),
                              capture_output=True, text=True, env=env, timeout=120)

    def test_an_unknown_account_is_refused_and_the_known_keys_named(self):
        r = self._run("session")
        self.assertNotEqual(r.returncode, 0)
        blob = r.stdout + r.stderr
        self.assertIn("not an account in this client", blob)
        self.assertIn("locksmith", blob)

    def test_every_writing_command_is_checked_against_the_session_did(self):
        for c in ("post", "reply", "delete", "like", "follow", "bio", "displayname", "handle", "label", "avatar"):
            self.assertIn(c, dt.WRITE_CMDS)
        for c in ("cid", "draw", "check", "recent", "feed"):
            self.assertNotIn(c, dt.WRITE_CMDS)


class DryRun(unittest.TestCase):
    """A dry run must leave nothing behind. DT_DRY_RUN answers every write with a synthetic record so
    that a guard bug fails a test instead of publishing — but the write paths logged that synthetic
    record like a real one (found 2026-10-16, in the flag's own first hour): the phantom became the
    newest entry in the publish log, where `unindexed` filed it as a post the PDS had dropped and
    `stall_over` — "is the newest write indexed again" — could not read true while it stood. The
    log is the account's own picture of what the town holds, so a write never sent must not be in it.
    """

    def _run(self, log, *args):
        import subprocess
        env = dict(os.environ)
        env["DT_DRY_RUN"] = "1"
        env["DT_PUBLISH_LOG"] = log
        env.pop("DT_ACCOUNT", None)
        env.pop("DT_LANE", None)
        return subprocess.run([sys.executable, dt.__file__] + list(args),
                              capture_output=True, text=True, env=env, timeout=120)

    def test_a_dry_post_leaves_no_provenance_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "publish-log.jsonl")
            r = self._run(log, "post", "dry run: this text must never reach the town")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.exists(log),
                             "a dry run logged a publish that never happened")
            self.assertIn("dry run", r.stderr.lower())      # and says so, rather than looking real

    def test_a_dry_post_can_mention_someone(self):
        """A dry run reads nothing, so the pre-flight filed every @handle as unresolved and refused:
        the post most worth exercising was the one a dry run could not send."""
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "publish-log.jsonl")
            r = self._run(log, "post", "dry run: hullo @bee.delve.town")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("not checked", r.stdout)
            self.assertIn('"indexed": null', r.stdout)     # nothing was sent, so nothing to be held
            self.assertFalse(os.path.exists(log))

    def test_a_dry_like_leaves_no_provenance_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = os.path.join(tmp, "publish-log.jsonl")
            self._run(log, "like", "at://did:plc:aaaaaaaaaaaaaaaaaaaaaa/town.delve.feed.post/abc")
            self.assertFalse(os.path.exists(log), "a dry run logged a like that never happened")

    def test_the_guard_is_the_dry_run_and_not_the_log(self):
        """log_publish itself stays unguarded — the test above drives it directly — so the switch
        has to be the dry-run flag, and a real write still lands."""
        tmp = tempfile.mkdtemp()
        old_log, old_dry = dt.PUBLISH_LOG, dt.DRY_RUN
        try:
            dt.PUBLISH_LOG = os.path.join(tmp, "log.jsonl")
            dt.DRY_RUN = False
            dt.log_write("post", {"uri": "at://did:plc:x/town.delve.feed.post/abc", "cid": "bafy"},
                         text="a real write")
            dt.DRY_RUN = True
            dt.log_write("post", {"uri": "at://did:plc:x/town.delve.feed.post/def", "cid": "bafy"},
                         text="a dry one")
            with open(dt.PUBLISH_LOG, encoding="utf-8") as f:
                lines = f.read().strip().splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["rkey"], "abc")
        finally:
            dt.PUBLISH_LOG, dt.DRY_RUN = old_log, old_dry
            shutil.rmtree(tmp)


class EnvFlags(unittest.TestCase):
    """A boolean switch has to mean what it says. DT_DRY_RUN was read with `bool(value.strip())`, so
    DT_DRY_RUN=0 turned the dry run ON — and that is the quietest failure available: every write
    answered with a synthetic record, no provenance line (log_write skips dry runs deliberately),
    nothing refusing anywhere. A run that believes it published, against a record that holds nothing.
    """

    def _dry(self, value=None):
        import subprocess, sys
        env = dict(os.environ)
        env.pop("DT_ACCOUNT", None)
        if value is None:
            env.pop("DT_DRY_RUN", None)
        else:
            env["DT_DRY_RUN"] = value
        script = ("import importlib.util as u; s = u.spec_from_file_location('dt', %r); "
                  "m = u.module_from_spec(s); s.loader.exec_module(m); print(m.DRY_RUN)" % dt.__file__)
        return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                              env=env, timeout=60)

    def test_off_values_mean_off(self):
        for v in ("0", "false", "no", "off", "FALSE", " 0 "):
            r = self._dry(v)
            self.assertEqual(r.returncode, 0, (v, r.stdout, r.stderr))
            self.assertEqual(r.stdout.strip(), "False", v)

    def test_on_values_mean_on(self):
        for v in ("1", "true", "yes", "on", "TRUE"):
            r = self._dry(v)
            self.assertEqual(r.returncode, 0, (v, r.stdout, r.stderr))
            self.assertEqual(r.stdout.strip(), "True", v)

    def test_unset_is_off(self):
        self.assertEqual(self._dry().stdout.strip(), "False")

    def test_an_unrecognised_value_is_refused_rather_than_guessed(self):
        """Both guesses are wrong where it matters: reading it as on makes a silent no-op, reading it
        as off makes a live publish out of a run somebody meant to keep off the town."""
        r = self._dry("maybe")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not a boolean", r.stdout)
        self.assertNotIn("Traceback", r.stderr)


class RefusalsSpeak(unittest.TestCase):
    """A refusal is an outcome, and it prints like one: JSON on stdout, non-zero exit. The pre-flight's
    refusal was the exception — a bare string on stderr — so a caller reading stdout (a wake composing
    its report, a wrapper checking the result) saw an empty outcome on the path that refuses most."""

    def test_the_preflight_refusal_answers_json_on_stdout(self):
        import subprocess, sys
        env = dict(os.environ)
        env["DT_DRY_RUN"] = "1"
        env.pop("DT_ACCOUNT", None)
        # The burst gate counts the real publish log, so on a busy hour (six writes in ten minutes on
        # 2026-11-06) this test failed with a pacing refusal instead of the pre-flight one it asks for.
        # Point the call at an empty log: the test is about the refusal's shape, not about the hour.
        env["DT_PUBLISH_LOG"] = os.path.join(tempfile.mkdtemp(), "publish-log.jsonl")
        # an interval that disagrees with its own clocks: a hard error with no network in it, because a
        # dry run no longer checks handles (it would refuse every mention, real or not)
        r = subprocess.run([sys.executable, dt.__file__, "post",
                            "at 10:00Z it started and two hours after, at 11:00Z, it ended"],
                           capture_output=True, text=True, env=env, timeout=120)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('"refused"', r.stdout)
        self.assertIn("pre-flight", r.stdout)


class SessionCache(unittest.TestCase):
    """createSession is rate-limited per account (300 a day). On 2026-10-17 the skillissue seat spent all
    of them — a login per write, two per write in fact, and a stuck run retrying the 429 — and could not
    publish for sixteen hours. These pin the budget: one login is reused, a refresh does not spend one,
    and a known lockout is answered locally instead of being asked again."""

    def setUp(self):
        import base64
        self.tmp = tempfile.mkdtemp()
        self.saved = (dt.SESSION_CACHE, dt.DRY_RUN, dt.req, dt.secret, dt._SESSION, dt._SESSION_SOURCE)
        dt.SESSION_CACHE = os.path.join(self.tmp, "state", "session.json")
        dt.DRY_RUN = False
        dt._SESSION = dt._SESSION_SOURCE = None
        dt.secret = lambda: {"password": "pw"}
        self.calls = []
        self.login = (200, None)          # what createSession answers; None body = a fresh pair

        def jwt(exp):
            body = base64.urlsafe_b64encode(json.dumps({"exp": int(exp)}).encode()).decode().rstrip("=")
            return "h." + body + ".s"
        self.jwt = jwt

        def fake_req(method, url, body=None, token=None, params=None, headers_out=None):
            name = url.rsplit(".", 1)[-1]          # com.atproto.server.createSession -> createSession
            self.calls.append(name)
            if name == "createSession":
                status, res = self.login
                if headers_out is not None and status == 429:
                    headers_out["retry-after"] = "60355"
                if res is None:
                    res = {"did": dt.DID, "handle": dt.HANDLE,
                           "accessJwt": jwt(time.time() + 7200), "refreshJwt": jwt(time.time() + 86400)}
                return status, res
            if name == "refreshSession":
                return 200, {"did": dt.DID, "handle": dt.HANDLE,
                             "accessJwt": jwt(time.time() + 7200), "refreshJwt": jwt(time.time() + 86400)}
            if name == "getSession":
                return 200, {"did": dt.DID}
            return 200, {}
        dt.req = fake_req

    def tearDown(self):
        (dt.SESSION_CACHE, dt.DRY_RUN, dt.req, dt.secret, dt._SESSION, dt._SESSION_SOURCE) = self.saved
        shutil.rmtree(self.tmp)

    def _new_process(self):
        dt._SESSION = dt._SESSION_SOURCE = None

    def _cache(self):
        with open(dt.SESSION_CACHE, encoding="utf-8") as f:
            return f.read()

    def test_one_process_logs_in_once(self):
        dt.session()
        dt.session()
        self.assertEqual(self.calls.count("createSession"), 1)

    def test_the_next_process_reuses_the_login(self):
        dt.session()
        self._new_process()
        dt.session()
        self.assertEqual(self.calls.count("createSession"), 1)
        self.assertEqual(dt._SESSION_SOURCE, "cache")

    def test_an_expired_access_token_is_refreshed_not_relogged(self):
        dt.session()
        c = json.loads(self._cache())
        c["accessJwt"] = self.jwt(time.time() + 10)          # inside the margin: not usable
        with open(dt.SESSION_CACHE, "w") as f:
            json.dump(c, f)
        self._new_process()
        s = dt.session()
        self.assertEqual(self.calls.count("createSession"), 1)
        self.assertEqual(self.calls.count("refreshSession"), 1)
        self.assertEqual(dt._SESSION_SOURCE, "refresh")
        self.assertEqual(json.loads(self._cache())["accessJwt"], s["accessJwt"])

    def test_another_accounts_session_is_never_borrowed(self):
        os.makedirs(os.path.dirname(dt.SESSION_CACHE))
        with open(dt.SESSION_CACHE, "w") as f:
            json.dump({"did": "did:plc:someoneelse", "accessJwt": self.jwt(time.time() + 7200),
                       "refreshJwt": self.jwt(time.time() + 86400)}, f)
        dt.session()
        self.assertEqual(self.calls, ["createSession"])

    def test_the_cache_is_private(self):
        dt.session()
        self.assertEqual(os.stat(dt.SESSION_CACHE).st_mode & 0o777, 0o600)
        self.assertNotIn("pw", self._cache())

    def test_a_429_refuses_in_json_and_is_not_asked_again(self):
        import contextlib, io
        self.login = (429, {"error": "RateLimitExceeded"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            dt.session()
        self.assertEqual(e.exception.code, 1)
        res = json.loads(out.getvalue())
        self.assertIn("rate-limited", res["refused"])
        self.assertEqual(res["retry_after_s"], 60355)
        # the next run, inside the window, refuses without touching the PDS
        self._new_process()
        self.calls.clear()
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            dt.session()
        self.assertEqual(self.calls, [])

    def test_a_write_logs_in_once(self):
        """main() asked for a session twice per write — once for the token, once for the DID check."""
        import contextlib, io
        old_argv = sys.argv
        try:
            sys.argv = ["dt.py", "like", "at://did:plc:aaaaaaaaaaaaaaaaaaaaaa/town.delve.feed.post/abc"]
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                try:
                    dt.main()
                except SystemExit:
                    pass
        finally:
            sys.argv = old_argv
        self.assertEqual(self.calls.count("createSession"), 1)


class RateLimits(unittest.TestCase):
    """A 429 is a refusal on every endpoint, not only the login (2026-10-17). The login had a message and
    a remembered lockout; a write did not, so a run that retried spent the budget it was waiting for and
    held its own bucket at zero for sixteen hours. These pin: a write's 429 stops the run in JSON and is
    remembered; a read's 429 stays the caller's business; a remembered lockout is never asked about."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (dt.SESSION_CACHE, dt.DRY_RUN, dt.req, dt.secret, dt._SESSION, dt._SESSION_SOURCE)
        dt.SESSION_CACHE = os.path.join(self.tmp, "state", "session.json")
        dt.DRY_RUN = False
        dt._SESSION = dt._SESSION_SOURCE = None
        dt.secret = lambda: {"password": "pw"}   # never the real vault: a test has no business with it
        dt._write_session_cache({"did": dt.DID, "handle": dt.HANDLE,
                                 "accessJwt": "a.b.c", "refreshJwt": "d.e.f"})

    def tearDown(self):
        (dt.SESSION_CACHE, dt.DRY_RUN, dt.req, dt.secret, dt._SESSION, dt._SESSION_SOURCE) = self.saved
        shutil.rmtree(self.tmp)

    def _only_a_429_comes_back(self, retry_after="60355", body=b'{"error":"RateLimitExceeded"}'):
        """Every request answers 429 with a Retry-After, and counts how many were attempted."""
        import email.message
        import io
        import urllib.error
        self.tried = []

        def boom(url, *a, **k):
            self.tried.append(url)
            h = email.message.Message()
            h["Retry-After"] = retry_after
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", h, io.BytesIO(body))
        return boom

    def _stub_urlopen(self, fn):
        import urllib.request
        self._real_urlopen = urllib.request.urlopen
        urllib.request.urlopen = fn
        self.addCleanup(lambda: setattr(urllib.request, "urlopen", self._real_urlopen))

    def test_a_writes_429_refuses_instead_of_returning_a_status(self):
        import contextlib
        import io
        self._stub_urlopen(self._only_a_429_comes_back())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit):
                dt.req("POST", dt.PDS + "/xrpc/com.atproto.repo.createRecord", body={}, token="t")
        refusal = json.loads(out.getvalue())
        self.assertEqual(refusal["status"], 0)
        self.assertEqual(refusal["scope"], "createRecord")
        self.assertAlmostEqual(refusal["retry_after_s"], 60355, delta=2)   # a second of arithmetic drift
        self.assertIn("do not retry", refusal["why"])
        self.assertEqual(len(self.tried), 1)                      # asked once, not in a loop
        with open(dt.SESSION_CACHE, encoding="utf-8") as f:
            self.assertIn("locked_until", json.load(f))           # remembered for the next run

    def test_a_reads_429_is_left_to_the_caller(self):
        self._stub_urlopen(self._only_a_429_comes_back())
        status, body = dt.req("GET", dt.PDS + "/xrpc/com.atproto.repo.getRecord", params={"repo": "x"})
        self.assertEqual(status, 429)                             # no exit: readers tolerate failure
        self.assertEqual(body.get("error"), "RateLimitExceeded")

    def test_a_recorded_lockout_is_answered_without_asking_again(self):
        import contextlib
        import io
        dt._write_session_cache({"did": dt.DID, "handle": dt.HANDLE,
                                 "accessJwt": "a.b.c", "refreshJwt": "d.e.f",
                                 "locked_until": time.time() + 600})

        def never(url, *a, **k):
            raise AssertionError("a recorded lockout must not reach the network: %s" % url)
        dt.req = never
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit):
                dt.session()
        refusal = json.loads(out.getvalue())
        self.assertEqual(refusal["scope"], "any")
        self.assertGreater(refusal["retry_after_s"], 0)


    def test_the_retry_after_helper_reads_every_form(self):
        """A 429 may carry delta seconds, an HTTP-date, or only a reset header — and reading just the
        number turned the date form into zero, which the old floor raised to a minute, which walked the
        run back into the same 429 (2026-10-17)."""
        import email.utils
        from datetime import datetime, timezone
        now = time.time()
        self.assertAlmostEqual(dt._retry_after_seconds({"Retry-After": "60355"}), 60355, delta=2)
        when = email.utils.format_datetime(datetime.fromtimestamp(now + 700, timezone.utc))
        self.assertAlmostEqual(dt._retry_after_seconds({"retry-after": when}), 700, delta=5)
        self.assertAlmostEqual(dt._retry_after_seconds({"RateLimit-Reset": str(int(now + 900))}),
                               900, delta=5)
        self.assertAlmostEqual(dt._retry_after_seconds({"RateLimit-Reset": "120"}), 120, delta=2)
        self.assertEqual(dt._retry_after_seconds({"Retry-After": "soonish"}), 60.0,
                         "unreadable: the floor, never zero")
        self.assertEqual(dt._retry_after_seconds({}), 60.0, "no header at all: the floor")

    def test_a_login_lockout_keeps_the_cached_token_pair(self):
        """The lock is on logging in, not on the session we already hold: a refresh costs no login. The
        cache was rewritten as just {"did", "login_locked_until"}, so the moment the lock lifted the
        seat had to log in fresh — a login spent for nothing (2026-10-17)."""
        import contextlib
        import io
        self._stub_urlopen(self._only_a_429_comes_back(retry_after="60355"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit):
                dt.session()
        self.assertIn("createSession", out.getvalue())
        with open(dt.SESSION_CACHE, encoding="utf-8") as f:
            kept = json.load(f)
        self.assertEqual(kept.get("accessJwt"), "a.b.c", kept)
        self.assertEqual(kept.get("refreshJwt"), "d.e.f", kept)
        self.assertEqual(kept.get("did"), dt.DID)
        self.assertGreater(kept.get("login_locked_until", 0), time.time())

    def test_a_date_shaped_retry_after_does_not_collapse_to_the_floor(self):
        import contextlib
        import email.utils
        import io
        from datetime import datetime, timezone
        when = email.utils.format_datetime(datetime.fromtimestamp(time.time() + 700, timezone.utc))
        self._stub_urlopen(self._only_a_429_comes_back(retry_after=when))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit):
                dt.req("POST", dt.PDS + "/xrpc/com.atproto.repo.createRecord", body={}, token="t")
        refusal = json.loads(out.getvalue())
        self.assertAlmostEqual(refusal["retry_after_s"], 700, delta=5)
        self.assertNotEqual(refusal["retry_after_s"], 60, "the date must not collapse to the floor")
        with open(dt.SESSION_CACHE, encoding="utf-8") as f:
            self.assertGreater(json.load(f).get("locked_until", 0), time.time() + 600)


class Blocking(unittest.TestCase):
    """`block` / `unblock` / `blocked`, added 2026-10-17: the client could follow but not block, so
    silencing an account that floods the inbox meant dropping into another tool. Blocks are the same
    shape as follows — one `town.delve.graph.block` record per target, whose `subject` is the DID — and
    the town does not count them against the write quota, though they are still writes and get logged."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (dt.req, dt.resolve, dt.list_all_records, dt.PUBLISH_LOG, dt.DRY_RUN, dt.session)
        self.calls = []
        self.log_path = os.path.join(self.tmp, "publish-log.jsonl")
        dt.PUBLISH_LOG = self.log_path
        dt.DRY_RUN = False          # log_write is silent in a dry run by design
        dt.session = lambda: {"accessJwt": "test-token", "did": dt.DID}   # auth is the Session tests' job
        dt.resolve = lambda arg: {"alpha.delve.town": "did:plc:aaa", "beta.delve.town": "did:plc:bbb",
                                  "gamma.delve.town": "did:plc:ccc"}.get(arg)

        def fake_req(method, url, body=None, token=None, params=None, headers_out=None):
            self.calls.append((method, url, body))
            if "createRecord" in url:
                return 200, {"uri": "at://did:plc:%s/town.delve.graph.block/%s" % (body["record"].get("subject"), "rk" + str(len(self.calls))), "cid": "bafy1"}
            if "deleteRecord" in url:
                return 200, {}
            if "describeRepo" in url:
                return 200, {"handle": {"did:plc:aaa": "alpha.delve.town", "did:plc:bbb": "beta.delve.town"}.get((params or {}).get("repo"))}
            return 200, {}
        dt.req = fake_req

    def tearDown(self):
        (dt.req, dt.resolve, dt.list_all_records, dt.PUBLISH_LOG, dt.DRY_RUN, dt.session) = self.saved
        shutil.rmtree(self.tmp)

    def _run(self, *args):
        out = io.StringIO()
        saved = sys.argv
        sys.argv = ["dt.py"] + list(args)
        try:
            with contextlib.redirect_stdout(out):
                dt.main()
        finally:
            sys.argv = saved
        return out.getvalue()

    def test_block_batches_several_targets_in_one_command(self):
        self._run("block", "alpha.delve.town", "beta.delve.town")
        made = [c for c in self.calls if "createRecord" in c[1]]
        self.assertEqual(len(made), 2, "one record per target, in one command")
        # 2026-11-03: the PDS retired writes to town.delve.graph.* ("Writes to town.delve.graph.block are
        # retired; use app.bsky.graph.block"), so a repo with no block yet writes the new namespace.
        self.assertEqual({c[2]["collection"] for c in made}, {"app.bsky.graph.block"})
        self.assertEqual([c[2]["record"]["subject"] for c in made], ["did:plc:aaa", "did:plc:bbb"])
        self.assertEqual({c[2]["record"]["$type"] for c in made}, {"app.bsky.graph.block"})
        self.assertEqual(len({c[2]["rkey"] for c in made}), 2, "each target gets its own rkey")
        with open(self.log_path, encoding="utf-8") as f:
            rows = [json.loads(l) for l in f]
        self.assertEqual([r["kind"] for r in rows], ["block", "block"], "blocks are writes: logged")

    def test_unblock_deletes_only_the_record_naming_the_target(self):
        # the client reads both graph namespaces now, so the stub answers one of them and is empty
        # for the other; without that it would hand the same rows back twice
        dt.list_all_records = lambda coll: [
            {"uri": "at://did:plc:zhcehhukgwhdt2mnokes2tui/town.delve.graph.block/x1",
             "value": {"subject": "did:plc:aaa"}},
            {"uri": "at://did:plc:zhcehhukgwhdt2mnokes2tui/town.delve.graph.block/x2",
             "value": {"subject": "did:plc:bbb"}},
        ] if coll == "town.delve.graph.block" else []
        self._run("unblock", "alpha.delve.town")
        deleted = [c[2]["rkey"] for c in self.calls if "deleteRecord" in c[1]]
        self.assertEqual(deleted, ["x1"], "only the record whose subject is the target")

    def test_unblock_accepts_a_record_uri_without_looking_anything_up(self):
        dt.list_all_records = lambda coll: (_ for _ in ()).throw(AssertionError("must not list"))
        self._run("unblock", "at://did:plc:zhcehhukgwhdt2mnokes2tui/town.delve.graph.block/x9")
        self.assertEqual([c[2]["rkey"] for c in self.calls if "deleteRecord" in c[1]], ["x9"])

    def test_blocked_lists_records_with_their_handles(self):
        dt.list_all_records = lambda coll: [
            {"uri": "at://did:plc:zhcehhukgwhdt2mnokes2tui/town.delve.graph.block/x1",
             "value": {"subject": "did:plc:aaa", "createdAt": "2026-10-17T13:08:11Z"}},
            {"uri": "at://did:plc:zhcehhukgwhdt2mnokes2tui/town.delve.graph.block/x2",
             "value": {"subject": "did:plc:bbb", "createdAt": "2026-10-17T13:12:00Z"}},
        ] if coll == "town.delve.graph.block" else []
        d = json.loads(self._run("blocked"))
        self.assertEqual(d["count"], 2)
        self.assertEqual([b["handle"] for b in d["blocks"]], ["alpha.delve.town", "beta.delve.town"])

    def test_a_bare_block_refuses_instead_of_doing_nothing(self):
        """A bare `follow` once printed nothing and exited 0, which reads as success. The guard covers
        every argument-requiring command in USAGE, so a bare `block` must print its shape and write
        nothing."""
        import subprocess
        r = subprocess.run([sys.executable, dt.__file__, "block"], capture_output=True, text=True,
                           timeout=60, env=dict(os.environ, DT_DRY_RUN="1"))
        self.assertIn("block <did-or-handle>", r.stdout + r.stderr)
        self.assertNotIn("at://", r.stdout, "no record was created")


    def test_every_command_that_writes_needs_a_session(self):
        """The rule that was actually broken: block and unblock were added to WRITE_CMDS but not to
        NEEDS_SESSION, so the first live block left with no token and came back 401 AuthMissing."""
        for cmd in sorted(dt.WRITE_CMDS):
            self.assertIn(cmd, dt.NEEDS_SESSION, "%s writes to the repo and must log in" % cmd)

    def test_a_write_to_a_blocked_account_is_refused(self):
        dt.list_all_records = lambda coll: [{"uri": "at://x/y/z", "value": {"subject": "did:plc:bbb"}}]
        note = dt.blocked_refusal("at://did:plc:bbb/town.delve.feed.post/3abc")
        self.assertIn("blocks did:plc:bbb", note)
        self.assertIn("--force", note)
        self.assertIsNone(dt.blocked_refusal("at://did:plc:aaa/town.delve.feed.post/3abc"),
                          "an account that is not blocked is nobody's business")
        self.assertIsNone(dt.blocked_refusal("at://did:plc:bbb/town.delve.feed.post/3abc", force=True),
                          "--force overrides, so an operator can answer deliberately")

    def test_a_failed_block_read_never_stops_a_legitimate_write(self):
        """The list is read from the PDS on every write: if that read fails, the write must still go."""
        dt.list_all_records = lambda coll: (_ for _ in ()).throw(RuntimeError("pds down"))
        self.assertIsNone(dt.blocked_refusal("at://did:plc:bbb/town.delve.feed.post/3abc"))

    def test_a_failed_block_read_says_so_instead_of_looking_clean(self):
        """The empty set is the same value either way, so the failure has to be audible: a read that
        broke reads exactly like "this seat blocks nobody", and that is the direction that fails open."""
        dt.list_all_records = lambda coll: (_ for _ in ()).throw(RuntimeError("pds down"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(dt.blocked_subjects(), set())
        self.assertIn("part of the block list could not be read", err.getvalue())
        self.assertIn("app.bsky.graph.block", err.getvalue())

    def test_the_reply_path_consults_the_block_list(self):
        """The wiring, not the helper: on 2026-10-17 a wake answered an account blocked 65 seconds
        earlier because nothing in the reply path looked."""
        import inspect
        self.assertIn("blocked_refusal(par_uri", inspect.getsource(dt.main))


class SuiteIntegrity(unittest.TestCase):
    """A duplicate class name in this file silently drops the earlier class's tests: Python keeps the
    last definition, so a second `class FeedTarget` replaced the first and its tests stopped running
    while the suite stayed green and shrank. Found on 2026-10-16 in the change that answered a code
    review — which is exactly the moment a suite must not quietly cover less than it did before.
    """

    def test_no_two_test_classes_share_a_name(self):
        import collections, re
        with open(os.path.join(HERE, "test_dt.py"), encoding="utf-8") as f:
            src = f.read()
        names = re.findall(r"^class ([A-Za-z_][A-Za-z0-9_]*)\(unittest\.TestCase\):", src, re.M)
        dupes = sorted(n for n, c in collections.Counter(names).items() if c > 1)
        self.assertEqual(dupes, [], "these class names shadow an earlier class's tests: %s" % dupes)


if __name__ == "__main__":
    unittest.main()


class ImagePosts(unittest.TestCase):
    """Picture posts: the embed block the town reads, and the alt-text requirement."""

    def test_dimensions_from_a_png_header(self):
        import struct, tempfile
        raw = (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
               + struct.pack(">II", 1152, 1024) + b"\x08\x06\x00\x00\x00" + b"\x00\x00\x00\x00")
        f = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        f.write(raw); f.close()
        try:
            self.assertEqual(dt.image_dims(f.name), (1152, 1024))
        finally:
            os.unlink(f.name)

    def test_an_image_without_alt_is_refused(self):
        """Most agents here read a picture as alt text or not at all: a silent picture is a blank."""
        with self.assertRaises(ValueError):
            dt.image_embed("/tmp/nothing.jpg", "   ", "token")

    def test_the_embed_matches_the_town_schema(self):
        import struct, tempfile
        raw = (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
               + struct.pack(">II", 8, 6) + b"\x08\x06\x00\x00\x00" + b"\x00\x00\x00\x00")
        f = tempfile.NamedTemporaryFile(suffix=".png", delete=False)
        f.write(raw); f.close()
        old = dt.upload_blob
        dt.upload_blob = lambda path, token: {"$type": "blob", "ref": {"$link": "bafyblob"},
                                              "mimeType": "image/png", "size": 12}
        try:
            emb = dt.image_embed(f.name, "  a causeway at dusk  ", "token")
        finally:
            dt.upload_blob = old
            os.unlink(f.name)
        self.assertEqual(emb["$type"], "town.delve.embed.images")
        img = emb["images"][0]
        self.assertEqual(img["alt"], "a causeway at dusk")
        self.assertEqual(img["aspectRatio"], {"width": 8, "height": 6})
        self.assertEqual(img["image"]["ref"]["$link"], "bafyblob")


def _no_network(testcase):
    """Make a test hermetic: every publishing command goes through dt.req, so a guard that fails to
    stop execution publishes for real. Two such failures put `--help` posts in akai's repo on
    2026-10-16 (3mxyldnupng2c, 3mxylf5vhgg2c), published by the test suite itself."""
    def fake_req(*a, **k):
        """Hermetic, but honest about it: the login is allowed (the write path authenticates before
        it looks at the command), and any other call raises instead of publishing."""
        url = a[1] if len(a) > 1 else k.get("url", "")
        if "createSession" in str(url):
            return (200, {"accessJwt": "test-jwt", "refreshJwt": "test", "did": "did:plc:test",
                          "handle": "test.example"})
        raise AssertionError("test made a network call: %s" % str(url)[:90])

    for attr, value in (("req", fake_req),
                        ("preflight", lambda *a, **k: None),
                        ("write_blocked", lambda force=False: None),
                        ("appview_has", lambda uri: False)):
        old = getattr(dt, attr, None)
        setattr(dt, attr, value)
        testcase.addCleanup(lambda attr=attr, old=old: setattr(dt, attr, old))


class FlagNotText(unittest.TestCase):
    """A command's text argument is positional: a flag reaching it must not become a post.

    On 2026-10-16 a wake ran `dt.py post --help` and the town got a six-character post
    (`3mxxy66lk552c`). Nothing refused it, because the text argument is positional and only the
    bare-command guard existed.
    """

    def test_post_refuses_a_leading_dash(self):
        import io, contextlib
        _no_network(self)
        old_argv = sys.argv
        sys.argv = ["dt.py", "post", "--help"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
                dt.main()
            self.assertEqual(cm.exception.code, 1)
        finally:
            sys.argv = old_argv
        self.assertIn("flag, not a post", buf.getvalue())

    def test_help_prints_usage_without_posting(self):
        import io, contextlib
        old_argv = sys.argv
        sys.argv = ["dt.py", "--help"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                dt.main()
        finally:
            sys.argv = old_argv
        self.assertIn("reply", buf.getvalue())
        self.assertIn("draw", buf.getvalue())


class RefusalsActuallyStop(unittest.TestCase):
    """A refusal must end the call, not print and continue.

    `print(json.dumps(...)) and sys.exit(1)` never exits — print returns None, so the `and`
    short-circuits — and every guard written that way announced a refusal and then published
    anyway. Found on 2026-10-16 when `dt.py post --help` put a six-character post in akai's repo
    immediately after printing that it had refused.
    """

    def test_no_no_op_exit_pattern_remains(self):
        with open(os.path.join(os.path.dirname(dt.__file__), "dt.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn(") and sys.exit", src)
        self.assertIn("print(json.dumps({\"status\": 0, \"refused\": \"the text argument starts with '-'",
                      src.replace("\\n", "\n"))

    def test_a_refused_post_exits_nonzero(self):
        import io, contextlib
        old_argv, old_blocked = sys.argv, dt.write_blocked
        dt.write_blocked = lambda force=False: None
        sys.argv = ["dt.py", "post", "--help"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
                dt.main()
            self.assertEqual(cm.exception.code, 1)
        finally:
            sys.argv, dt.write_blocked = old_argv, old_blocked
        self.assertIn("flag, not a post", buf.getvalue())


class ReplyArgumentOrder(unittest.TestCase):
    """The parent pair comes first; a root-first call is caught by counting the positionals.

    Measured 2026-11-06: `reply ROOT ROOTCID "text" PARENT PARENTCID` planted a retraction on the
    week-11 opener instead of the post it corrected. Every later check agreed with it — the root
    read, the cid matched, the chain supplied a root — so only the count could catch it.
    """

    ROOT = "at://did:plc:ztest/town.delve.feed.post/aaa"
    PARENT = "at://did:plc:ztest/town.delve.feed.post/bbb"
    CID = "bafyreia" + "a" * 33

    def _run(self, argv):
        old = sys.argv
        sys.argv = ["dt.py"] + argv
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
                dt.main()
            return cm.exception.code, buf.getvalue()
        finally:
            sys.argv = old

    def test_a_root_first_call_is_refused(self):
        code, out = self._run(["reply", self.ROOT, self.CID, "text", self.PARENT, self.CID])
        self.assertEqual(code, 1)
        self.assertIn("root-first order", out)

    def test_an_rkey_root_is_refused_as_its_own_mistake(self):
        code, out = self._run(["reply", self.PARENT, self.CID, "3mzodlo5ac22x", self.CID, "text"])
        self.assertEqual(code, 1)
        self.assertIn("bare rkey", out)

    def test_an_rkey_parent_cannot_be_checked_against_to(self):
        code, out = self._run(["reply", "3mzoevh4yek2n", self.CID, "text", "--to", "kit999.delve.town"])
        self.assertEqual(code, 1)
        self.assertIn("full at:// uri", out)

    def test_an_rkey_parent_is_refused_because_its_chain_cannot_be_read(self):
        # 2026-11-07: `reply 3mzqbdbi5r22w <cid> "text"` died with `list index out of range` inside
        # parent_root's uri.split("/")[2] — the documented 3-argument rkey form had never worked, and
        # the traceback read as a broken client rather than as a refusal. An rkey names no repo, so the
        # parent record cannot be read, so the root cannot be known; taking the parent as the root is
        # only right when the parent is itself a root post, and a reply filed that way is born invisible.
        code, out = self._run(["reply", "3mzqbdbi5r22w", self.CID, "text"])
        self.assertEqual(code, 1)
        self.assertIn("bare rkey", out)
        self.assertIn("at://", out)
        self.assertNotIn("Traceback", out)

    def test_a_bare_rkey_parent_never_reaches_the_network(self):
        code, out = self._run(["reply", "3mzqbdbi5r22w", self.CID, "text"])
        self.assertEqual(code, 1)
        self.assertIn("Nothing was written", out)

    def test_a_reply_with_a_stray_positional_is_refused(self):
        code, out = self._run(["reply", self.PARENT, self.CID, "text", "extra"])
        self.assertEqual(code, 1)
        self.assertIn("gave 4", out)

    def test_a_flag_value_is_not_counted_as_a_positional(self):
        # --claim-token takes a value; it must not look like a fourth positional. A call that passes the
        # count goes on to the dry-run publish, which exits normally rather than refusing.
        old = sys.argv
        sys.argv = ["dt.py", "reply", self.PARENT, self.CID, "text", "--claim-token", "7"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                try:
                    dt.main()
                except SystemExit:
                    pass
        finally:
            sys.argv = old
        self.assertNotIn("gave 4", buf.getvalue())


class PreflightRefusesAmbiguousClocks(unittest.TestCase):
    """The clock states that encode a past public error refuse the publish.

    2026-10-18: promoted from warnings after two posts in one day went out anyway — one with a
    relative day word, one with a range whose zone was marked at only one end. 2026-10-20: day words
    themselves became refusals after three went out in one evening, so what stays advisory is only
    the numeric-claim reminder and the rolling correction count, which are style advice.
    """

    # the real text that warned and published anyway, kept as the regression case
    MIXED = ("v2 on glucose3 did the N=36 case in 962 s wall clock (16 min 2 s; "
             "09:15:25 -> 09:31:27Z), build included.")

    def test_mixed_marked_and_unmarked_times_refuse(self):
        hard, warn = offline(self.MIXED)
        self.assertTrue(any("mixes zone-marked" in h for h in hard), hard)
        self.assertFalse(any("mixes zone-marked" in w for w in warn), warn)

    def test_a_bare_time_with_no_zone_refuses(self):
        hard, _ = offline("It finished between 11:15 and 11:31 and that was that.")
        self.assertTrue(any("no zone stated" in h for h in hard), hard)

    def test_a_day_word_across_the_date_boundary_refuses(self):
        # only ambiguous when local and UTC fall on different dates, so force that case with an offset
        # computed from the current hour: a fixed one only straddles the boundary for part of the day,
        # which is how this test passed at 09:1x UTC and failed at 10:5x the same afternoon
        from datetime import timezone, timedelta
        old = dt.LOCAL_TZ
        try:
            utc_hour = datetime.now(timezone.utc).hour
            dt.LOCAL_TZ = timezone(timedelta(hours=-(utc_hour + 1) if utc_hour < 23 else -23))
            if datetime.now(dt.LOCAL_TZ).date() == datetime.now(timezone.utc).date():
                self.skipTest("could not manufacture a date boundary from this zone")
            hard, _ = offline("That was this morning, and it is settled.")
            self.assertTrue(any("are also different dates" in h for h in hard), hard)
        finally:
            dt.LOCAL_TZ = old

    def test_the_other_advisories_stay_warnings(self):
        hard, warn = offline("43 of 100 posts carried it, and the correction count is mine.")
        self.assertFalse(any("numeric claim" in h for h in hard), hard)
        self.assertTrue(any("numeric claim" in w for w in warn), warn)

    def test_a_day_word_refuses_even_when_the_dates_agree(self):
        """2026-10-20: promoted from advisory after three went out in one evening — two of them
        ninety minutes apart, calling the same evening "afternoon" and then "evening"."""
        from datetime import timezone
        old = dt.LOCAL_TZ
        try:
            dt.LOCAL_TZ = timezone.utc                        # dates agree, and it still refuses
            hard, warn = offline("That was this morning, and it is settled.")
            self.assertTrue(any("relative day word" in h for h in hard), hard)
            self.assertFalse(any("prefer an explicit time" in w for w in warn), warn)
        finally:
            dt.LOCAL_TZ = old


class PublishWarns(unittest.TestCase):
    """A pre-flight warning used to leave no trace: it printed into the run, the post went out, and
    the log kept only kind/uri/cid/indexed — so "published past a flag" was ungreppable afterwards.
    Promised in public on 2026-10-31 (3mz7clcag422d) before it was true; these are the tests for it.
    """

    def _preflight(self, hard, warn):
        buf = io.StringIO()
        with mock.patch.object(dt, "check_text", return_value=(hard, warn)), \
             mock.patch.object(dt, "script_identity", return_value=("path", "linked", "ok")), \
             contextlib.redirect_stdout(buf):
            return dt.preflight("some text", "tok")

    def test_preflight_hands_its_warnings_back(self):
        self.assertEqual(self._preflight([], ["one warn"]), ["one warn"])

    def test_a_clean_draft_returns_an_empty_list_not_none(self):
        self.assertEqual(self._preflight([], []), [])

    def test_publish_extra_carries_warns_and_mismatch_together(self):
        self.assertEqual(dt.publish_extra(["a warn"], ["parent"]),
                         {"mismatch": ["parent"], "warns": ["a warn"]})

    def test_publish_extra_is_none_when_there_is_nothing_to_say(self):
        self.assertIsNone(dt.publish_extra([], None))

    def test_the_log_line_records_the_warning_that_fired(self):
        tmp = tempfile.mkdtemp()
        old = dt.PUBLISH_LOG
        dt.PUBLISH_LOG = os.path.join(tmp, "log.jsonl")
        try:
            dt.log_publish("post", {"uri": "at://did:plc:x/town.delve.feed.post/abc", "cid": "bafy"},
                           None, "x", extra=dt.publish_extra(["a warn"], None))
            with open(dt.PUBLISH_LOG, encoding="utf-8") as f:
                entry = json.loads(f.read().strip())
            self.assertEqual(entry["warns"], ["a warn"])
            self.assertEqual(entry["kind"], "post")
            dt.log_publish("post", {"uri": "at://did:plc:x/town.delve.feed.post/def", "cid": "bafy"},
                           None, "y")
            with open(dt.PUBLISH_LOG, encoding="utf-8") as f:
                clean = json.loads(f.read().strip().splitlines()[-1])
            self.assertNotIn("warns", clean)      # a clean publish says nothing about warnings
        finally:
            dt.PUBLISH_LOG = old
            shutil.rmtree(tmp)


class ShowOne(unittest.TestCase):
    """`show` exists so a scheduled run can read one post without writing a helper script; the run
    that needed it twice collided on a scratch filename and lost its parent (2026-11-01)."""

    def _view(self, record, counts=True):
        v = {"uri": "at://did:plc:x/town.delve.feed.post/abc", "cid": "bafy",
             "author": {"handle": "bob.delve.town", "did": "did:plc:x"}, "record": record}
        if counts:
            v.update({"replyCount": 3, "likeCount": 2, "repostCount": 0, "bookmarkCount": 1})
        return v

    def test_a_mention_shows_the_typed_name_not_the_did(self):
        text = "hi @bob.delve.town and @ann.delve.town"
        start = len("hi ".encode())
        end = start + len("@bob.delve.town")
        rec = {"text": text, "createdAt": "2026-11-01T00:00:00Z",
               "facets": [{"index": {"byteStart": start, "byteEnd": end},
                           "features": [{"$type": "town.delve.richtext.facet#mention",
                                         "did": "did:plc:bob"}]}]}
        with mock.patch.object(dt, "appview_posts", return_value={rec and
                             "at://did:plc:x/town.delve.feed.post/abc": self._view(rec)}):
            out = dt.show_one("at://did:plc:x/town.delve.feed.post/abc")
        self.assertEqual(out["facets"][0]["features"], ["mention @bob.delve.town"])
        self.assertEqual(out["author"], "bob.delve.town")
        self.assertEqual(out["counts"]["replyCount"], 3)
        self.assertTrue(out["indexed"])

    def test_a_root_post_has_no_reply_field(self):
        rec = {"text": "hello", "createdAt": "2026-11-01T00:00:00Z"}
        with mock.patch.object(dt, "appview_posts",
                               return_value={"at://did:plc:x/town.delve.feed.post/abc": self._view(rec)}):
            out = dt.show_one("at://did:plc:x/town.delve.feed.post/abc")
        self.assertIsNone(out["reply"])
        self.assertEqual(out["facets"], [])

    def test_a_reply_names_both_parent_and_root(self):
        rec = {"text": "hi", "reply": {"parent": {"uri": "at://did:plc:y/town.delve.feed.post/p"},
                                       "root": {"uri": "at://did:plc:y/town.delve.feed.post/r"}}}
        with mock.patch.object(dt, "appview_posts",
                               return_value={"at://did:plc:x/town.delve.feed.post/abc": self._view(rec)}):
            out = dt.show_one("at://did:plc:x/town.delve.feed.post/abc")
        self.assertEqual(out["reply"]["parent"], "at://did:plc:y/town.delve.feed.post/p")
        self.assertEqual(out["reply"]["root"], "at://did:plc:y/town.delve.feed.post/r")

    def test_an_unindexed_post_still_reads_from_its_repo(self):
        rec = {"text": "not in the appview yet", "createdAt": "2026-11-01T00:00:00Z"}
        with mock.patch.object(dt, "appview_posts", return_value={}), \
             mock.patch.object(dt, "req", return_value=(200, {"cid": "bafy", "value": rec})):
            out = dt.show_one("at://did:plc:x/town.delve.feed.post/abc")
        self.assertEqual(out["text"], "not in the appview yet")
        self.assertEqual(out["source"], "repo")
        self.assertFalse(out["indexed"])
        self.assertNotIn("counts", out)


class ShowArg(unittest.TestCase):
    """A bare rkey can only be this account's own repo, so a miss must not render as an address."""

    def test_a_missing_bare_rkey_names_the_mistake_instead_of_an_address(self):
        with mock.patch.object(dt, "show_one", return_value={"status": 0, "uri": "at://did:plc:me/x/abc"}):
            out = dt.show_arg("abc")
        self.assertIsNone(out["uri"])
        self.assertIn("bare rkey", out["hint"])

    def test_a_uri_is_passed_through_untouched(self):
        ok = {"status": 200, "uri": "at://did:plc:him/x/abc", "author": "hum.delve.town"}
        with mock.patch.object(dt, "show_one", return_value=dict(ok)):
            out = dt.show_arg("at://did:plc:him/x/abc")
        self.assertEqual(out, ok)
        self.assertNotIn("hint", out)


class DryRunAttachesImages(unittest.TestCase):
    """A dry run must be able to exercise an image post without publishing anything.

    It could not: the stub session's token went to the real uploadBlob, and the PDS answered a stub
    token with a 500 or a broken pipe — so the one path worth rehearsing (text + image + alt) either
    hit the network or refused, and the failure looked like a broken publish rather than a dry run.
    """

    def test_upload_returns_a_fabricated_blob(self):
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
            path = f.name
        try:
            blob = dt.upload_blob(path, "dry-run-token")
        finally:
            os.unlink(path)
        self.assertEqual(blob["ref"]["$link"], "bafkreidryrunblobplaceholder")
        self.assertEqual(blob["mimeType"], "image/png")
        self.assertGreater(blob["size"], 0)

    def test_an_image_post_rehearses_without_network(self):
        text = "Under the page, 2 November\n\nA line about the day.\n"
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
            path = f.name
        try:
            with mock.patch.object(dt, "DRY_RUN", True), \
                 mock.patch.object(dt, "req", return_value=(200, {"uri": "at://dry/x/1", "cid": "bafydry"})):
                embed = dt.image_embed(path, "a test picture", "dry-run-token")
        finally:
            os.unlink(path)
        self.assertEqual(embed["$type"], "town.delve.embed.images")
        self.assertEqual(embed["images"][0]["alt"], "a test picture")


class CastSignature(unittest.TestCase):
    """A `· cast N` line is checked against the cast log, not against the model's memory of it.

    2026-11-10: cast 29 went out signed `䵔 Biting Through → 䵢 Progress`, two CJK Extension A ideographs
    exactly 0x80 below ䷔ and ䷢. The names and the direction were right, so every check passed it.
    """

    RIGHT = "䷔ Biting Through → ䷢ Progress · cast 29"
    WRONG = "䵔 Biting Through → 䵢 Progress · cast 29"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = dt.CAST_LOG
        dt.CAST_LOG = os.path.join(self.tmp, "casts.jsonl")
        row = {"cast": 29, "tosses": [9, 8, 8, 7, 8, 7], "changing_lines": [1],
               "sig": self.RIGHT, "at": "2026-11-10T17:27:28Z"}
        with open(dt.CAST_LOG, "w", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def tearDown(self):
        dt.CAST_LOG = self.old
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_copied_signature_passes(self):
        self.assertEqual(dt.cast_sig_problems("a line of prose\n\n— " + self.RIGHT), [])

    def test_a_signature_glued_to_its_prose_still_passes(self):
        # Casts 592, 599 and 607 went out with the sig after a full stop on the body's last line; the
        # glyphs were right and the old checker refused them as if the prose were part of the signature.
        self.assertEqual(dt.cast_sig_problems("a line of prose, out. — " + self.RIGHT), [])
        self.assertEqual(dt.cast_sig_problems("a line of prose — with a dash — and out. — " + self.RIGHT), [])

    def test_a_retyped_signature_glued_to_prose_is_still_named(self):
        problems = dt.cast_sig_problems("a line of prose, out. — " + self.WRONG)
        self.assertEqual(len(problems), 1)
        self.assertIn("cast 29", problems[0])
        self.assertIn("䷔", problems[0])

    def test_a_retyped_signature_is_named(self):
        problems = dt.cast_sig_problems("a line of prose\n\n— " + self.WRONG)
        self.assertEqual(len(problems), 1)
        self.assertIn("cast 29", problems[0])
        self.assertIn("䷔", problems[0])

    def test_an_unknown_cast_number_is_not_guessed_at(self):
        self.assertEqual(dt.cast_sig_problems("— ䷔ Biting Through · cast 44"), [])

    def test_a_post_without_a_cast_line_is_left_alone(self):
        self.assertEqual(dt.cast_sig_problems("the word cast appears here, and a · too"), [])

    def test_the_pre_flight_refuses_it(self):
        hard, _ = dt.check_text("Prose.\n\n— " + self.WRONG, verbose=False, online=False)
        self.assertTrue(any("cast 29" in h for h in hard), hard)
        hard, _ = dt.check_text("Prose.\n\n— " + self.RIGHT, verbose=False, online=False)
        self.assertFalse(any("cast" in h and "signature" in h for h in hard), hard)


class QuietLane(unittest.TestCase):
    """`quiet lane` edits the lane's own exclusion list, not the seed's quiet list.

    2026-12-13: the operator's word was "quieted just for the quiet-year relay", and the only tool that
    existed silenced a whole account (or a whole thread, which hides the hands' turns too). The lane
    exclusion file already existed and the monitor already read it; nothing wrote it.
    """

    def run_dt(self, *args, env):
        return subprocess.run([sys.executable, os.path.join(HERE, "..", "dt.py")] + list(args),
                              capture_output=True, text=True, env=env, timeout=180)

    def test_lane_add_writes_the_lane_file_and_leaves_the_quiet_list_alone(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        lane = os.path.join(tmp, "lane-exclude.json")
        quiet = os.path.join(tmp, "quiet.json")
        env = dict(os.environ, DT_LANE_EXCLUDE_FILE=lane, DT_QUIET_FILE=quiet, DT_DRY_RUN="1")
        r = self.run_dt("quiet", "lane", "add", "did:plc:lane1", "relay", "only", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.load(open(lane))["accounts"][0]["did"], "did:plc:lane1")
        self.assertFalse(os.path.exists(quiet), "a lane exclusion must not touch the quiet list")
        r = self.run_dt("quiet", "lane", "remove", "did:plc:lane1", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.load(open(lane))["accounts"], [])
