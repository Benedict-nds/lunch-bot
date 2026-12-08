"""Validate conversational HR actions and apply lunch administration rules."""
import hashlib
import json
import os
import re
from datetime import datetime, timedelta

import ai
import db
import logic
from phone import normalize_phone


FIELDS = {
    "save_menu": {"menu_text": str, "date_hint": str},
    "set_close": {"day": str, "minutes": int, "time": str, "cutoff_day": str},
    "send_menu": {"day": str},
    "send_one": {"day": str, "recipient": str, "menu_text": str},
    "send_selected": {"day": str, "recipients": list, "menu_text": str},
    "staff_lookup": {"name": str},
    "send_one_info": {},
    "stop_sending": {"day": str},
    "chat": {"reply": str},
    "close_now": {"day": str},
    "closing_time": {"day": str},
    "extend": {"day": str, "minutes": int},
    "summary": {"day": str},
    "add_staff": {"name": str, "phone": str},
    "remove_staff": {"target": str},
    "list_staff": {},
    "order": {},
    "clarify": {"question": str},
    "other": {},
}

REQUIRED = {
    "send_selected": {"recipients"},
    "staff_lookup": {"name"},
    "send_one": {"recipient"},
    "chat": {"reply"},
    "extend": {"minutes"},
    "add_staff": {"name", "phone"},
    "remove_staff": {"target"},
    "clarify": {"question"},
}

SINGLE_SEND_HELP = "Yes. Tell me who should get the lunch menu. Staff names or WhatsApp numbers work."

HELP = "I couldn’t understand that lunch request. Could you say what you’d like me to do?"


def asks_for_staff_list(text):
    words = re.sub(r"[^a-z ]", "", text.casefold().replace("’", "'")).split()
    return " ".join(words) in {
        "staff", "staff list", "whats the staff list", "what is the staff list",
        "show me the staff list", "show staff list", "list staff",
    }


def state(phone):
    return json.loads(db.get_flag(f"hr_state:{phone}") or "{}")


def set_state(phone, value):
    db.set_flag(f"hr_state:{phone}", json.dumps(value))


def waiting_for_confirmation(phone):
    menu = json.loads(db.get_flag(f"hr_menu:{phone}") or "{}")
    return bool(menu.get("replace") or state(phone).get("confirm"))


def remember(phone, text, reply):
    key = f"hr_history:{phone}"
    history = json.loads(db.get_flag(key) or "[]")
    history.append({"role": "hr", "text": redact(text)})
    if reply is not None:
        history.append({"role": "bot", "text": redact(reply)})
    db.set_flag(key, json.dumps(history[-6:], ensure_ascii=False))


def redact(text):
    for key in ("OPENAI_API_KEY", "CBA_API_KEY", "DATABASE_URL", "APP_SECRET",
                "VERIFY_TOKEN", "WEBHOOK_SECRET"):
        secret = os.getenv(key)
        if secret:
            text = text.replace(secret, "[redacted]")
    return re.sub(
        r"(?i)\b(?:sk-[a-z0-9_-]{8,}|(?:bearer\s+)[a-z0-9._-]+|"
        r"(?:api[_ -]?key|password|secret|token)\s*[:=]\s*[^\s,;\"}]+)",
        "[redacted]", text,
    )


def context(phone):
    now = logic._now()
    days = set(logic.active_days()) | set(logic.open_days())
    return {
        "ghana_now": now.isoformat(),
        "weekday": now.strftime("%A"),
        "recent_messages": json.loads(db.get_flag(f"hr_history:{phone}") or "[]"),
        "pending": state(phone),
        "pending_menu": {
            key: value for key, value in json.loads(db.get_flag(f"hr_menu:{phone}") or "{}").items()
            if key == "replace"
        },
        "awaiting_menu_date": "raw" in json.loads(db.get_flag(f"hr_menu:{phone}") or "{}"),
        "latest_menu_day": logic.latest_menu_day(),
        "menus": [
            {
                "day": day,
                "dish_count": len(db.get_menu(day)["items"]),
                "closing_time": logic.format_cutoff(logic.get_close(day)) if logic.get_close(day) else None,
                "sent": bool(db.get_flag(f"broadcast_done:{day}")),
            }
            for day in sorted(days)
        ],
    }


def interpret(phone, text):
    if not db.reserve_model_call(phone, logic._ts()):
        return None, {}
    result = None
    valid = False
    try:
        result = ai.interpret_hr(redact(text), context(phone))
        if isinstance(result, dict) and isinstance(result.get("action"), str):
            action = result["action"]
            fields = FIELDS.get(action)
            args = {key: value for key, value in result.items() if key != "action" and value is not None}
            valid = fields is not None and REQUIRED.get(action, set()) <= args.keys() and all(
                type(value) is fields.get(key) and (not isinstance(value, str) or bool(value.strip()))
                for key, value in args.items()
            )
            if valid:
                valid = ("minutes" not in args or args["minutes"] > 0) and (
                    action != "set_close" or (
                        ("minutes" in args) != ("time" in args)
                        and ("cutoff_day" not in args or "time" in args)
                    )
                )
                if valid and action == "send_selected":
                    recipients = args["recipients"]
                    valid = bool(recipients) and all(type(value) is str and value.strip() for value in recipients)
                    if valid:
                        return "send_one", {**{key: value for key, value in args.items() if key != "recipients"},
                                            "recipient": ", ".join(recipients)}
                elif valid:
                    return action, args
        return None, {}
    except Exception as exc:
        result = {"error": type(exc).__name__}
        return None, {}
    finally:
        db.run("INSERT INTO ai_log (ts, phone, role, input, output, ok) VALUES (?,?,?,?,?,?)",
               (logic._ts(), phone, "hr", redact(text),
                redact(json.dumps(result, ensure_ascii=False, default=str)), valid))


def find_recipient(text):
    """Prefer exact matches, then match whole name words without guessing between people."""
    text = text.strip()
    exact = db.find_staff(text)
    if exact:
        return exact
    words = set(re.findall(r"[^\W_]+", text.casefold()))
    if not words or not all(word.isalpha() for word in words):
        return []
    return [
        person for person in db.get_staff()
        if words <= set(re.findall(r"[^\W_]+", person["name"].casefold()))
    ]


def recipient_entries(text):
    return [part.strip() for part in re.split(r"[,;\n]+|\s+and\s+|\s*&\s*", text, flags=re.I)
            if part.strip() and part.strip().casefold() != "and"]


def resolve_recipients(entries):
    """Resolve every target independently and deduplicate by phone."""
    people, unresolved = {}, []
    for index, entry in enumerate(entries):
        if re.fullmatch(r"\+?\d[\d ().-]*", entry):
            phone = normalize_phone(entry)
            matches = [{"phone": phone, "name": db.staff_name(phone)}] if re.fullmatch(r"[1-9]\d{10,14}", phone) else []
        else:
            matches = find_recipient(entry)
        if len(matches) == 1:
            person = matches[0]
            people[person["phone"]] = person["name"] or person["phone"]
        else:
            unresolved.append((index, [person["name"] for person in matches]))
    return people, unresolved


def cutoff_answer(text):
    text = re.sub(
        r"^(?:please\s+)?(?:(?:set|make|change|move)\s+(?:the\s+)?"
        r"(?:cut[\s-]*off|closing time|it)\s+(?:to|for|at|in)\s+|"
        r"(?:close|end)(?:\s+(?:the\s+)?orders)?\s+(?:at|in)\s+)",
        "", text.strip(), flags=re.I,
    )
    duration = re.fullmatch(
        r"(?:in\s+|give them\s+)?(?:(\d{1,9})|(an?|one))\s*(minutes?|mins?|hours?|hrs?)[.!]?",
        text.strip(), re.I,
    )
    if duration:
        count = int(duration[1]) if duration[1] else 1
        return {"minutes": count * (60 if duration[3].lower().startswith("h") else 1)}
    clock = re.fullmatch(r"(?:at\s+)?(\d{1,2}):(\d{2})\s*(am|pm)?[.!]?", text.strip(), re.I)
    if clock:
        hour = int(clock[1])
        if clock[3] and 1 <= hour <= 12:
            hour = hour % 12 + (12 if clock[3].lower() == "pm" else 0)
        elif clock[3]:
            return None
        return {"time": f"{hour:02}:{clock[2]}"}
    return None


def target_day(phone, hint=None):
    if hint:
        return logic.resolve_lunch_date(hint, logic._now(), allow_past=True)
    current = state(phone).get("day")
    available = logic.open_days()
    if current and (current in available or current == logic.today()):
        return current
    if len(available) == 1:
        return available[0]
    if not available and db.get_menu(logic.today()):
        return logic.today()
    return None


def _menu_version(day):
    menu = db.get_menu(day)
    if menu is None:
        return None
    return hashlib.sha256(json.dumps(menu, sort_keys=True).encode()).hexdigest()


def cutoff_confirmation(phone, day, cutoff=None):
    close = logic.get_close(day)
    if cutoff is None and logic.orders_closed(day):
        return (f"Orders for {logic.format_day(day)} already closed {logic.format_cutoff(close)}."
                if close is not None else f"Orders for {logic.format_day(day)} are closed.")
    set_state(phone, {
        "day": day, "confirm": "cutoff", "current_close": close,
        "cutoff": cutoff, "menu_version": _menu_version(day),
    })
    when = f" at the earlier cutoff of {logic.format_cutoff(cutoff)}" if cutoff else " now"
    return f"Close orders for {logic.format_day(day)}{when}? Reply Yes or No."


def set_cutoff(phone, day, minutes=None, time=None, cutoff_day=None):
    now = logic._now()
    try:
        if minutes is not None:
            target = now + timedelta(minutes=minutes)
            if not db.get_flag(f"broadcast_done:{day}") and not db.get_flag(f"targeted_sent:{day}"):
                db.set_flag(f"close_minutes:{day}", str(minutes))
                db.set_flag(f"close_at:{day}", "")
                db.set_flag(f"summary_sent:{day}", "")
                set_state(phone, {**state(phone), "day": day, "awaiting": None})
                return f"Orders for {logic.format_day(day)} will close {minutes} minutes after Send."
        else:
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time):
                return "What time should orders close? Include AM or PM if needed."
            clock = datetime.strptime(time, "%H:%M").time()
            if cutoff_day:
                resolved = logic.resolve_lunch_date(cutoff_day, now)
                if not resolved:
                    return "That cutoff date is past or invalid. When should orders close?"
                target = datetime.combine(datetime.fromisoformat(resolved).date(), clock, now.tzinfo)
            else:
                target = datetime.combine(now.date(), clock, now.tzinfo)
                if target <= now:
                    target += timedelta(days=1)
    except (OverflowError, ValueError):
        return "I couldn't read that cutoff. When should orders close?"

    cutoff = int(target.timestamp())
    if cutoff <= logic._ts():
        return "That cutoff has passed. When should orders close?"
    current = logic.get_close(day)
    if current and logic._ts() < current and cutoff < current:
        return cutoff_confirmation(phone, day, cutoff)
    logic.update_cutoff(day, cutoff)
    set_state(phone, {**state(phone), "day": day, "awaiting": None})
    return f"Orders for {logic.format_day(day)} close {logic.format_cutoff(cutoff)}."


def request_removal(phone, target):
    found = db.find_staff(target)
    if not found and normalize_phone(target):
        found = db.find_staff(normalize_phone(target))
    if not found:
        return "I couldn't find that staff member. Reply Staff to see the list."
    if len(found) > 1:
        return "More than one person has that name. Which phone number should I remove?"
    person = found[0]
    current = state(phone)
    set_state(phone, {**current, "confirm": "remove", "person": person})
    return f"Remove {person['name']} ({person['phone']}) from staff? Reply Yes or No."


def confirm(phone, answer):
    key = f"hr_state:{phone}"
    stored = db.get_flag(key) or "{}"
    pending = json.loads(stored)
    if answer not in {"yes", "no"} or not pending.get("confirm"):
        return None, None
    day = pending.get("day")
    previous_context = {key: pending[key] for key in ("day", "awaiting") if key in pending}
    consumed = db.run("UPDATE meta SET value=? WHERE key=? AND value=?",
                      (json.dumps(previous_context), key, stored), "rowcount")
    if not consumed:
        return "That confirmation changed. Please check the latest prompt.", None
    if answer == "no":
        return "Cancelled.", None
    if pending["confirm"] == "remove":
        person = pending["person"]
        if db.staff_name(person["phone"]) != person["name"]:
            return "That staff record changed. Please request removal again.", None
        db.remove_staff(person["phone"])
        return f"Removed {person['name']} ({person['phone']}).", None
    if _menu_version(day) != pending["menu_version"] or logic.get_close(day) != pending["current_close"]:
        return "That menu or cutoff changed. Please request the change again.", None
    cutoff = pending["cutoff"]
    if cutoff is not None and cutoff <= logic._ts():
        return "That cutoff has passed. When should orders close?", None
    close = cutoff if cutoff is not None else logic._ts()
    logic.update_cutoff(day, close)
    set_state(phone, {"day": day})
    reply = f"Orders for {logic.format_day(day)} {'close' if cutoff else 'closed'} {logic.format_cutoff(close)}."
    return reply, day if cutoff is None else None
