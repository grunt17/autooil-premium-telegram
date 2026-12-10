"""Telegram polling for the AutoOil Premium store."""

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import KeyboardButton, MenuButtonWebApp, Message, ReplyKeyboardMarkup, WebAppInfo
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application

SHOP = "https://autooil-premium-60d60e.mythicberet5.chatgpt.site"
MAIN = ("🛢 Подобрать масло", "💬 Заказать консультацию", "🛒 Каталог и заказ",
        "📦 Мои заказы", "🌐 Открыть сайт")
BACK, CANCEL, MENU, SKIP = "Назад", "Отменить", "В меню", "Пропустить"
TOPICS = ["Вопрос по товару", "Доставка и оплата", "Уточнить по заказу", "Другой вопрос"]
STATUS = {"new": "Новый", "processing": "В обработке", "confirmed": "Подтверждён",
          "fulfilled": "Выполнен", "cancelled": "Отменён"}
FIELDS = {
    "make": ("Марка автомобиля", 60), "model": ("Модель автомобиля", 60),
    "year": ("Год выпуска", 4), "engine": ("Двигатель", 65),
    "gearbox": ("Тип или модель коробки передач", 90),
    "comment": ("Комментарий", 1000), "customer": ("Имя получателя", 90),
    "phone": ("Номер телефона", 30), "city": ("Город", 90),
    "address": ("Адрес доставки", 220),
}
Cart = dict[str, int]
Data = dict[str, Any]


def new_draft() -> Data:
    return {"screen": "menu", "cart": {}, "trail": []}


class StoreError(Exception):
    """A safe message from the store or a temporary connection failure."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Store:
    """Store API client. All customer identity comes from a private Telegram chat."""

    def __init__(self, http: ClientSession, origin: str, secret: str, public: bool = False) -> None:
        self.http, self.origin, self.secret = http, origin.rstrip("/"), secret
        self.public = public

    async def call(self, chat: int, path: str, data: Data | None = None) -> Data:
        if self.public and (path != "catalog" or data is not None):
            raise StoreError(403, "Онлайн-приём обращений и заказов пока закрыт.")
        url = self.origin + ("/api/catalog?fresh=1" if self.public else "/api/telegram/" + path)
        headers = {} if self.public else {
            "Authorization": "Bearer " + self.secret, "X-Telegram-User": str(chat),
        }
        try:
            async with self.http.request(
                "GET" if data is None else "POST", url, headers=headers, json=data, allow_redirects=False,
            ) as response:
                body = await response.json()
                if response.status >= 300:
                    raise StoreError(response.status, body.get("error", "Сервис недоступен."))
                return body
        except (ClientError, TimeoutError, ValueError) as error:
            raise StoreError(503, "Магазин временно недоступен. Повторите действие.") from error


class Drafts:
    """Retain unfinished chats and submission IDs between polling restarts."""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("CREATE TABLE IF NOT EXISTS drafts "
                        "(chat INTEGER PRIMARY KEY, data TEXT, updated INTEGER)")

    async def load(self, chat: int) -> Data:
        with self.db:
            self.db.execute("DELETE FROM drafts WHERE updated < ?", (int(time.time()) - 86400,))
            result = self.db.execute("SELECT data FROM drafts WHERE chat=?", (chat,)).fetchone()
        return json.loads(result[0]) if result else new_draft()

    async def save(self, chat: int, state: Data) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO drafts VALUES (?,?,?) ON CONFLICT(chat) DO UPDATE "
                "SET data=excluded.data, updated=excluded.updated",
                (chat, json.dumps(state, ensure_ascii=False), int(time.time())),
            )


class StoreDrafts:
    """Keep production drafts in the approved store database."""

    def __init__(self, store: Store) -> None:
        self.store = store

    async def load(self, chat: int) -> Data:
        return (await self.store.call(chat, "draft"))["state"] or new_draft()

    async def save(self, chat: int, state: Data) -> None:
        await self.store.call(chat, "draft", {"state": state})


def money(amount: int) -> str:
    """Format the integer ruble prices used by the store."""
    return f"{amount:,}".replace(",", " ") + " ₽"


def navigate(state: Data, screen: str) -> None:
    state["trail"].append(state["screen"])
    state["screen"] = screen


def reset(state: Data) -> None:
    cart, last_message = state["cart"], state.get("last_message", 0)
    state.clear()
    state.update(cart=cart, screen="menu", trail=[], last_message=last_message)


def keyboard(choices: list[str], screen: str, contact: bool) -> ReplyKeyboardMarkup:
    rows = [[KeyboardButton(text=choice)] for choice in choices]
    if contact:
        rows.insert(0, [KeyboardButton(text="Поделиться своим номером", request_contact=True)])
    if screen != "menu":
        rows.append([KeyboardButton(text=label) for label in (BACK, CANCEL, MENU)])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def cart_view(cart: Cart, products: list[Data]) -> tuple[list[Data], list[str], int]:
    by_id = {str(item["id"]): item for item in products}
    lines, problems, subtotal = [], [], 0
    for product_id, qty in cart.items():
        product = by_id.get(product_id)
        if not product or qty > product["stock"]:
            name = product["name"] if product else f"Товар №{product_id}"
            stock = product["stock"] if product else 0
            problems.append(f"{name} · доступно {stock}, в корзине {qty}")
        if product:
            lines.append({**product, "quantity": qty})
            subtotal += product["price"] * qty
    return lines, problems, subtotal


class Dialogue:
    """Render the current step and apply chat actions through the store API."""

    def __init__(self, store: Store, drafts: Drafts | StoreDrafts, site: str, demo: bool,
                 allowlist: set[int]) -> None:
        self.store, self.drafts, self.site = store, drafts, site
        self.demo, self.allowlist = demo, allowlist
        self.chat_locks = [asyncio.Lock() for _ in range(64)]

    async def view(self, message: Message, state: Data, notice: str = "") -> None:
        screen, chat = state["screen"], message.chat.id
        choices: dict[str, Any] = {}
        photo = None
        if screen == "menu":
            text = "Автоил Премиум"
            choices = dict.fromkeys(MAIN)
        elif screen in {"select", "catalog", "results", "product", "cart", "delivery", "pickup"}:
            catalog = await self.store.call(chat, "catalog")
            text, choices, photo = self.catalog_view(state, catalog)
        elif screen == "contact_store":
            text = (f"{state['category_label']}\nПриём заявок в Telegram пока закрыт. "
                    f"На сайте откройте форму «Подобрать масло», чтобы связаться с магазином.\n{self.site}/#contacts")
        elif screen == "topic":
            text, choices = "Выберите тему консультации.", dict.fromkeys(TOPICS)
        elif screen == "channel":
            text = "Как менеджеру с вами связаться?"
            choices = {"В Telegram": "telegram", "По телефону": "phone"}
        elif screen == "request_review":
            data = state["data"]
            lines = [state["category_label"]]
            lines.extend(f"{label} · {data[key]}" for key, (label, _) in FIELDS.items() if data.get(key))
            if state["flow"] == "selection":
                lines.append("Допуски и совместимость уточнит менеджер.")
            lines.append("Связь · " + ("Telegram" if data["channel"] == "telegram" else "телефон"))
            text, choices = "\n".join(lines), {"Отправить заявку": None, "Исправить": None}
        elif screen == "order_review":
            revision = state.get("quote_revision", 0)
            confirm = "Оформить заказ" if not revision else f"Подтвердить новые условия · {revision}"
            text, choices = state["summary"], {confirm: None}
        elif screen in {"orders", "requests"}:
            page = state.get("history_page", 0)
            result = await self.store.call(chat, f"{screen}?page={page}")
            lines = []
            for entry in result["records"]:
                extra = money(entry["total"]) if screen == "orders" else (
                    "Консультация" if entry["request_type"] == "consultation" else "Подбор масла")
                lines.append(f"№{entry['id'].upper()}\n{STATUS[entry['status']]} · {extra}")
            text = "\n\n".join(lines) or "Записей пока нет."
            if result["more"]:
                choices["Следующая страница"] = page + 1
            if page:
                choices["Предыдущая страница"] = page - 1
            choices["Мои обращения" if screen == "orders" else "Мои заказы"] = None
        elif screen == "quantity":
            text = "Введите количество от 0 до 99. Ноль удаляет позицию."
            choices = {"Удалить позицию": 0}
        elif screen == "search":
            text = "Введите название, бренд или вязкость."
        else:
            text = FIELDS[screen][0] + (" или поделитесь контактом." if screen == "phone" else ".")
            if screen == "comment" and state["flow"] == "consultation":
                text = "Напишите ваш вопрос."
            if state["flow"] == "selection" and screen != "phone":
                choices[SKIP] = ""
        state["choices"] = choices
        await self.drafts.save(chat, state)
        if photo:
            try:
                await message.answer_photo(urljoin(self.store.origin + "/", photo))
            except TelegramBadRequest:
                pass
        prefix = "Учебный режим. Вводите только вымышленные данные.\n\n" if self.demo else ""
        content = prefix + (notice + "\n\n" if notice else "") + text
        while len(content.encode("utf-16-le")) > 8000:
            split = content.rfind("\n", 0, 3600)
            split = split if split > 0 else 3600
            await message.answer(content[:split], disable_web_page_preview=True)
            content = content[split:].lstrip("\n")
        await message.answer(content, reply_markup=keyboard(list(choices), screen, screen == "phone"),
                             disable_web_page_preview=True)

    def catalog_view(self, state: Data, catalog: Data) -> tuple[str, dict[str, Any], str | None]:
        screen = state["screen"]
        products = catalog["products"]
        choices: dict[str, Any] = {}
        if screen in {"select", "catalog"}:
            choices.update({c["name"]: c["id"] for c in catalog["categories"]})
            if screen == "catalog":
                choices.update({"Поиск": None, "Корзина": None})
            return "Выберите категорию.", choices, None
        if screen == "results":
            category, query = state.get("category"), state.get("query", "").casefold()
            matches = [p for p in products if (not category or category == p["category"]) and
                       all(term in f"{p['name']} {p['brand']} {p['viscosity']}".casefold()
                           for term in query.split())]
            page = state.get("page", 0)
            for item in matches[page * 6:page * 6 + 6]:
                choices[f"{item['name'][:65]} · {item['volume']:g} л · №{item['id']}"] = item["id"]
            if page:
                choices["Предыдущая страница"] = None
            if len(matches) > (page + 1) * 6:
                choices["Следующая страница"] = None
            choices["Корзина"] = None
            return ("Выберите товар." if matches else "Товары не найдены."), choices, None
        if screen == "product":
            item = next((p for p in products if p["id"] == state["product"]), None)
            if not item:
                return "Товар больше недоступен.", {"Корзина": None}, None
            text = (f"{item['name']}\n{item['brand']} · {item['volume']:g} л · {item['viscosity']}\n"
                    f"{item['spec']}\n{money(item['price'])} · в наличии {item['stock']} шт.")
            choices = {"Корзина": None}
            if item["stock"] > state["cart"].get(str(item["id"]), 0):
                choices = {"В корзину": str(item["id"]), **choices}
            return text, choices, item.get("image")
        if screen == "cart":
            lines, problems, subtotal = cart_view(state["cart"], products)
            names = {str(item["id"]): item["name"] for item in lines}
            choices = {f"{names.get(key, 'Товар')[:55]} · {qty} шт. · №{key}": key
                       for key, qty in state["cart"].items()}
            if choices and not problems and not self.store.public:
                choices["Оформление"] = None
            text = "\n".join(f"{p['name']} × {p['quantity']} · {money(p['price'] * p['quantity'])}" for p in lines)
            if problems:
                text += "\n\nПроверьте количество\n" + "\n".join(problems)
            if self.store.public and choices:
                text += f"\n\nЧтобы уточнить условия заказа, свяжитесь с магазином.\n{self.site}/#contacts"
            return (text + f"\n\nТовары на сумму {money(subtotal)}" if choices else "Корзина пуста."), choices, None
        if screen == "delivery":
            choices = {f"{m['name']} · {money(m['price'])}": key for key, m in catalog["shipping"].items()
                       if key != "pickup" or m.get("points")}
            return "Выберите способ получения.", choices, None
        choices = {f"{p['name']} · {p['address']}": p["id"]
                   for p in catalog["shipping"].get("pickup", {}).get("points", [])}
        return "Выберите пункт самовывоза.", choices, None

    async def quote(self, chat: int, state: Data) -> str:
        catalog = await self.store.call(chat, "catalog")
        lines, problems, subtotal = cart_view(state["cart"], catalog["products"])
        data = state["data"]
        method = catalog["shipping"].get(data["delivery"])
        point = next((p for p in (method or {}).get("points", []) if p["id"] == data.get("pickup")), None)
        if problems or not lines:
            state.update(screen="cart", trail=["menu", "catalog"])
            return "Корзина изменилась."
        if not method or (data["delivery"] == "pickup" and not point):
            state.update(screen="delivery", trail=["menu", "catalog", "cart"])
            return "Условия получения изменились."
        previous = {item["id"]: item for item in data.get("items", [])}
        changes = []
        for line in lines:
            old = previous.get(line["id"])
            if old and (old["price"], old["stock"]) != (line["price"], line["stock"]):
                changes.append(f"{line['name']} · {money(old['price'])} → {money(line['price'])}, "
                               f"остаток {old['stock']} → {line['stock']} шт.")
        if "deliveryPrice" in data and data["deliveryPrice"] != method["price"]:
            changes.append(f"Получение · {money(data['deliveryPrice'])} → {money(method['price'])}")
        point_address = f"{point['name']} · {point['address']}" if point else ""
        if data.get("pickupAddress") and data["pickupAddress"] != point_address:
            changes.append(f"Пункт самовывоза · {point_address}")
        data["pickupAddress"] = point_address
        data["items"] = [{k: p[k] for k in ("id", "quantity", "price", "stock")} for p in lines]
        data["deliveryPrice"] = method["price"]
        address = point_address if point else f"{data['city']}, {data['address']}"
        summary = [f"{p['name']} × {p['quantity']} · {money(p['quantity'] * p['price'])}" for p in lines]
        summary += [f"{method['name']} · {address} · {money(method['price'])}",
                    f"Получатель · {data['customer']} · {data['phone']}",
                    f"К оплате при получении · {money(subtotal + method['price'])}"]
        state["summary"] = "\n".join(summary)
        if state["screen"] != "order_review":
            navigate(state, "order_review")
        return "\n".join(changes)

    async def handle(self, message: Message) -> None:
        chat = message.chat.id
        async with self.chat_locks[chat % len(self.chat_locks)]:
            await self.handle_message(message)

    async def handle_message(self, message: Message) -> None:
        chat = message.chat.id
        if self.demo and chat not in self.allowlist:
            await message.answer("Бот зарегистрирован. Приём заказов и обращений пока закрыт.\n" + self.site)
            return
        value = (message.text or "").strip()
        try:
            state = await self.drafts.load(chat)
            if message.message_id <= state.get("last_message", 0):
                await self.view(message, state, state.get("receipt", ""))
                return
            notice = await self.advance(message, state, value)
            state["last_message"] = message.message_id
            await self.view(message, state, notice)
        except StoreError as error:
            await message.answer(str(error))

    async def advance(self, message: Message, state: Data, value: str) -> str:
        chat = message.chat.id
        screen = state["screen"]
        data = state.get("data", {})
        choices = state.get("choices", {})
        option = choices.get(value)
        command = value.split(maxsplit=1)[0].split("@")[0] if value.startswith("/") else ""
        if command in {"/start", "/menu"}:
            if command == "/menu":
                reset(state)
            return "Продолжаем с сохранённого шага." if state["screen"] != "menu" else ""
        if command == "/link":
            link = await self.store.call(chat, "link", {})
            if link.get("linked"):
                return "Telegram уже привязан."
            return f"Введите код в личном кабинете сайта. Код действует 10 минут.\n{link['code']}\n{self.store.origin}/account"
        if value in {CANCEL, MENU}:
            reset(state)
            return "Оформление отменено." if value == CANCEL else ""
        if value == BACK:
            if state["trail"]:
                state["screen"] = state["trail"].pop()
            return ""
        if screen == "menu":
            if self.store.public and value in {MAIN[1], MAIN[3]}:
                return f"Приём заказов и консультаций в Telegram пока закрыт.\n{self.site}/#contacts"
            if value in MAIN[:3]:
                flow, target = dict(zip(MAIN[:3], [
                    ("selection", "select"), ("consultation", "topic"), ("order", "catalog"),
                ]))[value]
                state.update(flow=flow, data={"id": str(uuid.uuid4())})
                navigate(state, target)
                return "" if flow == "order" else f"Политика обработки данных\n{self.store.origin}/legal/privacy"
            if value == MAIN[3]:
                state["history_page"] = 0
                navigate(state, "orders")
            return self.site if value == MAIN[4] else ""
        if screen in {"orders", "requests"}:
            if value in {"Мои обращения", "Мои заказы"}:
                state.update(screen="requests" if screen == "orders" else "orders", history_page=0)
            elif value in choices:
                state["history_page"] = option
            return ""
        if screen in {"select", "topic"} and value in choices:
            data["category"] = option if screen == "select" else value
            state["category_label"] = value
            navigate(state, "contact_store" if self.store.public else "make" if screen == "select" else "comment")
            return ""
        if screen == "channel" and value in choices:
            data["channel"] = option
            if option == "telegram":
                data.pop("phone", None)
            navigate(state, "phone" if option == "phone" else "request_review")
            return ""
        if screen == "request_review":
            if value == "Исправить":
                state.update(screen="select" if state["flow"] == "selection" else "topic", trail=["menu"])
                return ""
            if value == "Отправить заявку":
                await self.drafts.save(chat, state)
                result = await self.store.call(chat, "requests", {**data, "type": state["flow"]})
                channel = "в Telegram" if data["channel"] == "telegram" else "по телефону"
                reset(state)
                state["receipt"] = f"Обращение №{result['id'].upper()} принято. Менеджер ответит {channel}."
                return state["receipt"]
        if screen in {"catalog", "search", "results", "product", "cart", "quantity"}:
            return self.shop_action(state, value)
        if screen in {"delivery", "pickup"} and value in choices:
            data[screen] = option
            navigate(state, "pickup" if screen == "delivery" and option == "pickup"
                     else "city" if screen == "delivery" else "customer")
            return ""
        if screen == "order_review" and value in choices:
            await self.drafts.save(chat, state)
            try:
                result = await self.store.call(chat, "orders", data)
            except StoreError as error:
                if error.status != 409:
                    raise
                changes = await self.quote(chat, state)
                state["quote_revision"] = state.get("quote_revision", 0) + 1
                return "Цена, остаток или получение изменились. Проверьте данные и подтвердите заново.\n" + changes
            state["cart"].clear()
            reset(state)
            state["receipt"] = f"Заказ №{result['id'].upper()} · {STATUS[result['status']]} · {money(result['total'])}"
            return state["receipt"]
        if screen in FIELDS:
            return await self.field(message, state, value)
        return "Выберите действие на клавиатуре."

    def shop_action(self, state: Data, value: str) -> str:
        screen, cart = state["screen"], state["cart"]
        choices = state.get("choices", {})
        if value == "Корзина" and value in choices:
            navigate(state, "cart")
        elif screen == "search" and value:
            state.update(query=value[:100], category=None, page=0)
            navigate(state, "results")
        elif screen == "catalog" and value in choices:
            if value == "Поиск":
                navigate(state, "search")
            else:
                state.update(category=choices[value], query="", page=0)
                navigate(state, "results")
        elif screen == "results" and value in choices:
            if value in {"Следующая страница", "Предыдущая страница"}:
                state["page"] += 1 if value == "Следующая страница" else -1
            else:
                state["product"] = choices[value]
                navigate(state, "product")
        elif screen == "product" and value == "В корзину" and value in choices:
            product_id = choices[value]
            if len(cart) >= 30 and product_id not in cart:
                return "В корзине уже 30 разных позиций."
            if cart.get(product_id, 0) >= 99:
                return "Достигнут предел количества для этой позиции."
            cart[product_id] = cart.get(product_id, 0) + 1
            return "Добавлено в корзину."
        elif screen == "cart" and value in choices:
            if value == "Оформление":
                state.update(flow="order", data={"id": str(uuid.uuid4())}, quote_revision=0)
                navigate(state, "delivery")
                return f"Политика обработки данных\n{self.store.origin}/legal/privacy"
            state["edit_product"] = choices[value]
            navigate(state, "quantity")
        elif screen == "quantity":
            if value == "Удалить позицию" or re.fullmatch(r"[0-9]{1,2}", value):
                quantity = 0 if value == "Удалить позицию" else int(value)
                product_id = state["edit_product"]
                if quantity:
                    cart[product_id] = quantity
                else:
                    cart.pop(product_id, None)
                state["screen"] = state["trail"].pop()
            else:
                return "Введите целое число от 0 до 99."
        return ""

    async def field(self, message: Message, state: Data, value: str) -> str:
        screen, flow, data = state["screen"], state["flow"], state["data"]
        if screen == "phone" and message.contact:
            if message.contact.user_id != message.chat.id:
                return "Поделитесь своим контактом или введите номер вручную."
            value = message.contact.phone_number
        skip = value == SKIP and flow == "selection" and screen != "phone"
        if not skip and (not value or len(value) > FIELDS[screen][1]):
            return f"Введите от 1 до {FIELDS[screen][1]} символов."
        if screen == "year" and not skip and not re.fullmatch(r"(?:18|19|20|21)[0-9]{2}", value):
            return "Введите год четырьмя цифрами или пропустите этот шаг."
        if screen == "phone" and (not re.fullmatch(r"[+()0-9 -]+", value) or
                                  not 10 <= len(re.sub(r"\D", "", value)) <= 15):
            return "Укажите номер из 10–15 цифр."
        if screen == "customer" and len(value) < 2:
            return "Укажите имя получателя."
        data[screen] = "" if skip else value
        if screen == "phone" and flow == "order":
            return await self.quote(message.chat.id, state)
        next_screen = {
            "make": "model", "model": "year", "year": "engine",
            "engine": "gearbox" if data.get("category") in {"atf", "mtf", "cvt", "gear"} else "comment",
            "gearbox": "comment", "comment": "channel", "city": "address", "address": "customer",
            "customer": "phone", "phone": "request_review",
        }[screen]
        navigate(state, next_screen)
        return ""


def miniapp_routes(app: web.Application, store: Store) -> None:
    """Expose the Mini App assets and a same-origin view of the public catalogue."""
    assets = Path(__file__).with_name("miniapp")

    async def index(_request: web.Request) -> web.FileResponse:
        return web.FileResponse(assets / "index.html", headers={"Cache-Control": "no-cache"})

    async def catalog(_request: web.Request) -> web.Response:
        try:
            data = await store.call(0, "catalog")
        except StoreError:
            raise web.HTTPServiceUnavailable(text="Catalogue unavailable") from None
        return web.json_response({"origin": store.origin, "products": data["products"]},
                                 headers={"Cache-Control": "public, max-age=30"})

    async def asset(request: web.Request) -> web.FileResponse:
        return web.FileResponse(assets / request.match_info["filename"],
                                headers={"Cache-Control": "no-cache"})

    async def product_image(request: web.Request) -> web.FileResponse:
        return web.FileResponse(assets / "images" / request.match_info["filename"],
                                headers={"Cache-Control": "public, max-age=86400"})

    app.router.add_get("/app", index)
    app.router.add_get("/app/", index)
    app.router.add_get("/app/catalog", catalog)
    app.router.add_get(r"/app/{filename:styles\.css|app\.js}", asset)
    app.router.add_get(r"/app/images/{filename:product-[0-9]+\.(?:png|jpg|webp)}", product_image)


async def run_webhook(bot: Bot, dispatcher: Dispatcher, catalog_store: Store | None = None) -> None:
    """Serve the Telegram endpoint and Render health check over one HTTP listener."""
    origin = (os.getenv("TELEGRAM_WEBHOOK_URL") or os.environ["RENDER_EXTERNAL_URL"]).rstrip("/")
    secret = os.environ["TELEGRAM_WEBHOOK_SECRET"]
    if urlsplit(origin).scheme != "https" or not re.fullmatch(r"[A-Za-z0-9_-]{32,256}", secret):
        raise SystemExit("Set the HTTPS webhook origin and a dedicated webhook secret.")
    path = "/telegram"

    async def register() -> None:
        await bot.set_webhook(origin + path, secret_token=secret, allowed_updates=["message"],
                              max_connections=1)
        if catalog_store is not None:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Открыть каталог", web_app=WebAppInfo(url=origin + "/app/?v=cart-1")))

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    dispatcher.startup.register(register)
    app = web.Application(client_max_size=128 * 1024)
    app.router.add_get("/healthz", health)
    if catalog_store is not None:
        miniapp_routes(app, catalog_store)
    SimpleRequestHandler(dispatcher, bot, handle_in_background=False,
                         secret_token=secret).register(app, path=path)
    setup_application(app, dispatcher, bot=bot)
    runner = web.AppRunner(app, access_log=None, handle_signals=True)
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()


async def main() -> None:
    """Start polling locally or serve a Telegram webhook on the hosting platform."""
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    mode = os.getenv("TELEGRAM_MODE", "catalog")
    if mode not in {"catalog", "demo", "production"}:
        raise SystemExit("Set TELEGRAM_MODE to catalog, demo or production.")
    demo, public = mode == "demo", mode == "catalog"
    site = os.getenv("TELEGRAM_SITE_URL", SHOP).rstrip("/")
    api = site if public else os.environ["TELEGRAM_STORE_URL"]
    secret = "" if public else os.environ["TELEGRAM_API_SECRET"]
    allowlist = {int(chat) for chat in os.getenv("TELEGRAM_TEST_CHAT_IDS", "").split(",") if chat.strip()}
    address = urlsplit(api)
    if (not public and len(secret) < 32) or (address.scheme != "https" and
                            not (demo and address.scheme == "http" and address.hostname in {"localhost", "127.0.0.1"})):
        raise SystemExit("Configure the API secret and HTTPS store origin.")
    async with ClientSession(timeout=ClientTimeout(total=12)) as http:
        bot = Bot(token)
        dispatcher = Dispatcher(disable_fsm=True)
        store = Store(http, api, secret, public)
        drafts = (StoreDrafts(store) if mode == "production" else
                  Drafts(Path(os.getenv("TELEGRAM_DRAFTS_PATH") or f".bot-data/{mode}.sqlite")))
        dialogue = Dialogue(store, drafts, site, demo, allowlist)
        dispatcher.message.register(dialogue.handle, F.chat.type == "private")
        if os.getenv("TELEGRAM_TRANSPORT", "polling") == "webhook":
            await run_webhook(bot, dispatcher, Store(http, site, "", public=True))
        else:
            await dispatcher.start_polling(bot, handle_as_tasks=False, allowed_updates=["message"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    asyncio.run(main())
