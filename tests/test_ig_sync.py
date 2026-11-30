import unittest
from unittest.mock import Mock, patch

from backend.ig_sync import InstagramAccessRestricted, InboxResult, _web_reels, fetch_inbox_reels


def page(section, **fields):
    response = Mock(status_code=200, url="https://www.instagram.com/api/v1/direct_v2/")
    response.json.return_value = {section: fields}
    return response


class InboxSyncTests(unittest.TestCase):
    @patch("backend.ig_sync.requests.Session")
    def test_discovers_shared_reels_across_threads_and_pages(self, session):
        get = session.return_value.__enter__.return_value.get
        clip = {"clip": {"clip": {"code": "preview", "user": {"username": "creator"}}}}
        get.side_effect = [
            page("inbox", threads=[{"thread_id": "1", "items": [clip]}],
                 has_older=True, oldest_cursor="older-inbox"),
            page("thread", items=[clip], has_older=True, oldest_cursor="older-message"),
            page("thread", items=[{"xma_clip": [{"ig_media_id": "65"}]}]),
            page("inbox", threads=[{"thread_id": "2"}]),
            page("thread", items=[{"link": {"text": "watch this", "link_context": {
                "link_url": "https://www.instagram.com/reel/linked/"}}}]),
        ]
        reels = fetch_inbox_reels("test-session").reels
        self.assertEqual(get.call_args_list[0].args[0], "https://i.instagram.com/api/v1/direct_v2/inbox/")
        self.assertEqual([r["reel_id"] for r in reels], ["preview", "BB", "linked"])
        self.assertEqual(reels[0]["creator_username"], "creator")
        self.assertTrue(get.call_args_list[1].args[0].endswith("/threads/1/"))
        self.assertEqual(get.call_args_list[2].kwargs["params"]["cursor"], "older-message")
        self.assertEqual(get.call_args_list[3].kwargs["params"]["cursor"], "older-inbox")
        self.assertTrue(get.call_args_list[4].args[0].endswith("/threads/2/"))

    @patch("backend.ig_sync.requests.Session")
    def test_thread_404_preserves_preview_and_reads_next_chat(self, session):
        get = session.return_value.__enter__.return_value.get
        get.side_effect = [
            page("inbox", threads=[{"thread_id": "1", "items": [{"text": "instagram.com/reel/first/"}]},
                                   {"thread_id": "2"}]),
            Mock(status_code=404, url="https://i.instagram.com/api/v1/direct_v2/threads/1/"),
            page("thread", items=[{"text": "instagram.com/reel/second/"}]),
        ]
        result = fetch_inbox_reels("test-session")
        self.assertEqual(result.unavailable_chats, 1)
        self.assertEqual([r["reel_id"] for r in result.reels], ["first", "second"])

    @patch("backend.ig_sync.requests.Session")
    @patch("backend.ig_sync._fetch_web_reels")
    def test_inbox_errors_use_web_reader(self, web, session):
        web.return_value = InboxResult([], 0)
        session.return_value.__enter__.return_value.get.return_value = Mock(status_code=404, url="")
        self.assertIs(fetch_inbox_reels("test-session"), web.return_value)
        web.assert_called_with("test-session")

    @patch("backend.ig_sync._fetch_web_reels")
    @patch("backend.ig_sync.requests.Session")
    def test_restrictions_never_fall_back(self, session, web):
        for status, body in ((400, {}), (404, {"message": "challenge_required"}), (200, {"checkpoint_url": "check"}),
                             (403, {}), (429, {})):
            response = Mock(status_code=status, url="")
            response.json.return_value = body
            session.return_value.__enter__.return_value.get.return_value = response
            with self.assertRaises(InstagramAccessRestricted):
                fetch_inbox_reels("test-session")
        web.assert_not_called()

    def test_web_reader_pages_and_deduplicates(self):
        def connection(nodes, cursor=None):
            return {"edges": [{"node": node} for node in nodes],
                    "page_info": {"has_next_page": bool(cursor), "end_cursor": cursor}}

        def thread(fbid):
            return {"as_ig_direct_thread": {"thread_fbid": fbid}}

        reel = {"content": {"xma": {"target_url": "https://www.instagram.com/reel/card/"}}}
        mailbox = {"id": "mail", "threads_by_folder": connection([thread("1")], "next-chat")}
        query = Mock(side_effect=[
            {"get_slide_thread_nullable": {"as_ig_direct_thread": {
                "id": "detail", "slide_messages": connection([reel], "older")}}},
            {"fetch__SlideThread": {"as_ig_direct_thread": {"slide_messages": connection([
                reel, {"text_body": "https://instagram.com/reel/linked/"}])}}},
            {"node": {"threads_by_folder": connection([thread("1"), thread("2")])}},
            {"get_slide_thread_nullable": None},
        ])
        result = _web_reels(mailbox, query)
        self.assertEqual([r["reel_id"] for r in result.reels], ["card", "linked"])
        self.assertEqual(result.unavailable_chats, 1)
        self.assertEqual(query.call_args_list[1].args[1], {"id": "detail", "after": "older"})
        self.assertEqual(query.call_args_list[2].args[1]["cursor"], "next-chat")

    @patch("backend.ig_sync.requests.Session")
    def test_rejected_inbox_is_reported(self, session):
        session.return_value.__enter__.return_value.get.return_value = page("error", status="fail")
        with self.assertRaisesRegex(ValueError, "did not provide chat data"):
            fetch_inbox_reels("test-session")
