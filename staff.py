"""Staff conversation, restricted to the sender's own order."""
import json
import re
import time

import ai
import db
import logic
from hr import redact


QUESTIONS = {
    "my_order": {"what did i choose", "what did i order", "what's my order", "my order"},
    "closing_time": {"when do orders close", "what time do orders close", "what time is the cutoff", "whats the cutoff", "what's the cutoff", "closing time", "cutoff"},
    "popular": {"what's popular", "what is popular", "popular"},
}
ACTIONS = {*QUESTIONS, "order", "change", "cancel", "skip", "show_menu", "chat", "other"}
FALLBACK = "I can help with the menu, your lunch order, popular picks, or when orders close."


def stored_messages(phone):
    return db.run(
        "SELECT role, text FROM chat_log WHERE phone=? AND ts>? ORDER BY ts DESC LIMIT 6",
        (phone, (logic._ts() - 86400) * 1_000_000), "all",
    )


def remember(phone, text, reply):
    now = logic._ts() * 1_000_000
    db.run("DELETE FROM chat_log WHERE ts<=?", (now - 86400 * 1_000_000,))
    stamp = now + time.time_ns() // 1000 % 1_000_000
    for offset, (role, body) in enumerate((("staff", text), ("bot", reply))):
        db.run("INSERT INTO chat_log (phone, ts, role, text) VALUES (?,?,?,?)",
               (phone, stamp + offset, role, redact(body)))
    db.run("""DELETE FROM chat_log WHERE phone=? AND ts NOT IN
              (SELECT ts FROM chat_log WHERE phone=? ORDER BY ts DESC LIMIT 6)""",
           (phone, phone))


def model_call(phone, text, call, validate):
    if not db.reserve_model_call(phone, logic._ts()):
        return None
    result = None
    valid = False
    try:
        result = call(redact(text))
        valid = validate(result)
        return result if valid else None
    except Exception as exc:
        result = {"error": type(exc).__name__}
        return None
    finally:
        db.run("INSERT INTO ai_log (ts, phone, role, input, output, ok) VALUES (?,?,?,?,?,?)",
               (logic._ts(), phone, "staff", redact(text),
                redact(json.dumps(result, ensure_ascii=False, default=str)), valid))


def context(phone):
    menus = []
    for day in logic.open_days():
        menu = db.get_menu(day)
        order = db.get_order(day, phone)
        menus.append({
            "day": day, "items": menu["items"], "closes_at": logic.get_close(day),
            "order": {key: order[key] for key in ("status", "lines", "notes")} if order else None,
        })
    return {
        "today": logic.today(), "menus": menus,
        "recent_messages": [dict(row) for row in reversed(stored_messages(phone))],
    }


def valid_action(result):
    return (
        isinstance(result, dict) and set(result) <= {"action", "day", "reply"}
        and isinstance(result.get("action"), str) and result["action"] in ACTIONS
        and (("reply" not in result) if result["action"] != "chat" else (
            isinstance(result.get("reply"), str) and 0 < len(result["reply"].strip()) <= 400
        ))
        and (result.get("day") is None or (
            isinstance(result["day"], str)
            and logic.resolve_lunch_date(result["day"], logic._now(), allow_past=True) is not None
        ))
    )


def valid_order(result, items):
    item_ids = {item["id"] for item in items}
    return (
        isinstance(result, dict)
        and result.get("intent") in ("order", "unclear")
        and isinstance(result.get("lines", []), list)
        and all(
            isinstance(line, dict) and (
                line.get("item_id") is None
                or (type(line["item_id"]) is int and line["item_id"] in item_ids)
            )
            for line in result.get("lines", [])
        )
    )


def answer(phone, day, action):
    label = logic.format_day(day)
    menu = db.get_menu(day)
    by_id = {item["id"]: item for item in menu["items"]}
    if action == "popular":
        return logic.popular_picks(day, by_id) or f"Popular picks appear after at least {logic.POPULAR_MIN_ORDERS} people order."
    if action == "closing_time":
        close = logic.get_close(day)
        if close is None:
            minutes = db.get_flag(f"close_minutes:{day}")
            if minutes and not logic.orders_closed(day):
                return f"Orders for {label} will close {minutes} minutes after the menu is sent."
            return f"No cutoff has been set for {label}."
        verb = "closed" if logic.orders_closed(day) else "close"
        return f"Orders for {label} {verb} {logic.format_cutoff(close)}."
    if action == "show_menu":
        return (f"Menu for {label}:\n" + logic.format_menu(menu["items"])
                + logic._close_note(day)
                + ("\n" + popular if (popular := logic.popular_picks(day, by_id)) else ""))
    order = db.get_order(day, phone)
    if not order:
        return f"You don't have an order for {label} yet."
    if order["status"] == "skipped":
        return f"You said you're not eating on {label}."
    if order["status"] == "pending":
        return f"Your order for {label} needs an answer. {order['question']}"
    dishes = ", ".join(logic._line_label(line, by_id) for line in order["lines"])
    notes = f" ({order['notes']})" if order["notes"] else ""
    return f"You chose {dishes}{notes} for {label}."


def handle_reply(phone, name, text):
    reply = _reply(phone, name, text.strip())
    remember(phone, text, reply)
    return reply


def _reply(phone, name, text):
    greeting = logic.greeting(text)
    if greeting:
        return greeting
    body, hint = logic.split_day(text)
    if logic.asks_about_custom_orders(body):
        return logic.CUSTOM_ORDER_HELP
    if not hint and db.get_flag(f"route:{phone}"):
        hint = logic.date_answer(text)
    day = None
    if hint:
        day, body, question = logic.resolve_order_day(phone, text)
        if question:
            return question

    normalized = re.sub(r"[^\w\s']", "", body.lower().replace("’", "'")).strip()
    action = next((key for key, phrases in QUESTIONS.items() if normalized in phrases), None)
    if action is None:
        if body.lower() in logic.MENU_WORDS:
            action = "show_menu"
        elif not logic.is_simple_staff_reply(phone, body, day=day) and body.lower() != "cancel":
            result = model_call(
                phone, body, lambda message: ai.interpret_staff(message, context(phone)), valid_action
            )
            if result is None:
                return FALLBACK
            action = result["action"]
            if action == "chat":
                return redact(result["reply"])
            if result.get("day") and not day:
                day, _, question = logic.resolve_order_day(phone, f"{body} for {result['day']}")
                if question:
                    return question
    if action == "other":
        return FALLBACK
    if day is None:
        day, body, question = logic.resolve_order_day(phone, text)
        if question:
            return question
    if day is None:
        return "There is no open lunch menu right now."
    if action in QUESTIONS or action == "show_menu":
        return answer(phone, day, action)
    if action in {"skip", "cancel"}:
        body = "none" if action == "skip" else "cancel"

    def parse(items, existing, text):
        return model_call(
            phone, text, lambda message: ai.parse_order(items, existing, message),
            lambda result: valid_order(result, items),
        )

    return logic.handle_staff_reply(phone, name, body, day=day, parse_order=parse)
