import re
from dataclasses import dataclass
from pathlib import Path
from http.cookies import SimpleCookie
import sys
from urllib.parse import quote, unquote, urlsplit, parse_qs

import requests

IG_DIRECT_URL = "https://i.instagram.com/api/v1/direct_v2"
REEL_REGEX = re.compile(r"(?<![\w.-])(?:www\.)?instagram\.com/(?:reel|reels|p)/([A-Za-z0-9_-]+)", re.I)
SHORTCODE = re.compile(r"[A-Za-z0-9_-]+")
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"


class ThreadUnavailable(ValueError):
    pass


class InboxEndpointUnavailable(ValueError):
    pass


class InstagramAccessRestricted(ValueError):
    """A user-facing reason to stop inbox access until the owner reviews it."""


@dataclass
class InboxResult:
    reels: list
    unavailable_chats: int


def extract_shortcode_from_url(url):
    match = REEL_REGEX.search(url)
    return match.group(1) if match else None


def _media_code(media):
    code = media.get("code") or media.get("shortcode")
    if isinstance(code, str) and SHORTCODE.fullmatch(code):
        return code
    # XMA cards can identify the shared post only by its numeric media PK.
    pk = str(media.get("ig_media_id") or media.get("pk") or "").split("_")[0]
    if re.fullmatch(r"[0-9]{1,20}", pk):
        number = int(pk)
        code = ""
        while number:
            number, digit = divmod(number, 64)
            code = ALPHABET[digit] + code
        return code or None


def _reel(code, media):
    caption = media.get("caption") or {}
    images = (media.get("image_versions2") or {}).get("candidates") or []
    return {
        "reel_id": code,
        "taken_at": media.get("taken_at"),
        "reel_url": f"https://www.instagram.com/reel/{code}/",
        "creator_username": (media.get("user") or {}).get("username"),
        "caption": caption.get("text", "") if isinstance(caption, dict) else str(caption),
        "thumbnail_url": images[0].get("url") if images else media.get("preview_url"),
    }


def _item_reels(item):
    clip = item.get("clip") or {}
    link = item.get("link") or {}
    urls = [item.get("text"), link.get("text"), (link.get("link_context") or {}).get("link_url")]
    media_items = [clip.get("clip") or clip, item.get("media_share")]
    for key in ("xma_clip", "xma_media_share", "xma"):
        cards = item.get(key) or []
        media_items.extend(cards if isinstance(cards, list) else [cards])
    for media in media_items:
        if isinstance(media, dict):
            code = _media_code(media)
            if code:
                yield _reel(code, media)
            else:
                target = media.get("target_url")
                if isinstance(target, str) and target.startswith(("instagram://clips/", "instagram://media/")):
                    ids = parse_qs(urlsplit(target).query).get("id", [])
                    code = _media_code({"pk": ids[0]}) if ids else None
                if code:
                    yield _reel(code, media)
                else:
                    urls.append(target)
    for url in urls:
        if isinstance(url, str):
            for code in REEL_REGEX.findall(unquote(url)):
                yield _reel(code, {})


def _read_page(client, path, params, section, collection):
    try:
        response = client.get(f"{IG_DIRECT_URL}/{path}/", params=params, timeout=15)
    except requests.RequestException as exc:
        raise ValueError("Could not reach Instagram. Try syncing again.") from exc
    if response.status_code == 429:
        raise InstagramAccessRestricted("Instagram rate limited inbox access.")
    if response.status_code in (401, 403) or "/accounts/login" in response.url:
        raise InstagramAccessRestricted("Instagram rejected the saved session.")
    if any(path in response.url for path in ("/challenge/", "/checkpoint/", "/accounts/suspended")):
        raise InstagramAccessRestricted("Instagram requested an account check.")
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict) and (data.get("challenge") or data.get("checkpoint_url") or
            data.get("message") in ("challenge_required", "checkpoint_required", "login_required", "feedback_required",
                                    "consent_required")):
        raise InstagramAccessRestricted("Instagram requested an account check.")
    if response.status_code == 400:
        raise InstagramAccessRestricted("Instagram declined the inbox request (HTTP 400).")
    if section == "inbox" and response.status_code == 404:
        raise InboxEndpointUnavailable()
    if response.status_code == 404:
        if section == "thread":
            raise ThreadUnavailable("Instagram could not find this chat.")
        raise ValueError("Instagram returned HTTP 404 for the Direct inbox. Sync could not read the chat list.")
    if response.status_code != 200:
        raise ValueError(f"Instagram returned HTTP {response.status_code} while reading your chats.")
    page = data.get(section) if isinstance(data, dict) else None
    if not isinstance(page, dict) or not isinstance(page.get(collection), list):
        raise ValueError("Instagram did not provide chat data. Check your account for a login challenge.")
    return page


def _pages(client, path, params, section, collection, more_flag):
    cursors = set()
    while True:
        page = _read_page(client, path, params, section, collection)
        yield page[collection]
        cursor = page.get("oldest_cursor") or page.get("prev_cursor")
        if not page.get(more_flag, bool(cursor)):
            return
        if not cursor or cursor in cursors:
            raise ValueError("Instagram stopped paging before the chat history was complete. Try again later.")
        cursors.add(cursor)
        params = {**params, "cursor": cursor, "direction": "older"}
        if section == "inbox":
            params["fetch_reason"] = "page_scroll"


def _fetch_direct_reels(session_id):
    cookie = session_id.strip()
    if "sessionid=" not in cookie:
        cookie = f"sessionid={cookie}"
    found = {}
    visited = set()
    unavailable_chats = 0
    with requests.Session() as client:
        client.headers.update({
            "User-Agent": "Instagram 449.0.0.52.84 Android (34/14; 480dpi; 1344x2992; Google/google; Pixel 8 Pro; husky; husky; en_US; 1079242191)",
            "X-IG-App-ID": "567067343352427",
            "Cookie": cookie,
        })
        for threads in _pages(client, "inbox", {"limit": 20, "thread_message_limit": 20, "fetch_reason": "initial_snapshot"},
                              "inbox", "threads", "has_older"):
            for thread in threads:
                for item in thread.get("items") or []:
                    for reel in _item_reels(item):
                        found.setdefault(reel["reel_id"], reel)
                thread_id = thread.get("thread_id")
                if not thread_id or thread_id in visited:
                    continue
                visited.add(thread_id)
                path = "threads/" + quote(str(thread_id), safe="")
                try:
                    for items in _pages(client, path, {"limit": 50}, "thread", "items", "has_older"):
                        for item in items:
                            for reel in _item_reels(item):
                                found.setdefault(reel["reel_id"], reel)
                except ThreadUnavailable:
                    unavailable_chats += 1
    return InboxResult(list(found.values()), unavailable_chats)


def _web_messages(connection, found):
    for edge in connection["edges"]:
        node = edge["node"]
        content = node.get("content") or {}
        card = content.get("xma") or {}
        for value in (card.get("target_url"), node.get("text_body"), content.get("xma_text_body")):
            if isinstance(value, str):
                for code in REEL_REGEX.findall(unquote(value)):
                    found.setdefault(code, _reel(code, {
                        "preview_url": (card.get("preview_image") or {}).get("url")
                    }))


def _next_cursor(connection, seen):
    info = connection["page_info"]
    if not info["has_next_page"]:
        return None
    cursor = info.get("end_cursor")
    if not cursor or cursor in seen:
        raise ValueError("Instagram stopped providing older chat history.")
    seen.add(cursor)
    return cursor


def _web_reels(mailbox, query):
    found = {}
    unavailable = 0
    visited = set()
    inbox_cursors = set()
    threads = mailbox["threads_by_folder"]
    while True:
        for edge in threads["edges"]:
            thread = edge["node"].get("as_ig_direct_thread")
            if not thread or thread["thread_fbid"] in visited:
                continue
            visited.add(thread["thread_fbid"])
            data = query("IGDThreadDetailQuery", {"thread_fbid": thread["thread_fbid"]})
            detail = (data["get_slide_thread_nullable"] or {}).get("as_ig_direct_thread")
            if not detail:
                unavailable += 1
                continue
            messages = detail["slide_messages"]
            message_cursors = set()
            while True:
                _web_messages(messages, found)
                cursor = _next_cursor(messages, message_cursors)
                if not cursor:
                    break
                data = query("IGDMessageListOffMsysQuery", {"id": detail["id"], "after": cursor})
                messages = data["fetch__SlideThread"]["as_ig_direct_thread"]["slide_messages"]
        cursor = _next_cursor(threads, inbox_cursors)
        if not cursor:
            return InboxResult(list(found.values()), unavailable)
        data = query("IGDThreadListOffMsysPaginationQuery", {
            "id": mailbox["id"], "cursor": cursor, "count": 15, "folder": "INBOX",
        })
        threads = next(root["threads_by_folder"] for root in data.values()
                       if isinstance(root, dict) and "threads_by_folder" in root)


def _fetch_web_reels(session_id):
    from playwright.sync_api import Error, TimeoutError, sync_playwright

    value = session_id.strip()
    if "sessionid=" in value:
        cookie = SimpleCookie(value)
        if "sessionid" not in cookie:
            raise ValueError("Check the sessionid value in Settings.")
        value = cookie["sessionid"].value
    with sync_playwright() as playwright:
        chromium = playwright.chromium
        channels = [None]
        if sys.platform == "win32" and not Path(chromium.executable_path).exists():
            channels = ["msedge", "chrome", None]
        for channel in channels:
            try:
                browser = chromium.launch(channel=channel, headless=True)
                break
            except Error:
                if channel == channels[-1]:
                    raise ValueError("Install the inbox browser with python -m playwright install chromium.") from None
        try:
            context = browser.new_context(locale="en-US")
            context.add_cookies([{"name": "sessionid", "value": value, "domain": ".instagram.com",
                                  "path": "/", "secure": True, "httpOnly": True}])
            page = context.new_page()
            with page.expect_response(lambda response:
                    urlsplit(response.url).hostname == "www.instagram.com"
                    and "fb_api_req_friendly_name=PolarisDirectInboxQuery" in (response.request.post_data or ""),
                    timeout=45000) as initial:
                page.goto("https://www.instagram.com/direct/inbox/", wait_until="domcontentloaded")
                if any(path in page.url for path in ("/accounts/login", "/challenge/", "/checkpoint/", "/accounts/suspended")):
                    raise InstagramAccessRestricted("Instagram requested sign-in or an account check.")
            mailbox = initial.value.json()["data"]["get_slide_mailbox_for_iris_subscription"]
            script = Path(__file__).with_name("instagram_web_query.js").read_text(encoding="utf-8")
            return _web_reels(mailbox, lambda name, variables: page.evaluate(script, [name, variables]))
        except TimeoutError:
            raise ValueError("The Instagram web inbox timed out. Check that Direct opens with the saved account.") from None
        except (Error, KeyError, TypeError, StopIteration):
            raise ValueError("Instagram did not return the expected web chat history. Please retry sync.") from None
        finally:
            browser.close()


def fetch_inbox_reels(session_id):
    try:
        return _fetch_direct_reels(session_id)
    except InboxEndpointUnavailable:
        return _fetch_web_reels(session_id)
