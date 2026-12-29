import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from apps.challenge.PowCaptchaSolver import (
    InvalidPowCaptchaRequest,
    PowCaptchaFailed,
    PowCaptchaSolver,
)

router = APIRouter()
logger = logging.getLogger(__name__)

LOCALE_PATTERN = re.compile(r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$")
TIMEZONE_PATTERN = re.compile(r"^(UTC|[A-Za-z_]+(/[A-Za-z0-9_+\-]+)+)$")


class PowCaptchaRequest(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=128)
    script: str = Field(min_length=1, max_length=2048)
    locale: str = Field(default="en-GB", max_length=64)
    timezone_id: str | None = Field(default=None, max_length=128)


class PowCaptchaResponse(BaseModel):
    status: str = "solved"


def _normalize_context_param(
    value: str | None,
    default: str,
    pattern: re.Pattern,
    param_name: str,
) -> str:
    if value is None or value == "":
        return default
    if not pattern.fullmatch(value):
        raise HTTPException(
            status_code=400,
            detail=f"Bad Request: Unsupported {param_name} parameter",
        )
    return value


async def get_pow_captcha_solver(request: Request) -> PowCaptchaSolver:
    return request.app.state.pow_captcha_solver


@router.post("/v1/challenge/pow", response_model=PowCaptchaResponse)
async def solve_pow_captcha_route(
    payload: PowCaptchaRequest,
    solver: Annotated[PowCaptchaSolver, Depends(get_pow_captcha_solver)],
):
    """Solve a Gameforge ``gf-pow-captcha`` challenge in Chromium.

    The client first fetches ``challenge.gameforge.com/challenge/<id>`` to
    learn the challenge type, then sends the challenge id and script URL here.
    Gameforge's own script performs the proof of work and browser checks.
    """
    try:
        locale = _normalize_context_param(
            payload.locale, "en-GB", LOCALE_PATTERN, "locale"
        )
        timezone_id = _normalize_context_param(
            payload.timezone_id, "Europe/London", TIMEZONE_PATTERN, "timezone_id"
        )
        await solver.solve(
            payload.challenge_id,
            payload.script,
            locale,
            timezone_id,
        )
        return PowCaptchaResponse()
    except HTTPException:
        raise
    except InvalidPowCaptchaRequest as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    except PowCaptchaFailed:
        raise HTTPException(
            status_code=502, detail="Gameforge did not accept the browser check"
        ) from None
    except TimeoutError:
        logger.warning("Pow captcha solving timed out")
        raise HTTPException(
            status_code=504, detail="Challenge solving timed out"
        ) from None
    except RuntimeError as exc:
        if "closed" in str(exc).lower():
            raise HTTPException(
                status_code=503, detail="Browser service is unavailable"
            ) from None
        logger.error("Pow captcha solving failed with RuntimeError")
        raise HTTPException(
            status_code=500, detail="An error occurred during challenge solving"
        ) from None
    except Exception as exc:
        logger.error("Pow captcha solving failed with %s", type(exc).__name__)
        raise HTTPException(
            status_code=500, detail="An error occurred during challenge solving"
        ) from None
