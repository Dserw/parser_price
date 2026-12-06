import os
import re
import json
import time
import socket
import random
from datetime import datetime
from pathlib import Path
import requests
from playwright.sync_api import sync_playwright

try:
    import winsound
except ImportError:
    winsound = None

# === НАСТРОЙКИ ===
BASE_DIR = Path(__file__).resolve().parent
GAS_URL_FILE = BASE_DIR / ".gas-url"
GAS_URL = os.getenv("GAS_WEBAPP_URL", "").strip() or os.getenv("GAS_URL", "").strip()
if not GAS_URL and GAS_URL_FILE.is_file():
    GAS_URL = GAS_URL_FILE.read_text(encoding="utf-8").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
HEADLESS = os.getenv("PARSER_HEADLESS") == "1"
TEST_RUN = os.getenv("PARSER_TEST_RUN") == "1"

# False — при повторном запуске сегодня пропустит уже записанные в таблицу строки и дособерёт остаток
# True  — принудительно пересоберёт все 251 строку заново
FORCE_REFRESH = False

PROFILE_DIR = BASE_DIR / "chrome_profile"
PROGRESS_FILE = BASE_DIR / "progress_today.json"

OZON_CHALLENGE = re.compile("Доступ ограничен|Подтвердите, что вы не бот")

_last_ai_call_ts = 0.0


class MarketplaceAccessBlocked(RuntimeError):
    pass


def load_today_progress() -> set:
    if FORCE_REFRESH or not os.path.exists(PROGRESS_FILE):
        return set()
    try:
        with open(PROGRESS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        today = datetime.now().strftime("%Y-%m-%d")
        if data.get("date") == today:
            return set(data.get("done_rows", []))
    except Exception:
        pass
    return set()


def save_today_progress(done_rows: set):
    try:
        today = datetime.now().strftime("%Y-%m-%d")
        with open(PROGRESS_FILE, "w", encoding="utf-8") as f:
            json.dump({"date": today, "done_rows": sorted(done_rows)}, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def wait_for_internet(timeout=180) -> bool:
    start = time.time()
    while time.time() - start < timeout:
        try:
            socket.gethostbyname("script.google.com")
            return True
        except socket.gaierror:
            print("  ⏳ Нет соединения с интернетом/DNS, жду 5 сек...")
            time.sleep(5)
    return False


def clean_price(val):
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return int(round(val))
    digits = re.sub(r"[^\d]", "", str(val))
    return int(digits) if digits else None


def alert_sound():
    if winsound:
        try:
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass


def extract_prices_with_gemini(page_text: str, marketplace_hint: str):
    """Резервное извлечение цен через бесплатный Gemini 2.5 Flash API."""
    global _last_ai_call_ts
    if not GEMINI_API_KEY or not page_text:
        return None, None

    # Соблюдаем бесплатный лимит Google AI Studio (не чаще 1 запроса в 4.2 сек)
    elapsed = time.time() - _last_ai_call_ts
    if elapsed < 4.2:
        time.sleep(4.2 - elapsed)

    prompt = f"""Извлеки из текста страницы товара ({marketplace_hint}) актуальные цены в рублях (игнорируй зачёркнутую старую цену):
1) regular_price — обычная цена без карты/кошелька (число)
2) card_price — цена со скидкой по Ozon Карте, Яндекс Пэй или карте магазина (число)
Если товара нет в наличии, укажи status: "out_of_stock".
Если страница заблокирована (капча/403), укажи status: "blocked".
Ответь строго JSON: {{"regular_price": number|null, "card_price": number|null, "status": "ok|out_of_stock|blocked"}}

Текст страницы:
{page_text[:9000]}"""

    try:
        _last_ai_call_ts = time.time()
        res = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}",
            json={
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "temperature": 0.0},
            },
            timeout=25,
        )
        if res.status_code != 200:
            return None, None
        raw_text = res.json()["candidates"][0]["content"]["parts"][0]["text"]
        parsed = json.loads(raw_text)
        status = parsed.get("status")
        if status == "out_of_stock":
            return "Нет в наличии", "Нет в наличии"
        if status == "ok":
            reg = clean_price(parsed.get("regular_price"))
            card = clean_price(parsed.get("card_price"))
            if reg or card:
                return (reg or card), (card or reg)
    except Exception:
        pass
    return None, None


def parse_ozon_page(page, url: str):
    if not url or "ozon.ru" not in url:
        return None, None

    for attempt in range(2):
        captured = {"no_card": None, "with_card": None, "out_of_stock": False}

        def handle_response(response):
            if "entrypoint-api.bx/page/json/v2" not in response.url:
                return
            try:
                data = response.json()
                widgets = data.get("widgetStates", {})
                for k, v in widgets.items():
                    if k.startswith("webOutOfStock"):
                        captured["out_of_stock"] = True
                    elif k.startswith("webPrice") or k.startswith("webSale"):
                        w = json.loads(v) if isinstance(v, str) else v
                        c_price = clean_price(w.get("cardPrice"))
                        r_price = clean_price(w.get("price"))
                        if not r_price and "cellTrackingInfo" in w:
                            prod = w["cellTrackingInfo"].get("product", {})
                            r_price = clean_price(prod.get("price"))
                            c_price = clean_price(prod.get("finalPrice"))
                        if r_price or c_price:
                            captured["no_card"] = r_price or c_price
                            captured["with_card"] = c_price or r_price
            except Exception:
                pass

        page.on("response", handle_response)
        try:
            if attempt == 0:
                response = page.goto(url, wait_until="domcontentloaded", timeout=35000)
            else:
                response = page.reload(wait_until="domcontentloaded", timeout=35000)

            if HEADLESS and response and response.status in (403, 429):
                raise MarketplaceAccessBlocked(f"HTTP {response.status}")

            widgets = page.locator(
                '[data-widget="webPrice"], [data-widget="webSale"], [data-widget="webOutOfStock"]'
            )
            widgets.or_(page.get_by_text(OZON_CHALLENGE)).first.wait_for(state="attached", timeout=18000)
            page.wait_for_timeout(random.randint(800, 1300))

            body_text = page.evaluate("() => document.body ? document.body.innerText : ''")
            if OZON_CHALLENGE.search(body_text):
                if HEADLESS:
                    raise MarketplaceAccessBlocked("сайт запросил проверку в браузере")
                print("  ⚠️ Ozon показал проверку — кликните в свёрнутом Chrome (жду автоматически)...")
                alert_sound()
                for _ in range(90):
                    time.sleep(2)
                    txt = page.evaluate("() => document.body ? document.body.innerText : ''")
                    if not OZON_CHALLENGE.search(txt):
                        break
                page.goto(url, wait_until="domcontentloaded", timeout=35000)
                page.wait_for_timeout(2000)

            if captured["out_of_stock"]:
                return "Нет в наличии", "Нет в наличии"
            if captured["no_card"]:
                return captured["no_card"], captured["with_card"]

            dom_res = page.evaluate("""() => {
                if (document.querySelector('[data-widget="webOutOfStock"]') ||
                    (document.body && document.body.innerText.includes('Этот товар закончился'))) {
                    return { out: true };
                }
                const box = document.querySelector('[data-widget="webPrice"]') ||
                            document.querySelector('[data-widget="webSale"]');
                if (!box) return { prices: [] };
                const res = [];
                for (const el of box.querySelectorAll('span, div')) {
                    if (el.children.length > 0) continue;
                    const txt = (el.innerText || '').trim();
                    if (!txt.includes('₽')) continue;
                    if (window.getComputedStyle(el).textDecorationLine.includes('line-through')) continue;
                    const num = parseInt(txt.replace(/[^\\d]/g, ''), 10);
                    if (num && num > 10) res.push(num);
                }
                return { out: false, prices: [...new Set(res)].sort((a, b) => a - b) };
            }""")

            if dom_res.get("out"):
                return "Нет в наличии", "Нет в наличии"
            prices = dom_res.get("prices") or []
            if len(prices) >= 2:
                return prices[1], prices[0]
            if len(prices) == 1:
                return prices[0], prices[0]

            # Если стандартные селекторы не сработали — пробуем извлечь через Gemini Flash
            if GEMINI_API_KEY and body_text:
                ai_reg, ai_card = extract_prices_with_gemini(body_text, "Ozon")
                if ai_reg is not None:
                    print("  🤖 Цены Ozon извлечены через Gemini Flash")
                    return ai_reg, ai_card

        except MarketplaceAccessBlocked:
            raise
        except Exception as e:
            err_msg = str(e)
            if "ERR_NAME_NOT_RESOLVED" in err_msg or "ERR_INTERNET_DISCONNECTED" in err_msg:
                wait_for_internet()
                continue
            if attempt == 0:
                continue
            print(f"  [Ozon пропуск] {err_msg.splitlines()[0]}")
        finally:
            page.remove_listener("response", handle_response)

    return None, None


def parse_ym_page(page, url: str):
    if not url or "market.yandex.ru" not in url:
        return None, None

    for attempt in range(3):
        try:
            if attempt == 0:
                response = page.goto(url, wait_until="domcontentloaded", timeout=35000)
                if HEADLESS and response and response.status in (403, 429):
                    raise MarketplaceAccessBlocked(f"HTTP {response.status}")
            page.wait_for_timeout(random.randint(1500, 2300))

            has_captcha = "captcha" in page.url.lower() or page.evaluate("""() => {
                return Boolean(document.querySelector('.SmartCaptcha, input[name="rep"], form[action*="checkcaptcha"]'));
            }""")

            if has_captcha:
                if HEADLESS:
                    raise MarketplaceAccessBlocked("сайт запросил проверку в браузере")
                print("  ⚠️ Яндекс показал капчу — кликните галочку в свёрнутом Chrome (продолжу сам)...")
                alert_sound()
                for _ in range(90):
                    time.sleep(2)
                    still = "captcha" in page.url.lower() or page.evaluate("""() => {
                        return Boolean(document.querySelector('.SmartCaptcha, input[name="rep"], form[action*="checkcaptcha"]'));
                    }""")
                    if not still:
                        break
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=10000)
                except Exception:
                    pass
                page.wait_for_timeout(2000)
                if "/card/" not in page.url:
                    page.goto(url, wait_until="domcontentloaded", timeout=35000)
                    page.wait_for_timeout(2000)
                continue

            data = page.evaluate("""() => {
                const body = document.body ? document.body.innerText : '';
                if (body.includes('Товара нет в продаже') || body.includes('Нет в наличии')) {
                    return { out: true, body };
                }
                const payMatch = body.match(/([\\d\\s\\u00a0\\u2009]+)\\s*₽\\s*(?:с\\s*Пэй|с\\s*картой\\s*Пэй)/i);
                const withPay = payMatch ? parseInt(payMatch[1].replace(/[^\\d]/g, ''), 10) : null;

                const nodes = document.querySelectorAll(
                    '[data-auto="price-value"], [data-zone-name="price"] span, [data-auto="main-price"] span'
                );
                const active = [];
                for (const el of nodes) {
                    if (el.children.length > 0) continue;
                    const txt = (el.innerText || '').trim();
                    if (!txt.includes('₽')) continue;
                    if (window.getComputedStyle(el).textDecorationLine.includes('line-through')) continue;
                    const num = parseInt(txt.replace(/[^\\d]/g, ''), 10);
                    if (num && num > 10) active.push(num);
                }
                return { out: false, withPay, active: [...new Set(active)].sort((a, b) => a - b), body };
            }""")

            if data.get("out"):
                return "Нет в наличии", "Нет в наличии"

            with_pay = data.get("withPay")
            active = data.get("active") or []

            if with_pay:
                higher = [p for p in active if p > with_pay]
                return (higher[0] if higher else with_pay), with_pay
            if len(active) >= 2:
                return active[1], active[0]
            if len(active) == 1:
                return active[0], active[0]

            html = page.content()
            m_pay = re.search(r'"(?:yaPayPrice|greenPrice)"\s*:\s*\{\s*"value"\s*:\s*(\d+)', html)
            m_reg = re.search(r'"price"\s*:\s*\{\s*"value"\s*:\s*(\d+)\s*,\s*"currency"\s*:\s*"RUR"', html)
            p_pay = int(m_pay.group(1)) if m_pay else None
            p_reg = int(m_reg.group(1)) if m_reg else None
            if p_reg or p_pay:
                return (p_reg or p_pay), (p_pay or p_reg)

            if GEMINI_API_KEY and data.get("body"):
                ai_reg, ai_card = extract_prices_with_gemini(data["body"], "Яндекс Маркет")
                if ai_reg is not None:
                    print("  🤖 Цены ЯМ извлечены через Gemini Flash")
                    return ai_reg, ai_card

            return None, None

        except MarketplaceAccessBlocked:
            raise
        except Exception as e:
            err_msg = str(e)
            if "ERR_NAME_NOT_RESOLVED" in err_msg or "ERR_INTERNET_DISCONNECTED" in err_msg:
                wait_for_internet()
                continue
            if "Execution context was destroyed" in err_msg:
                page.wait_for_timeout(2000)
                continue
            print(f"  [YM пропуск] {err_msg.splitlines()[0]}")
            return None, None

    return None, None


def send_updates(updates, done_rows: set) -> bool:
    if not updates:
        return True
    for attempt in range(4):
        if not wait_for_internet(timeout=120):
            break
        try:
            r = requests.post(
                GAS_URL,
                data=json.dumps(updates, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=30,
            )
            res_json = r.json()
            if res_json.get("status") == "ok":
                for u in updates:
                    done_rows.add(u["row"])
                save_today_progress(done_rows)
                print(f"  -> Записано в таблицу: {res_json.get('updated')} строк (всего за сегодня: {len(done_rows)})")
                return True
            print(f"  -> ❌ Ошибка Apps Script: {res_json}")
            return False
        except Exception:
            print(f"  -> ⚠️ Попытка {attempt + 1}/4 отправки не удалась, повторяю через 5 сек...")
            time.sleep(5)
    print("  -> ❌ Пакет не удалось записать в Google Таблицу")
    return False


def main():
    if not GAS_URL:
        raise RuntimeError("Укажите GAS_WEBAPP_URL в переменной окружения или в локальном файле .gas-url")

    wait_for_internet()
    print("Загружаем список товаров из Google Таблицы...")
    resp = requests.get(GAS_URL, timeout=30)
    resp.raise_for_status()
    tasks = resp.json()
    if not isinstance(tasks, list):
        raise RuntimeError(f"Ошибка Google Apps Script: {tasks}")

    if TEST_RUN:
        done_rows = set()
        remaining_tasks = [t for t in tasks if t.get("ozonUrl") or t.get("ymUrl")][:5]
        print("Пробный запуск: до 5 строк со ссылками, без записи в Google Таблицу.")
        if not remaining_tasks:
            raise RuntimeError("В списке задач нет строк со ссылками для пробного запуска.")
    else:
        done_rows = load_today_progress()
        remaining_tasks = [t for t in tasks if t["row"] not in done_rows]

    print(
        f"Всего строк: {len(tasks)} | Уже собрано сегодня: {len(done_rows)} | "
        f"Осталось пройти: {len(remaining_tasks)} | Gemini AI: {'ВКЛ' if GEMINI_API_KEY else 'ВЫКЛ'}"
    )

    if not remaining_tasks:
        print("Все строки на сегодня уже собраны! Чтобы запустить заново, поставьте FORCE_REFRESH = True.")
        return

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir="" if HEADLESS else PROFILE_DIR,
            channel="chromium" if HEADLESS else "chrome",
            headless=HEADLESS,
            viewport={"width": 1366, "height": 768},
            locale="ru-RU",
            timezone_id="Europe/Moscow",
            args=[] if HEADLESS else ["--start-minimized"],
        )
        page = context.pages[0] if context.pages else context.new_page()

        markets = (
            ("Ozon", "ozonUrl", parse_ozon_page, "ozonNoCard", "ozonWithCard"),
            ("Яндекс Маркет", "ymUrl", parse_ym_page, "ymNoPay", "ymWithPay"),
        )
        total_links = {
            market: sum(bool(item.get(url_key)) for item in remaining_tasks)
            for market, url_key, *_ in markets
        }
        collected = dict.fromkeys(total_links, 0)
        blocked_markets = set()
        updates = []
        write_failed = False

        for idx, item in enumerate(remaining_tasks, 1):
            row = item["row"]
            if not any(item.get(url_key) for _, url_key, *_ in markets):
                done_rows.add(row)
                continue

            sku = item.get("sku", "")
            print(f"[{idx}/{len(remaining_tasks)}]" if HEADLESS else f"[{idx}/{len(remaining_tasks)}] {sku}...")
            row_update = {"row": row}
            requested_page = False

            for market, url_key, parse, regular_key, card_key in markets:
                url = item.get(url_key)
                if not url or market in blocked_markets:
                    continue
                requested_page = True
                try:
                    regular, card = parse(page, url)
                except MarketplaceAccessBlocked as error:
                    blocked_markets.add(market)
                    print(f"  {market}: {error}. Остальные запросы к этому сайту пропущены.")
                    continue
                if regular is not None:
                    row_update[regular_key] = regular
                    row_update[card_key] = card
                    collected[market] += 1
                    if not HEADLESS:
                        print(f"  {market}: обычная цена={regular}, цена с картой={card}")

            if not TEST_RUN and len(row_update) > 1:
                updates.append(row_update)

            if len(updates) >= 15:
                if not send_updates(updates, done_rows):
                    write_failed = True
                updates = []

            if all(not total_links[market] or market in blocked_markets for market in total_links):
                break
            if requested_page:
                if idx % 45 == 0:
                    print("  Пауза 25 секунд")
                    time.sleep(25)
                else:
                    time.sleep(random.uniform(1.3, 2.4))

        if updates and not send_updates(updates, done_rows):
            write_failed = True
        summary = ", ".join(f"{market} {collected[market]}/{total}" for market, total in total_links.items())
        print(f"\nОбработано ссылок: {summary}")
        context.close()

    if HEADLESS and write_failed:
        raise RuntimeError("Часть результатов не удалось записать в Google Таблицу.")
    if HEADLESS and blocked_markets:
        raise RuntimeError("Сбор остановлен из-за ограничения доступа к маркетплейсу.")
    if HEADLESS and any(total and not collected[market] for market, total in total_links.items()):
        raise RuntimeError("По одному или обоим маркетплейсам не удалось получить ни одного результата.")


if __name__ == "__main__":
    main()
