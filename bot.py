import asyncio
import websockets
import json
import time
import uuid
import requests
import datetime
import base64
import threading
import os  # for siren alarm

from colorama import Fore, Style, init
from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.asymmetric import padding

from config import (
    KEY_ID,
    PRIVATE_KEY_PATH,
    WS_URL,
    MARKET_TICKER,
    BUY_PRICE,
    POSITION_SIZE,
    AUTO_BUY,
    AUTO_BUY_PRICE,
    AUTO_BUY_COUNT,
    AUTO_TAKE_PROFIT,
    TAKE_PROFIT_PRICE,
    ENABLE_MANUAL_PANIC,
    PANIC_DROP_CENTS,
    AUTO_CONFIRM_SECONDS,
    SELL_ALL_ON_PANIC,
    CONTRACT_COUNT,
)

# --------------------------
# INITIAL SETUP
# --------------------------
init(autoreset=True)

market_state = {"yes_bid": 0, "yes_ask": 100, "no_bid": 0, "no_ask": 100}
BASE_URL = "https://api.elections.kalshi.com"

last_asks = []
manual_panic_active = False
auto_take_profit_enabled = AUTO_TAKE_PROFIT
stop_alarm = False  # controls when to stop siren


# --------------------------
# HELPER: decimal → cents
# --------------------------
def to_cents(price_float: float) -> int:
    return int(round(price_float * 100))


# --------------------------
# 🔊  SIREN ALARM
# --------------------------
def play_alarm():
    """
    Very loud siren alarm that stops when stop_alarm = True.
    Runs in a background thread so it doesn't block the bot.
    """
    global stop_alarm
    stop_alarm = False  # reset each time we start the alarm

    def _play():
        # Repeat the siren a few times unless stopped
        for _ in range(5):
            if stop_alarm:
                break
            os.system("afplay alarm.mp3")  # plays full sound file
            time.sleep(0.05)

    t = threading.Thread(target=_play)
    t.daemon = True
    t.start()


# --------------------------
# PRIVATE KEY
# --------------------------
def load_private_key(path):
    with open(path, "rb") as f:
        return serialization.load_pem_private_key(
            f.read(), password=None, backend=default_backend()
        )


private_key = load_private_key(PRIVATE_KEY_PATH)


# --------------------------
# SIGNATURES (REST & WS)
# --------------------------
def create_signature(timestamp, method, path):
    clean_path = path.split("?")[0]
    message = f"{timestamp}{method}{clean_path}".encode("utf-8")

    sig = private_key.sign(
        message,
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH,
        ),
        hashes.SHA256(),
    )
    return base64.b64encode(sig).decode("utf-8")


def sign_ws_request():
    ts = str(int(time.time() * 1000))
    msg = ts + "GET" + "/trade-api/ws/v2"

    sig = private_key.sign(
        msg.encode("utf-8"),
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.DIGEST_LENGTH,
        ),
        hashes.SHA256(),
    )
    return ts, base64.b64encode(sig).decode("utf-8")


# --------------------------
# REST POST
# --------------------------
def rest_post(path, payload):
    ts = str(int(datetime.datetime.now().timestamp() * 1000))
    sig = create_signature(ts, "POST", path)

    headers = {
        "KALSHI-ACCESS-KEY": KEY_ID,
        "KALSHI-ACCESS-SIGNATURE": sig,
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "Content-Type": "application/json",
    }

    return requests.post(BASE_URL + path, headers=headers, json=payload)


# --------------------------
# ORDER FUNCTIONS
# --------------------------
def place_limit_buy_yes(price_cents, count):
    order = {
        "ticker": MARKET_TICKER,
        "action": "buy",
        "side": "yes",
        "count": count,
        "type": "limit",
        "yes_price": price_cents,
        "client_order_id": str(uuid.uuid4()),
    }

    print(Fore.CYAN + f"\n📤 BUY → YES @ {price_cents}¢ x {count}" + Style.RESET_ALL)
    r = rest_post("/trade-api/v2/portfolio/orders", order)

    if r.status_code == 201:
        print(Fore.GREEN + "✅ BUY ACCEPTED" + Style.RESET_ALL)
    else:
        print(Fore.RED + f"❌ BUY ERROR: {r.text}" + Style.RESET_ALL)


def place_limit_sell_yes(price_cents, count):
    order = {
        "ticker": MARKET_TICKER,
        "action": "sell",
        "side": "yes",
        "count": count,
        "type": "limit",
        "yes_price": price_cents,
        "client_order_id": str(uuid.uuid4()),
    }

    print(Fore.CYAN + f"\n📤 SELL → YES @ {price_cents}¢ x {count}" + Style.RESET_ALL)
    r = rest_post("/trade-api/v2/portfolio/orders", order)

    try:
        payload = r.json()
    except Exception:
        payload = {}

    if r.status_code == 201 or "order" in payload:
        print(Fore.GREEN + "✅ SELL ACCEPTED" + Style.RESET_ALL)
    else:
        print(Fore.RED + f"❌ SELL ERROR: {r.text}" + Style.RESET_ALL)


def place_panic_sell_yes(best_bid_cents, count):
    if not best_bid_cents or best_bid_cents <= 0:
        print(Fore.RED + "❌ Panic sell failed — invalid best bid" + Style.RESET_ALL)
        return

    print(Fore.MAGENTA + f"\n📉 PANIC SELL @ {best_bid_cents}¢ x {count}" + Style.RESET_ALL)
    place_limit_sell_yes(best_bid_cents, count)


# --------------------------
# PANIC DETECTION
# --------------------------
def detect_fast_drop(current_ask):
    entry = to_cents(BUY_PRICE)
    threshold = entry - PANIC_DROP_CENTS

    if current_ask > threshold:
        return False

    if len(last_asks) < 3:
        return False

    fast = (last_asks[-3] - current_ask) >= 3
    return fast


# --------------------------
# PANIC PROMPT + ALARM (BACKGROUND THREAD)
# --------------------------
def start_manual_panic(current_ask, best_bid):
    """
    Panic flow runs in its own thread:
    - Starts siren
    - Shows prompt
    - Waits for y/n or timeout
    - Stops siren and sells if needed
    """
    global manual_panic_active, stop_alarm

    if manual_panic_active:
        return  # already handling a panic

    manual_panic_active = True

    def panic_flow():
        global manual_panic_active, stop_alarm

        # start alarm
        play_alarm()

        entry = to_cents(BUY_PRICE)

        print(Fore.RED + Style.BRIGHT)
        print("\n🚨🚨 EMERGENCY PRICE DROP 🚨🚨")
        print(f"Ask fell to {current_ask}¢ (entry was {entry}¢)")
        print(f"Sell ALL YES? (y/n) — Auto in {AUTO_CONFIRM_SECONDS}s")
        print(Style.RESET_ALL)

        reply = [None]

        def get_input():
            try:
                reply[0] = input().strip().lower()
            except Exception:
                reply[0] = None

        t_input = threading.Thread(target=get_input)
        t_input.daemon = True
        t_input.start()

        start_t = time.time()
        while time.time() - start_t < AUTO_CONFIRM_SECONDS:
            if reply[0] is not None:
                break
            time.sleep(0.15)

        # stop alarm now that we have a decision (or timeout)
        stop_alarm = True

        sell_count = POSITION_SIZE if SELL_ALL_ON_PANIC else CONTRACT_COUNT

        if reply[0] == "y":
            print(Fore.YELLOW + "🟡 YES selected — selling now" + Style.RESET_ALL)
            place_panic_sell_yes(best_bid, sell_count)

        elif reply[0] == "n":
            print(Fore.GREEN + "🟢 NO selected — staying in" + Style.RESET_ALL)

        else:
            print(Fore.RED + "⛔ No response — AUTO-SELLING!" + Style.RESET_ALL)
            place_panic_sell_yes(best_bid, sell_count)

        manual_panic_active = False

    t = threading.Thread(target=panic_flow)
    t.daemon = True
    t.start()


# --------------------------
# MARKET UPDATE
# --------------------------
def update_market_state(yes_bid, yes_ask):
    yes_bid = yes_bid or 0
    yes_ask = yes_ask or 100

    market_state["yes_bid"] = yes_bid
    market_state["yes_ask"] = yes_ask
    market_state["no_bid"] = 100 - yes_ask
    market_state["no_ask"] = 100 - yes_bid


def display_bbo():
    yb = market_state["yes_bid"]
    ya = market_state["yes_ask"]
    nb = market_state["no_bid"]
    na = market_state["no_ask"]
    print(
        f"\rYES: {yb}¢ / {ya}¢    NO: {nb}¢ / {na}¢",
        end="",
        flush=True,
    )


# --------------------------
# MAIN LOOP
# --------------------------
async def run_bot():
    global auto_take_profit_enabled

    print(Fore.CYAN + "Connecting to Kalshi…" + Style.RESET_ALL)

    ts, sig = sign_ws_request()

    async with websockets.connect(
        WS_URL,
        extra_headers={
            "KALSHI-ACCESS-KEY": KEY_ID,
            "KALSHI-ACCESS-SIGNATURE": sig,
            "KALSHI-ACCESS-TIMESTAMP": ts,
        },
    ) as ws:

        print(Fore.GREEN + f"CONNECTED ✔ {MARKET_TICKER}" + Style.RESET_ALL)
        print("-" * 80)

        await ws.send(
            json.dumps(
                {
                    "id": 1,
                    "cmd": "subscribe",
                    "params": {
                        "channels": ["ticker", "trade", "orderbook_snapshot"],
                        "market_tickers": [MARKET_TICKER],
                    },
                }
            )
        )

        # -------- AUTO BUY --------
        if AUTO_BUY and AUTO_BUY_PRICE > 0 and AUTO_BUY_COUNT > 0:
            entry_price = to_cents(AUTO_BUY_PRICE)
            print(
                Fore.CYAN
                + f"\nAUTO-BUY ENABLED → BUY @ {entry_price}¢ x {AUTO_BUY_COUNT}"
                + Style.RESET_ALL
            )
            place_limit_buy_yes(entry_price, AUTO_BUY_COUNT)

        # -------- MAIN LOOP --------
        async for raw in ws:
            msg = json.loads(raw)
            t = msg.get("type")
            d = msg.get("msg")

            if t == "ticker":
                yes_bid = d.get("yes_bid")
                yes_ask = d.get("yes_ask")

                # PANIC CHECK
                if ENABLE_MANUAL_PANIC and yes_ask is not None:
                    last_asks.append(yes_ask)
                    if len(last_asks) > 20:
                        last_asks.pop(0)

                    if not manual_panic_active and detect_fast_drop(yes_ask):
                        start_manual_panic(yes_ask, yes_bid)

                # TAKE PROFIT
                if (
                    AUTO_TAKE_PROFIT
                    and auto_take_profit_enabled
                    and TAKE_PROFIT_PRICE > 0
                ):
                    tp_cents = to_cents(TAKE_PROFIT_PRICE)
                    if yes_bid is not None and yes_bid >= tp_cents and POSITION_SIZE > 0:
                        print(
                            Fore.GREEN
                            + f"\n🎯 TAKE PROFIT → SELL @ {yes_bid}¢ x {POSITION_SIZE}"
                            + Style.RESET_ALL
                        )
                        place_limit_sell_yes(yes_bid, POSITION_SIZE)
                        auto_take_profit_enabled = False

                update_market_state(yes_bid, yes_ask)
                display_bbo()

            elif t == "trade":
                print(
                    Fore.YELLOW
                    + f"\n⭐ TRADE: {d.get('count')} @ {d.get('yes_price')}¢ (YES)"
                    + Style.RESET_ALL
                )

            elif t == "orderbook_snapshot":
                yes = d.get("yes", [])
                yes_bid = yes[-1][0] if yes else market_state["yes_bid"]
                yes_ask = market_state["yes_ask"]  # keep previous ask (ticker drives ask)

                update_market_state(yes_bid, yes_ask)
                display_bbo()


# --------------------------
# RUN BOT
# --------------------------
if __name__ == "__main__":
    try:
        asyncio.run(run_bot())
    except KeyboardInterrupt:
        print("\nBot stopped.")
