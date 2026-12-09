# SPDX-License-Identifier: MIT

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

import requests
import responses
from bs4 import BeautifulSoup
from responses.matchers import query_string_matcher

from amazonauth.conf import AmazonAuthConfig
from amazonauth.constants import AuthConstants
from amazonauth.exception import (AmazonAuthSignInError, AmazonAuthRedirectError, AmazonAuthError,
                                  AmazonAuthWafSolverError)
from amazonauth.forms import AcicAuthBlocker, AuthForm, JSAuthBlocker, MfaDeviceSelectForm
from amazonauth.selectors import AuthSelectors
from amazonauth.session import AmazonSession, IODefault
from amazonauth.util import AmazonSessionResponse
from tests._auth_form_stubs import OtherStubAuthForm, StubAuthForm
from tests.unittestcase import UnitTestCase


class TestSession(UnitTestCase):
    def setUp(self):
        super().setUp()

        self.amazon_session = AmazonSession("some-username@gmail.com",
                                            "some-password",
                                            config=self.test_config)

    @responses.activate
    def test_import_cookies_without_verification(self):
        # GIVEN
        self.amazon_session.session.cookies.set("old", "stale", domain=".amazon.com")
        self.amazon_session.is_authenticated = True
        self.amazon_session._sign_in_required = True
        cookies = [{"name": "x-main", "value": "signed-in", "domain": ".amazon.com", "path": "/",
                    "secure": True, "expires": -1},
                   {"name": "session-id", "value": "session", "domain": "www.amazon.com", "path": "/orders",
                    "secure": True, "expires": 2000000000},
                   {"name": "foreign", "value": "ignored", "domain": ".amazon.de"},
                   {"name": "suffix", "value": "ignored", "domain": "notamazon.com"},
                   {"name": "prefix", "value": "ignored", "domain": "amazon.com.example.com"},
                   {"name": "hostless", "value": "ignored"}]

        # WHEN
        self.amazon_session.import_cookies(cookies, verify=False)

        # THEN
        self.assertEqual(0, len(responses.calls))
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertFalse(self.amazon_session._sign_in_required)
        restored = AmazonSession(config=self.test_config)
        self.assertEqual({"x-main": "signed-in", "session-id": "session"}, restored.session.cookies.get_dict())
        attributes = {cookie.name: cookie for cookie in restored.session.cookies}
        self.assertTrue(attributes["x-main"].secure)
        self.assertIsNone(attributes["x-main"].expires)
        self.assertEqual(".amazon.com", attributes["x-main"].domain)
        self.assertEqual("/orders", attributes["session-id"].path)
        self.assertEqual(2000000000, attributes["session-id"].expires)
        if sys.platform != "win32":
            self.assertEqual(0o600, os.stat(self.test_config.cookie_jar_path).st_mode & 0o777)

    @responses.activate
    def test_import_cookies_keeps_zero_expiry(self):
        # WHEN
        self.amazon_session.import_cookies(
            [{"name": "expired", "value": "old", "domain": ".amazon.com", "expires": 0}], verify=False)

        # THEN
        restored = AmazonSession(config=self.test_config)
        self.assertEqual(0, next(iter(restored.session.cookies)).expires)
        request = restored.session.prepare_request(requests.Request("GET", self.test_config.constants.BASE_URL))
        self.assertNotIn("expired=old", request.headers.get("Cookie", ""))
        self.assertEqual(0, len(responses.calls))

    @responses.activate
    def test_import_cookies_verifies_by_default(self):
        # GIVEN
        check_response = self.given_session_check_page_exists()
        self.amazon_session._sign_in_required = True

        # WHEN
        self.amazon_session.import_cookies([{"name": "x-main", "value": "signed-in", "domain": ".amazon.com"}])

        # THEN
        self.assertEqual(1, check_response.call_count)
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assertFalse(self.amazon_session._sign_in_required)
        self.assertEqual("signed-in", AmazonSession(config=self.test_config).session.cookies.get("x-main"))

    @responses.activate
    def test_import_cookies_rejects_missing_auth_cookies(self):
        # GIVEN
        self.amazon_session.is_authenticated = True

        # WHEN
        with self.assertRaises(AmazonAuthSignInError):
            self.amazon_session.import_cookies([{"name": "x-main", "value": "foreign", "domain": ".amazon.de"}])

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertEqual(0, len(responses.calls))

    @responses.activate
    def test_import_cookies_rejects_expired_session(self):
        # GIVEN
        self.given_authenticated_url_redirects_to_login()
        self.given_login_responses_success()
        self.amazon_session.is_authenticated = True

        # WHEN
        with self.assertRaises(AmazonAuthSignInError):
            self.amazon_session.import_cookies([{"name": "x-main", "value": "expired", "domain": ".amazon.com"}])

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertTrue(self.amazon_session._sign_in_required)

    @responses.activate
    def test_import_cookies_propagates_verification_error(self):
        # GIVEN
        self.given_session_check_page_exists(status=503)
        self.amazon_session.is_authenticated = True

        # WHEN
        with self.assertRaises(AmazonAuthError):
            self.amazon_session.import_cookies([{"name": "x-main", "value": "session", "domain": ".amazon.com"}])

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)

    @responses.activate
    def test_import_cookies_uses_configured_site(self):
        # GIVEN
        config = AmazonAuthConfig(data={"domain": "amazon.de"})
        session = AmazonSession(config=config)

        # WHEN
        session.import_cookies([{"name": "x-main", "value": "de", "domain": ".amazon.de"},
                                {"name": "foreign", "value": "com", "domain": ".amazon.com"}], verify=False)

        # THEN
        self.assertEqual({"x-main": "de"}, AmazonSession(config=config).session.cookies.get_dict())
        self.assertEqual(0, len(responses.calls))

    @responses.activate
    def test_login(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        self.given_login_responses_success()

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assert_login_responses_success()

    @responses.activate
    def test_login_claim(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        self.given_login_claim_responses_success()

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assert_login_responses_success()

    @responses.activate
    def test_login_email_only_claim(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        self.given_login_email_only_claim_responses_success()

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assert_login_responses_success()

    @responses.activate
    @patch("builtins.input", return_value="123456")
    def test_login_passkey_claim_chooses_password(self, input_mock):
        # GIVEN
        self.given_unauthenticated_home_page()
        self.given_login_passkey_claim_responses_success()

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assert_login_responses_success()
        self.assertEqual(1, self.password_challenge_response.call_count)
        self.assertEqual(1, self.password_response.call_count)
        self.assertEqual(1, input_mock.call_count)

    @responses.activate
    def test_login_email_only_claim_invalid_password(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin-claim-username-email-only-claim.html"), "r",
                  encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-claim-invalid-password.html"), "r",
                  encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_CLAIM_URL,
                body=f.read(),
                status=200,
            )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertEqual("Error from Amazon: There was a problem. Your email or password was incorrect. Please try "
                         "again.", str(cm.exception))
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)

    @responses.activate
    def test_login_bad_index_retries(self):
        # GIVEN
        with open(os.path.join(self.RESOURCES_DIR, "auth", "unauth-bad-index.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.BASE_URL,
                body=f.read(),
                status=200,
            )
        self.given_unauthenticated_home_page()
        self.given_login_claim_responses_success()

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assertEqual(1, resp1.call_count)
        self.assert_login_responses_success()

    @responses.activate
    def test_logout(self):
        # GIVEN
        signout_response = self.given_logout_response_success()
        self.amazon_session.is_authenticated = True
        old_session = self.amazon_session.session

        # WHEN
        self.amazon_session.logout()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertNotEqual(old_session, self.amazon_session.session)
        self.assertEqual(1, signout_response.call_count)

    @responses.activate
    def test_login_password_form_using_get_fails(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            signin_html = f.read().replace('<form name="signIn" method="post"', '<form name="signIn" method="get"')
        responses.add(responses.GET, self.test_config.constants.SIGN_IN_URL, body=signin_html, status=200)

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertIn("your password was not sent", str(cm.exception))
        self.assertFalse(any("some-password" in call.request.url for call in responses.calls))

    @responses.activate
    def test_debug_logs_request_url_without_params(self):
        # GIVEN
        amazon_session = AmazonSession("some-username@gmail.com",
                                       "some-password",
                                       debug=True,
                                       config=self.test_config)
        url = f"{self.test_config.constants.BASE_URL}/some/page"
        responses.add(responses.GET, url, body="<html></html>", status=200)

        # WHEN
        with self.assertLogs("amazonauth.session", level="DEBUG") as logs:
            amazon_session.get(url, params={"startIndex": "10"})

        # THEN
        self.assertIn(f"DEBUG:amazonauth.session:GET request: {url}", logs.output)
        self.assertIn(f"DEBUG:amazonauth.session:Response: 200 - {url}?startIndex=10", logs.output)

    @responses.activate
    def test_debug_write_provisions_output_dir(self):
        # GIVEN a debug session whose output dir does not exist (the config no longer creates it)
        self.assertFalse(os.path.exists(self.test_output_dir))
        amazon_session = AmazonSession("some-username@gmail.com",
                                       "some-password",
                                       debug=True,
                                       config=self.test_config)
        responses.add(responses.GET,
                      f"{self.test_config.constants.BASE_URL}/some/page",
                      body="<html><body>debug page</body></html>",
                      status=200)

        # WHEN
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page")

        # THEN the debug write provisioned the output dir itself
        self.assertTrue(os.path.exists(self.test_output_dir))
        self.assertEqual(1, len(os.listdir(self.test_output_dir)))

    @responses.activate
    def test_request_cookies(self):
        # GIVEN
        config = AmazonAuthConfig(data={
            "constants_class": "tests.test_session.RequestCookiesConstants",
            "domain": "amazon.de",
            "output_dir": self.test_output_dir,
            "cookie_jar_path": self.test_cookie_jar_path,
        })
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=config)
        amazon_session.session.cookies.set("lc-acbde", "de_DE", domain=".amazon.de", path="/")
        amazon_session.session.cookies.set("session-id", "some-session-id", domain=".amazon.de", path="/")
        url = f"{config.constants.BASE_URL}/some/page"
        responses.add(responses.GET, url, body="<html></html>", status=200,
                      headers={"Set-Cookie": "lc-acbde=de_DE; Domain=.amazon.de; Path=/"})

        # WHEN
        amazon_session.get(url)
        amazon_session.get(url)

        # THEN
        for call in responses.calls:
            cookie_header = call.request.headers["Cookie"]
            self.assertIn("lc-acbde=en_GB", cookie_header)
            self.assertNotIn("de_DE", cookie_header)
            self.assertIn("session-id=some-session-id", cookie_header)

    @responses.activate
    def test_only_language_cookie_by_default(self):
        # GIVEN
        url = f"{self.test_config.constants.BASE_URL}/some/page"
        responses.add(responses.GET, url, body="<html></html>", status=200)

        # WHEN
        self.amazon_session.get(url)

        # THEN
        self.assertEqual("lc-main=en_US", responses.calls[0].request.headers["Cookie"])

    @responses.activate
    def test_session_cookie_sent_to_amazon(self):
        # GIVEN
        self.amazon_session.session.cookies.set("session-token", "some-token", domain=".amazon.com", path="/")
        url = f"{self.test_config.constants.BASE_URL}/some/page"
        responses.add(responses.GET, url, body="<html></html>", status=200)

        # WHEN
        self.amazon_session.get(url)

        # THEN
        self.assertNotIn("Host", responses.calls[0].request.headers)
        self.assertIn("session-token=some-token", responses.calls[0].request.headers["Cookie"])

    @responses.activate
    def test_session_cookie_not_sent_on_off_site_redirect(self):
        # GIVEN
        self.amazon_session.session.cookies.set("session-token", "some-token", domain=".amazon.com", path="/")
        url = f"{self.test_config.constants.BASE_URL}/some/page"
        off_site_url = "https://evil.example/x"
        responses.add(responses.GET, url, status=302, headers={"Location": off_site_url})
        responses.add(responses.GET, off_site_url, body="<html></html>", status=200)

        # WHEN
        self.amazon_session.get(url)

        # THEN
        self.assertIn("session-token=some-token", responses.calls[0].request.headers["Cookie"])
        self.assertEqual(off_site_url, responses.calls[1].request.url)
        self.assertNotIn("Cookie", responses.calls[1].request.headers)

    @responses.activate
    def test_caller_host_header_does_not_send_session_cookie_off_site(self):
        # GIVEN
        self.amazon_session.session.cookies.set("session-token", "some-token", domain=".amazon.com", path="/")
        off_site_url = "https://evil.example/x"
        responses.add(responses.GET, off_site_url, body="<html></html>", status=200)

        for host_header in ("Host", "host", "HOST"):
            with self.subTest(host_header=host_header):
                # WHEN
                self.amazon_session.get(off_site_url, headers={host_header: "www.amazon.com"})

                # THEN
                self.assertNotIn("Host", responses.calls[-1].request.headers)
                self.assertNotIn("Cookie", responses.calls[-1].request.headers)

    def test_legacy_cookie_jar_loads_with_site_domain(self):
        # GIVEN
        self.given_persisted_session_exists()

        # WHEN
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)

        # THEN
        cookies = {cookie.name: cookie.domain for cookie in amazon_session.session.cookies}
        self.assertEqual(".amazon.com", cookies["x-main"])
        self.assertEqual(".amazon.com", cookies["session-id"])

    @responses.activate
    def test_site_session_persisted_to_own_cookie_jar(self):
        # GIVEN
        self.given_persisted_session_exists()
        with open(self.test_cookie_jar_path, "r", encoding="utf-8") as f:
            shared_before = f.read()
        config = AmazonAuthConfig(data={"domain": "amazon.de", "output_dir": self.test_output_dir})
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=config)
        url = f"{config.constants.BASE_URL}/some/page"
        responses.add(responses.GET, url, body="<html></html>", status=200,
                      headers={"Set-Cookie": "session-id=de-session-id; Domain=.amazon.de; Path=/"})

        # WHEN
        amazon_session.get(url, persist_cookies=True)

        # THEN the amazon.com session is untouched
        self.assertEqual(os.path.join(os.path.dirname(self.test_cookie_jar_path), "cookies.amazon.de.json"),
                         config.cookie_jar_path)
        with open(config.cookie_jar_path, "r", encoding="utf-8") as f:
            persisted = json.loads(f.read())
        self.assertEqual(["de-session-id"], [cookie["value"] for cookie in persisted
                                             if cookie["name"] == "session-id" and cookie["domain"] == ".amazon.de"])
        with open(self.test_cookie_jar_path, "r", encoding="utf-8") as f:
            self.assertEqual(shared_before, f.read())

    @responses.activate
    def test_site_logout_keeps_other_site_session(self):
        # GIVEN
        self.given_persisted_session_exists()
        with open(self.test_cookie_jar_path, "r", encoding="utf-8") as f:
            shared_before = f.read()
        config = AmazonAuthConfig(data={"domain": "amazon.de", "output_dir": self.test_output_dir})
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=config)
        responses.add(responses.GET, config.constants.SIGN_OUT_URL, body="<html></html>", status=200)

        # WHEN
        amazon_session.logout()

        # THEN
        with open(self.test_cookie_jar_path, "r", encoding="utf-8") as f:
            self.assertEqual(shared_before, f.read())
        self.assertTrue(os.path.exists(config.cookie_jar_path))

    def test_site_session_loads_from_shared_cookie_jar(self):
        # GIVEN a session saved before each site had its own jar
        with open(self.test_cookie_jar_path, "w", encoding="utf-8") as f:
            f.write(json.dumps([
                {"name": "x-acbde", "value": "de-main", "domain": ".amazon.de", "path": "/"},
                {"name": "x-main", "value": "com-main", "domain": ".amazon.com", "path": "/"},
                {"name": "x-main", "value": "au-main", "domain": ".amazon.com.au", "path": "/"},
            ]))

        # WHEN
        de_session = AmazonSession("some-username@gmail.com", "some-password",
                                   config=AmazonAuthConfig(data={"domain": "amazon.de"}))
        com_session = AmazonSession("some-username@gmail.com", "some-password",
                                    config=AmazonAuthConfig(data={"domain": "amazon.com"}))

        # THEN another site gets only its own cookies, and amazon.com keeps the jar as it is
        self.assertEqual({("x-acbde", ".amazon.de")},
                         {(cookie.name, cookie.domain) for cookie in de_session.session.cookies
                          if cookie.name.startswith("x-")})
        self.assertFalse(os.path.exists(de_session.config.cookie_jar_path))
        self.assertEqual({("x-acbde", ".amazon.de"), ("x-main", ".amazon.com"), ("x-main", ".amazon.com.au")},
                         {(cookie.name, cookie.domain) for cookie in com_session.session.cookies
                          if cookie.name.startswith("x-")})

    def test_site_cookie_jar_preferred_over_shared_cookie_jar(self):
        # GIVEN
        config = AmazonAuthConfig(data={"domain": "amazon.de"})
        with open(self.test_cookie_jar_path, "w", encoding="utf-8") as f:
            f.write(json.dumps([{"name": "x-acbde", "value": "old", "domain": ".amazon.de", "path": "/"}]))
        with open(config.cookie_jar_path, "w", encoding="utf-8") as f:
            f.write(json.dumps([{"name": "x-acbde", "value": "new", "domain": ".amazon.de", "path": "/"}]))

        # WHEN
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=config)

        # THEN
        self.assertEqual(["new"], [cookie.value for cookie in amazon_session.session.cookies
                                   if cookie.name == "x-acbde"])

    @responses.activate
    def test_reissued_cookie_replaces_persisted_cookie(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        self.given_response_reissues_cookie("x-main", "reissued-main")

        # WHEN
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page")

        # THEN
        self.assertEqual(1, len([cookie for cookie in amazon_session.session.cookies if cookie.name == "x-main"]))
        persisted = self.read_persisted_cookies()
        self.assertEqual(["reissued-main"], [cookie["value"] for cookie in persisted if cookie["name"] == "x-main"])
        self.assertEqual(".amazon.com", [cookie["domain"] for cookie in persisted if cookie["name"] == "x-main"][0])

    @responses.activate
    def test_unchanged_cookies_are_not_persisted(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        with open(self.test_config.cookie_jar_path, "r", encoding="utf-8") as f:
            persisted_before = f.read()
        url = f"{self.test_config.constants.BASE_URL}/some/page"
        responses.add(responses.GET, url, body="<html></html>", status=200)

        # WHEN
        amazon_session.get(url)

        # THEN
        with open(self.test_config.cookie_jar_path, "r", encoding="utf-8") as f:
            self.assertEqual(persisted_before, f.read())

    @responses.activate
    def test_reissued_cookie_is_not_persisted_over_a_newer_save_by_another_process(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        newer_sign_in = [{"name": "x-main", "value": "newer-sign-in", "domain": ".amazon.com", "path": "/"}]
        with open(self.test_config.cookie_jar_path, "w", encoding="utf-8") as f:
            f.write(json.dumps(newer_sign_in))
        saved_at = os.path.getmtime(self.test_config.cookie_jar_path) + 10
        os.utime(self.test_config.cookie_jar_path, (saved_at, saved_at))
        self.given_response_reissues_cookie("x-main", "stale-reissue")

        # WHEN
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page")

        # THEN
        self.assertEqual(newer_sign_in, self.read_persisted_cookies())

    @responses.activate
    def test_reissued_cookie_is_persisted_again_after_this_session_saved(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        self.given_response_reissues_cookie("x-main", "first-reissue")
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page")
        self.given_response_reissues_cookie("x-main", "second-reissue")

        # WHEN
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page")

        # THEN
        self.assertEqual(["second-reissue"],
                         [cookie["value"] for cookie in self.read_persisted_cookies() if cookie["name"] == "x-main"])

    @responses.activate
    def test_reissued_cookie_is_not_persisted_when_persist_cookies_is_false(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        with open(self.test_config.cookie_jar_path, "r", encoding="utf-8") as f:
            persisted_before = f.read()
        self.given_response_reissues_cookie("x-main", "reissued-main")

        # WHEN
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page", persist_cookies=False)

        # THEN
        with open(self.test_config.cookie_jar_path, "r", encoding="utf-8") as f:
            self.assertEqual(persisted_before, f.read())

    @responses.activate
    def test_reissued_cookie_is_persisted_when_no_jar_existed_at_load(self):
        # GIVEN
        self.assertFalse(os.path.exists(self.test_config.cookie_jar_path))
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        self.given_response_reissues_cookie("x-main", "reissued-main")

        # WHEN
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page")

        # THEN
        self.assertEqual(["reissued-main"],
                         [cookie["value"] for cookie in self.read_persisted_cookies() if cookie["name"] == "x-main"])
        self.assertEqual(os.path.getmtime(self.test_config.cookie_jar_path), amazon_session.cookie_jar_mtime)
        self.assertEqual([], [name for name in os.listdir(os.path.dirname(self.test_config.cookie_jar_path))
                              if name.endswith(".tmp")])

    @unittest.skipIf(sys.platform == "win32", reason="Windows does not support POSIX file permissions")
    @responses.activate
    def test_debug_page_and_output_dir_are_owner_only(self):
        # GIVEN
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", debug=True,
                                       config=self.test_config)
        responses.add(responses.GET, f"{self.test_config.constants.BASE_URL}/some/page",
                      body="<html><body>debug page</body></html>", status=200)

        # WHEN
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page")

        # THEN
        self.assertEqual(0o700, os.stat(self.test_output_dir).st_mode & 0o777)
        page_name = os.listdir(self.test_output_dir)[0]
        self.assertEqual(0o600, os.stat(os.path.join(self.test_output_dir, page_name)).st_mode & 0o777)

    @responses.activate
    def test_redirect_to_http_is_refused(self):
        # GIVEN
        amazon_session = AmazonSession(config=self.test_config)
        amazon_session.session.cookies.set("at-main", "auth-token-value", domain=".amazon.com", path="/")
        responses.add(responses.GET, "https://www.amazon.com/some/page", status=302,
                      headers={"Location": "http://www.amazon.com/other/page"})
        insecure_response = responses.add(responses.GET, "http://www.amazon.com/other/page", body="insecure")

        # WHEN
        with self.assertRaises(AmazonAuthError) as cm:
            amazon_session.get("https://www.amazon.com/some/page")

        # THEN
        self.assertIn("which isn't over https", str(cm.exception))
        self.assertEqual(0, insecure_response.call_count)

    @responses.activate
    def test_redirect_resending_data_to_another_site_is_refused(self):
        # GIVEN
        amazon_session = AmazonSession(config=self.test_config)
        responses.add(responses.POST, "https://www.amazon.com/ap/signin", status=307,
                      headers={"Location": "https://other.example/collect"})
        other_site_response = responses.add(responses.POST, "https://other.example/collect", body="collected")

        # WHEN
        with self.assertRaises(AmazonAuthError) as cm:
            amazon_session.post("https://www.amazon.com/ap/signin", data={"password": "some-password"})

        # THEN
        self.assertIn("would send the request's data to another site", str(cm.exception))
        self.assertEqual(0, other_site_response.call_count)

    @responses.activate
    def test_redirect_to_another_site_drops_origin_referer_and_cookies(self):
        # GIVEN
        amazon_session = AmazonSession(config=self.test_config)
        amazon_session.session.cookies.set("at-main", "auth-token-value", domain=".amazon.com", path="/")
        responses.add(responses.GET, "https://www.amazon.com/some/invoice", status=302,
                      headers={"Location": "https://files.example/invoice.pdf"})
        other_site_response = responses.add(responses.GET, "https://files.example/invoice.pdf", body=b"%PDF")

        # WHEN
        amazon_session.get("https://www.amazon.com/some/invoice", binary=True)

        # THEN
        request = other_site_response.calls[0].request
        self.assertNotIn("Origin", request.headers)
        self.assertNotIn("Referer", request.headers)
        self.assertNotIn("auth-token-value", request.headers.get("Cookie", ""))

    @responses.activate
    def test_redirect_within_the_site_keeps_data_and_headers(self):
        # GIVEN
        amazon_session = AmazonSession(config=self.test_config)
        responses.add(responses.POST, "https://www.amazon.com/ap/signin", status=307,
                      headers={"Location": "https://na.account.amazon.com/ap/signin"})
        same_site_response = responses.add(responses.POST, "https://na.account.amazon.com/ap/signin", body="ok")

        # WHEN
        amazon_session.post("https://www.amazon.com/ap/signin", data={"email": "some-username@gmail.com"})

        # THEN
        request = same_site_response.calls[0].request
        self.assertEqual("email=some-username%40gmail.com", request.body)
        self.assertIn("Origin", request.headers)
        self.assertIn("Referer", request.headers)

    @unittest.skipIf(sys.platform == "win32", reason="Windows does not support POSIX file permissions")
    @responses.activate
    def test_persisted_cookie_jar_is_owner_only(self):
        # GIVEN
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        self.given_response_reissues_cookie("x-main", "reissued-main")

        # WHEN
        amazon_session.get(f"{self.test_config.constants.BASE_URL}/some/page")

        # THEN
        self.assertEqual(0o600, os.stat(self.test_config.cookie_jar_path).st_mode & 0o777)

    def test_js_challenge_message_when_browser_extra_installed(self):
        # GIVEN
        blocker = JSAuthBlocker(self.test_config, "not a robot")
        parsed = BeautifulSoup("<html><body>Verify that you're not a robot</body></html>", "html.parser")

        # WHEN
        with patch("amazonauth.forms.importlib.util.find_spec", return_value=MagicMock()):
            with self.assertRaises(AmazonAuthSignInError) as cm:
                blocker.select_form(self.amazon_session, parsed)

        # THEN
        self.assertIn("Add amazonauth.contrib.browser.playwright.PlaywrightAcicForm, then "
                      "amazonauth.contrib.browser.playwright.PlaywrightJSAuthForm, to auth_forms_classes",
                      str(cm.exception))
        self.assertNotIn("pip install", str(cm.exception))

    def test_js_challenge_message_when_browser_extra_not_installed(self):
        # GIVEN
        blocker = JSAuthBlocker(self.test_config, "not a robot")
        parsed = BeautifulSoup("<html><body>Verify that you're not a robot</body></html>", "html.parser")

        # WHEN
        with patch("amazonauth.forms.importlib.util.find_spec", return_value=None):
            with self.assertRaises(AmazonAuthSignInError) as cm:
                blocker.select_form(self.amazon_session, parsed)

        # THEN
        self.assertIn("`pip install amazon-auth[browser]`", str(cm.exception))
        self.assertNotIn("auth_forms_classes", str(cm.exception))

    def given_response_reissues_cookie(self, name, value):
        responses.upsert(responses.GET,
                         f"{self.test_config.constants.BASE_URL}/some/page",
                         body="<html></html>",
                         status=200,
                         headers={"Set-Cookie": f"{name}={value}; Domain=.amazon.com; Path=/; Secure"})

    def read_persisted_cookies(self):
        with open(self.test_config.cookie_jar_path, "r", encoding="utf-8") as f:
            return json.loads(f.read())

    @responses.activate
    def test_login_claim_invalid_username(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin-claim-username.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-intent.html"), "r",
                  encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_CLAIM_URL,
                body=f.read(),
                status=200,
            )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertIn("Error from Amazon: Looks like you're new to Amazon", str(cm.exception))
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)

    @responses.activate
    def test_login_invalid_username(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-invalid-email.html"), "r",
                  encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertIn("Error from Amazon: There was a problem. We cannot find an account with that "
                      "email address.", str(cm.exception))
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)

    @responses.activate
    def test_login_invalid_password(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-invalid-password.html"), "r",
                  encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertEqual("Error from Amazon: There was a problem. Your password is incorrect.", str(cm.exception))
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)

    @responses.activate
    @patch("builtins.input")
    def test_mfa(self, input_mock):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-mfa.html"), "r", encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "orders", "order-history-2018-0.html"), "r", encoding="utf-8") as f:
            resp3 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assertEqual(1, input_mock.call_count)
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)
        self.assertEqual(1, resp3.call_count)

    @responses.activate
    @patch("builtins.input")
    def test_new_otp(self, input_mock):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-new-otp.html"), "r", encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-mfa.html"), "r", encoding="utf-8") as f:
            resp3 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "orders", "order-history-2018-0.html"), "r", encoding="utf-8") as f:
            resp4 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assertEqual(2, input_mock.call_count)
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)
        self.assertEqual(1, resp3.call_count)
        self.assertEqual(1, resp4.call_count)

    @responses.activate
    def test_amazon_blocks_auth(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        resp2 = responses.add(
            responses.POST,
            self.test_config.constants.SIGN_IN_URL,
            status=503
        )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)
        self.assertIn("The page https://www.amazon.com/ap/signin returned 503. Amazon had an issue on "
                      "their end, or may be temporarily blocking your requests.", str(cm.exception))

    @unittest.skipIf(sys.platform == "win32", reason="Windows does not respect PIL's show() method in tests")
    @responses.activate
    @patch("builtins.input")
    @patch("PIL.Image.Image.show")
    def test_captcha_prompts_for_characters(self, show_mock, input_mock):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        resp2 = responses.add(
            responses.POST,
            self.test_config.constants.SIGN_IN_URL,
            status=302,
            headers={"Location": f"{self.test_config.constants.BASE_URL}/ap/cvf/request"}
        )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-captcha-1.html"), "r", encoding="utf-8") as f:
            resp3 = responses.add(
                responses.GET,
                f"{self.test_config.constants.BASE_URL}/ap/cvf/request",
                body=f.read(),
                status=200
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "captcha_hard.jpg"), "rb") as f:
            resp4 = responses.add(
                responses.GET,
                "https://opfcaptcha-prod.s3.amazonaws.com/d32ff4fa043d4f969a1693adfb5d663a.jpg",
                body=f.read(),
                headers={"Content-Type": "image/jpeg"},
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "orders", "order-history-2018-0.html"), "r", encoding="utf-8") as f:
            resp5 = responses.add(
                responses.POST,
                f"{self.test_config.constants.BASE_URL}/ap/cvf/verify",
                body=f.read(),
                status=200,
            )

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assertEqual(1, input_mock.call_count)
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)
        self.assertEqual(1, resp3.call_count)
        self.assertEqual(1, resp4.call_count)
        self.assertEqual(1, resp5.call_count)

    @unittest.skipIf(sys.platform == "win32", reason="Windows does not respect PIL's show() method in tests")
    @responses.activate
    @patch("builtins.input", return_value="FBJRAC")
    @patch("PIL.Image.Image.show")
    def test_captcha_loop_retries_exhausted(self, show_mock, input_mock):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-captcha-2.html"), "r", encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "captcha_easy.jpg"), "rb") as f:
            resp3 = responses.add(
                responses.GET,
                "https://images-na.ssl-images-amazon.com/captcha/ddwwidnf/Captcha_gmwackhtzu.jpg",
                body=f.read(),
                headers={"Content-Type": "image/jpeg"},
                status=200,
            )
        resp4 = responses.add(
            responses.GET,
            f"{self.test_config.constants.BASE_URL}/errors/validateCaptcha",
            status=302,
            headers={"Location": f"{self.test_config.constants.BASE_URL}/"},
            match=[query_string_matcher(
                "amzn=Ozn2ONrAzGQc1ZETILqvvA%3D%3D&amzn-r=%2Fap%2Fsignin%3Fopenid.pape.max_auth_age%3D900%26"
                "openid.return_to%3Dhttps%253A%252F%252Fwww.amazon.com%253F%26openid.assoc_handle%3Dusflex%2"
                "6openid.mode%3Dcheckid_setup%26openid.ns%3Dhttp%253A%252F%252Fspecs.openid.net%252Fauth%252"
                "F2.0&amzn-pt=AuthenticationPortal&field-keywords=FBJRAC")],
        )
        # Successful Captcha redirects us back to the home page, which should restart the auth flow
        with open(os.path.join(self.RESOURCES_DIR, "index.html"), "r", encoding="utf-8") as f:
            resp5 = responses.add(
                responses.GET,
                f"{self.test_config.constants.BASE_URL}/",
                body=f.read(),
                status=200,
            )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertEqual(5, resp1.call_count)
        self.assertEqual(5, resp2.call_count)
        self.assertEqual(5, resp3.call_count)
        self.assertEqual(5, resp4.call_count)
        self.assertEqual(5, resp5.call_count)
        self.assertIn("Sign-in attempts exhausted.", str(cm.exception))

    @responses.activate
    def test_captcha_fields_keywords_1(self):
        # GIVEN
        self.given_unauthenticated_home_page("captcha-field-keywords.html")
        resp1 = responses.add(
            responses.GET,
            f"{self.test_config.constants.BASE_URL}/errors/validateCaptcha",
            status=302,
            headers={"Location": f"{self.test_config.constants.BASE_URL}/"},
            match=[query_string_matcher(
                "amzn=JC7LJGBaJlGTFs1Ao3s3XA%3D%3D&amzn-r=%2F&field-keywords=CJYYPE")],
        )
        # Successful Captcha redirects us back to the home page, which should restart the auth flow
        with open(os.path.join(self.RESOURCES_DIR, "index.html"), "r", encoding="utf-8") as f:
            resp2 = responses.add(
                responses.GET,
                f"{self.test_config.constants.BASE_URL}/",
                body=f.read(),
                status=200,
            )
        self.given_login_responses_success()

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)

    @responses.activate
    def test_captcha_fields_keywords_2(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "captcha-field-keywords.html"), "r",
                  encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200
            )
        resp3 = responses.add(
            responses.GET,
            f"{self.test_config.constants.BASE_URL}/errors/validateCaptcha",
            status=302,
            headers={"Location": f"{self.test_config.constants.BASE_URL}/"},
            match=[query_string_matcher(
                "amzn=JC7LJGBaJlGTFs1Ao3s3XA%3D%3D&amzn-r=%2F&field-keywords=CJYYPE")],
        )
        # Successful Captcha redirects us back to the home page, which should restart the auth flow
        with open(os.path.join(self.RESOURCES_DIR, "index.html"), "r", encoding="utf-8") as f:
            resp4 = responses.add(
                responses.GET,
                f"{self.test_config.constants.BASE_URL}/",
                body=f.read(),
                status=200,
            )
        self.given_login_responses_success()

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)
        self.assertEqual(1, resp3.call_count)
        self.assertEqual(1, resp4.call_count)

    @responses.activate
    @patch("builtins.input")
    def test_captcha_otp(self, input_mock):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-captcha-otp.html"),
                  "r", encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "orders", "order-history-2018-0.html"),
                  "r", encoding="utf-8") as f:
            resp3 = responses.add(
                responses.POST,
                f"{self.test_config.constants.BASE_URL}/ap/cvf/approval/verifyOtp",
                body=f.read(),
                status=200,
            )

        # WHEN
        self.amazon_session.login()

        # THEN
        self.assertTrue(self.amazon_session.is_authenticated)
        self.assertEqual(1, input_mock.call_count)
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)
        self.assertEqual(1, resp3.call_count)

    @responses.activate
    def test_js_waf_login_blocker(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-js-bot-challenge.html"), "r",
                  encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertIn("Amazon returned a JavaScript-based sign-in challenge.",
                      str(cm.exception))
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)

    @responses.activate
    def test_akamai_interstitial_login_blocker(self):
        # GIVEN
        self.given_unauthenticated_home_page("akamai-interstitial.html")
        signin_response = responses.add(
            responses.GET,
            self.test_config.constants.SIGN_IN_URL,
            status=200,
        )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertIn("Amazon returned a JavaScript-based sign-in challenge.",
                      str(cm.exception))
        self.assertEqual(1, self.index_response.call_count)
        self.assertEqual(0, signin_response.call_count)

    @responses.activate
    def test_acic_login_blocker(self):
        # GIVEN
        self.given_unauthenticated_home_page()
        with open(os.path.join(self.RESOURCES_DIR, "auth", "signin.html"), "r", encoding="utf-8") as f:
            resp1 = responses.add(
                responses.GET,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )
        with open(os.path.join(self.RESOURCES_DIR, "auth", "acic-challenge.html"), "r", encoding="utf-8") as f:
            resp2 = responses.add(
                responses.POST,
                self.test_config.constants.SIGN_IN_URL,
                body=f.read(),
                status=200,
            )

        # WHEN
        with self.assertRaises(AmazonAuthSignInError) as cm:
            self.amazon_session.login()

        # THEN
        self.assertFalse(self.amazon_session.is_authenticated)
        self.assertIn("Amazon returned a JavaScript-based sign-in challenge.",
                      str(cm.exception))
        self.assertEqual(1, resp1.call_count)
        self.assertEqual(1, resp2.call_count)

    def _config_with(self, **extra):
        return AmazonAuthConfig(data={
            "output_dir": self.test_output_dir,
            "cookie_jar_path": self.test_cookie_jar_path,
            "auth_reattempt_wait": 0,
            "max_auth_retries": 0,
            **extra,
        })

    def test_auth_forms_classes_loads_single_class(self):
        # GIVEN
        config = self._config_with(auth_forms_classes=["tests._auth_form_stubs.StubAuthForm"])

        # WHEN
        session = AmazonSession("user", "pass", config=config)

        # THEN
        self.assertIsInstance(session.auth_forms[-3], StubAuthForm)
        self.assertIsInstance(session.auth_forms[-1], JSAuthBlocker)

    def test_auth_forms_classes_preserves_order(self):
        # GIVEN
        config = self._config_with(auth_forms_classes=[
            "tests._auth_form_stubs.StubAuthForm",
            "tests._auth_form_stubs.OtherStubAuthForm",
        ])

        # WHEN
        session = AmazonSession("user", "pass", config=config)

        # THEN
        self.assertIsInstance(session.auth_forms[-4], StubAuthForm)
        self.assertIsInstance(session.auth_forms[-3], OtherStubAuthForm)
        self.assertIsInstance(session.auth_forms[-1], JSAuthBlocker)

    def test_auth_forms_classes_non_authform_class_raises(self):
        # GIVEN
        config = self._config_with(auth_forms_classes=["tests._auth_form_stubs.NotAnAuthForm"])

        # WHEN / THEN
        with self.assertRaises(AmazonAuthError) as cm:
            AmazonSession("user", "pass", config=config)
        self.assertIn("NotAnAuthForm", str(cm.exception))
        self.assertIn("AuthForm", str(cm.exception))

    def test_auth_forms_classes_bad_path_raises(self):
        # GIVEN
        config = self._config_with(auth_forms_classes=["nonexistent.module.NotAClass"])

        # WHEN / THEN
        with self.assertRaises(AmazonAuthError) as cm:
            AmazonSession("user", "pass", config=config)
        self.assertIn("nonexistent.module.NotAClass", str(cm.exception))

    def test_auth_forms_classes_empty_matches_default(self):
        # GIVEN
        config_empty = self._config_with(auth_forms_classes=[])
        config_default = self._config_with()

        # WHEN
        session_empty = AmazonSession("user", "pass", config=config_empty)
        session_default = AmazonSession("user", "pass", config=config_default)

        # THEN
        self.assertEqual(
            [type(f) for f in session_empty.auth_forms],
            [type(f) for f in session_default.auth_forms],
        )

    def test_auth_forms_kwarg_bypasses_config(self):
        # GIVEN
        config = self._config_with(auth_forms_classes=["tests._auth_form_stubs.StubAuthForm"])
        custom_forms = [JSAuthBlocker(config, "robot")]

        # WHEN
        session = AmazonSession("user", "pass", config=config, auth_forms=custom_forms)

        # THEN: config's auth_forms_classes is ignored when auth_forms is passed explicitly
        self.assertEqual(custom_forms, session.auth_forms)
        self.assertEqual(1, len(session.auth_forms))

    def test_request_timeout_forwarded(self):
        # GIVEN
        config = self._config_with(request_timeout=10)
        session = AmazonSession("user", "pass", config=config)
        mock_response = MagicMock()
        mock_response.text = ""

        with patch.object(session.session, "request", return_value=mock_response) as mock_request:
            # WHEN
            session.request("GET", "https://www.amazon.com/")

            # THEN
            self.assertEqual(10, mock_request.call_args.kwargs["timeout"])

    def test_request_timeout_not_set_by_default(self):
        # GIVEN
        mock_response = MagicMock()
        mock_response.text = ""

        with patch.object(self.amazon_session.session, "request", return_value=mock_response) as mock_request:
            # WHEN
            self.amazon_session.request("GET", "https://www.amazon.com/")

            # THEN
            self.assertNotIn("timeout", mock_request.call_args.kwargs)

    def test_request_timeout_caller_kwarg_wins(self):
        # GIVEN
        config = self._config_with(request_timeout=10)
        session = AmazonSession("user", "pass", config=config)
        mock_response = MagicMock()
        mock_response.text = ""

        with patch.object(session.session, "request", return_value=mock_response) as mock_request:
            # WHEN
            session.request("GET", "https://www.amazon.com/", timeout=5)

            # THEN
            self.assertEqual(5, mock_request.call_args.kwargs["timeout"])

    @responses.activate
    def test_request_connection_dropped(self):
        # GIVEN
        url = "https://www.amazon.com/"
        responses.add(responses.GET, url,
                      body=requests.ConnectionError("Remote end closed connection without response"))

        # WHEN
        with self.assertRaises(AmazonAuthError) as cm:
            self.amazon_session.get(url)

        # THEN
        self.assertEqual("The page https://www.amazon.com/ returned no response: Remote end closed connection "
                         "without response. Amazon had an issue on their end, or may be temporarily blocking your "
                         "requests. Wait a bit before trying again.", str(cm.exception))
        self.assertIsInstance(cm.exception.__cause__, requests.ConnectionError)

    @responses.activate
    def test_request_timed_out(self):
        # GIVEN
        url = "https://www.amazon.com/"
        responses.add(responses.GET, url, body=requests.ReadTimeout("Read timed out"))

        # WHEN
        with self.assertRaises(AmazonAuthError) as cm:
            self.amazon_session.get(url)

        # THEN
        self.assertIn("returned no response: Read timed out. Amazon had an issue on their end", str(cm.exception))
        self.assertIsInstance(cm.exception.__cause__, requests.ReadTimeout)

    @responses.activate
    def test_request_too_many_redirects(self):
        # GIVEN
        url = "https://www.amazon.com/"
        responses.add(responses.GET, url, body=requests.TooManyRedirects("Exceeded 30 redirects"))

        # WHEN
        with self.assertRaises(AmazonAuthError) as cm:
            self.amazon_session.get(url)

        # THEN
        self.assertEqual("The page https://www.amazon.com/ returned no response: Exceeded 30 redirects.",
                         str(cm.exception))

    def test_credentials_environment_variables_win_over_arguments_and_config(self):
        # GIVEN
        with patch.dict(os.environ, {"AMAZON_USERNAME": "env-username", "AMAZON_OTP_SECRET_KEY": "env-otp"}):
            config = self._config_with(username="config-username", password="config-password")

        # WHEN
        amazon_session = AmazonSession("argument-username", "argument-password", config=config,
                                       otp_secret_key="argument-otp")

        # THEN
        self.assertEqual("env-username", amazon_session.username)
        self.assertEqual("argument-password", amazon_session.password)
        self.assertEqual("env-otp", amazon_session.otp_secret_key)

    @responses.activate
    def test_check_session(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)

        # WHEN
        session_exists = amazon_session.check_session()

        # THEN
        self.assertTrue(session_exists)
        self.assertEqual(0, len(responses.calls))

    @responses.activate
    def test_check_session_no_persisted_session(self):
        # WHEN
        session_exists = self.amazon_session.check_session()
        session_verified = self.amazon_session.check_session(verify=True)

        # THEN
        self.assertFalse(session_exists)
        self.assertFalse(session_verified)
        self.assertEqual(0, len(responses.calls))

    @responses.activate
    def test_check_session_verify(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        history_response = self.given_session_check_page_exists()

        # WHEN
        session_verified = amazon_session.check_session(verify=True)

        # THEN
        self.assertTrue(session_verified)
        self.assertEqual(1, history_response.call_count)

    @responses.activate
    def test_check_session_verify_session_expired(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        auth_redirect_response = self.given_authenticated_url_redirects_to_login()
        self.given_login_responses_success()
        signout_response = self.given_logout_response_success()

        # WHEN
        session_verified = amazon_session.check_session(verify=True)

        # THEN
        self.assertFalse(session_verified)
        self.assertEqual(1, auth_redirect_response.call_count)
        self.assertEqual(0, signout_response.call_count)
        self.assertTrue(amazon_session.auth_cookies_stored())

    @responses.activate
    def test_check_session_verify_renders_login(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        auth_render_response = self.given_authenticated_url_renders_login()

        # WHEN
        session_verified = amazon_session.check_session(verify=True)

        # THEN
        self.assertFalse(session_verified)
        self.assertEqual(1, auth_render_response.call_count)

    @responses.activate
    def test_check_session_verify_response_not_ok(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        history_response = self.given_session_check_page_exists(status=503)

        # WHEN
        with self.assertRaises(AmazonAuthError) as cm:
            amazon_session.check_session(verify=True)

        # THEN
        self.assertNotIsInstance(cm.exception, AmazonAuthRedirectError)
        self.assertIn("returned 503", str(cm.exception))
        self.assertEqual(1, history_response.call_count)

    @responses.activate
    def test_check_session_verify_login_redirect_gated_by_interstitial(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        self.given_authenticated_url_redirects_through_login_to(
            f"{self.test_config.constants.BASE_URL}/nojavascript?__rx_cbl=2",
            "<html><body><div id='main-message'></div></body></html>")

        # WHEN
        session_verified = amazon_session.check_session(verify=True)

        # THEN
        self.assertFalse(session_verified)
        self.assertTrue(amazon_session._sign_in_required)

    @responses.activate
    def test_check_response_gated_signin_sets_redirect_url(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        signin_url = self.given_authenticated_url_redirects_through_login_to(
            f"{self.test_config.constants.BASE_URL}/nojavascript?__rx_cbl=2",
            "<html><body><div id='main-message'></div></body></html>")
        response = amazon_session.get(self.test_config.constants.SESSION_CHECK_URL)

        # WHEN
        with self.assertRaises(AmazonAuthRedirectError) as cm:
            amazon_session.check_response(response)

        # THEN
        self.assertEqual(signin_url, cm.exception.meta["redirect_url"])
        self.assertTrue(amazon_session._sign_in_required)

    @responses.activate
    def test_check_session_verify_sso_bounce_through_signin_stays_verified(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        self.given_authenticated_url_redirects_through_login_to(
            self.test_config.constants.SESSION_CHECK_URL,
            "<html><body><div class='order-card'></div></body></html>")

        # WHEN
        session_verified = amazon_session.check_session(verify=True)

        # THEN
        self.assertTrue(session_verified)

    @responses.activate
    def test_check_session_verify_redirects_to_claim(self):
        # GIVEN
        self.given_persisted_session_exists()
        amazon_session = AmazonSession("some-username@gmail.com", "some-password", config=self.test_config)
        orders_url = self.test_config.constants.SESSION_CHECK_URL
        claim_url = f"{self.test_config.constants.SIGN_IN_CLAIM_URL}?openid.return_to={orders_url}"
        responses.add(responses.GET, orders_url, status=302, headers={"Location": claim_url})
        responses.add(responses.GET, claim_url, body="<html><body><div>Sign in</div></body></html>")

        # WHEN
        session_verified = amazon_session.check_session(verify=True)

        # THEN
        self.assertFalse(session_verified)


class TestChallengeFormOrder(UnitTestCase):
    def setUp(self):
        super().setUp()

        with open(os.path.join(self.RESOURCES_DIR, "auth", "waf-challenge.html"), "r", encoding="utf-8") as f:
            response = MagicMock()
            response.text = f.read()
        self.challenge_page = AmazonSessionResponse(response, self.test_config.bs4_parser)

    def given_challenge_form(self, submit_result=None, error=None):
        form = MagicMock(spec=AuthForm)
        form.select_form.return_value = True
        form.submit.return_value = submit_result
        form.submit.side_effect = error
        return form

    def given_session(self, *forms):
        blockers = [AcicAuthBlocker(self.test_config),
                    JSAuthBlocker(self.test_config, self.test_config.constants.JS_ROBOT_TEXT_REGEX)]
        return AmazonSession(config=self.test_config, auth_forms=[*forms, *blockers])

    def test_first_form_that_handles_a_challenge_is_used(self):
        # GIVEN
        first = self.given_challenge_form(submit_result="first")
        second = self.given_challenge_form(submit_result="second")
        amazon_session = self.given_session(first, second)

        # WHEN
        result = amazon_session._process_forms(self.challenge_page)

        # THEN
        self.assertEqual("first", result)
        second.submit.assert_not_called()

    def test_unsolved_challenge_falls_back_to_the_next_form(self):
        # GIVEN
        unsolved = self.given_challenge_form(error=AmazonAuthWafSolverError("TestSolver is out of credit"))
        fallback = self.given_challenge_form(submit_result="fallback")
        amazon_session = self.given_session(unsolved, fallback)

        # WHEN
        result = amazon_session._process_forms(self.challenge_page)

        # THEN
        self.assertEqual("fallback", result)
        unsolved.submit.assert_called_once()

    def test_unsolved_challenge_raises_its_own_error_when_no_form_solves_it(self):
        # GIVEN
        error = AmazonAuthWafSolverError("TestSolver is out of credit", meta={"provider": "TestSolver"})
        amazon_session = self.given_session(self.given_challenge_form(error=error))

        # WHEN
        with self.assertRaises(AmazonAuthWafSolverError) as cm:
            amazon_session._process_forms(self.challenge_page)

        # THEN
        self.assertIs(error, cm.exception)


class RecordingIO(IODefault):
    def __init__(self, prompt_response):
        self.prompt_response = prompt_response
        self.choices = []

    def echo(self, msg, **kwargs):
        pass

    def prompt(self, msg, type=None, **kwargs):
        self.choices = kwargs.get("choices", [])

        return self.prompt_response


class TestMfaDeviceSelectForm(UnitTestCase):
    SMS_DEVICE_VALUE = "PKZe0oGlJ++N4zzxyJYvgbD5xe9sjooSY4K4t9Tt9e4=, SMS"
    VOICE_DEVICE_VALUE = "PKZe0oGlJ++N4zzxyJYvgbD5xe9sjooSY4K4t9Tt9e4=, VOICE"

    def given_device_select_form(self, prompt_response, with_labels=True):
        self.io = RecordingIO(prompt_response)
        amazon_session = AmazonSession("some-username@gmail.com",
                                       "some-password",
                                       io=self.io,
                                       config=self.test_config)
        with open(os.path.join(self.RESOURCES_DIR, "auth", "post-signin-new-otp.html"), "r", encoding="utf-8") as f:
            parsed = BeautifulSoup(f.read(), self.test_config.bs4_parser)
        if not with_labels:
            for label in parsed.select(self.test_config.selectors.MFA_DEVICE_SELECT_LABEL_SELECTOR):
                label.decompose()
        form = MfaDeviceSelectForm(self.test_config)
        form.select_form(amazon_session, parsed)

        return form

    def test_fill_form_lists_devices_by_readable_label(self):
        # GIVEN
        form = self.given_device_select_form(prompt_response=1)

        # WHEN
        form.fill_form()

        # THEN
        self.assertEqual(["1: Text me at my number ending in 1234",
                          "2: Call me at my number ending in 1234"],
                         self.io.choices)

    def test_fill_form_selects_device_matching_listed_number(self):
        # GIVEN
        form = self.given_device_select_form(prompt_response=2)

        # WHEN
        form.fill_form()

        # THEN
        self.assertEqual(self.VOICE_DEVICE_VALUE, form.data["otpDeviceContext"])

    def test_fill_form_rejects_choice_outside_listed_range(self):
        # GIVEN
        form = self.given_device_select_form(prompt_response=0)

        # WHEN
        with self.assertRaises(AmazonAuthError) as cm:
            form.fill_form()

        # THEN
        self.assertIn("0", str(cm.exception))

    def test_fill_form_falls_back_to_input_value_when_label_missing(self):
        # GIVEN
        form = self.given_device_select_form(prompt_response=1, with_labels=False)

        # WHEN
        form.fill_form()

        # THEN
        self.assertEqual([f"1: {self.SMS_DEVICE_VALUE}",
                          f"2: {self.VOICE_DEVICE_VALUE}"],
                         self.io.choices)


class RequestCookiesConstants(AuthConstants):
    REQUEST_COOKIES = {"lc-acbde": "en_GB"}


class CustomCheckpointConstants(AuthConstants):
    CHECKPOINT_CHECKBOX_NAME = "customContinue"


class CustomCheckpointSelectors(AuthSelectors):
    CHECKPOINT_TOKEN_INPUT_SELECTOR = "input[name='customToken']"


CHECKPOINT_PAGE = ('<html><body><form method="POST" action="/checkpoint/validate" id="checkpointForm">'
                   '<input type="hidden" value="SYNTH-TOKEN" name="token">'
                   '<input type="checkbox" name="continueCheck" value="true"><span>I am human</span>'
                   '</form></body></html>')


class TestCheckpoint(UnitTestCase):
    """Amazon's "I am human" page is ticked and the request repeated, without a browser."""

    def setUp(self):
        super().setUp()

        self.amazon_session = AmazonSession("user@example.com", "some-password", config=self.test_config)
        self.url = "https://www.amazon.com/your-orders/orders"
        self.checkpoint = "https://www.amazon.com/checkpoint/continue?token=SYNTH"

    @responses.activate
    def test_checkpoint_page_is_ticked_and_the_request_repeated(self):
        # GIVEN
        responses.add(responses.GET, self.url, status=302, headers={"Location": self.checkpoint})
        responses.add(responses.GET, self.checkpoint, body=CHECKPOINT_PAGE, content_type="text/html")
        responses.add(
            responses.POST,
            "https://www.amazon.com/checkpoint/validate",
            body="cleared",
            content_type="text/html",
            match=[
                responses.matchers.urlencoded_params_matcher(
                    {"token": "SYNTH-TOKEN", "continueCheck": "true"}
                )
            ],
        )
        responses.add(responses.GET, self.url, body="<html>21 orders</html>", content_type="text/html")

        # WHEN
        result = self.amazon_session.get(self.url)

        # THEN
        self.assertIn("21 orders", result.response.text)
        self.assertEqual([responses.GET, responses.GET, responses.POST, responses.GET],
                         [call.request.method for call in responses.calls])

    @responses.activate
    def test_checkpoint_overrides_via_constants_and_selectors(self):
        # GIVEN
        config = AmazonAuthConfig(
            data={
                "output_dir": self.test_config.output_dir,
                "cookie_jar_path": self.test_config.cookie_jar_path,
                "constants_class": f"{CustomCheckpointConstants.__module__}.CustomCheckpointConstants",
                "selectors_class": f"{CustomCheckpointSelectors.__module__}.CustomCheckpointSelectors",
            }
        )
        session = AmazonSession("user@example.com", "some-password", config=config)
        custom_page = ('<html><body><form method="POST" action="/checkpoint/validate">'
                       '<input type="hidden" name="customToken" value="CUSTOM-TOKEN">'
                       '<input type="checkbox" name="customContinue" value="true">'
                       '</form></body></html>')
        responses.add(responses.GET, self.url, status=302, headers={"Location": self.checkpoint})
        responses.add(responses.GET, self.checkpoint, body=custom_page, content_type="text/html")
        responses.add(
            responses.POST,
            "https://www.amazon.com/checkpoint/validate",
            body="cleared",
            content_type="text/html",
            match=[
                responses.matchers.urlencoded_params_matcher(
                    {"customToken": "CUSTOM-TOKEN", "customContinue": "true"}
                )
            ],
        )
        responses.add(responses.GET, self.url, body="<html>21 orders</html>", content_type="text/html")

        # WHEN
        result = session.get(self.url)

        # THEN
        self.assertIn("21 orders", result.response.text)
        self.assertEqual([responses.GET, responses.GET, responses.POST, responses.GET],
                         [call.request.method for call in responses.calls])

    @responses.activate
    def test_checkpoint_is_only_retried_once(self):
        # GIVEN
        responses.add(responses.GET, self.url, status=302, headers={"Location": self.checkpoint})
        responses.add(responses.GET, self.checkpoint, body=CHECKPOINT_PAGE, content_type="text/html")
        responses.add(responses.POST, "https://www.amazon.com/checkpoint/validate",
                      body="cleared", content_type="text/html")
        responses.add(responses.GET, self.url, status=302, headers={"Location": self.checkpoint})
        responses.add(responses.GET, self.checkpoint, body=CHECKPOINT_PAGE, content_type="text/html")

        # WHEN
        result = self.amazon_session.get(self.url)

        # THEN
        self.assertIn("/checkpoint/", result.response.url)
        self.assertEqual([responses.GET, responses.GET, responses.POST, responses.GET, responses.GET],
                         [call.request.method for call in responses.calls])

    @responses.activate
    def test_a_checkpoint_without_a_form_is_returned_as_it_is(self):
        # GIVEN
        responses.add(responses.GET, self.url, status=302, headers={"Location": self.checkpoint})
        responses.add(responses.GET, self.checkpoint, body="<html>no form</html>", content_type="text/html")

        # WHEN
        result = self.amazon_session.get(self.url)

        # THEN
        self.assertIn("/checkpoint/", result.response.url)
        self.assertEqual([responses.GET, responses.GET], [call.request.method for call in responses.calls])

    @responses.activate
    def test_a_page_that_is_no_checkpoint_is_untouched(self):
        # GIVEN
        responses.add(responses.GET, self.url, body="<html>orders</html>", content_type="text/html")

        # WHEN
        self.amazon_session.get(self.url)

        # THEN
        self.assertEqual(1, len(responses.calls))
