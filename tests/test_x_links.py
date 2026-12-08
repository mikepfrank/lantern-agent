import unittest
from unittest.mock import patch

from lantern.x_api import format_x_page
from lantern.x_browsing import _request
from lantern.x_room import XTurnContent


def entity(short, expanded, **fields):
    return {"url": short, "expanded_url": expanded, **fields}


class XLinkTests(unittest.TestCase):
    def test_each_post_request_asks_for_url_entities(self):
        for relation in ("lookup", "search", "replies", "quotes"):
            with self.subTest(relation=relation):
                _, params = _request(relation, "123", "hello", "", "2026-12-08T00:00:00Z")
                self.assertIn("entities", params["tweet.fields"].split(","))

    def test_link_expansion_from_x_only_with_original_text_and_provenance(self):
        a, b = "https://t.co/someA", "https://t.co/someB"
        post = {"id": "101", "text": f"📎 {a} and {b}.",
                "referenced_tweets": [{"type": "quoted", "id": "202"}],
                "entities": {"urls": [
                    entity(a, "https://old.example/p", unwound_url="https://NEWS.example/p#fig-2",
                           display_url="misleading.example"),
                    entity(b, "http://archive.example/p"),
                    entity(a, "https://other.example/spurious")]}}
        quoted = {"id": "202", "text": a, "entities": {"urls": [entity(a, "https://quoted.example/page")]}}
        with patch("socket.socket", side_effect=AssertionError("Unexpected network call")):
            page = format_x_page({"data": post, "includes": {"tweets": [quoted]}}, single=True)
        item, = page["posts"]
        self.assertEqual(item["text"], post["text"])
        self.assertEqual(item["quoted_post_id"], "202")
        self.assertEqual(item["links"], [
            {"short_url": a, "expanded_url": "https://news.example/p#fig-2"},
            {"short_url": b, "expanded_url": "http://archive.example/p"}])
        turn = XTurnContent()
        receipt = turn.remember("call", page)
        self.assertNotIn("links", receipt["posts"][0])
        self.assertTrue(turn.has_link("https://news.example/p#fig-2"))
        for url in (a, "http://archive.example/p", "https://old.example/p", "https://quoted.example/page"):
            self.assertFalse(turn.has_link(url))

    def test_long_post_entities_prefer_the_note_and_fall_back_to_visible_row_links(self):
        a, b, hidden = ("https://t.co/" + code for code in ("a", "b", "hidden"))
        row = {"id": "99", "text": hidden, "entities": {"urls": [
            entity(hidden, "https://old.example/hidden"), entity(b, "https://old.example/b"),
            entity(a, "https://old.example/a")]},
            "note_tweet": {"text": f"Extended text {a} {b}", "entities": {"urls": [
                entity(a, "https://note.example/a", unwound_url="javascript:alert(1)")]}}}
        result = format_x_page({"data": row}, single=True)["posts"][0]
        self.assertEqual([link["expanded_url"] for link in result["links"]],
                         ["https://note.example/a", "https://old.example/b"])

    def test_unusable_entities_and_nonmatching_short_links_do_not_disclose_destinations(self):
        short = "https://t.co/seal"
        for value in ("/relative", "//unsigned.example/offsite", "file:///etc/passwd",
                      "HTTPS://127.0.0.1/private", "https://user:pw@public.example/",
                      "https://public.example/p#access_token=secret", "https://public.example/?token=secret",
                      "https://public.example/\u202etxe", short, None, ["no"]):
            row = {"id": "1", "text": f"Read {short}", "entities": {"urls": [
                None, [], {"url": []}, entity(short[:-1], "https://wrong.example/p"),
                entity("https://private.example/other", "https://wrong.example/other"), entity(short, value)]}}
            with self.subTest(value=value):
                self.assertEqual(format_x_page({"data": row}, single=True)["posts"][0]["links"], [])

    def test_truncation_and_restricted_posts_bound_link_content(self):
        short = "https://t.co/a"
        hidden = entity(short, "https://hidden.example/secret")
        large = "https://long.example/" + "a" * 2900
        links = [entity(short + str(n), large + str(n)) for n in range(5)]
        rows = [
            {"id": "1", "text": " ".join(e["url"] for e in links), "entities": {"urls": links}},
            {"id": "2", "text": "a" * 2500 + short, "entities": {"urls": [hidden]}},
            {"id": "3", "text": short, "withheld": {"scope": "tweet"}, "entities": {"urls": [hidden]}}]
        result = format_x_page({"data": rows})
        self.assertEqual(len(result["posts"]), 2)
        self.assertTrue(result["posts"][1]["truncated"])
        self.assertNotIn("hidden.example", repr(result))
        self.assertTrue(any("link limit" in msg for msg in result["warnings"]))
