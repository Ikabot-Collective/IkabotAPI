import pytest
from fastapi.testclient import TestClient

import apps.challenge.routes as challenge_routes
from apps.challenge.PowCaptchaSolver import (
    InvalidPowCaptchaRequest,
    PowCaptchaFailed,
)

VALID_PAYLOAD = {
    "challenge_id": "12345678-1234-1234-1234-123456789abc",
    "script": "https://pow-captcha.gameforge.com/js/index.js",
    "locale": "es-ES",
    "timezone_id": "America/Argentina/Buenos_Aires",
}


class FakeSolver:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    async def solve(self, challenge_id, script_url, locale, timezone_id):
        self.calls.append((challenge_id, script_url, locale, timezone_id))
        if self.error is not None:
            raise self.error


def override_solver(client, solver):
    client.app.dependency_overrides[
        challenge_routes.get_pow_captcha_solver
    ] = lambda: solver


def test_pow_challenge_route_solves_and_passes_context(client: TestClient):
    solver = FakeSolver()
    override_solver(client, solver)
    try:
        response = client.post("/v1/challenge/pow", json=VALID_PAYLOAD)
    finally:
        client.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {"status": "solved"}
    assert solver.calls == [
        (
            VALID_PAYLOAD["challenge_id"],
            VALID_PAYLOAD["script"],
            "es-ES",
            "America/Argentina/Buenos_Aires",
        )
    ]


@pytest.mark.parametrize(
    "payload_patch, detail_part",
    [
        ({"locale": "not a locale"}, "Unsupported locale"),
        ({"timezone_id": "not a timezone"}, "Unsupported timezone_id"),
    ],
)
def test_pow_challenge_route_rejects_invalid_context(
    client: TestClient, payload_patch, detail_part
):
    solver = FakeSolver()
    override_solver(client, solver)
    payload = {**VALID_PAYLOAD, **payload_patch}
    try:
        response = client.post("/v1/challenge/pow", json=payload)
    finally:
        client.app.dependency_overrides.clear()

    assert response.status_code == 400
    assert detail_part in response.json()["detail"]
    assert solver.calls == []


def test_app_uses_an_isolated_challenge_browser_service(client: TestClient):
    solver = client.app.state.pow_captcha_solver
    assert solver._owns_browser_service
    assert solver._browser_service is not client.app.state.token_generator


def test_pow_challenge_route_maps_domain_errors(client: TestClient):
    cases = [
        (InvalidPowCaptchaRequest("Unsupported challenge script URL"), 400),
        (PowCaptchaFailed("Gameforge did not accept the browser check"), 502),
        (TimeoutError("Captcha solving timed out"), 504),
        (RuntimeError("Challenge solver is closed"), 503),
        (RuntimeError("private driver details"), 500),
    ]
    for error, expected_status in cases:
        solver = FakeSolver(error)
        override_solver(client, solver)
        try:
            response = client.post("/v1/challenge/pow", json=VALID_PAYLOAD)
        finally:
            client.app.dependency_overrides.clear()

        assert response.status_code == expected_status
        assert "private driver details" not in response.text
        assert VALID_PAYLOAD["challenge_id"] not in response.text
