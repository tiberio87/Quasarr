# -*- coding: utf-8 -*-

import http.client
import io
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

import requests
from requests.adapters import HTTPAdapter
from urllib3.response import HTTPResponse

from quasarr.providers.sessions import th

HOST = "th.invalid"
SESSION_COOKIE = "sid=synthetic-session; Path=/; HttpOnly; Secure; SameSite=Lax"
HOME_HTML = (
    "<html><body><nav><div id='user-menu-panel'>"
    "<a href='/account/area'>Area</a><a href='/esci'>Logout</a>"
    "</div></nav><main>Synthetic home</main></body></html>"
)
PUBLIC_HTML = (
    "<html><body><nav><a href='/accedi'>Accedi</a></nav>"
    "<main>Synthetic public home</main></body></html>"
)
LOGIN_HTML = (
    "<html><body><form method='post' action='/accedi?next=%2F'>"
    "<input name='next' value='/'><input name='login'>"
    "<input name='password' type='password'></form></body></html>"
)


def reply(status=200, body="", location=None, cookies=(), content_type="text/html"):
    return {
        "status": status,
        "body": body,
        "location": location,
        "cookies": list(cookies),
        "content_type": content_type,
    }


class FakeAdapter(HTTPAdapter):
    """Serves queued synthetic responses; any other request fails the test."""

    def __init__(self, replies):
        super().__init__()
        self.replies = list(replies)
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append((request, kwargs))
        if not self.replies:
            raise AssertionError(f"Unexpected request {request.method} {request.url}")
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        msg = http.client.HTTPMessage()
        msg["Content-Type"] = item["content_type"]
        if item["location"]:
            msg["Location"] = item["location"]
        for cookie in item["cookies"]:
            msg["Set-Cookie"] = cookie
        raw = HTTPResponse(
            body=io.BytesIO(item["body"].encode("utf-8")),
            headers=dict(msg.items()),
            status=item["status"],
            preload_content=False,
            original_response=SimpleNamespace(msg=msg, isclosed=lambda: True),
        )
        return self.build_response(request, raw)


def make_session(replies):
    sess = requests.Session()
    adapter = FakeAdapter(replies)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess, adapter


class FakeConfigSection:
    def __init__(self, data):
        self.data = dict(data)
        self.saved = []

    def get(self, key):
        return self.data.get(key)

    def save(self, key, value):
        self.saved.append((key, value))


class FakeTable:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def retrieve(self, key):
        return self.data.get(key)

    def update_store(self, key, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)


def make_shared_state(host=HOST, user="unituser", password="unitpass", skip=False):
    th_section = FakeConfigSection({"user": user, "password": password})
    tables = {
        "sessions": FakeTable(),
        "skip_login": FakeTable({"th": "true"} if skip else {}),
    }

    def config(section):
        if section == "Hostnames":
            return {"th": host}
        if section == "TH":
            return th_section
        return {}

    return SimpleNamespace(
        values={
            "config": config,
            "user_agent": "UnitTestAgent/1.0",
            "database": lambda table: tables[table],
        }
    )


def login_ok():
    return reply(302, location="/", cookies=[SESSION_COOKIE])


class CryptoTestCase(unittest.TestCase):
    """Gives Quasarr's config key a temporary Quasarr.db for each test."""

    def setUp(self):
        from quasarr.providers import shared_state
        from quasarr.storage import config

        tmp = tempfile.TemporaryDirectory()
        saved = shared_state.values, shared_state.lock
        shared_state.values = {"dbfile": os.path.join(tmp.name, "Quasarr.db")}
        shared_state.lock = None
        config._encryption_params.clear()

        def restore():
            shared_state.values, shared_state.lock = saved
            config._encryption_params.clear()
            tmp.cleanup()

        self.addCleanup(restore)


def stored_cookies(state):
    raw = state.values["database"]("sessions").retrieve("th")
    if raw is None:
        return None
    decoded = th._decode(raw, HOST, th._account(HOST, "unituser", "unitpass"))
    return None if decoded is None else {c["name"]: c["value"] for c in decoded[1]}


def store_session(state, value="old", expires=None):
    sess = requests.Session()
    sess.cookies.set("sid", value, domain=HOST, path="/", expires=expires)
    th._store(state, sess, HOST, th._account(HOST, "unituser", "unitpass"))
    return sess.th_generation


class ThLoginTests(CryptoTestCase):
    def login(self, state, replies):
        sess, adapter = make_session(replies)
        with (
            patch("quasarr.providers.sessions.th.requests.Session", return_value=sess),
            patch("quasarr.providers.sessions.th.clear_hostname_issue") as clear,
            patch("quasarr.providers.sessions.th.mark_hostname_issue") as mark,
        ):
            result = th.create_and_persist_session(state)
        return result, adapter, clear, mark

    def test_login_posts_form_and_persists_verified_session(self):
        state = make_shared_state()
        result, adapter, clear, mark = self.login(
            state, [login_ok(), reply(200, HOME_HTML)]
        )

        self.assertIsNotNone(result)
        login_request, login_kwargs = adapter.requests[0]
        self.assertEqual("POST", login_request.method)
        self.assertEqual("https://th.invalid/accedi?next=%2F", login_request.url)
        self.assertEqual(
            {"next": ["/"], "login": ["unituser"], "password": ["unitpass"]},
            parse_qs(login_request.body),
        )
        self.assertEqual("UnitTestAgent/1.0", login_request.headers["User-Agent"])
        self.assertIsNotNone(login_kwargs["timeout"])

        verify_request, _ = adapter.requests[1]
        self.assertEqual("GET", verify_request.method)
        self.assertEqual("https://th.invalid/", verify_request.url)
        self.assertIn("sid=synthetic-session", verify_request.headers["Cookie"])

        cookie = next(iter(result.cookies))
        self.assertTrue(cookie.secure)
        self.assertTrue(cookie.has_nonstandard_attr("HttpOnly"))

        stored = state.values["database"]("sessions").retrieve("th")
        self.assertTrue(stored.startswith("th2:"))
        self.assertEqual({"sid": "synthetic-session"}, stored_cookies(state))
        clear.assert_called_once_with("th")
        mark.assert_not_called()

    def test_absolute_redirect_to_start_page_is_accepted(self):
        state = make_shared_state()
        ok = reply(302, location="https://th.invalid/", cookies=[SESSION_COOKIE])
        result, _, _, mark = self.login(state, [ok, reply(200, HOME_HTML)])
        self.assertIsNotNone(result)
        mark.assert_not_called()

    def test_redirect_without_session_cookie_is_not_a_login(self):
        state = make_shared_state()
        result, adapter, clear, mark = self.login(state, [reply(302, location="/")])

        self.assertIsNone(result)
        self.assertEqual(1, len(adapter.requests))
        mark.assert_called_once_with("th", "session", "No session cookie")
        clear.assert_not_called()
        self.assertIsNone(state.values["database"]("sessions").retrieve("th"))

    def test_redirect_with_cookie_but_login_page_fails_verification(self):
        state = make_shared_state()
        result, _, _, mark = self.login(state, [login_ok(), reply(200, LOGIN_HTML)])

        self.assertIsNone(result)
        mark.assert_called_once_with("th", "session", "Login verification failed")
        self.assertIsNone(state.values["database"]("sessions").retrieve("th"))

    def test_verification_redirected_back_to_login_fails(self):
        state = make_shared_state()
        back = reply(302, location="/accedi?next=%2F")
        result, _, _, mark = self.login(state, [login_ok(), back])

        self.assertIsNone(result)
        mark.assert_called_once_with("th", "session", "Login verification failed")

    def test_rejected_login_rendering_form_again(self):
        state = make_shared_state()
        result, adapter, _, mark = self.login(state, [reply(200, LOGIN_HTML)])

        self.assertIsNone(result)
        self.assertEqual(1, len(adapter.requests))
        mark.assert_called_once_with("th", "session", "Login rejected")
        # an ambiguous failure must not wipe the stored credentials
        self.assertEqual([], state.values["config"]("TH").saved)

    def test_redirect_back_to_login_is_rejected(self):
        state = make_shared_state()
        back = reply(302, location="/accedi?next=%2F", cookies=[SESSION_COOKIE])
        result, _, _, mark = self.login(state, [back])

        self.assertIsNone(result)
        mark.assert_called_once_with("th", "session", "Login rejected")

    def test_redirect_to_foreign_host_is_rejected(self):
        state = make_shared_state()
        away = reply(302, location="https://other.invalid/", cookies=[SESSION_COOKIE])
        result, _, _, mark = self.login(state, [away])

        self.assertIsNone(result)
        mark.assert_called_once_with("th", "session", "Login rejected")

    def test_http_error_is_reported_with_response(self):
        state = make_shared_state()
        result, _, _, mark = self.login(state, [reply(403, "denied")])

        self.assertIsNone(result)
        error = mark.call_args.args[2]
        self.assertIsInstance(error, requests.HTTPError)
        self.assertEqual(403, error.response.status_code)

    def test_login_timeout_is_reported_as_exception(self):
        state = make_shared_state()
        timeout = requests.ReadTimeout("synthetic timeout")
        result, _, clear, mark = self.login(state, [timeout])

        self.assertIsNone(result)
        reported = mark.call_args.args[2]
        self.assertIsInstance(reported, requests.ReadTimeout)
        self.assertNotIn("synthetic timeout", str(reported))
        clear.assert_not_called()

    def test_verification_timeout_is_reported_as_exception(self):
        state = make_shared_state()
        timeout = requests.ConnectTimeout("synthetic timeout")
        result, _, _, mark = self.login(state, [login_ok(), timeout])

        self.assertIsNone(result)
        self.assertIsInstance(mark.call_args.args[2], requests.ConnectTimeout)
        self.assertIsNone(state.values["database"]("sessions").retrieve("th"))

    def test_missing_credentials_send_no_request(self):
        state = make_shared_state(password="")
        result, adapter, _, mark = self.login(state, [])

        self.assertIsNone(result)
        self.assertEqual([], adapter.requests)
        mark.assert_called_once_with("th", "session", "Missing credentials")

    def test_missing_hostname_sends_no_request(self):
        state = make_shared_state(host="")
        result, adapter, _, mark = self.login(state, [])

        self.assertIsNone(result)
        self.assertEqual([], adapter.requests)
        mark.assert_called_once_with("th", "session", "Missing hostname")

    def test_public_home_without_login_form_is_not_a_login(self):
        state = make_shared_state()
        result, _, clear, mark = self.login(
            state, [login_ok(), reply(200, PUBLIC_HTML)]
        )

        self.assertIsNone(result)
        mark.assert_called_once_with("th", "session", "Login verification failed")
        clear.assert_not_called()
        self.assertIsNone(state.values["database"]("sessions").retrieve("th"))

    def test_generic_cookie_without_user_menu_is_not_a_login(self):
        state = make_shared_state()
        tracking = "visitor=synthetic; Path=/; Secure; SameSite=Lax"
        login = reply(302, location="/", cookies=[tracking])
        result, _, _, mark = self.login(state, [login, reply(200, PUBLIC_HTML)])

        self.assertIsNone(result)
        mark.assert_called_once_with("th", "session", "Login verification failed")

    def test_user_menu_without_account_links_is_not_a_login(self):
        state = make_shared_state()
        empty_menu = "<html><body><div id='user-menu-panel'></div></body></html>"
        result, _, _, mark = self.login(state, [login_ok(), reply(200, empty_menu)])

        self.assertIsNone(result)
        mark.assert_called_once_with("th", "session", "Login verification failed")

    def test_account_links_outside_user_menu_are_not_a_login(self):
        state = make_shared_state()
        loose = (
            "<html><body><a href='/account/area'>Area</a>"
            "<a href='/esci'>Logout</a></body></html>"
        )
        result, _, _, mark = self.login(state, [login_ok(), reply(200, loose)])

        self.assertIsNone(result)
        mark.assert_called_once_with("th", "session", "Login verification failed")

    def test_authenticated_home_is_accepted_without_calling_logout(self):
        state = make_shared_state()
        result, adapter, clear, mark = self.login(
            state, [login_ok(), reply(200, HOME_HTML)]
        )

        self.assertIsNotNone(result)
        mark.assert_not_called()
        clear.assert_called_once_with("th")
        urls = [request.url for request, _ in adapter.requests]
        self.assertEqual(
            ["https://th.invalid/accedi?next=%2F", "https://th.invalid/"], urls
        )
        self.assertFalse(any("/esci" in url for url in urls))


class ThStoredSessionTests(CryptoTestCase):
    def test_skipped_login_returns_none_without_requests(self):
        state = make_shared_state(skip=True)
        with patch.object(th, "_login") as login:
            self.assertIsNone(th.retrieve_and_validate_session(state))
        login.assert_not_called()

    def test_valid_stored_session_is_reused(self):
        state = make_shared_state()
        store_session(state, "synthetic")

        with patch.object(th, "_login") as login:
            result = th.retrieve_and_validate_session(state)

        login.assert_not_called()
        self.assertEqual("synthetic", result.cookies.get("sid"))
        cookie = next(iter(result.cookies))
        self.assertTrue(cookie.secure)

    def test_expired_stored_cookie_triggers_new_login(self):
        state = make_shared_state()
        store_session(state, expires=1)

        with patch.object(th, "_login", return_value=None) as login:
            th.retrieve_and_validate_session(state)

        login.assert_called_once()
        self.assertIsNone(state.values["database"]("sessions").retrieve("th"))

    def test_corrupt_stored_session_triggers_new_login(self):
        state = make_shared_state()
        state.values["database"]("sessions").update_store("th", "not-a-session")

        with patch.object(th, "_login", return_value=None) as login:
            th.retrieve_and_validate_session(state)

        login.assert_called_once()
        self.assertIsNone(state.values["database"]("sessions").retrieve("th"))


class ThFetchTests(CryptoTestCase):
    def fetch(self, state, sessions, **patches):
        with (
            patch.object(th, "_new_session", side_effect=sessions),
            patch("quasarr.providers.sessions.th.clear_hostname_issue"),
            patch("quasarr.providers.sessions.th.mark_hostname_issue") as mark,
        ):
            self.mark = mark
            return th.fetch_via_requests_session(state, "GET", "https://th.invalid/x")

    def test_page_is_returned_and_rotated_cookie_stored(self):
        state = make_shared_state()
        store_session(state)
        rotated = "sid=new; Path=/; HttpOnly; Secure; SameSite=Lax"
        sess, _ = make_session([reply(200, HOME_HTML, cookies=[rotated])])

        r = self.fetch(state, [sess])

        self.assertEqual(HOME_HTML, r.text)
        self.assertEqual({"sid": "new"}, stored_cookies(state))

    def test_expired_session_is_renewed_through_verified_login(self):
        state = make_shared_state()
        store_session(state)
        expired, _ = make_session(
            [reply(302, location="/accedi?next=%2Fx"), reply(200, LOGIN_HTML)]
        )
        reloaded, _ = make_session([])
        page = "<html><body><main>Synthetic page</main></body></html>"
        fresh, fresh_adapter = make_session(
            [login_ok(), reply(200, HOME_HTML), reply(200, page)]
        )

        r = self.fetch(state, [expired, reloaded, fresh])

        self.assertEqual(page, r.text)
        self.mark.assert_not_called()
        self.assertEqual(
            [
                "https://th.invalid/accedi?next=%2F",
                "https://th.invalid/",
                "https://th.invalid/x",
            ],
            [request.url for request, _ in fresh_adapter.requests],
        )
        self.assertEqual({"sid": "synthetic-session"}, stored_cookies(state))

    def test_expired_session_with_unverified_new_login_raises_skipped(self):
        state = make_shared_state()
        store_session(state)
        expired, _ = make_session(
            [reply(302, location="/accedi?next=%2Fx"), reply(200, LOGIN_HTML)]
        )
        reloaded, _ = make_session([])
        fresh, _ = make_session([login_ok(), reply(200, PUBLIC_HTML)])

        with self.assertRaises(th.SkippedSiteError):
            self.fetch(state, [expired, reloaded, fresh])

        self.assertIsNone(state.values["database"]("sessions").retrieve("th"))

    def test_login_page_after_new_login_raises(self):
        state = make_shared_state()
        store_session(state)
        first, _ = make_session([reply(200, LOGIN_HTML)])
        reloaded, _ = make_session([])
        second, _ = make_session(
            [login_ok(), reply(200, HOME_HTML), reply(200, LOGIN_HTML)]
        )

        with self.assertRaises(th.SessionExpiredError):
            self.fetch(state, [first, reloaded, second])

        self.mark.assert_called_once_with(
            "th", "session", "Session expired after new login"
        )
        self.assertIsNone(state.values["database"]("sessions").retrieve("th"))

    def test_unusable_site_raises_skipped(self):
        state = make_shared_state(password="")
        with self.assertRaises(th.SkippedSiteError):
            self.fetch(state, [])

    def test_fetch_timeout_propagates(self):
        state = make_shared_state()
        store_session(state)
        sess, _ = make_session([requests.ReadTimeout("synthetic timeout")])

        with self.assertRaises(requests.ReadTimeout):
            self.fetch(state, [sess])


class ThConfigTests(unittest.TestCase):
    def test_hostname_and_credentials_use_native_config(self):
        from quasarr.storage.config import Config

        hostnames = [key for key, _, _ in Config._DEFAULT_CONFIG["Hostnames"]]
        self.assertIn("th", hostnames)
        self.assertEqual(len(hostnames), len(set(hostnames)))
        self.assertEqual(
            [
                ("user", "secret", ""),
                ("password", "secret", ""),
                ("releases_path", "str", "/releases"),
                ("movies_kind", "str", ""),
                ("shows_kind", "str", ""),
                ("downloads_enabled", "bool", "False"),
                ("authorized_pages", "str", ""),
            ],
            Config._DEFAULT_CONFIG["TH"],
        )


def response(body, content_type, url="https://th.invalid/x"):
    r = requests.Response()
    r.status_code = 200
    r._content = body.encode("utf-8")
    r.headers["Content-Type"] = content_type
    r.url = url
    return r


class ThSessionExpiryDetectionTests(unittest.TestCase):
    def test_regular_page_is_not_expired(self):
        self.assertFalse(th.is_session_expired(response(HOME_HTML, "text/html"), HOST))

    def test_non_html_body_is_not_parsed_as_login_page(self):
        r = response(LOGIN_HTML, "application/json", "https://th.invalid/file")
        self.assertFalse(th.is_session_expired(r, HOST))

    def test_login_page_is_expired(self):
        self.assertTrue(th.is_session_expired(response(LOGIN_HTML, "text/html"), HOST))


if __name__ == "__main__":
    unittest.main()
