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
async def token_generator(monkeypatch):
    monkeypatch.setattr(settings, "POW_CAPTCHA_TIMEOUT_SECONDS", 10)
    generator = TokenGenerator(supported_user_agents)
    yield generator
    await generator.close()


async def test_pow_solver_runs_widget_and_reuses_browser(fake_widget, token_generator):
    solver = PowCaptchaSolver(token_generator)
    await solver.solve(
        "12345678-1234-1234-1234-123456789abc",
        fake_widget + "/js/index.js?type=solved",
        "es-ES",
        "America/Argentina/Buenos_Aires",
    )

    assert token_generator._session.browser.contexts == []
    verify_token_format(await token_generator.get_token())
    assert token_generator._session.browser.contexts == []


async def test_pow_solver_reports_widget_failure(fake_widget, token_generator):
    solver = PowCaptchaSolver(token_generator)
    with pytest.raises(PowCaptchaFailed):
        await solver.solve(
            "12345678-1234-1234-1234-123456789abc",
            fake_widget + "/js/index.js?type=failed",
        )
    # A rejected challenge is not a broken browser: keep the session alive.
    assert token_generator._session.browser.contexts == []
    verify_token_format(await token_generator.get_token())


async def test_pow_solver_rejects_untrusted_script_without_launching_browser(
    token_generator,
):
    solver = PowCaptchaSolver(token_generator)
    with pytest.raises(InvalidPowCaptchaRequest):
        await solver.solve(
            "12345678-1234-1234-1234-123456789abc",
            "https://evil.example/script.js",
        )
    assert token_generator._session is None


async def test_pow_solver_timeout_retires_session_and_recovers(
    fake_widget, token_generator, monkeypatch
):
    monkeypatch.setattr(settings, "POW_CAPTCHA_TIMEOUT_SECONDS", 0.4)
    solver = PowCaptchaSolver(token_generator)
    with pytest.raises(TimeoutError):
        await solver.solve(
            "12345678-1234-1234-1234-123456789abc",
            fake_widget + "/js/index.js?type=hang",
        )
    assert not token_generator.closed
    verify_token_format(await token_generator.get_token())
