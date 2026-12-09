import logging
import os
import threading
import urllib.parse

import aiohttp
from aiogram import Bot, Dispatcher, executor, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ParseMode
from bs4 import BeautifulSoup
from fastapi import FastAPI

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "").strip()
if not TELEGRAM_TOKEN:
    raise RuntimeError("Set the TELEGRAM_TOKEN environment variable.")

ADMIN_IDS = {
    int(value.strip())
    for value in os.getenv("ADMIN_IDS", "").split(",")
    if value.strip().isdigit()
}

bot = Bot(token=TELEGRAM_TOKEN, parse_mode=ParseMode.HTML)
dp = Dispatcher(bot)

app = FastAPI()


@app.get("/health")
async def health():
    return {"status": "ok"}


def run_health_server():
    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)


HEADERS = {"User-Agent": "Mozilla/5.0"}
USERS_LOG = set()


async def search_wildberries(query: str):
    url = (
        "https://search.wb.ru/exactmatch/ru/common/v4/search?"
        f"appType=1&query={urllib.parse.quote(query)}&curr=rub&sort=price_asc"
    )
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=HEADERS, timeout=20) as response:
            response.raise_for_status()
            data = await response.json()

    products = data.get("data", {}).get("products", [])[:20]
    return [
        {
            "name": product["name"],
            "price": product["salePriceU"] / 100,
            "link": f"https://www.wildberries.ru/catalog/{product['id']}/detail.aspx",
            "source": "Wildberries",
        }
        for product in products
    ]


async def search_ozon(query: str):
    url = f"https://www.ozon.ru/search/?text={urllib.parse.quote(query)}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=HEADERS, timeout=20) as response:
            response.raise_for_status()
            html = await response.text()

    soup = BeautifulSoup(html, "lxml")
    items = []
    for tag in soup.select('a[href^="/product/"]')[:20]:
        name = tag.get_text(strip=True)
        href = tag.get("href")
        price_tag = tag.find_next("span")
        if name and href and price_tag:
            price_text = "".join(filter(str.isdigit, price_tag.get_text()))
            if price_text:
                items.append(
                    {
                        "name": name,
                        "price": float(price_text),
                        "link": f"https://www.ozon.ru{href}",
                        "source": "Ozon",
                    }
                )
    return items


async def search_yandex_market(query: str):
    url = f"https://market.yandex.ru/search?text={urllib.parse.quote(query)}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers=HEADERS, timeout=20) as response:
            response.raise_for_status()
            html = await response.text()

    soup = BeautifulSoup(html, "lxml")
    items = []
    for link in soup.select("a._1f4y6")[:20]:
        name = link.get("title")
        href = link.get("href")
        price_tag = link.find_next("span", {"data-auto": "price-value"})
        if name and href and price_tag:
            price = "".join(filter(str.isdigit, price_tag.get_text()))
            if price:
                items.append(
                    {
                        "name": name,
                        "price": float(price),
                        "link": f"https://market.yandex.ru{href}",
                        "source": "Яндекс.Маркет",
                    }
                )
    return items


async def aggregate_results(query: str):
    import asyncio

    searches = await asyncio.gather(
        search_wildberries(query),
        search_ozon(query),
        search_yandex_market(query),
        return_exceptions=True,
    )

    all_items = []
    for result in searches:
        if isinstance(result, Exception):
            logger.warning("A marketplace search failed: %s", result)
            continue
        all_items.extend(item for item in result if item.get("price"))

    all_items.sort(key=lambda item: item["price"])
    if len(all_items) <= 5:
        return all_items

    step = max(len(all_items) // 5, 1)
    return [all_items[index] for index in range(0, len(all_items), step)][:5]


@dp.message_handler(commands=["start", "help"])
async def start(message: types.Message):
    await message.answer(
        "Привет! Я Имперский работник — бот для поиска товаров на Wildberries, "
        "Ozon и Яндекс.Маркете.\n\n"
        "Напиши название товара, и я найду для тебя лучшие предложения 🔎"
    )


@dp.message_handler(commands=["stats"])
async def stats(message: types.Message):
    if message.from_user.id not in ADMIN_IDS:
        return
    await message.answer(f"Всего пользователей: {len(USERS_LOG)}")


@dp.message_handler(content_types=types.ContentTypes.TEXT)
async def search_handler(message: types.Message):
    USERS_LOG.add(message.from_user.id)
    query = (message.text or "").strip()
    if not query:
        return

    await message.answer("Поиск 🔎")
    try:
        results = await aggregate_results(query)
    except Exception:
        logger.exception("Product search failed")
        await message.answer("Не удалось выполнить поиск. Попробуй позже.")
        return

    if not results:
        await message.answer("Хмм, ничего не найдено...")
        return

    await message.answer("Найдено:")
    for item in results:
        keyboard = InlineKeyboardMarkup().add(
            InlineKeyboardButton(
                f"🛒 Купить на {item['source']}",
                url=item["link"],
            )
        )
        safe_name = (
            item["name"]
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        await message.answer(
            f"<b>{safe_name}</b>\nЦена: {item['price']:g} ₽",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )


async def on_startup(dispatcher):
    await bot.delete_webhook(drop_pending_updates=True)
    threading.Thread(target=run_health_server, daemon=True).start()


if __name__ == "__main__":
    executor.start_polling(
        dp,
        skip_updates=True,
        on_startup=on_startup,
    )
