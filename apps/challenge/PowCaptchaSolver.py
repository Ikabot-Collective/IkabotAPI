"""Solve Gameforge's ``gf-pow-captcha`` browser check with Playwright.

Gameforge sends a challenge script that runs a proof of work and a set of
browser instrumentation probes in the background. There is no puzzle for the
user to answer, but the script needs a real browser environment.

The solver loads Gameforge's script in a fresh page and waits for the widget
to report its verdict through ``postMessage``. It owns an isolated browser
service by default, with its own queue and lifecycle, so challenge timeouts
or slowness cannot block or retire token generation.
"""

import logging
from urllib.parse import urlsplit

import settings
from apps.token.TokenGenerator import BrowserService

logger = logging.getLogger(__name__)

WIDGET_ORIGIN = "https://pow-captcha.gameforge.com"
_MAX_CHALLENGE_ID_LENGTH = 128

_EMPTY_PAGE = """<!doctype html>
<html>
<head><meta charset="utf-8"></head>
<body style="margin:0">
  <div id="pow-captcha-container"></div>
</body>
</html>
"""

_SOLVE_SCRIPT = """
async ({ scriptUrl, challengeId, locale, widgetOrigin }) => {
  const container = document.getElementById('pow-captcha-container');

  return await new Promise((resolve) => {
    let settled = false;
    const finish = (status, detail) => {
      if (settled) return;
      settled = true;
      window.removeEventListener('message', onMessage);
      resolve({ status, detail: String(detail || '') });
    };

    const onMessage = (event) => {
      if (event.origin !== widgetOrigin) return;
      const type = event.data && event.data.type;
      if (type === 'pow-captcha-solved') {
        finish('solved', type);
      } else if (type === 'pow-captcha-failed' ||
                 type === 'pow-captcha-canceled') {
        finish('failed', type);
      }
    };
    window.addEventListener('message', onMessage);

    const script = document.createElement('script');
    script.async = true;
    script.onload = async () => {
      const run = window['gf-pow-captcha'];
      if (typeof run !== 'function') {
        finish('failed', 'widget script did not define gf-pow-captcha');
        return;
      }
      try {
        await run(container, { challengeId, locale });
        // The loader resolves both for solved and failed challenges. The
        // message listener normally settles first; give a late message a tick.
        setTimeout(() => finish('failed', 'widget ended without a verdict'), 100);
      } catch (error) {
        finish('failed', (error && error.message) || String(error));
      }
    };
    script.onerror = () => finish('failed', 'widget script could not be loaded');
    script.src = scriptUrl;
    document.head.appendChild(script);
  });
}
"""


class InvalidPowCaptchaRequest(ValueError):
    """The client supplied a challenge the API cannot safely solve."""


class PowCaptchaFailed(Exception):
    """The browser ran the challenge, but Gameforge did not accept it."""


def validate_script_url(script_url: str) -> str:
    """Only load Gameforge's own pow-captcha script in the solver page."""
    if not isinstance(script_url, str):
        raise InvalidPowCaptchaRequest("Invalid challenge script URL")
    widget_origin = urlsplit(WIDGET_ORIGIN)
    parsed = urlsplit(script_url)
    if (
        parsed.scheme != widget_origin.scheme
        or parsed.netloc != widget_origin.netloc
        or not parsed.path.startswith(widget_origin.path.rstrip("/") + "/")
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise InvalidPowCaptchaRequest("Unsupported challenge script URL")
    return script_url


def validate_challenge_id(challenge_id: str) -> str:
    """Reject empty or malformed identifiers without logging their value."""
    if not isinstance(challenge_id, str):
        raise InvalidPowCaptchaRequest("Invalid challenge identifier")
    if (
        not challenge_id
        or len(challenge_id) > _MAX_CHALLENGE_ID_LENGTH
        or any(ord(char) < 33 or ord(char) == 127 for char in challenge_id)
    ):
        raise InvalidPowCaptchaRequest("Invalid challenge identifier")
    return challenge_id


class PowCaptchaSolver:
    """Run a ``gf-pow-captcha`` challenge in an isolated browser service."""

    def __init__(self, browser_service=None):
        self._owns_browser_service = browser_service is None
        self._browser_service = browser_service or BrowserService(
            "Challenge solver"
        )

    @property
    def closed(self) -> bool:
        return self._browser_service.closed

    async def close(self) -> None:
        if self._owns_browser_service:
            await self._browser_service.close()

    async def solve(
        self,
        challenge_id: str,
        script_url: str,
        locale: str = "en-GB",
        timezone_id: str | None = None,
    ) -> None:
        validate_challenge_id(challenge_id)
        validate_script_url(script_url)
        locale = locale or "en-GB"
        timezone_id = timezone_id or "Europe/London"

        result = await self._browser_service.run_browser_operation(
            lambda session: self._solve_in_browser(
                session, challenge_id, script_url, locale, timezone_id
            ),
            lambda: settings.POW_CAPTCHA_TIMEOUT_SECONDS,
            "Captcha solving timed out",
        )
        if result.get("status") != "solved":
            logger.warning("Pow captcha widget did not solve the challenge")
            raise PowCaptchaFailed("Gameforge did not accept the browser check")

    async def _solve_in_browser(
        self,
        session,
        challenge_id: str,
        script_url: str,
        locale: str,
        timezone_id: str,
    ) -> dict:
        browser = await session.get_browser()
        context = await browser.new_context(locale=locale, timezone_id=timezone_id)
        try:
            # Gameforge's instrumentation probes inspect the browser; hide the
            # automation flag while keeping normal browser behaviour intact.
            await context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', "
                "{get: () => undefined});"
            )
            # The outer deadline owns the time limit so the browser can be
            # retired cleanly if the challenge hangs.
            context.set_default_timeout(0)
            page = await context.new_page()
            await page.set_content(_EMPTY_PAGE)
            result = await page.evaluate(
                _SOLVE_SCRIPT,
                {
                    "scriptUrl": script_url,
                    "challengeId": challenge_id,
                    "locale": locale,
                    "widgetOrigin": WIDGET_ORIGIN,
                },
            )
            if not isinstance(result, dict):
                raise RuntimeError("Unexpected result from challenge page")
            return result
        finally:
            await context.close()
