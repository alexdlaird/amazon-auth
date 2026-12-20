# SPDX-License-Identifier: MIT

import base64
import json
import logging
import os
import re
import subprocess
import sys
import time
from abc import abstractmethod
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING
from urllib.parse import urlencode, urljoin, urlparse

from bs4 import Tag
from requests import Response

from amazonauth.conf import AmazonAuthConfig, cookies_file_lock
from amazonauth.exception import (
    AmazonAuthChallengeUnsolvedError,
    AmazonAuthSignInError,
    AmazonAuthRedirectError,
    AmazonAuthBrowserNotInstalledError,
    AmazonAuthError,
    AmazonAuthWafSolverError,
)
from amazonauth.forms import AcicAuthBlocker, AuthForm, JSAuthBlocker, PasskeyForm
from amazonauth.util import AmazonSessionResponse, has_display, make_private_dirs, write_private_file

if TYPE_CHECKING:
    from amazonauth.contrib.waf.base import AwsWafForm
    from amazonauth.session import AmazonSession

logger = logging.getLogger(__name__)

BODY_TEXT_LENGTH_JS = "() => (document.body && document.body.innerText || '').length"
SIGN_IN_POLL_INTERVAL_MS = 2000
SIGN_IN_SETTLE_MS = 2000
SIGN_IN_PREFILL_TIMEOUT_MS = 5000
TYPING_DELAY_MS = 60
TYPED_INPUT_TYPES = ("text", "email", "tel", "password", "number", "search")
FILL_FORM_JS = """([index, data]) => {
  const form = document.querySelectorAll('form')[index];
  for (const [name, value] of Object.entries(data)) {
    const fields = Array.from(form.elements).filter(field => field.name === name);
    if (!fields.length) {
      const input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = value;
      form.appendChild(input);
    }
    for (const field of fields) {
      if (field.type === 'checkbox') {
        field.checked = true;
      } else if (field.type === 'radio') {
        field.checked = field.value === String(value);
      } else {
        field.value = value;
      }
      field.dispatchEvent(new Event('input', {bubbles: true}));
      field.dispatchEvent(new Event('change', {bubbles: true}));
    }
  }
}"""
FIND_FORM_JS = """([id, name, action]) => Array.from(document.querySelectorAll('form')).findIndex(form =>
  id ? form.id === id : form.getAttribute('name') === name && (form.getAttribute('action') || '') === action)"""
SUBMIT_FORM_JS = "(index) => document.querySelectorAll('form')[index].requestSubmit()"


class PlaywrightBrowserLauncher:
    """
    Launches the browser the config selects, from whatever Playwright supports. ``browser`` is either a browser that's
    already installed, as a Playwright channel like ``chrome`` or ``msedge``, or a browser type Playwright installs,
    like ``chromium`` or ``firefox``. ``browser_executable_path`` launches any other browser of that type. With neither
    set, the installed Chrome is used, then the installed Edge, then Playwright's Chromium.
    """

    #: The installed browser launched when ``browser`` isn't set.
    DEFAULT_BROWSER_CHANNEL = "chrome"
    #: The installed browser launched when ``browser`` isn't set and the default channel isn't installed.
    FALLBACK_BROWSER_CHANNEL = "msedge"
    #: The Playwright browser type launched when ``browser`` isn't set and neither channel is installed.
    FALLBACK_BROWSER_TYPE = "chromium"

    def __init__(self,
                 config: AmazonAuthConfig) -> None:
        #: The config that selects the browser.
        self.config: AmazonAuthConfig = config

    def launch(self,
               pw: Any,
               headless: bool,
               args: Optional[List[str]] = None,
               env: Optional[Dict[str, str]] = None) -> Any:
        """
        Launch the browser the config selects.

        :param pw: The running Playwright instance.
        :param headless: Whether to launch the browser without a window.
        :param args: Command line arguments to launch the browser with, beside Playwright's own.
        :param env: The browser child's environment, or ``None`` to inherit the process environment.
        :return: The launched Playwright ``Browser``.
        :raises AmazonAuthBrowserNotInstalledError: If no browser is installed to launch.
        :raises AmazonAuthError: If the browser can't be launched.
        """
        from playwright.sync_api import Error as PlaywrightError  # type: ignore[import-not-found]

        browser_name = self.config.browser
        executable_path = self.config.browser_executable_path
        if not browser_name and not executable_path:
            return self._launch_default(pw, headless, args, env)

        launch_options = self._launch_options(headless, args, env)
        channel = None
        browser_type = self._browser_types(pw).get(browser_name or self.FALLBACK_BROWSER_TYPE)
        if browser_type is None:
            channel = browser_name
            browser_type = pw.chromium
            launch_options["channel"] = channel
        if executable_path:
            launch_options["executable_path"] = executable_path
        elif not channel and not self._is_installed(browser_type):
            raise AmazonAuthBrowserNotInstalledError(
                f"{browser_type.name} isn't installed. Install it with: `playwright install {browser_type.name}`",
                meta={"browser_types": [browser_type.name]}
            )

        try:
            return browser_type.launch(**launch_options)
        except PlaywrightError as e:
            raise AmazonAuthError(
                f"{self._describe_launch_failure(browser_type.name, channel, executable_path)} "
                f"({self._first_line(e)})"
            ) from e

    def install(self,
                browser_type: str) -> bool:
        """
        Download a Playwright browser type (what ``playwright install <browser_type>`` does). If the config wouldn't
        otherwise launch it, ``browser`` is set to it and persisted to the config file.

        :param browser_type: The Playwright browser type to download, like ``chromium`` or ``firefox``.
        :return: ``True`` if ``browser`` was set to the downloaded browser type.
        :raises AmazonAuthError: If the download fails.
        """
        if subprocess.run([sys.executable, "-m", "playwright", "install", browser_type]).returncode != 0:
            raise AmazonAuthError(f"Could not download {browser_type}. To try again yourself, run: "
                                  f"`playwright install {browser_type}`")

        if browser_type == (self.config.browser or self.FALLBACK_BROWSER_TYPE):
            return False

        self._select(browser_type)
        return True

    def _select(self,
                browser_type: str) -> None:
        type(self.config)(config_path=self.config.config_path).update_config("browser", browser_type)
        self.config.update_config("browser", browser_type, save=False)

    def _launch_default(self,
                        pw: Any,
                        headless: bool,
                        args: Optional[List[str]],
                        env: Optional[Dict[str, str]]) -> Any:
        from playwright.sync_api import Error as PlaywrightError  # type: ignore[import-not-found]

        launch_options = self._launch_options(headless, args, env)
        for channel in (self.DEFAULT_BROWSER_CHANNEL, self.FALLBACK_BROWSER_CHANNEL):
            try:
                return pw.chromium.launch(channel=channel, **launch_options)
            except PlaywrightError as channel_error:
                logger.debug(f"Could not launch {channel}: {self._first_line(channel_error)}")

        browser_types = self._browser_types(pw)
        fallback = browser_types[self.FALLBACK_BROWSER_TYPE]
        if not self._is_installed(fallback):
            installable = [self.FALLBACK_BROWSER_TYPE] + sorted(name for name in browser_types
                                                                if name != self.FALLBACK_BROWSER_TYPE)
            raise AmazonAuthBrowserNotInstalledError(
                "No default browser was found. Set \"browser\" to one that's installed, or run: "
                "`playwright install chromium`",
                meta={"browser_types": installable}
            )

        try:
            return fallback.launch(**launch_options)
        except PlaywrightError as e:
            raise AmazonAuthError(
                f"{self._describe_launch_failure(self.FALLBACK_BROWSER_TYPE, None, None)} ({self._first_line(e)})"
            ) from e

    @staticmethod
    def _launch_options(headless: bool,
                        args: Optional[List[str]],
                        env: Optional[Dict[str, str]]) -> Dict[str, Any]:
        launch_options: Dict[str, Any] = {"headless": headless}
        if args:
            launch_options["args"] = args
        if env is not None:
            launch_options["env"] = env

        return launch_options

    @staticmethod
    def _browser_types(pw: Any) -> Dict[str, Any]:
        from playwright.sync_api import BrowserType  # type: ignore[import-not-found]

        return {name: getattr(pw, name) for name in dir(pw)
                if not name.startswith("_") and isinstance(getattr(pw, name), BrowserType)}

    @staticmethod
    def _is_installed(browser_type: Any) -> bool:
        return os.path.exists(browser_type.executable_path)

    @staticmethod
    def _first_line(error: Exception) -> str:
        return str(error).partition("\n")[0]

    @staticmethod
    def _describe_launch_failure(browser_type_name: str,
                                 channel: Optional[str],
                                 executable_path: Optional[str]) -> str:
        if executable_path:
            return f"Could not launch the browser at {executable_path}. Check that it exists and is a " \
                   f"{browser_type_name} browser."
        if channel:
            return f"Could not launch {channel}. Check that it is installed, or set `browser` to `chromium` and " \
                   f"run: `playwright install chromium`."
        return f"Could not launch {browser_type_name}. If it is not installed, run: " \
               f"`playwright install {browser_type_name}`."


class PlaywrightAuthForm(AuthForm):
    """
    Shared base for Playwright-based JavaScript challenge solvers. Subclasses detect the challenge page with
    :func:`~amazonauth.forms.AuthForm.select_form`, and say when the browser has navigated past it.

    This base class handles the Playwright browser lifecycle, bidirectional cookie bridging
    between :mod:`requests` and the Playwright browser context, and re-fetching the final
    URL once the challenge resolves.

    Requires the ``[browser]`` extra: ``pip install amazon-auth[browser]``. Defaults to Chrome, then
    Edge, then Playwright's Chromium (``playwright install chromium``), whichever is installed first.
    """

    def __init__(self,
                 config: AmazonAuthConfig) -> None:
        super().__init__(config, selector=None)
        #: Whether to launch the browser in headless mode. Defaults to ``True``.
        #: Set to ``False`` in subclasses that require user interaction.
        self.headless: bool = True
        #: Whether this form solves challenges by handing off to a human in a visible
        #: browser window (as opposed to an automated third-party solver). Forms with
        #: this set act as the free, manual solver for an embedded ACIC challenge.
        self.manual: bool = False
        self._document: Any = None

    def fill_form(self,
                  additional_attrs: Optional[Dict[str, Any]] = None) -> None:
        """JavaScript challenge pages have no ``<form>`` to populate; no-op override."""
        pass

    def check_available(self) -> None:
        """
        Check that this form can handle a challenge here. Every form can, unless it needs something this machine
        doesn't have.

        :raises AmazonAuthChallengeUnsolvedError: if it can't.
        """
        pass

    def submit(self,
               last_response: Response) -> AmazonSessionResponse:
        """
        Launch a headless browser, bridge the current session cookies into it,
        navigate to the challenge URL, wait for the challenge to resolve, harvest the
        resulting cookies back into the session, and re-fetch the final URL.

        :param last_response: The response that returned the JavaScript challenge page.
        :return: The :class:`~amazonauth.util.AmazonSessionResponse` from re-fetching
            the URL after the challenge resolves.
        :raises AmazonAuthError: if the ``playwright`` package is not installed, if
            :func:`~amazonauth.forms.AuthForm.select_form` was not called first, or if the challenge does not resolve
            within the timeout.
        :raises AmazonAuthChallengeUnsolvedError: if this form can't handle the challenge here (see
            :func:`check_available`).
        """
        if not self.amazon_session:
            raise AmazonAuthError(
                "Call PlaywrightAuthForm.select_form() first."
            )  # pragma: no cover

        self.check_available()

        try:
            from playwright.sync_api import (  # type: ignore[import-not-found]
                sync_playwright,
                TimeoutError as PlaywrightTimeoutError,
            )
        except ImportError as e:
            raise AmazonAuthError(
                f"{type(self).__name__} requires the [browser] extra. "
                f"Install it with: `pip install {self.config.PACKAGE_NAME}[browser]`"
            ) from e

        debug = self.amazon_session.debug

        message = "Info: A browser is handling a JavaScript sign-in challenge."
        logger.info(message)
        self.amazon_session.io.echo(message)
        output_dir = self.config.output_dir if debug else None
        original_url = last_response.url

        with sync_playwright() as pw:
            browser = PlaywrightBrowserLauncher(self.config).launch(pw, self.headless)

            context = browser.new_context(user_agent=self.config.constants.BASE_HEADERS.get("User-Agent"))

            self._inject_cookies(context, original_url)

            page = context.new_page()
            self._document = None
            page.on("response", lambda document: self._remember_document(page, document))
            page.goto(original_url)
            logger.debug(f"Browser navigated to challenge URL: {page.url}")

            self._save_debug_snapshot(page, output_dir, "browser-challenge")
            self._on_challenge_page(page, context, output_dir)

            try:
                page.wait_for_url(
                    lambda url: not self._is_challenge_url(url, original_url),
                    timeout=self.config.browser_timeout * 1000
                )
            except PlaywrightTimeoutError as e:
                logger.debug(f"Browser timed out at URL: {page.url}")
                self._save_debug_snapshot(page, output_dir, "browser-timeout")
                browser.close()
                raise AmazonAuthError(
                    f"Timed out after {self.config.browser_timeout} seconds waiting for the JavaScript challenge to "
                    f"resolve in the browser."
                ) from e

            final_url = page.url
            logger.debug(f"Browser challenge resolved, final URL: {final_url}")
            self._save_debug_snapshot(page, output_dir, "browser-resolved")
            browser_response = self._continue_in_browser(page, output_dir)
            self._harvest_cookies(context)
            browser.close()

        if browser_response:
            with cookies_file_lock:
                self.amazon_session._write_cookie_jar()
            response = browser_response
        else:
            response = self.amazon_session.get(final_url, persist_cookies=True)
        self.clear_form()
        return response

    def _on_challenge_page(self, page: Any, context: Any, output_dir: Optional[str]) -> None:
        """
        Hook called after navigating to the challenge page and saving the initial
        snapshot, but before waiting for the challenge URL to resolve. Override in
        subclasses to take additional action (e.g. solving an embedded Puzzle).

        :param page: The Playwright ``Page`` currently on the challenge URL.
        :param context: The Playwright ``BrowserContext``.
        :param output_dir: Directory for debug snapshots, or ``None`` when not in debug mode.
        """
        pass

    def _continue_in_browser(self, page: Any, output_dir: Optional[str]) -> Optional[AmazonSessionResponse]:
        """
        Hook called once the challenge resolves, before the browser closes. Override in subclasses to carry on in the
        browser rather than having the session fetch the page the challenge resolved to.

        :param page: The Playwright ``Page`` past the challenge.
        :param output_dir: Directory for debug snapshots, or ``None`` when not in debug mode.
        :return: The page the browser stopped on, or ``None`` for the session to fetch the resolved page itself.
        """
        return None

    def _remember_document(self, page: Any, response: Any) -> None:
        request = response.request
        if request.is_navigation_request() and request.frame == page.main_frame and not 300 <= response.status < 400:
            self._document = response

    @abstractmethod
    def _is_challenge_url(self, url: str, original_url: str) -> bool:
        """
        Return ``True`` if ``url`` is still on the challenge page; ``False`` once
        the challenge has resolved and navigation may stop.

        :param url: The current browser URL.
        :param original_url: The URL of the page that first showed the challenge.
        :return: ``True`` while the challenge is active.
        """
        raise NotImplementedError  # pragma: no cover

    def _inject_cookies(self, context: Any, url: str) -> None:
        if not self.amazon_session:
            return  # pragma: no cover
        domain = urlparse(url).netloc
        playwright_cookies = []
        for cookie in self.amazon_session.session.cookies:
            playwright_cookies.append({
                "name": cookie.name,
                "value": cookie.value or "",
                "domain": cookie.domain or domain,
                "path": cookie.path or "/",
                "secure": bool(cookie.secure),
                "expires": cookie.expires if cookie.expires else -1,
            })
        if playwright_cookies:
            context.add_cookies(playwright_cookies)

    def _harvest_cookies(self, context: Any) -> None:
        if not self.amazon_session:
            return  # pragma: no cover
        site_cookies = [cookie for cookie in context.cookies() if self.amazon_session._is_site_cookie(cookie)]
        self.amazon_session._load_cookie_jar_data(site_cookies)

    def _save_debug_snapshot(self, page: Any, output_dir: Optional[str], name: str) -> None:
        if not output_dir:
            return
        try:
            make_private_dirs(output_dir)
            screenshot_path = os.path.join(output_dir, f"{name}.png")
            page.screenshot(path=screenshot_path)
            os.chmod(screenshot_path, 0o600)
            write_private_file(os.path.join(output_dir, f"{name}.html"), page.content())
            logger.debug(f"Debug snapshot saved: {name} (url={page.url})")
        except Exception:
            logger.debug(f"Debug snapshot failed to save: {name}", exc_info=True)


class PlaywrightAcicForm(PlaywrightAuthForm):
    """
    Handles Amazon's ACIC (Amazon Challenge and Identity Component) JavaScript challenge
    by running it in a headless browser. If an embedded AWS WAF challenge or visual grid
    Puzzle is present on the ACIC page, it's passed to the solvers registered in ``auth_forms_classes``, in the order
    they're listed: a :class:`~amazonauth.contrib.waf.base.AwsWafForm`, or
    :class:`~amazonauth.contrib.browser.playwright.PlaywrightManualWafForm`, which opens a **visible** browser window
    so the user can solve it themselves. If one can't, the next one is tried.

    Detects the challenge via the ``#aa-challenge-page-captcha-container`` element and
    waits for navigation away from ``/ax/aaut/verify/ap/challenge``.

    Register by adding ``amazonauth.contrib.browser.playwright.PlaywrightAcicForm`` to ``auth_forms_classes`` in
    :class:`~amazonauth.conf.AmazonAuthConfig`.
    """

    def __init__(self,
                 config: AmazonAuthConfig) -> None:
        super().__init__(config)
        self._solver: Optional[AuthForm] = None
        self._fallback_remains: bool = False

    def select_form(self,
                    amazon_session: "AmazonSession",
                    parsed: Tag) -> bool:
        """
        Detect an ACIC challenge page by the presence of
        ``#aa-challenge-page-captcha-container``.

        :param amazon_session: The ``AmazonSession`` on which to submit the form.
        :param parsed: The ``Tag`` for the page being inspected.
        :return: ``True`` if an ACIC challenge was detected, ``False`` otherwise.
        """
        self.amazon_session = amazon_session
        return bool(parsed.select_one(self.config.selectors.ACIC_CHALLENGE_SELECTOR))

    def submit(self,
               last_response: Response) -> AmazonSessionResponse:
        """
        Pass the ACIC challenge to each registered solver in turn, in the order they're listed, until one handles it,
        as :func:`PlaywrightAuthForm.submit` does with one.

        :param last_response: The response that returned the ACIC challenge page.
        :return: The :class:`~amazonauth.util.AmazonSessionResponse` from re-fetching the URL after the challenge
            resolves.
        :raises AmazonAuthError: if the ``playwright`` package is not installed, or if the challenge does not
            resolve within the timeout.
        :raises AmazonAuthChallengeUnsolvedError: if the last solver can't solve it.
        """
        solvers = self._available_solvers()
        for index, solver in enumerate(solvers):
            self._solver = solver
            self._fallback_remains = index < len(solvers) - 1
            self.headless = not isinstance(solver, PlaywrightAuthForm)
            try:
                return super().submit(last_response)
            except AmazonAuthChallengeUnsolvedError as e:
                if not self._fallback_remains:
                    raise
                logger.debug(f"{type(solver).__name__} couldn't solve the ACIC challenge, trying the next solver: {e}")

        self._solver = None
        self.headless = True
        return super().submit(last_response)

    def _available_solvers(self) -> List[AuthForm]:
        if not self.amazon_session:
            return []  # pragma: no cover
        from amazonauth.contrib.waf.base import AwsWafForm

        solvers: List[AuthForm] = []
        for form in self.amazon_session.auth_forms:
            if not (isinstance(form, AwsWafForm) or (isinstance(form, PlaywrightAuthForm) and form.manual)):
                continue
            try:
                form.check_available()
                solvers.append(form)
            except AmazonAuthChallengeUnsolvedError as e:
                logger.debug(f"{type(form).__name__} can't solve the ACIC challenge here: {e}")

        return solvers

    def _unsolved_if_fallback_remains(self,
                                      error: Exception) -> None:
        if self._fallback_remains:
            raise AmazonAuthChallengeUnsolvedError(str(error), meta=getattr(error, "meta", None)) from error

    def _on_challenge_page(self, page: Any, context: Any, output_dir: Optional[str]) -> None:
        from amazonauth.contrib.waf.base import AwsWafForm

        solver = self._solver
        if solver is None:
            return

        if not isinstance(solver, AwsWafForm):
            message = (
                "Info: A browser window has opened — solve the challenge, then return "
                "here when done."
            )
            logger.info(message)
            if self.amazon_session:
                self.amazon_session.io.echo(message)
            return

        max_solves = self.config.max_auth_attempts
        solves = 0
        while solves < max_solves:
            if not self._is_challenge_url(page.url, page.url):
                break
            if self._try_solve_embedded_waf(solver, page, context, output_dir):
                solves += 1
            elif self._try_solve_visual_captcha(solver, page, context, output_dir):
                solves += 1
            else:
                break

    def _try_solve_embedded_waf(self,
                                waf_form: "AwsWafForm",
                                page: Any,
                                context: Any,
                                output_dir: Optional[str]) -> bool:
        """
        If the ACIC challenge page contains an embedded AWS WAF challenge, pass it to the current
        :class:`~amazonauth.contrib.waf.base.AwsWafForm` solver, inject the resulting ``aws-waf-token`` cookie
        into the browser context, and reload the page.

        :param waf_form: The solver to pass the challenge to.
        :param page: The Playwright ``Page`` on the ACIC challenge URL.
        :param context: The Playwright ``BrowserContext``.
        :param output_dir: Directory for debug snapshots, or ``None``.
        :return: ``True`` if a WAF token was obtained and injected, ``False`` otherwise.
        :raises AmazonAuthChallengeUnsolvedError: if the solver fails, or can't solve it and another solver is
            registered after it.
        """
        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # type: ignore[import-not-found]
        except ImportError:
            return False  # pragma: no cover

        try:
            page.wait_for_function(
                "() => typeof window.gokuProps !== 'undefined'",
                timeout=self.config.browser_timeout * 1000
            )
        except PlaywrightTimeoutError:
            logger.debug("No window.gokuProps detected in ACIC page.")
            return False

        try:
            goku = page.evaluate("() => window.gokuProps")
            challenge_script = page.evaluate(
                "() => (Array.from(document.querySelectorAll('script[src]'))"
                ".find(s => s.src.includes('awswaf.com')) || {}).src || null"
            )
        except Exception:
            logger.debug("Failed to extract WAF props from ACIC page.", exc_info=True)
            return False

        if not goku or not challenge_script:
            return False

        if not self.amazon_session:
            return False  # pragma: no cover

        try:
            token = waf_form.solve_token(page.url, goku, challenge_script)
        except AmazonAuthWafSolverError:
            raise
        except Exception as e:
            self._unsolved_if_fallback_remains(e)
            logger.info("WAF solver failed to solve embedded WAF challenge.", exc_info=True)
            return False

        message = f"Info: Solved embedded WAF challenge via {waf_form.PROVIDER_NAME}."
        logger.info(message)
        self.amazon_session.io.echo(message)

        domain = urlparse(page.url).netloc
        context.add_cookies([{
            "name": self.config.constants.WAF_TOKEN_COOKIE,
            "value": token,
            "domain": f".{domain}",
            "path": "/",
        }])
        page.reload(wait_until="load")
        self._save_debug_snapshot(page, output_dir, "browser-waf-injected")
        return True

    def _try_solve_visual_captcha(self,
                                  waf_form: "AwsWafForm",
                                  page: Any,
                                  context: Any,
                                  output_dir: Optional[str]) -> bool:
        """
        If the ACIC challenge page contains a visual grid Puzzle rendered by
        ``CaptchaScript.renderCaptcha``, extract the challenge images and question,
        pass it to the current :class:`~amazonauth.contrib.waf.base.AwsWafForm` solver,
        and submit the answer.

        :param waf_form: The solver to pass the Puzzle to.
        :param page: The Playwright ``Page`` on the ACIC challenge URL.
        :param context: The Playwright ``BrowserContext``.
        :param output_dir: Directory for debug snapshots, or ``None``.
        :return: ``True`` if the Puzzle was solved and submitted, ``False`` otherwise.
        :raises AmazonAuthChallengeUnsolvedError: if the solver fails, or can't solve it and another solver is
            registered after it.
        """
        try:
            from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # type: ignore[import-not-found]
        except ImportError:
            return False  # pragma: no cover

        canvas_selector = self.config.selectors.ACIC_VISUAL_CAPTCHA_CANVAS_SELECTOR
        try:
            page.wait_for_selector(canvas_selector, state="attached",
                                   timeout=self.config.browser_timeout * 1000)
        except PlaywrightTimeoutError:
            logger.debug("No Puzzle canvas detected on ACIC page.")
            return False

        if not self.amazon_session:
            return False  # pragma: no cover

        question_selector = self.config.selectors.ACIC_VISUAL_CAPTCHA_QUESTION_SELECTOR
        try:
            canvas_locator = page.locator(canvas_selector).first
            box = canvas_locator.bounding_box()
            cols, rows = 3, 3
            tw = box["width"] / cols
            th = box["height"] / rows
            challenge_images = []
            for r in range(rows):
                for c in range(cols):
                    tile_bytes = page.screenshot(
                        clip={"x": box["x"] + c * tw, "y": box["y"] + r * th,
                              "width": tw, "height": th}
                    )
                    challenge_images.append(base64.b64encode(tile_bytes).decode())

            question = page.evaluate(
                "(sel) => {"
                "  const el = document.querySelector(sel);"
                "  return el ? el.textContent.trim() : null;"
                "}",
                question_selector,
            )
        except Exception:
            logger.debug("Failed to extract Puzzle data from page.", exc_info=True)
            return False

        if not challenge_images or not question:
            return False

        try:
            answer = waf_form.solve_visual_captcha(page.url, challenge_images, question)
        except AmazonAuthWafSolverError:
            raise
        except Exception as e:
            self._unsolved_if_fallback_remains(e)
            logger.info("WAF solver failed to solve Puzzle.", exc_info=True)
            return False

        if answer is None:
            message = f"{waf_form.PROVIDER_NAME} does not support Puzzle solving."
            self._unsolved_if_fallback_remains(AmazonAuthError(message))
            logger.info(message)
            return False

        message = f"Info: Puzzle answered via {waf_form.PROVIDER_NAME}."
        logger.info(message)
        self.amazon_session.io.echo(message)

        verify_selector = self.config.selectors.ACIC_VISUAL_CAPTCHA_VERIFY_SELECTOR
        try:
            indices = answer if isinstance(answer[0], int) else [
                i for i, v in enumerate(answer) if v]

            page.evaluate(
                "([sel, indices]) => {"
                "  const canvas = document.querySelector(sel);"
                "  if (!canvas) return;"
                "  const rect = canvas.getBoundingClientRect();"
                "  const cols = 3, rows = 3;"
                "  const tw = rect.width / cols, th = rect.height / rows;"
                "  indices.forEach(idx => {"
                "    const r = Math.floor(idx / cols), c = idx % cols;"
                "    const x = c * tw + tw / 2, y = r * th + th / 2;"
                "    const evt = new MouseEvent('click', {"
                "      bubbles: true, clientX: rect.left + x, clientY: rect.top + y"
                "    });"
                "    canvas.dispatchEvent(evt);"
                "  });"
                "}",
                [canvas_selector, indices],
            )

            page.locator(verify_selector).click()
        except Exception:
            logger.debug("Failed to submit Puzzle answer.", exc_info=True)
            return False

        try:
            page.wait_for_load_state("load", timeout=10000)
        except PlaywrightTimeoutError:
            pass

        self._save_debug_snapshot(page, output_dir, "browser-visual-captcha-solved")
        return True

    def _is_challenge_url(self, url: str, original_url: str) -> bool:
        return self.config.constants.ACIC_CHALLENGE_PATH in url


class PlaywrightJSAuthForm(PlaywrightAuthForm):
    """
    Handles Amazon's JavaScript bot-detection challenge page by running it in a
    headless browser. This is a best-effort form; effectiveness
    depends on whether the challenge can be resolved by a real browser without a visual puzzle.

    Detects the challenge via ``JS_ROBOT_TEXT_REGEX`` against the page text, or Akamai Bot Manager's interstitial via
    ``AKAMAI_INTERSTITIAL_REGEX`` and Amazon's "Verifying browser capabilities" page via ``RX_CHALLENGE_REGEX``
    against their markup, and waits for the page to render something other than the challenge, away from
    ``RX_CHALLENGE_PATH``. If that's a sign-in page, the browser fills it in and submits it, with the same
    :class:`~amazonauth.forms.AuthForm` the session would use, and each page after it, until the session is signed in.

    Register by adding ``amazonauth.contrib.browser.playwright.PlaywrightJSAuthForm`` to ``auth_forms_classes`` in
    :class:`~amazonauth.conf.AmazonAuthConfig`.
    """

    def __init__(self,
                 config: AmazonAuthConfig) -> None:
        super().__init__(config)
        #: The regex used to detect the JavaScript bot-detection page text.
        self.regex: str = config.constants.JS_ROBOT_TEXT_REGEX
        #: The regex used to detect Akamai's interstitial and Amazon's "Verifying browser capabilities" page by their
        #: markup.
        self.markup_regex: str = f"{config.constants.AKAMAI_INTERSTITIAL_REGEX}|{config.constants.RX_CHALLENGE_REGEX}"
        self._found_by_markup: bool = False

    def select_form(self,
                    amazon_session: "AmazonSession",
                    parsed: Tag) -> bool:
        """
        Detect a JavaScript bot-detection page by matching ``JS_ROBOT_TEXT_REGEX`` against the page text, or Akamai's
        interstitial or Amazon's "Verifying browser capabilities" page by matching ``AKAMAI_INTERSTITIAL_REGEX`` or
        ``RX_CHALLENGE_REGEX`` against its markup.

        :param amazon_session: The ``AmazonSession`` on which to submit the form.
        :param parsed: The ``Tag`` for the page being inspected.
        :return: ``True`` if a JavaScript bot challenge was detected, ``False`` otherwise.
        """
        self.amazon_session = amazon_session
        self._found_by_markup = bool(re.search(self.markup_regex, str(parsed)))
        return self._found_by_markup or bool(re.search(self.regex, parsed.text))

    def _on_challenge_page(self, page: Any, context: Any, output_dir: Optional[str]) -> None:
        # The challenge resolves by reloading the original URL, so wait on the content rather than the URL.
        # The reload leaves the DOM empty then partially rendered, so the challenge page's own length is
        # the bar a resolved page has to clear. Akamai's interstitial has no text, and usually reloads before
        # page.goto() returns, so it has resolved once its markup is gone and the page has any text
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # type: ignore[import-not-found]

        challenge_text_length = 0 if self._found_by_markup else page.evaluate(BODY_TEXT_LENGTH_JS)

        try:
            page.wait_for_function(
                "([pattern, markupPattern, challengeTextLength]) => {"
                "  const el = document.body;"
                "  if (!el) return false;"
                "  const text = el.innerText || '';"
                "  return text.length > challengeTextLength && !new RegExp(pattern, 'i').test(text) &&"
                "    !new RegExp(markupPattern).test(document.documentElement.innerHTML);"
                "}",
                arg=[self.regex, self.markup_regex, challenge_text_length],
                timeout=self.config.browser_timeout * 1000,
            )
        except PlaywrightTimeoutError as e:
            logger.debug(f"Browser timed out at URL: {page.url}")
            self._save_debug_snapshot(page, output_dir, "browser-timeout")
            if page.context.browser:
                page.context.browser.close()
            raise AmazonAuthError(
                f"Timed out after {self.config.browser_timeout} seconds waiting for the JavaScript challenge to "
                f"resolve in the browser."
            ) from e

    def _is_challenge_url(self, url: str, original_url: str) -> bool:
        # Most of these resolve at their own URL, so only _on_challenge_page can detect them resolving
        return urlparse(url).path.startswith(self.config.constants.RX_CHALLENGE_PATH)

    def _continue_in_browser(self, page: Any, output_dir: Optional[str]) -> Optional[AmazonSessionResponse]:
        # Amazon checks each sign-in page with JavaScript, so a token the session takes from the browser lasts only a
        # request or so
        if not self.amazon_session:
            return None  # pragma: no cover

        constants = self.config.constants
        sign_in_pages = tuple(urljoin(sign_in_url, "./")
                              for sign_in_url in (constants.SIGN_IN_URL, constants.SIGN_IN_CLAIM_URL))
        submitted = False
        for step in range(self.config.max_auth_attempts):
            cookie_names = {cookie["name"] for cookie in page.context.cookies()
                            if self.amazon_session._is_site_cookie(cookie)}
            if all(name in cookie_names for name in constants.COOKIES_SET_WHEN_AUTHENTICATED):
                break
            if page.url.startswith(urljoin(constants.BASE_URL, constants.CHECKPOINT_PATH)):
                self._pass_checkpoint_in_browser(page)
                continue
            if not page.url.startswith(sign_in_pages):
                break

            selected = self._select_browser_form(page, self._served_page(page))
            if not selected:
                break

            self._submit_in_browser(*selected, page, output_dir)
            self._save_debug_snapshot(page, output_dir, f"browser-sign-in-{step}")
            submitted = True

        return self._served_page(page) if submitted else None

    def _served_page(self, page: Any) -> AmazonSessionResponse:
        from playwright.sync_api import Error as PlaywrightError  # type: ignore[import-not-found]

        html = None
        status_code = 200
        if self._document is not None and self._document.url == page.url:
            try:
                html = self._document.text()
                status_code = self._document.status
            except PlaywrightError:
                logger.debug(f"The browser kept no copy of {page.url} as served, so its current content is read.")
        if html is None:
            html = page.content()

        response = Response()
        response.status_code = status_code
        response.url = page.url
        response._content = html.encode("utf-8")
        response.encoding = "utf-8"
        return AmazonSessionResponse(response, self.config.bs4_parser)

    def _select_browser_form(self, page: Any, response: AmazonSessionResponse) -> Optional[Tuple[AuthForm, int]]:
        if not self.amazon_session:
            return None  # pragma: no cover

        for form in self.amazon_session.auth_forms:
            if isinstance(form, (AcicAuthBlocker, JSAuthBlocker)):
                return None
            if not form.select_form(self.amazon_session, response.parsed):
                continue
            if not (type(form).submit is AuthForm.submit or isinstance(form, PasskeyForm)) or form.form is None:
                return None

            index = page.evaluate(FIND_FORM_JS, [form.form.get("id"), form.form.get("name"),
                                                 str(form.form.get("action", ""))])
            return (form, index) if index >= 0 else None

        return None

    def _submit_in_browser(self,
                           form: AuthForm,
                           index: int,
                           page: Any,
                           output_dir: Optional[str]) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError  # type: ignore[import-not-found]

        timeout = self.config.browser_timeout * 1000
        try:
            form.fill_form()
            if isinstance(form, PasskeyForm) and form.password_challenge_link:
                page.goto(urljoin(page.url, str(form.password_challenge_link["href"])))
            else:
                form._checked_method()
                untyped = self._type_visible_fields(page.locator("form").nth(index), form.data or {})
                page.evaluate(FILL_FORM_JS, [index, untyped])
                with page.expect_navigation(timeout=timeout):
                    self._click_submit(page, index)
            page.wait_for_url(lambda url: not self._is_challenge_url(url, url), timeout=timeout)
            page.wait_for_load_state("load", timeout=timeout)

            form._handle_errors(self._served_page(page))
        except PlaywrightTimeoutError as e:
            logger.debug(f"Browser timed out after {type(form).__name__} at URL: {page.url}")
            self._save_debug_snapshot(page, output_dir, "browser-sign-in-timeout")
            raise AmazonAuthError(
                f"Timed out after {self.config.browser_timeout} seconds waiting for Amazon to answer the sign-in page "
                f"in the browser."
            ) from e
        finally:
            form.clear_form()

    def _pass_checkpoint_in_browser(self, page: Any) -> None:
        checkbox = page.locator(f"input[name='{self.config.constants.CHECKPOINT_CHECKBOX_NAME}']")
        form = page.locator("form").filter(has=checkbox)
        checkbox.check()
        with page.expect_navigation(timeout=self.config.browser_timeout * 1000):
            form.locator("button[type='submit']").click()
        page.wait_for_load_state("load", timeout=self.config.browser_timeout * 1000)

    def _type_visible_fields(self, form_locator: Any, data: Dict[str, Any]) -> Dict[str, Any]:
        untyped = {}
        for name, value in data.items():
            field = form_locator.locator(f"[name={json.dumps(name)}]")
            if field.count() != 1 or not field.is_visible() or \
                    (field.get_attribute("type") or "text").lower() not in TYPED_INPUT_TYPES:
                untyped[name] = value
                continue
            if field.input_value() == str(value):
                continue
            field.click()
            field.fill("")
            field.press_sequentially(str(value), delay=TYPING_DELAY_MS)
        return untyped

    def _click_submit(self, page: Any, index: int) -> None:
        submit = page.locator("form").nth(index).locator(
            "input[type='submit'], button[type='submit'], button:not([type])").first
        if submit.count() and submit.is_visible():
            submit.click()
        else:
            page.evaluate(SUBMIT_FORM_JS, index)


class PlaywrightManualWafForm(PlaywrightAuthForm):
    """
    Handles Amazon's AWS WAF JavaScript challenge by opening a **visible** browser
    window so the user can solve the Puzzle manually. Once the challenge
    resolves and the browser navigates away, cookies are harvested back into the
    session automatically.

    Because it opens a browser window it requires a display and a user at the
    keyboard, making it suitable for local/interactive use but not for headless
    environments.

    Detects the challenge via the ``window.gokuProps`` blob and the
    ``challenge.js`` script tag (same signals as
    :class:`~amazonauth.contrib.waf.base.AwsWafForm`), and waits for navigation
    away from the original challenge URL path.

    Register by adding ``amazonauth.contrib.browser.playwright.PlaywrightManualWafForm`` to ``auth_forms_classes`` in
    :class:`~amazonauth.conf.AmazonAuthConfig`.
    """

    def __init__(self,
                 config: AmazonAuthConfig) -> None:
        super().__init__(config)
        self.headless = False
        self.manual = True

    def check_available(self) -> None:
        """
        Check that a browser window can be opened here, as solving a challenge with this form needs.

        :raises AmazonAuthChallengeUnsolvedError: if this machine doesn't have a display.
        """
        if not has_display():
            raise AmazonAuthChallengeUnsolvedError(f"{type(self).__name__} requires a display to open a browser "
                                                   f"window, and this machine doesn't have one.")

    def select_form(self,
                    amazon_session: "AmazonSession",
                    parsed: Tag) -> bool:
        """
        Detect an AWS WAF challenge page by matching the ``window.gokuProps``
        blob and the ``challenge.js`` script tag.

        :param amazon_session: The ``AmazonSession`` on which to submit the form.
        :param parsed: The ``Tag`` for the page being inspected.
        :return: ``True`` if a WAF challenge was detected, ``False`` otherwise.
        """
        self.amazon_session = amazon_session

        goku_re = re.compile(self.config.constants.GOKU_PROPS_REGEX, re.DOTALL)
        match = goku_re.search(str(parsed))
        if not match:
            return False
        try:
            json.loads(match.group(1))
        except (json.JSONDecodeError, ValueError):
            return False

        challenge_tag = parsed.select_one(self.config.selectors.AWS_WAF_CHALLENGE_SCRIPT_SELECTOR)
        return challenge_tag is not None and isinstance(challenge_tag.get("src"), str)

    def _on_challenge_page(self, page: Any, context: Any, output_dir: Optional[str]) -> None:
        message = (
            "Info: A browser window has opened — solve the Puzzle, then return here when done."
        )
        logger.info(message)
        if self.amazon_session:
            self.amazon_session.io.echo(message)

    def _is_challenge_url(self, url: str, original_url: str) -> bool:
        return url.split("?")[0] == original_url.split("?")[0]


class PlaywrightBrowserLogin:
    """
    Signs in to Amazon on Amazon's own page, in a **visible** browser window, so your credentials never need to be
    stored. Once the sign-in completes, the browser's Amazon cookies become the session and are persisted, so later
    calls need no credentials.

    .. code-block:: python

        from amazonauth.contrib.browser.playwright import PlaywrightBrowserLogin
        from amazonauth.session import AmazonSession

        amazon_session = AmazonSession()
        PlaywrightBrowserLogin(amazon_session).login()

    Because it opens a browser window it requires a display and a user at the keyboard, making it suitable for
    local/interactive use but not for headless environments.

    To customize the sign-in, subclass it and override its hooks.

    Requires the ``[browser]`` extra: ``pip install amazon-auth[browser]``. Defaults to Chrome, then
    Edge, then Playwright's Chromium (``playwright install chromium``), whichever is installed first.
    """

    def __init__(self,
                 amazon_session: "AmazonSession") -> None:
        #: The session to sign in.
        self.amazon_session: "AmazonSession" = amazon_session
        #: The config to use.
        self.config: AmazonAuthConfig = amazon_session.config
        #: Whether to launch the browser in headless mode. Defaults to ``False``, since a person completes the
        #: sign-in in the browser's window; with ``True``, no display is needed.
        self.headless: bool = False

    def login(self,
              timeout: int = 300) -> None:
        """
        Open a browser window at Amazon's sign-in page, wait for the sign-in to be completed there, then persist the
        resulting session. On success, ``is_authenticated`` is set to ``True`` on the session.

        :param timeout: The number of seconds to wait for the sign-in to be completed.
        :raises AmazonAuthBrowserNotInstalledError: If no browser is installed to sign in with.
        :raises AmazonAuthError: If the ``[browser]`` extra is not installed, there is no display, the browser stops
            or the timeout passes before the sign-in completes, or Amazon does not accept the browser's session.
        """
        try:
            from playwright.sync_api import (  # type: ignore[import-not-found]
                Error as PlaywrightError,
                sync_playwright,
            )
        except ImportError as e:
            raise AmazonAuthError(
                f"{type(self).__name__} requires the [browser] extra. "
                f"Install it with: `pip install {self.config.PACKAGE_NAME}[browser]`"
            ) from e

        env = self.launch_env()
        self._require_display(env)

        constants = self.config.constants
        sign_in_url = f"{constants.SIGN_IN_URL}?{urlencode(constants.SIGN_IN_QUERY_PARAMS)}"

        with sync_playwright() as pw:
            browser = PlaywrightBrowserLauncher(self.config).launch(pw, self.headless, self.launch_args(), env=env)

            try:
                context = self.new_context(browser)
                page = context.new_page()
                page.goto(sign_in_url)
                self._prefill_username(page)
                self.on_sign_in_page(context, page)

                self.wait_for_sign_in(context, page, timeout)
                page.wait_for_timeout(SIGN_IN_SETTLE_MS)
                self._harvest_cookies(context)
            except PlaywrightError as e:
                raise AmazonAuthError(f"The browser stopped before sign-in completed: {e}") from e
            finally:
                browser.close()

        self._verify_session()

    def launch_args(self) -> Optional[List[str]]:
        """
        Hook for the command line arguments to launch the browser with, beside Playwright's own. By default, there are
        none.

        :return: The arguments, or ``None`` for none.
        """
        return None

    def launch_env(self) -> Optional[Dict[str, str]]:
        """
        Hook for the environment to launch the browser with. By default, the browser inherits this process's. A
        mapping replaces it, so copy ``os.environ`` first if the browser should inherit other variables.

        :return: The child's environment, or ``None`` to inherit it.
        """
        return None

    def new_context(self,
                    browser: Any) -> Any:
        """
        Hook that creates the browser context the sign-in runs in. By default, a context with the session's
        ``User-Agent``.

        :param browser: The launched Playwright ``Browser``.
        :return: The new Playwright ``BrowserContext``.
        """
        return browser.new_context(user_agent=self.config.constants.BASE_HEADERS.get("User-Agent"))

    def on_sign_in_page(self,
                        context: Any,
                        page: Any) -> None:
        """
        Hook called once the browser is on Amazon's sign-in page, with the username filled in if one is configured,
        before :func:`wait_for_sign_in`. By default, it tells the person to sign in in the browser's window.

        :param context: The Playwright ``BrowserContext``.
        :param page: The Playwright ``Page`` on the sign-in page.
        """
        message = ("Info: A browser window has opened. Sign in to Amazon there, and this will continue once you're "
                   "signed in.")
        logger.info(message)
        self.amazon_session.io.echo(message)

    def _prefill_username(self,
                          page: Any) -> None:
        """
        Best effort: if a username is configured, fill it into Amazon's email field and submit it, so the browser
        opens on the password or passkey step. Skipped silently when there's no username, the field is missing or
        already filled, or anything about it fails, since the sign-in then continues by hand as usual.
        """
        username = self.amazon_session.username
        if not username:
            return

        try:
            email_input = page.locator(self.config.selectors.SIGN_IN_EMAIL_INPUT_SELECTOR).first
            email_input.wait_for(state="visible", timeout=SIGN_IN_PREFILL_TIMEOUT_MS)
            if email_input.input_value():
                return

            email_input.fill(username)
            email_input.press("Enter")
        except Exception as e:
            logger.debug(f"Skipped pre-filling the username in the browser: {e}")

    def _require_display(self,
                         env: Optional[Dict[str, str]]) -> None:
        if not self.headless and not has_display(env):
            raise AmazonAuthError("Signing in with a browser requires a display, and this machine doesn't have one.")

    def wait_for_sign_in(self,
                         context: Any,
                         page: Any,
                         timeout: int) -> None:
        """
        Hook that waits for the sign-in to complete in the browser. By default, it checks :func:`is_signed_in` with
        the browser's cookies every few seconds.

        :param context: The Playwright ``BrowserContext``.
        :param page: The Playwright ``Page`` the sign-in started on.
        :param timeout: The number of seconds to wait for the sign-in to be completed.
        :raises AmazonAuthError: If the timeout passes before the sign-in completes.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.is_signed_in(context.cookies()):
                return

            page.wait_for_timeout(SIGN_IN_POLL_INTERVAL_MS)

        raise AmazonAuthError(f"Timed out after {timeout} seconds waiting for sign-in to complete in the browser.")

    def is_signed_in(self,
                     cookies: List[Dict[str, Any]]) -> bool:
        """
        Whether the browser's cookies hold a signed-in session: the site's cookies include every one in
        ``COOKIES_SET_WHEN_AUTHENTICATED``.

        :param cookies: The browser's cookies, as Playwright's ``BrowserContext.cookies()`` returns them.
        :return: Whether the browser is signed in.
        """
        cookie_names = {cookie["name"] for cookie in self._amazon_cookies(cookies)}

        return all(name in cookie_names for name in self.config.constants.COOKIES_SET_WHEN_AUTHENTICATED)

    def _amazon_cookies(self,
                        cookies: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [cookie for cookie in cookies if self.amazon_session._is_site_cookie(cookie)]

    def _harvest_cookies(self,
                         context: Any) -> None:
        cookie_jar = self.amazon_session.session.cookies
        cookie_jar.clear()
        self.amazon_session._load_cookie_jar_data(self._amazon_cookies(context.cookies()))

    def _verify_session(self) -> None:
        try:
            response = self.amazon_session.get(self.config.constants.SESSION_CHECK_URL, persist_cookies=True)
            self.amazon_session.check_response(response)
        except AmazonAuthRedirectError as e:
            self.amazon_session.logout()

            raise AmazonAuthSignInError("Amazon did not accept the browser's session when it was used outside the "
                                        "browser. Try signing in again.") from e

        self.amazon_session.is_authenticated = True
