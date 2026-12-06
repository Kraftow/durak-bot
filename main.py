import os
import asyncio
import hashlib
import json
import logging
import random
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, Header, HTTPException

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("durak")

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise RuntimeError("Задай переменную окружения BOT_TOKEN")
API = f"https://api.telegram.org/bot{BOT_TOKEN}"
BASE_URL = (os.environ.get("BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
SECRET = os.environ.get("WEBHOOK_SECRET") or hashlib.sha256(BOT_TOKEN.encode()).hexdigest()[:32]

DB_PATH = os.environ.get("DURAK_DB", "durak.db")
http = httpx.AsyncClient(timeout=15)
tasks: set = set()

SUITS = ["♠", "♥", "♦", "♣"]
SUIT_NAMES = {"♠": "spades", "♥": "hearts", "♦": "diamonds", "♣": "clubs"}
RANKS = ["6", "7", "8", "9", "10", "J", "Q", "K", "A"]
RANK_VAL = {r: i for i, r in enumerate(RANKS)}

def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS games(
        user_id INTEGER PRIMARY KEY,
        state TEXT NOT NULL,
        updated_at REAL
    )""")
    conn.commit()
    conn.close()

def save_game(user_id: int, state: dict):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT OR REPLACE INTO games(user_id, state, updated_at) VALUES (?, ?, ?)",
                 (user_id, json.dumps(state), asyncio.get_event_loop().time()))
    conn.commit()
    conn.close()

def load_game(user_id: int) -> dict | None:
    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT state FROM games WHERE user_id=?", (user_id,)).fetchone()
        conn.close()
        return json.loads(row[0]) if row else None
    except Exception:
        return None

def delete_game(user_id: int):
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.execute("DELETE FROM games WHERE user_id=?", (user_id,))
        conn.commit()
        conn.close()
    except Exception:
        pass

def create_deck() -> list:
    deck = []
    for suit in SUITS:
        for rank in RANKS:
            deck.append({"suit": suit, "rank": rank})
    random.shuffle(deck)
    return deck

def card_str(card: dict) -> str:
    return f"{card['rank']}{card['suit']}"

def card_label(card: dict) -> str:
    names = {"♠": "Пики", "♥": "Черви", "♦": "Бубны", "♣": "Крести"}
    return f"{card['rank']} {names[card['suit']]}"

def sort_cards(cards: list, trump_suit: str) -> list:
    def key(c):
        suit_order = 0 if c["suit"] == trump_suit else 1
        return (suit_order, RANK_VAL[c["rank"]])
    return sorted(cards, key=key)

def card_value(card: dict, trump_suit: str) -> int:
    if card["suit"] == trump_suit:
        return RANK_VAL[card["rank"]] + 100
    return RANK_VAL[card["rank"]]

def can_beat(attack_card: dict, def_card: dict, trump_suit: str) -> bool:
    if def_card["suit"] == attack_card["suit"]:
        return RANK_VAL[def_card["rank"]] > RANK_VAL[attack_card["rank"]]
    if def_card["suit"] == trump_suit and attack_card["suit"] != trump_suit:
        return True
    return False

def find_beat(hand: list, card: dict, trump_suit: str) -> dict | None:
    candidates = [c for c in hand if can_beat(card, c, trump_suit)]
    if candidates:
        return min(candidates, key=lambda c: card_value(c, trump_suit))
    return None

def matches_any_on_table(card: dict, table_cards: list) -> bool:
    return any(c["rank"] == card["rank"] for c in table_cards)

def deal_hand(deck: list, n: int = 6) -> list:
    hand = deck[:n]
    del deck[:n]
    return hand

def determine_attacker(state: dict) -> int | None:
    if state.get("player_taken") or not state.get("bot_beaten_all"):
        if len(state.get("player_hand", [])) == 0:
            return None
        if len(state.get("bot_hand", [])) == 0:
            return None
        return state["user_id"]
    else:
        if len(state.get("player_hand", [])) == 0:
            return None
        if len(state.get("bot_hand", [])) == 0:
            return None
        return -1

def new_game(user_id: int) -> dict:
    deck = create_deck()
    trump_card = deck[-1]
    player_hand = sort_cards(deal_hand(deck, 6), trump_card["suit"])
    bot_hand = sort_cards(deal_hand(deck, 6), trump_card["suit"])

    state = {
        "user_id": user_id,
        "deck": deck,
        "trump_suit": trump_card["suit"],
        "trump_card": trump_card,
        "player_hand": player_hand,
        "bot_hand": bot_hand,
        "table": [],
        "phase": "attack",
        "attacker": -1,
        "player_taken": False,
        "bot_beaten_all": True,
        "game_over": None,
    }

    attacker = determine_attacker(state)
    state["attacker"] = attacker

    if attacker == -1:
        state["phase"] = "bot_attack"

    return state

def format_hand(hand: list, trump_suit: str) -> str:
    if not hand:
        return "— пусто —"
    return " ".join(card_str(c) for c in sort_cards(hand, trump_suit))

def table_text(table: list) -> str:
    lines = []
    for a, d in table:
        a_str = card_str(a)
        d_str = card_str(d) if d else "…"
        lines.append(f"{a_str} ➜ {d_str}")
    return "\n".join(lines) if lines else "—"

def game_status_text(state: dict, user_id: int) -> str:
    lines = []
    lines.append(f"🃏 Козырь: {card_str(state['trump_card'])} ({card_str({'rank':'','suit':state['trump_suit']})})")
    lines.append(f"📦 В колоде: {len(state['deck'])}")
    lines.append(f"🤖 У бота: {len(state['bot_hand'])} карт")
    lines.append(f"👤 Ваши карты:")
    lines.append(format_hand(state["player_hand"], state["trump_suit"]))
    lines.append(f"\n🎴 Стол:")
    lines.append(table_text(state["table"]))

    attacker = state.get("attacker", -1)
    if attacker == user_id:
        lines.append(f"\n⚔️ Ваш ход — атакуйте (кнопки выше).")
        if state.get("player_taken") or not state.get("bot_beaten_all"):
            lines.append("Или нажмите «Взять» — забираете все карты со стола.")
        else:
            lines.append("Или нажмите «Бито» — заканчиваете атаку.")
    elif attacker == -1:
        lines.append(f"\n🐵 Ход бота — он атакует…")
    else:
        lines.append(f"\n🛡️ Ваш ход — защищайтесь (кнопки выше).")
        lines.append("«Беру» — забираете все со стола. «Бито» — все отбиты, закончили.")

    if state.get("game_over"):
        return state["game_over"]

    return "\n".join(lines)

def build_inline_keyboard(state: dict, user_id: int) -> dict | None:
    kb = {"inline_keyboard": []}
    attacker = state.get("attacker", -1)
    phase = state.get("phase", "attack")

    if phase == "game_over":
        return None

    if attacker == user_id:
        hand = state.get("player_hand", [])
        max_cards = len(state.get("bot_hand", []))
        current_attack = len(state.get("table", []))

        if hand and current_attack < max_cards * 2:
            for c in sort_cards(hand, state["trump_suit"]):
                label = card_str(c)
                data = f"a|{c['suit']}|{c['rank']}"
                if len(data) <= 64:
                    kb["inline_keyboard"].append([{"text": label, "callback_data": data}])

        actions = []
        if state.get("bot_beaten_all") and not state.get("player_taken"):
            actions.append({"text": "✅ Бито", "callback_data": "done_beat"})
        if not state.get("player_taken"):
            actions.append({"text": "📥 Взять", "callback_data": "take_all"})
        if actions:
            kb["inline_keyboard"].append(actions)

    elif attacker == -1:
        kb["inline_keyboard"].append([{"text": "⏳ Ход бота…", "callback_data": "noop"}])
    else:
        hand = state.get("player_hand", [])
        table = state.get("table", [])

        if table:
            last_attack = table[-1][0]
            valid = [c for c in hand if can_beat(last_attack, c, state["trump_suit"])]
            for c in sort_cards(valid, state["trump_suit"]):
                label = card_str(c)
                data = f"d|{c['suit']}|{c['rank']}"
                if len(data) <= 64:
                    kb["inline_keyboard"].append([{"text": label, "callback_data": data}])

        actions = []
        actions.append({"text": "📥 Беру", "callback_data": "player_take"})
        if table and all(t[1] for t in table):
            actions.append({"text": "✅ Бито", "callback_data": "player_done"})
        kb["inline_keyboard"].append(actions)

    first_row = []
    first_row.append({"text": "🔄 Новая игра", "callback_data": "new_game"})
    first_row.append({"text": "❌ Сдаюсь", "callback_data": "surrender"})
    kb["inline_keyboard"] = [first_row] + kb["inline_keyboard"]

    if not kb["inline_keyboard"][1:] and not kb["inline_keyboard"][0]:
        return None

    return kb

def refill_hands(state: dict) -> tuple:
    while len(state["player_hand"]) < 6 and state["deck"]:
        state["player_hand"].append(state["deck"].pop(0))
    while len(state["bot_hand"]) < 6 and state["deck"]:
        state["bot_hand"].append(state["deck"].pop(0))
    return state

def is_game_over(state: dict) -> str | None:
    if not state["player_hand"] and not state["bot_hand"]:
        return "🤝 Ничья! Оба остались без карт."
    if not state["player_hand"]:
        return "🎉 Вы выиграли! Бот — дурак!"
    if not state["bot_hand"]:
        return "💀 Бот остался без карт — вы проиграли."
    return None

def bot_attack(state: dict) -> tuple:
    if not state["bot_hand"]:
        state["game_over"] = is_game_over(state)
        state["phase"] = "game_over"
        return state, ""

    hand = state["bot_hand"]
    attacks = []

    attack_card = min(hand, key=lambda c: card_value(c, state["trump_suit"]))
    attacks.append(attack_card)
    hand.remove(attack_card)

    round_cards = {attack_card["rank"]}
    max_add = min(len(state.get("player_hand", [])), 5 - len(attacks))

    for _ in range(max_add):
        candidates = [c for c in hand if c["rank"] in round_cards]
        if not candidates:
            break
        add_card = min(candidates, key=lambda c: card_value(c, state["trump_suit"]))
        attacks.append(add_card)
        hand.remove(add_card)
        round_cards.add(add_card["rank"])

    return state, attacks

async def bot_defend(state: dict) -> tuple:
    table = state["table"]
    if not table:
        return state, []

    unbeaten = [i for i, (a, d) in enumerate(table) if d is None]
    if not unbeaten:
        return state, []

    defended_indices = []
    for i in unbeaten:
        attack_card = table[i][0]
        hand = state["bot_hand"]
        beat = find_beat(hand, attack_card, state["trump_suit"])
        if beat is not None:
            hand.remove(beat)
            table[i] = (attack_card, beat)
            defended_indices.append(i)

    state["bot_beaten_all"] = len(defended_indices) == len(unbeaten)
    if not state["bot_beaten_all"]:
        state["player_taken"] = False

    return state, defended_indices

def finish_round(state: dict) -> tuple:
    attacker_takes = []
    if state.get("player_taken"):
        for attack, defend in state["table"]:
            attacker_takes.append(attack)
            if defend:
                attacker_takes.append(defend)
        state["player_hand"].extend(attacker_takes)
    elif not state.get("bot_beaten_all"):
        for attack, defend in state["table"]:
            attacker_takes.append(attack)
            if defend:
                attacker_takes.append(defend)
        state["bot_hand"].extend(attacker_takes)

    state["table"] = []

    if not state.get("player_taken"):
        refill_hands(state)
    else:
        refill_hands(state)
        while len(state["bot_hand"]) < 6 and state["deck"]:
            state["bot_hand"].append(state["deck"].pop(0))

    state["player_taken"] = False
    state["bot_beaten_all"] = True

    over = is_game_over(state)
    if over:
        state["game_over"] = over
        state["phase"] = "game_over"
        return state, over

    attacker = determine_attacker(state)
    state["attacker"] = attacker

    if attacker == -1:
        state["phase"] = "bot_attack"
        return state, "Ход бота"
    else:
        state["phase"] = "attack"
        return state, "Ваш ход"

async def tg(method: str, **params) -> dict:
    try:
        resp = await http.post(f"{API}/{method}", json=params)
        data = resp.json()
    except Exception as exc:
        log.error("Telegram %s: %s", method, type(exc).__name__)
        return {"ok": False}
    if not data.get("ok"):
        log.warning("Telegram %s: %s", method, data.get("description"))
    return data

@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    if BASE_URL:
        await tg("setWebhook", url=f"{BASE_URL}/webhook", secret_token=SECRET,
                 allowed_updates=["message", "callback_query"])
        await tg("setMyCommands", commands=[
            {"command": "start", "description": "Новая игра в дурака"},
            {"command": "help", "description": "Правила игры"},
            {"command": "newgame", "description": "Начать заново"},
        ])
    else:
        log.warning("BASE_URL не задан: вебхук не установлен")
    yield
    await http.aclose()

app = FastAPI(lifespan=lifespan)


@app.api_route("/", methods=["GET", "HEAD"])
async def health():
    return {"ok": True}


async def send_game_message(user_id: int, state: dict, text: str):
    kb = build_inline_keyboard(state, user_id)
    try:
        await tg("sendMessage", chat_id=user_id, text=text,
                 reply_markup=kb, disable_web_page_preview=True)
    except Exception:
        log.exception("Не удалось отправить сообщение %d", user_id)


async def process_attack_card(state: dict, suit: str, rank: str) -> tuple:
    hand = state["player_hand"]
    card = next((c for c in hand if c["suit"] == suit and c["rank"] == rank), None)
    if not card:
        return state, "Карта не найдена в руке!"

    table = state["table"]
    max_attack = len(state.get("bot_hand", []))
    if len(table) >= max_attack * 2:
        return state, "Нельзя атаковать больше карт, чем у бота!"

    if table:
        if not matches_any_on_table(card, [c for t in table for c in t]):
            return state, f"Можно добавлять только карты ранга {card['rank']} или старше уже выложенных!"

    table.append((card, None))
    hand.remove(card)
    state["table"] = table

    state["player_taken"] = False
    state["bot_beaten_all"] = True

    await bot_defend(state)

    return state, "Атаковал"


async def process_defend_card(state: dict, suit: str, rank: str) -> tuple:
    table = state["table"]
    if not table:
        return state, "Стол пуст!"

    last_attack = table[-1][0]
    hand = state["player_hand"]
    card = next((c for c in hand if c["suit"] == suit and c["rank"] == rank), None)
    if not card:
        return state, "Карта не найдена в руке!"

    if not can_beat(last_attack, card, state["trump_suit"]):
        return state, f"{card_str(card)} не бьёт {card_str(last_attack)}!"

    table[-1] = (last_attack, card)
    hand.remove(card)
    state["table"] = table
    state["bot_beaten_all"] = all(t[1] is not None for t in table)

    if state["bot_beaten_all"]:
        state["phase"] = "attack"
        state["attacker"] = state["user_id"]

    return state, "Отбил"


async def do_bot_turn(state: dict, user_id: int) -> tuple:
    bot_phase = state.get("phase", "attack")

    if bot_phase == "bot_attack":
        state, attacks = bot_attack(state)
        if attacks:
            for ac in attacks:
                state["table"].append((ac, None))
                state["bot_beaten_all"] = False

        if not state["table"]:
            over = is_game_over(state)
            if over:
                state["game_over"] = over
                state["phase"] = "game_over"
                text = game_status_text(state, user_id)
                return state, text

            refill_hands(state)
            state["phase"] = "attack"
            state["attacker"] = user_id
            state["player_taken"] = False
            state["bot_beaten_all"] = True
            text = game_status_text(state, user_id)
            return state, text

        state["phase"] = "player_defend"
        state["attacker"] = -1
        text = game_status_text(state, user_id)
        return state, text

    else:
        await bot_defend(state)
        if state.get("bot_beaten_all"):
            state, msg = finish_round(state)
            text = game_status_text(state, user_id)
            if state.get("game_over"):
                return state, text
            if state.get("attacker") == -1:
                state, text2 = await do_bot_turn(state, user_id)
                return state, text2
            return state, text + "\n\n✅ Бото отбил все. Бито!"
        else:
            state["player_taken"] = False
            refill_hands(state)
            state["bot_hand"] = sort_cards(state["bot_hand"], state["trump_suit"])
            while len(state["bot_hand"]) < 6 and state["deck"]:
                state["bot_hand"].append(state["deck"].pop(0))
            state["phase"] = "attack"
            state["attacker"] = user_id
            state["player_taken"] = False
            state["bot_beaten_all"] = True
            text = game_status_text(state, user_id)
            return state, text


async def handle_update(upd: dict):
    msg = upd.get("message")
    if msg:
        text = (msg.get("text") or "").strip()
        chat_id = msg["chat"]["id"]
        user_id = msg["from"]["id"]

        if not text or text.startswith("/"):
            cmd = text.split(" ")[0].split("@")[0].lower()
            if cmd in ("/start", "/help", "/newgame"):
                state = new_game(user_id)
                save_game(user_id, state)
                intro = (
                    "🃏 *Дурак*\n"
                    "Классическая карточная игра против бота.\n\n"
                    "📋 *Правила:*\n"
                    "• 36 карт (6–А), 1 козырь\n"
                    "• Атакующий выкладывает карту\n"
                    "• Защищающийся бьёт старшей картой той же масти или козырем\n"
                    "• Можно подкидывать карты того же ранга, что на столе\n"
                    "• Максимум атака = 2 × карт защиты (но не больше 6)\n"
                    "• «Бито» — все отбиты, заканчиваем раунд\n"
                    "• «Взять» — забираешь все со стола\n"
                    "• Кто первый остался без карт — выиграл\n\n"
                    "⚠️ На бесплатном Render диск временный — игры не сохраняются между перезапусками."
                )
                await tg("sendMessage", chat_id=chat_id, text=intro, parse_mode="Markdown")
                state, bot_text = await do_bot_turn(state, user_id)
                save_game(user_id, state)
                status = game_status_text(state, user_id)
                if state.get("game_over"):
                    await send_game_message(user_id, state, status)
                else:
                    await send_game_message(user_id, state, bot_text)
            return

    cq = upd.get("callback_query")
    if not cq:
        return

    user_id = cq["from"]["id"]
    cq_id = cq["id"]
    data = cq.get("data", "")
    chat_id = None
    message_id = None
    inline_id = cq.get("inline_message_id")

    if cq.get("message"):
        chat_id = cq["message"]["chat"]["id"]
        message_id = cq["message"]["message_id"]

    await tg("answerCallbackQuery", callback_query_id=cq_id)

    if data == "noop":
        return

    if data == "new_game":
        state = new_game(user_id)
        save_game(user_id, state)
        text = "🔄 Новая игра!\n\n" + game_status_text(state, user_id)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))
        return

    if data == "surrender":
        state = load_game(user_id)
        if state:
            state["game_over"] = "🏳️ Вы сдались. Бот выиграл!"
            state["phase"] = "game_over"
            save_game(user_id, state)
            text = game_status_text(state, user_id)
            if inline_id:
                await tg("editMessageText", inline_message_id=inline_id, text=text)
            elif chat_id and message_id:
                await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text)
        return

    if data == "done_beat":
        state = load_game(user_id)
        if not state:
            return
        if not state.get("bot_beaten_all") or state.get("player_taken"):
            return

        state["table"] = []
        state["player_taken"] = False
        state["bot_beaten_all"] = True
        refill_hands(state)

        over = is_game_over(state)
        if over:
            state["game_over"] = over
            state["phase"] = "game_over"
            save_game(user_id, state)
            text = game_status_text(state, user_id)
            if inline_id:
                await tg("editMessageText", inline_message_id=inline_id, text=text)
            elif chat_id and message_id:
                await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text)
            return

        state["phase"] = "bot_attack"
        state["attacker"] = -1
        save_game(user_id, state)

        text = "✅ Бито!\n\n" + game_status_text(state, user_id)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))

        state, new_text = await do_bot_turn(state, user_id)
        save_game(user_id, state)
        await asyncio.sleep(0.5)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=new_text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=new_text,
                     reply_markup=build_inline_keyboard(state, user_id))
        return

    if data == "take_all":
        state = load_game(user_id)
        if not state:
            return
        if state.get("player_taken"):
            return

        for attack, defend in state["table"]:
            state["player_hand"].append(attack)
            if defend:
                state["player_hand"].append(defend)
        state["table"] = []
        state["player_taken"] = True
        state["bot_beaten_all"] = True
        refill_hands(state)

        state["phase"] = "bot_attack"
        state["attacker"] = -1
        save_game(user_id, state)

        text = "📥 Взяли!\n\n" + game_status_text(state, user_id)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))

        state, new_text = await do_bot_turn(state, user_id)
        save_game(user_id, state)
        await asyncio.sleep(0.5)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=new_text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=new_text,
                     reply_markup=build_inline_keyboard(state, user_id))
        return

    if data == "player_take":
        state = load_game(user_id)
        if not state:
            return
        if state.get("player_taken"):
            return

        for attack, defend in state["table"]:
            state["player_hand"].append(attack)
            if defend:
                state["player_hand"].append(defend)
        state["table"] = []
        state["player_taken"] = True
        state["bot_beaten_all"] = True
        refill_hands(state)

        state["phase"] = "bot_attack"
        state["attacker"] = -1
        save_game(user_id, state)

        text = "📥 Взяли!\n\n" + game_status_text(state, user_id)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))

        state, new_text = await do_bot_turn(state, user_id)
        save_game(user_id, state)
        await asyncio.sleep(0.5)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=new_text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=new_text,
                     reply_markup=build_inline_keyboard(state, user_id))
        return

    if data == "player_done":
        state = load_game(user_id)
        if not state:
            return
        table = state.get("table", [])
        if not all(t[1] is not None for t in table):
            return

        state["table"] = []
        state["player_taken"] = False
        state["bot_beaten_all"] = True
        refill_hands(state)

        over = is_game_over(state)
        if over:
            state["game_over"] = over
            state["phase"] = "game_over"
            save_game(user_id, state)
            text = game_status_text(state, user_id)
            if inline_id:
                await tg("editMessageText", inline_message_id=inline_id, text=text)
            elif chat_id and message_id:
                await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text)
            return

        state["phase"] = "bot_attack"
        state["attacker"] = -1
        save_game(user_id, state)

        text = "✅ Бито!\n\n" + game_status_text(state, user_id)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                     reply_markup=build_inline_keyboard(state, user_id))

        state, new_text = await do_bot_turn(state, user_id)
        save_game(user_id, state)
        await asyncio.sleep(0.5)
        if inline_id:
            await tg("editMessageText", inline_message_id=inline_id, text=new_text,
                     reply_markup=build_inline_keyboard(state, user_id))
        elif chat_id and message_id:
            await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=new_text,
                     reply_markup=build_inline_keyboard(state, user_id))
        return

    if data.startswith("a|") or data.startswith("d|"):
        state = load_game(user_id)
        if not state or state.get("phase") == "game_over":
            return

        parts = data.split("|")
        suit, rank = parts[1], parts[2]

        if data.startswith("a|"):
            state, result = await process_attack_card(state, suit, rank)
            if isinstance(result, str) and result != "Атаковал":
                text = game_status_text(state, user_id)
                if inline_id:
                    await tg("editMessageText", inline_message_id=inline_id, text=text,
                             reply_markup=build_inline_keyboard(state, user_id))
                elif chat_id and message_id:
                    await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                             reply_markup=build_inline_keyboard(state, user_id))
                return

            if not state.get("bot_beaten_all") and state["phase"] == "player_defend":
                state["phase"] = "attack"
                state["attacker"] = user_id
                save_game(user_id, state)
                text = game_status_text(state, user_id)
                if inline_id:
                    await tg("editMessageText", inline_message_id=inline_id, text=text,
                             reply_markup=build_inline_keyboard(state, user_id))
                elif chat_id and message_id:
                    await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                             reply_markup=build_inline_keyboard(state, user_id))
                return

            state["phase"] = "attack"
            state["attacker"] = user_id
            save_game(user_id, state)
            text = game_status_text(state, user_id)
            if inline_id:
                await tg("editMessageText", inline_message_id=inline_id, text=text,
                         reply_markup=build_inline_keyboard(state, user_id))
            elif chat_id and message_id:
                await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                         reply_markup=build_inline_keyboard(state, user_id))
            return

        else:
            state, result = await process_defend_card(state, suit, rank)
            if isinstance(result, str) and result != "Отбил":
                text = game_status_text(state, user_id)
                if inline_id:
                    await tg("editMessageText", inline_message_id=inline_id, text=text,
                             reply_markup=build_inline_keyboard(state, user_id))
                elif chat_id and message_id:
                    await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                             reply_markup=build_inline_keyboard(state, user_id))
                return

            save_game(user_id, state)
            text = game_status_text(state, user_id)
            if inline_id:
                await tg("editMessageText", inline_message_id=inline_id, text=text,
                         reply_markup=build_inline_keyboard(state, user_id))
            elif chat_id and message_id:
                await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text,
                         reply_markup=build_inline_keyboard(state, user_id))

            if not state.get("bot_beaten_all"):
                state["player_taken"] = False
                refill_hands(state)
                while len(state["bot_hand"]) < 6 and state["deck"]:
                    state["bot_hand"].append(state["deck"].pop(0))
                state["phase"] = "attack"
                state["attacker"] = user_id
                state["bot_beaten_all"] = True
                save_game(user_id, state)
                text2 = game_status_text(state, user_id)
                await asyncio.sleep(0.3)
                if inline_id:
                    await tg("editMessageText", inline_message_id=inline_id, text=text2,
                             reply_markup=build_inline_keyboard(state, user_id))
                elif chat_id and message_id:
                    await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text2,
                             reply_markup=build_inline_keyboard(state, user_id))
            else:
                state["table"] = []
                state["player_taken"] = False
                state["bot_beaten_all"] = True
                refill_hands(state)

                over = is_game_over(state)
                if over:
                    state["game_over"] = over
                    state["phase"] = "game_over"
                    save_game(user_id, state)
                    text2 = game_status_text(state, user_id)
                    if inline_id:
                        await tg("editMessageText", inline_message_id=inline_id, text=text2)
                    elif chat_id and message_id:
                        await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text2)
                    return

                state["phase"] = "bot_attack"
                state["attacker"] = -1
                save_game(user_id, state)

                text2 = "✅ Бито!\n\n" + game_status_text(state, user_id)
                if inline_id:
                    await tg("editMessageText", inline_message_id=inline_id, text=text2,
                             reply_markup=build_inline_keyboard(state, user_id))
                elif chat_id and message_id:
                    await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text2,
                             reply_markup=build_inline_keyboard(state, user_id))

                state, new_text = await do_bot_turn(state, user_id)
                save_game(user_id, state)
                await asyncio.sleep(0.5)
                if inline_id:
                    await tg("editMessageText", inline_message_id=inline_id, text=new_text,
                             reply_markup=build_inline_keyboard(state, user_id))
                elif chat_id and message_id:
                    await tg("editMessageText", chat_id=chat_id, message_id=message_id, text=new_text,
                             reply_markup=build_inline_keyboard(state, user_id))
            return


async def safe(coro):
    try:
        await coro
    except Exception:
        log.exception("Ошибка обработки апдейта")


@app.post("/webhook")
async def webhook(req: Request, x_telegram_bot_api_secret_token: str = Header(None)):
    if x_telegram_bot_api_secret_token != SECRET:
        raise HTTPException(403)
    upd = await req.json()
    task = asyncio.create_task(safe(handle_update(upd)))
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return {"ok": True}