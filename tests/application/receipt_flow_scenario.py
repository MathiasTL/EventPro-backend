"""Guion del flujo del comprobante, ejecutable sobre el arnés del bot de develop y de esta rama.

``tests/application/develop_receipt_flow.json`` es la salida de este mismo guion sobre
``origin/develop`` (antes del link de pago). Con Mercado Pago desactivado y
``PAYMENT_ATTENTION_HANDOFF`` en true, la rama debe producir exactamente lo mismo. Para
regenerarlo, copia este archivo a un worktree de develop y ejecuta desde su raíz::

    python -c "import asyncio, json; from tests.application.receipt_flow_scenario import run_all;\
 print(json.dumps(asyncio.run(run_all()), ensure_ascii=False, indent=2))"

El guion solo usa lo que el arnés de develop ya tenía; las opciones nuevas se pasan solo si el
arnés las admite. Los identificadores aleatorios se normalizan.
"""

import inspect
import re
from typing import Any

from tests.application.agent_support import ScriptedLanguageModel, call, say
from tests.application.bot_support import (
    CONVERSATION_ID,
    HAPPY_PATH,
    INVALID_RECEIPT,
    BotHarness,
    add_receipt_file,
    receipt_attachment,
)
from tests.application.test_conversation_agent import QUOTE_ARGS

_QUOTE_ID = re.compile(r"Cotización [0-9a-f]{8}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _harness(**options: Any) -> BotHarness:
    """Arnés con Mercado Pago desactivado y la derivación por avisos de pago activada."""

    accepted = inspect.signature(BotHarness).parameters
    if "payment_handoff" in accepted:
        options["payment_handoff"] = True
    if "payments" in accepted:
        options["payments"] = False
    return BotHarness(**options)


def _menu() -> BotHarness:
    return _harness()


def _agent() -> BotHarness:
    model = ScriptedLanguageModel(
        [
            call("create_quote", **QUOTE_ARGS),
            say("Cotizado."),
            call("pay_advance"),
            say("Envía tu comprobante."),
        ]
    )
    return _harness(model=model)


async def _start(bot: BotHarness, engine: str) -> None:
    if engine == "menu":
        await bot.run(*HAPPY_PATH, "1")
    else:
        await bot.run("confirmo", "pagar")


def _normalize(value: str | None) -> str | None:
    if value is None:
        return None
    return _UUID.sub("<uuid>", _QUOTE_ID.sub("Cotización <id>", value))


async def _snapshot(bot: BotHarness) -> dict[str, Any]:
    link = bot.links.links.get(CONVERSATION_ID)
    return {
        "sent": [_normalize(body) for body in bot.sent],
        "statuses": [status.value for _, status in bot.messaging.statuses],
        "handoff_reason": link.handoff_reason.value if link and link.handoff_reason else None,
        "handoff_summary": _normalize(link.handoff_summary) if link else None,
        "registered": len(bot.register_receipt.registered),
        "session_kept": await bot.sessions.get(CONVERSATION_ID) is not None,
    }


async def valid_receipt(engine: str) -> dict[str, Any]:
    bot = _menu() if engine == "menu" else _agent()
    await _start(bot, engine)
    add_receipt_file(bot)
    await bot.say("", attachments=(receipt_attachment(),))
    return await _snapshot(bot)


async def invalid_then_valid_receipt(engine: str) -> dict[str, Any]:
    bot = _menu() if engine == "menu" else _agent()
    await _start(bot, engine)
    add_receipt_file(bot, data=INVALID_RECEIPT)
    await bot.say("", attachments=(receipt_attachment(),))
    first = await _snapshot(bot)
    add_receipt_file(bot, attachment_id=2)
    await bot.say("", attachments=(receipt_attachment(2),))
    return {"after_invalid": first, "after_valid": await _snapshot(bot)}


async def not_an_image(engine: str) -> dict[str, Any]:
    bot = _menu() if engine == "menu" else _agent()
    await _start(bot, engine)
    audio = receipt_attachment(file_type="audio", content_type="audio/ogg")
    await bot.say("", attachments=(audio,))
    return await _snapshot(bot)


SCENARIOS = {
    "valid_receipt": valid_receipt,
    "invalid_then_valid_receipt": invalid_then_valid_receipt,
    "not_an_image": not_an_image,
}


async def run_all() -> dict[str, Any]:
    return {
        f"{name}[{engine}]": await scenario(engine)
        for name, scenario in SCENARIOS.items()
        for engine in ("menu", "agent")
    }
