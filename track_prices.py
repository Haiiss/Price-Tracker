"""
Personal price + stock tracker.

Paste product links into urls.txt (one per line). Every time this runs it
checks each one and sends a notification (ntfy, email, and/or Telegram) when:
  - the price drops below what it was when you first added the link
    (or below a target you set yourself), or
  - an item that was sold out / taken off the site comes back.

Run manually:       python track_prices.py
Run on a schedule:   see .github/workflows/price-check.yml
Send a test alert:   set TEST_NOTIFY=1 (the workflow's "Run workflow" button
                      has a checkbox for this).
"""

import json
import os
import re
import smtplib
from datetime import datetime, timezone
from email.mime.text import MIMEText
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(__file__)
WATCHLIST_FILE = os.path.join(HERE, "urls.txt")
STATE_FILE = os.path.join(HERE, "state.json")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; personal-price-tracker/1.0)"}
CURRENCY_RE = re.compile(r'(?:Rs\.?|PKR|₨)\s?([\d,]+(?:\.\d+)?)')

# A carousel of OTHER products often sits below the real one, with its own
# prices and stock labels. Everything from that heading down is ignored.
RELATED_SECTION_RE = re.compile(
    r'you may also like|related products?|recommended for you|'
    r'customers also (bought|viewed)|you might also like|similar (items|products)',
    re.I,
)
STOCK_OUT_RE = re.compile(
    r'sold\s*out|out\s*of\s*stock|currently\s*unavailable', re.I,
)
STOCK_IN_RE = re.compile(r'add\s*to\s*(cart|bag)|buy\s*now|in\s*stock', re.I)
PRESALE_RE = re.compile(r'sale\s*starts\s*in|once\s*the\s*timer\s*hits', re.I)
SKU_RE = re.compile(r'\bSKU\b', re.I)
HIDDEN_CLASS_RE = re.compile(r'\b(d-none|hidden|is-hidden|modal)\b', re.I)


# ---------- reading what to track ----------

def load_watchlist():
    """urls.txt: one product link per line. Add "| 3500" after a link to set
    your own target price. Lines starting with # are ignored."""
    entries = []
    if not os.path.exists(WATCHLIST_FILE):
        return entries
    with open(WATCHLIST_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                url, target = line.split("|", 1)
                url, target = url.strip(), target.strip()
                target_price = float(target) if target else None
            else:
                url, target_price = line, None
            entries.append((url, target_price))
    return entries


# ---------- state ----------

def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)


def new_entry():
    return {
        "name": None,
        "base_price": None,
        "last_price": None,
        "last_compare_at": None,
        "was_below_base": False,
        "in_stock": None,
        "last_checked_utc": None,
    }


# ---------- page helpers ----------

def last_segment(url):
    return urlparse(url.split("?")[0]).path.rstrip("/").split("/")[-1].lower()


def page_was_removed(requested_url, response):
    """True when the store took the product page down. Sapphire (and many
    others) do this to sold-out items: the old link quietly redirects to a
    category listing. Reading that listing as if it were the product is how
    a false alert gets built out of other products' prices. We compare the
    product part of the URL (its last segment) so harmless redirects such as
    http->https or a different collection path to the same product still
    count as the same page."""
    if response.status_code in (404, 410):
        return True
    if response.history and last_segment(response.url) != last_segment(requested_url):
        return True
    return False


def to_shopify_json_url(product_url):
    """Most Shopify stores expose product data at /products/<handle>.json."""
    parsed = urlparse(product_url.split("?")[0])
    if "/products/" not in parsed.path:
        return None
    handle = parsed.path.split("/products/")[-1].rstrip("/")
    for suffix in (".html", ".json"):
        if handle.endswith(suffix):
            handle = handle[: -len(suffix)]
    return f"{parsed.scheme}://{parsed.netloc}/products/{handle}.json"


def strip_related_products_section(soup):
    for tag in soup.find_all(["h1", "h2", "h3", "h4", "h5", "strong"]):
        heading_text = tag.get_text(strip=True)
        if heading_text and len(heading_text) < 60 and RELATED_SECTION_RE.search(heading_text):
            for el in list(tag.find_all_next()):
                el.decompose()
            tag.decompose()
            break


def strip_hidden_elements(soup):
    """Removes popups and hidden labels that sit in the page's code whether or
    not they're showing, e.g. a "Notify me when available" popup or a
    "Sold out" badge that only appears once stock runs out."""
    for el in soup.find_all(attrs={"role": "dialog"}):
        el.decompose()
    for el in soup.find_all(class_=HIDDEN_CLASS_RE):
        el.decompose()
    for el in soup.find_all(style=re.compile(r'display\s*:\s*none', re.I)):
        el.decompose()


def price_near_sku(text):
    """A non-zero price within ~150 characters before an "SKU" label. Product
    pages print the SKU right next to the real price; nav menus ("Under
    Rs. 2,000"), cart widgets and filters never mention an SKU."""
    match = SKU_RE.search(text)
    if not match:
        return None
    window = text[max(0, match.start() - 150):match.start()]
    for m in reversed(list(CURRENCY_RE.finditer(window))):
        val = float(m.group(1).replace(",", ""))
        if val > 0:
            return val
    return None


def parse_product_html(html):
    """Returns (price, was_price, name, in_stock, presale).
    in_stock is True / False / None (couldn't tell). presale is True when the
    page shows a "sale starts in" countdown."""
    soup = BeautifulSoup(html, "html.parser")
    presale = bool(PRESALE_RE.search(soup.get_text(" ")))
    strip_related_products_section(soup)

    price = None
    name = None
    in_stock = None

    for script in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(script.string)
        except Exception:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for item in items:
            if not isinstance(item, dict):
                continue
            item_type = item.get("@type")
            types = item_type if isinstance(item_type, list) else [item_type]
            # Only trust Product entries - stores also publish their company
            # ("Organization") here, which is where a product named just
            # "Sapphire" came from.
            if "Product" not in types:
                continue
            if name is None and item.get("name"):
                name = item["name"]
            offers = item.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict):
                if price is None and "price" in offers:
                    try:
                        price = float(offers["price"])
                    except (TypeError, ValueError):
                        pass
                avail = str(offers.get("availability") or "").lower().replace(" ", "")
                if in_stock is None and avail:
                    if "outofstock" in avail or "soldout" in avail:
                        in_stock = False
                    elif "instock" in avail:
                        in_stock = True

    if price is None:
        tag = soup.find(attrs={"itemprop": "price"})
        if tag:
            digits = re.sub(r"[^\d.]", "", tag.get("content") or tag.get_text())
            if digits:
                try:
                    price = float(digits) or None
                except ValueError:
                    pass

    if name is None:
        og = soup.find("meta", property="og:title")
        if og and og.get("content"):
            name = og["content"].strip()
        elif soup.title and soup.title.string:
            name = soup.title.string.strip()

    strip_hidden_elements(soup)

    was_price = None
    for tag in soup.find_all(["del", "s"]):
        match = CURRENCY_RE.search(tag.get_text(" "))
        if match:
            was_price = float(match.group(1).replace(",", ""))
            break

    if in_stock is None:
        text = soup.get_text(" ")
        if STOCK_OUT_RE.search(text):
            in_stock = False
        elif STOCK_IN_RE.search(text):
            in_stock = True

    if price is None:
        for tag in soup.find_all(["del", "s"]):
            tag.decompose()
        text = soup.get_text(" ")
        price = price_near_sku(text)
        if price is None:
            for m in CURRENCY_RE.finditer(text):
                val = float(m.group(1).replace(",", ""))
                if val > 0:
                    price = val
                    break

    return price, was_price, name, in_stock, presale


def fetch_product_info(product_url):
    """Returns {"price", "compare_at", "name", "in_stock", "presale", "removed"}.

    compare_at (the store's struck-through "regular" price) is shown as
    context only; it never triggers an alert, because some stores keep a
    permanently inflated "regular price" on display."""
    empty = {"price": None, "compare_at": None, "name": None,
             "in_stock": None, "presale": False, "removed": False}

    json_url = to_shopify_json_url(product_url)
    if json_url:
        try:
            r = requests.get(json_url, headers=HEADERS, timeout=15)
            if r.ok and "json" in r.headers.get("Content-Type", ""):
                data = r.json()["product"]
                variants = data["variants"]
                available = [v for v in variants if v.get("available")]
                pool = available or variants
                cheapest = min(pool, key=lambda v: float(v["price"]))
                compare_at = cheapest.get("compare_at_price")
                return {
                    "price": float(cheapest["price"]),
                    "compare_at": float(compare_at) if compare_at else None,
                    "name": data.get("title"),
                    "in_stock": any(v.get("available") for v in variants),
                    "presale": False,
                    "removed": False,
                }
        except Exception as e:
            print(f"  Shopify data not usable ({e}) - reading the page instead")

    try:
        r = requests.get(product_url, headers=HEADERS, timeout=15)
        if page_was_removed(product_url, r):
            print(f"  Product page is gone (now leads to {r.url}) - treating as sold out")
            return {**empty, "in_stock": False, "removed": True}
        r.raise_for_status()
        price, compare_at, name, in_stock, presale = parse_product_html(r.text)
        return {"price": price, "compare_at": compare_at, "name": name,
                "in_stock": in_stock, "presale": presale, "removed": False}
    except Exception as e:
        print(f"  Could not load the page: {e}")
        return empty


# ---------- notifications ----------
# GitHub passes an empty string for secrets you never set, so every fallback
# uses `get(X) or default` rather than `get(X, default)`.

def send_ntfy(message, title=None):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    server = os.environ.get("NTFY_SERVER") or "https://ntfy.sh"
    try:
        headers = {"Title": title, "Priority": "high"} if title else {}
        requests.post(f"{server}/{topic}", data=message.encode("utf-8"), headers=headers, timeout=15)
    except Exception as e:
        print(f"  ntfy send failed: {e}")


def send_telegram(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": message},
            timeout=15,
        )
    except Exception as e:
        print(f"  Telegram send failed: {e}")


def send_email(subject, message):
    address = os.environ.get("EMAIL_ADDRESS")
    app_password = os.environ.get("EMAIL_APP_PASSWORD")
    if not address or not app_password:
        return
    to_addr = os.environ.get("EMAIL_TO") or address
    msg = MIMEText(message)
    msg["Subject"] = subject
    msg["From"] = address
    msg["To"] = to_addr
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(address, app_password)
            server.sendmail(address, [to_addr], msg.as_string())
    except Exception as e:
        print(f"  Email send failed: {e}")


def broadcast(title, message):
    print("  " + message.replace("\n", " | "))
    send_ntfy(message, title=title)
    send_telegram(message)
    send_email(title, message)


def notify_price_drop(name, url, price, base_price, compare_at, presale=False, in_stock=None):
    lines = [
        f"Price drop: {name}",
        f"Now: Rs.{price:,.0f} (your saved price: Rs.{base_price:,.0f})",
    ]
    if compare_at and compare_at > price:
        pct = (1 - price / compare_at) * 100
        lines.append(f"Store shows it {pct:.0f}% off a Rs.{compare_at:,.0f} regular price")
    if presale:
        lines.append("Sale hasn't opened yet - there's a countdown on the page. Be ready when it hits zero.")
    elif in_stock is False:
        lines.append("Heads up: the page says it's sold out right now.")
    lines.append(url)
    broadcast(f"Price drop: {name}", "\n".join(lines))


def notify_restock(name, url, price):
    price_bit = f" - now Rs.{price:,.0f}" if price is not None else ""
    broadcast(f"Back in stock: {name}", f"Back in stock: {name}{price_bit}\n{url}")


def send_test_notification():
    broadcast("Price tracker test",
              "Test notification from your price tracker.\n"
              "If this reached you, notifications are wired up correctly.")


# ---------- core logic ----------

def check_and_notify(url, entry, target_price):
    info = fetch_product_info(url)
    price = info["price"]
    in_stock = info.get("in_stock")

    if price is None and in_stock is None:
        print(f"  Could not read anything for {entry.get('name') or url} this run")
        return entry

    # Refresh the name whenever the page gives one, so a bad name saved by
    # an older version (e.g. just "Sapphire") corrects itself.
    if info.get("name"):
        entry["name"] = info["name"]
    display_name = entry.get("name") or url

    # --- restock: alert only on a seen-sold-out -> seen-in-stock change.
    # The first time we learn stock status for a link we just record it, so
    # adding a link (or upgrading from an older version) never fires a
    # false "back in stock".
    if in_stock is not None:
        previously = entry.get("in_stock")
        if previously is False and in_stock is True:
            notify_restock(display_name, url, price)
        entry["in_stock"] = in_stock

    # --- page taken down: reset the price flag so the next time it comes
    # back on sale you DO get told, instead of the old state swallowing it.
    if info.get("removed"):
        entry["was_below_base"] = False

    # --- price drop ---
    if price is not None:
        is_first_check = entry.get("base_price") is None
        if target_price is not None:
            entry["base_price"] = target_price
            if is_first_check:
                print(f"  First check - tracking against your target of Rs.{target_price:,.0f}")
        elif is_first_check:
            entry["base_price"] = price
            print(f"  First check - saved base price as Rs.{price:,.0f}")

        base_price = entry["base_price"]
        compare_at = info["compare_at"]
        is_below = price < base_price
        was_below = bool(entry.get("was_below_base", False))
        if is_below and not was_below:
            notify_price_drop(display_name, url, price, base_price, compare_at,
                              presale=info.get("presale", False), in_stock=in_stock)
        entry["last_price"] = price
        entry["last_compare_at"] = compare_at
        entry["was_below_base"] = is_below

    entry["last_checked_utc"] = datetime.now(timezone.utc).isoformat(timespec="minutes")
    return entry


def main():
    if os.environ.get("TEST_NOTIFY", "").strip().lower() in ("1", "true", "yes"):
        print("TEST_NOTIFY is set - sending a test notification, skipping checks.")
        send_test_notification()
        return

    watchlist = load_watchlist()
    if not watchlist:
        print("urls.txt is empty - paste a product link on its own line to start tracking.")
        return

    state = load_state()

    for url, target_price in watchlist:
        entry = state.get(url) or new_entry()
        print(f"Checking {entry.get('name') or url} ...")
        try:
            entry = check_and_notify(url, entry, target_price)
        except Exception as e:
            print(f"  Unexpected error: {e}")
        state[url] = entry

    save_state(state)
    print("Done.")


if __name__ == "__main__":
    main()
