"""Telegram inbox for AutoOil Premium website leads."""

import hmac
import logging
import os
from typing import Any
from urllib.parse import urlsplit

from aiohttp import ClientSession, ClientTimeout, web


LOGGER = logging.getLogger(__name__)


def required(name: str) -> str:
    """Return a required environment setting without logging its value."""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Set {name} in the service environment")
    return value


async def telegram_call(app: web.Application, method: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Call the Telegram Bot API and fail closed on rejected messages."""
    url = f"https://api.telegram.org/bot{app['token']}/{method}"
    async with app["http"].post(url, json=payload) as response:
        result = await response.json(content_type=None)
        if response.status != 200 or not result.get("ok"):
            LOGGER.error("Telegram %s failed with HTTP %s", method, response.status)
            raise web.HTTPBadGateway(text="Telegram delivery failed")
        return result


def clean(value: Any, limit: int) -> str:
    """Normalize a text field before showing it in an admin notification."""
    return " ".join(str(value or "").split())[:limit]


async def notify(request: web.Request) -> web.Response:
    """Accept authenticated website leads and forward them to the owner chat."""
    if not request.app["active"]:
        raise web.HTTPGone(text="Bot moved to Cloudflare")
    if not request.app["notify_secret"] or not request.app["admin_chat_id"]:
        raise web.HTTPServiceUnavailable(text="Notification destination is not configured")
    expected = "Bearer " + request.app["notify_secret"]
    if not hmac.compare_digest(request.headers.get("Authorization", ""), expected):
        raise web.HTTPUnauthorized()
    try:
        data = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest(text="Invalid JSON") from None
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text="Invalid lead")
    lead_id = clean(data.get("id"), 40)
    name = clean(data.get("customer"), 90)
    phone = clean(data.get("phone"), 30)
    vehicle = clean(data.get("vehicle"), 100)
    category = clean(data.get("category"), 60)
    if not all((lead_id, name, phone, vehicle, category)):
        raise web.HTTPBadRequest(text="Incomplete lead")
    lines = [
        "🛢 Новая заявка AutoOil Premium",
        f"Номер: {lead_id}", f"Клиент: {name}", f"Телефон: {phone}",
        f"Автомобиль: {vehicle}", f"Категория: {category}",
    ]
    for label, key, limit in (("Год", "year", 4), ("Двигатель", "engine", 65)):
        value = clean(data.get(key), limit)
        if value:
            lines.append(f"{label}: {value}")
    await telegram_call(request.app, "sendMessage", {
        "chat_id": request.app["admin_chat_id"],
        "text": "\n".join(lines), "disable_web_page_preview": True,
    })
    return web.json_response({"ok": True})


async def webhook(request: web.Request) -> web.Response:
    """Answer /start; this bot has no catalog or customer order flow."""
    if not request.app["active"]:
        raise web.HTTPGone(text="Bot moved to Cloudflare")
    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(secret, request.app["webhook_secret"]):
        raise web.HTTPUnauthorized()
    try:
        update = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise web.HTTPBadRequest() from None
    message = update.get("message", {}) if isinstance(update, dict) else {}
    chat = message.get("chat", {})
    if chat.get("type") == "private" and str(message.get("text", "")).startswith("/start"):
        await telegram_call(request.app, "sendMessage", {
            "chat_id": chat["id"],
            "text": "Здравствуйте! Заявки на подбор масла отправляйте через сайт AutoOil Premium. "
                    "Бот уведомляет магазин о поступивших заявках.\n\n"
                    f"Ваш chat ID: {chat['id']}",
            "reply_markup": {"inline_keyboard": [[{"text": "Открыть сайт", "url": request.app["site_url"]}]]},
        })
    return web.json_response({"ok": True})


async def health(_request: web.Request) -> web.Response:
    """Expose a low cost host health check."""
    return web.json_response({"status": "ok"})


async def lifecycle(app: web.Application):
    """Register the Telegram webhook for the current deployment."""
    app["http"] = ClientSession(timeout=ClientTimeout(total=12))
    try:
        if app["active"]:
            await telegram_call(app, "setWebhook", {
                "url": app["public_url"] + "/telegram",
                "secret_token": app["webhook_secret"],
                "allowed_updates": ["message"],
            })
        yield
    finally:
        await app["http"].close()


def create_app() -> web.Application:
    """Build the notification service from deployment settings."""
    public_url = os.getenv("TELEGRAM_PUBLIC_URL", "https://autooil-premium-telegram.onrender.com").rstrip("/")
    site_url = os.getenv("TELEGRAM_SITE_URL", "https://autooil-premium-60d60e.mythicberet5.chatgpt.site").rstrip("/")
    if any(urlsplit(url).scheme != "https" for url in (public_url, site_url)):
        raise RuntimeError("Public and site URLs must use HTTPS")
    app = web.Application(client_max_size=16 * 1024)
    app["token"] = required("TELEGRAM_BOT_TOKEN")
    app["webhook_secret"] = required("TELEGRAM_WEBHOOK_SECRET")
    app["notify_secret"] = os.getenv("SITE_NOTIFY_SECRET", "").strip()
    app["admin_chat_id"] = os.getenv("TELEGRAM_ADMIN_CHAT_ID", "").strip()
    app["public_url"] = public_url
    app["site_url"] = site_url
    app["active"] = os.getenv("TELEGRAM_ACTIVE", "0") == "1"
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/healthz", health)
    app.router.add_post("/notify", notify)
    app.router.add_post("/telegram", webhook)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(create_app(), host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
