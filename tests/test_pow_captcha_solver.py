import asyncio
import http.server
import threading
from urllib.parse import urlsplit

import pytest
import pytest_asyncio

import settings
from apps.challenge import PowCaptchaSolver as solver_module
from apps.challenge.PowCaptchaSolver import (
    InvalidPowCaptchaRequest,
    PowCaptchaFailed,
    PowCaptchaSolver,
)
from apps.token import supported_user_agents
from apps.token.TokenGenerator import TokenGenerator
from tests.token_validator import verify_token_format

pytestmark = pytest.mark.asyncio

INDEX_JS = """
(() => {
  const scriptSrc = document.currentScript && document.currentScript.src;
  const base = new URL(scriptSrc).origin;
  const type = new URLSearchParams(scriptSrc.split("?")[1] || "").get("type") || "solved";
  window["gf-pow-captcha"] = (container, options) => {
    return new Promise((resolve) => {
      window.addEventListener("message", (event) => {
        if (event.data && (event.data.type === "pow-captcha-solved" ||
                           event.data.type === "pow-captcha-failed")) {
          resolve();
        }
      });
      const frame = document.createElement("iframe");
      const params = new URLSearchParams({
        challengeId: options.challengeId,
        locale: options.locale,
        type: type,
      });
      frame.src = base + "/widget?" + params.toString();
      container.appendChild(frame);
    });
  };
})();
"""

WIDGET_HTML = """
<!doctype html>
<script>
  const type = new URLSearchParams(location.search).get("type");
  if (type !== "hang") {
    setTimeout(() => parent.postMessage({type: "pow-captcha-" + type}, "*"), 30);
  }
</script>
"""


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        parsed = urlsplit(self.path)
        if parsed.path == "/js/index.js":
            body = INDEX_JS.encode()
            content_type = "application/javascript"
        elif parsed.path == "/widget":
            body = WIDGET_HTML.encode()
            content_type = "text/html"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def fake_widget(monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = "http://127.0.0.1:{}".format(server.server_address[1])
    monkeypatch.setattr(solver_module, "WIDGET_ORIGIN", origin)
    try:
        yield origin
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest_asyncio.fixture
async def solver(monkeypatch):
    monkeypatch.setattr(settings, "POW_CAPTCHA_TIMEOUT_SECONDS", 10)
    instance = PowCaptchaSolver()
    yield instance
    await instance.close()


async def test_pow_solver_runs_widget_and_reuses_its_browser(fake_widget, solver):
    await solver.solve(
        "12345678-1234-1234-1234-123456789abc",
        fake_widget + "/js/index.js?type=solved",
        "es-ES",
        "America/Argentina/Buenos_Aires",
    )

    browser_service = solver._browser_service
    session = browser_service._session
    browser = session.browser
    assert browser.contexts == []

    await solver.solve(
        "12345678-1234-1234-1234-123456789abd",
        fake_widget + "/js/index.js?type=solved",
    )
    assert browser_service._session is session
    assert browser_service._session.browser is browser
    assert browser.contexts == []


async def test_pow_solver_reports_widget_failure(fake_widget, solver):
    with pytest.raises(PowCaptchaFailed):
        await solver.solve(
            "12345678-1234-1234-1234-123456789abc",
            fake_widget + "/js/index.js?type=failed",
        )
    # A rejected challenge is not a broken browser: keep the session alive.
    assert solver._browser_service._session.browser.contexts == []
    await solver.solve(
        "12345678-1234-1234-1234-123456789abd",
        fake_widget + "/js/index.js?type=solved",
    )


async def test_pow_solver_rejects_untrusted_script_without_launching_browser(
    solver,
):
    with pytest.raises(InvalidPowCaptchaRequest):
        await solver.solve(
            "12345678-1234-1234-1234-123456789abc",
            "https://evil.example/script.js",
        )
    assert solver._browser_service._session is None


async def test_pow_solver_timeout_retires_session_and_recovers(
    fake_widget, solver, monkeypatch
):
    monkeypatch.setattr(settings, "POW_CAPTCHA_TIMEOUT_SECONDS", 0.4)
    with pytest.raises(TimeoutError):
        await solver.solve(
            "12345678-1234-1234-1234-123456789abc",
            fake_widget + "/js/index.js?type=hang",
        )
    assert not solver.closed
    assert solver._browser_service._session is None
    monkeypatch.setattr(settings, "POW_CAPTCHA_TIMEOUT_SECONDS", 10)
    await solver.solve(
        "12345678-1234-1234-1234-123456789abc",
        fake_widget + "/js/index.js?type=solved",
    )


async def test_tokens_are_not_queued_behind_a_running_challenge(fake_widget, solver):
    generator = TokenGenerator(supported_user_agents)
    release = asyncio.Event()
    started = asyncio.Event()
    try:
        verify_token_format(await generator.get_token())

        async def slow_challenge(session, challenge_id, script_url, locale, timezone_id):
            started.set()
            await release.wait()
            return {"status": "solved"}

        solver._solve_in_browser = slow_challenge
        challenge = asyncio.create_task(
            solver.solve(
                "12345678-1234-1234-1234-123456789abc",
                fake_widget + "/js/index.js?type=solved",
            )
        )
        await asyncio.wait_for(started.wait(), 5)
        try:
            token = await asyncio.wait_for(generator.get_token(), 15)
            verify_token_format(token)
            assert not challenge.done()
        finally:
            release.set()
        await asyncio.wait_for(challenge, 15)
    finally:
        release.set()
        await generator.close()


async def test_challenge_timeout_does_not_retire_token_browser(
    fake_widget, solver, monkeypatch
):
    generator = TokenGenerator(supported_user_agents)
    try:
        verify_token_format(await generator.get_token())
        token_session = generator._session
        token_browser = token_session.browser

        await solver.solve(
            "12345678-1234-1234-1234-123456789abc",
            fake_widget + "/js/index.js?type=solved",
        )
        solver_session = solver._browser_service._session
        assert solver_session is not token_session
        assert solver_session.browser is not token_browser

        monkeypatch.setattr(settings, "POW_CAPTCHA_TIMEOUT_SECONDS", 0.4)
        with pytest.raises(TimeoutError):
            await solver.solve(
                "12345678-1234-1234-1234-123456789abd",
                fake_widget + "/js/index.js?type=hang",
            )

        assert not solver.closed
        assert solver._browser_service._session is None
        assert generator._session is token_session
        assert generator._session.browser is token_browser
        assert not generator.closed
        verify_token_format(await generator.get_token())
    finally:
        await generator.close()


async def test_failed_challenge_stop_does_not_stop_tokens(
    fake_widget, solver, monkeypatch
):
    generator = TokenGenerator(supported_user_agents)
    try:
        verify_token_format(await generator.get_token())
        await solver.solve(
            "12345678-1234-1234-1234-123456789abc",
            fake_widget + "/js/index.js?type=solved",
        )
        solver_session = solver._browser_service._session
        original_close = solver_session.close

        async def close_that_cannot_confirm():
            await original_close()
            return False

        solver_session.close = close_that_cannot_confirm
        monkeypatch.setattr(settings, "POW_CAPTCHA_TIMEOUT_SECONDS", 0.4)
        with pytest.raises(TimeoutError):
            await solver.solve(
                "12345678-1234-1234-1234-123456789abd",
                fake_widget + "/js/index.js?type=hang",
            )

        assert solver.closed
        assert not generator.closed
        verify_token_format(await generator.get_token())
        with pytest.raises(RuntimeError, match="closed"):
            await solver.solve(
                "12345678-1234-1234-1234-123456789abe",
                fake_widget + "/js/index.js?type=solved",
            )
    finally:
        await generator.close()
