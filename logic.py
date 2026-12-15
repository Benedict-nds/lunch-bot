import json
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import ai
import db
from phone import normalize_phone


def _now():
    return datetime.now(timezone.utc)  # Ghana is on GMT (UTC+0) all year


def today():
    return _now().strftime("%Y-%m-%d")


WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DATE_HINT = (
    r"today|tomorrow|" + "|".join(WEEKDAYS)
    + r"|\d{4}-\d{2}-\d{2}|\d{1,2}[ /-][a-z]{3,9}(?:[ /-]\d{4})?"
)


def resolve_lunch_date(hint, now, allow_past=False):
    """Resolve a Ghana lunch date, returning None for missing, invalid or past dates."""
    hint = re.sub(r"^(?:for|on)\s+", "", (hint or "").strip().lower())
    current = now.date()
    if hint in ("today", "tomorrow"):
        target = current + timedelta(days=int(hint == "tomorrow"))
    elif hint in WEEKDAYS:
        target = current + timedelta(days=(WEEKDAYS.index(hint) - current.weekday()) % 7)
    else:
        try:
            target = date.fromisoformat(hint)
        except ValueError:
            parts = re.split(r"[- /]+", hint)
            if len(parts) == 2:
                parts.append(str(current.year))
            target = None
            for fmt in ("%d %b %Y", "%d %B %Y"):
                try:
                    target = datetime.strptime(" ".join(parts), fmt).date()
                    break
                except ValueError:
                    continue
    return target.isoformat() if target and (allow_past or target >= current) else None


def split_day(text):
    """Split a standalone date or an explicit date at the end of a reply."""
    text = text.strip()
    match = re.fullmatch(rf"(?:(.*?)\s+(?:for|on)\s+)?({DATE_HINT})[.!]?", text, re.I)
    return (match[1] or "", match[2]) if match else (text, None)


def date_answer(text):
    prefix = r"(?:(?:it(?:'s| is)\s+)?(?:for|on)|use|make it|go with|the one for)\s+"
    candidate = re.sub(rf"^{prefix}", "", text.strip(), flags=re.I)
    return candidate.rstrip(".!?") if re.fullmatch(rf"(?:{DATE_HINT})[.!]?", candidate, re.I) else None


def format_day(day):
    value = date.fromisoformat(day)
    return f"{value:%A} {value.day} {value:%b %Y}"


def latest_menu_day():
    days = db.menu_days()
    return db.get_flag("latest_menu_day") or (days[0] if days else None)


def active_days():
    return [
        day for day in db.menu_days()
        if get_close(day) is not None
        and (not orders_closed(day) or not db.get_flag(f"summary_sent:{day}"))
    ]


def open_days():
    return [day for day in db.menu_days() if not orders_closed(day)]


def resolve_order_day(phone, text):
    """Return (day, order text, question), retaining an ambiguous order for routing."""
    key = f"route:{phone}"
    pending = db.get_flag(key)
    body, hint = split_day(text)
    if pending and (answer := date_answer(text)):
        body, hint = "", answer
    days = db.menu_days()
    available = open_days()
    if hint:
        day = resolve_lunch_date(hint, _now(), allow_past=True)
        # A named earlier weekday can still refer to a menu open from a prior day.
        if day not in days and hint.lower() in WEEKDAYS:
            matches = [d for d in available if date.fromisoformat(d).weekday() == WEEKDAYS.index(hint.lower())]
            if len(matches) == 1:
                day = matches[0]
        if day not in days:
            return None, "", "There is no menu for that date. Which lunch date did you mean?"
        db.set_flag(key, "")
        return day, body or pending or "menu", None
    if len(available) > 1:
        db.set_flag(key, text)
        dates = " or ".join(format_day(day) for day in reversed(available))
        return None, "", f"Which menu is this for? {dates}."
    db.set_flag(key, "")
    if available:
        return available[0], text, None
    # History is still available when named explicitly. A greeting should not
    # implicitly select an archived lunch just because it was saved most recently.
    current = today()
    return (current if current in days else None), text, None


# order window: orders close WINDOW_MIN minutes after HR sends the menu to staff 
WINDOW_MIN = int(os.getenv("ORDER_WINDOW_MIN", "30"))
REMINDER_BEFORE_MIN = int(os.getenv("REMINDER_BEFORE_MIN", "15"))  # one reminder this long before closing
POPULAR_MIN_ORDERS = int(os.getenv("POPULAR_MIN_ORDERS", "3"))
POPULAR_TOP = 3

def _ts():
    return int(_now().timestamp())


def fmt_time(ts):
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%H:%M")


def format_cutoff(ts):
    day = datetime.fromtimestamp(int(ts), timezone.utc).date().isoformat()
    return f"{format_day(day)} at {fmt_time(ts)}"


def seconds_since(ts):
    return _ts() - int(ts)


def get_close(day=None):
    v = db.get_flag(f"close_at:{day or today()}")
    return int(v) if v else None


def orders_closed(day=None):
    day = day or today()
    cutoff = get_close(day)
    if cutoff is None:
        # Legacy menus and drafts can lack a cutoff. They expire after their lunch date.
        return day < today()
    return _ts() >= cutoff


def _close_note(day=None):
    c = get_close(day)
    if c is None:
        return ""
    cutoff_day = datetime.fromtimestamp(c, timezone.utc).date().isoformat()
    if (day and day != today()) or cutoff_day != today():
        return f"\n\nOrders close {format_cutoff(c)}."
    return f"\n\nOrders close at {fmt_time(c)}."


def mark_broadcast(day=None):
    """HR sent the menu to staff. The first time, start the clock; later sends never move it."""
    day = day or today()
    if db.get_flag(f"broadcast_done:{day}"):
        return get_close(day), False
    now = _ts()
    close = get_close(day)
    if close is None:
        minutes = int(db.get_flag(f"close_minutes:{day}") or WINDOW_MIN)
        close = now + minutes * 60
        db.set_flag(f"close_at:{day}", str(close))
    db.set_flag(f"broadcast_at:{day}", str(now))
    db.set_flag(f"broadcast_done:{day}", "1")
    return close, True


def update_cutoff(day, cutoff):
    db.set_flag(f"close_at:{day}", str(cutoff))
    db.set_flag(f"close_minutes:{day}", "")
    db.set_flag(f"summary_sent:{day}", "")



def extend_orders(minutes, day=None):
    """Reopen / extend orders by `minutes` and let the closing summary be sent again."""
    day = day or today()
    if not db.get_menu(day):
        return "There is no menu for that date yet."
    minutes = int(minutes)
    if minutes < 1:
        return "How many minutes should I add? Use at least 1."
    new_close = max(get_close(day) or 0, _ts()) + minutes * 60
    try:
        when = format_cutoff(new_close)
    except (OverflowError, ValueError, OSError):
        return "I couldn't read that duration. How many minutes should I add?"
    update_cutoff(day, new_close)
    return f"Orders for {format_day(day)} now close {when}."


def greeting(text, admin=False):
    if not re.fullmatch(r"(?:hi+|hello|hey+|good (?:morning|afternoon|evening))[ !.👋]*", text.strip(), re.I):
        return None
    if admin:
        return "Hi! What can I help with for lunch today? You can send me a menu, set a cutoff, or ask about orders."
    return "Hi! How can I help with lunch? You can ask what's on the menu or check your order."


MENU_WORDS = {"menu", "view menu", "hi", "hello", "hey", "todays menu", "today's menu", "what's for lunch", "wagwan wi di lunch",
              "what we dey chop", "wey chow dey"}
SKIP_WORDS = {"none", "not eating", "skip", "no lunch", "ano dey chop", "no lie", "echill chale"}
CUSTOM_ORDER_HELP = ("You can mix items from the menu. Send the items you want in one message, "
                     "using + or ‘and’ between them. HR will confirm your mix with the kitchen.")


def asks_about_custom_orders(text):
    return text.casefold().strip().rstrip(".!?") in {
        "custom order", "custom orders", "how do i place a custom order", "can i mix and match",
    }


def format_menu(items):
    out = []
    for it in items:
        out.append(f"{it['id']}. {it['name']}")
        for opt in it.get("options") or []:
            out.append(f"    ({opt['label']}: {' / '.join(opt['choices'])})")
    return "\n".join(out)


class MenuHasOrders(Exception):
    pass


def set_menu(raw_text, day=None, replace=False):
    day = day or today()
    items = ai.parse_menu(raw_text)
    count = db.save_menu(day, raw_text, items, replace=replace)
    if count:
        raise MenuHasOrders(count)
    return day


def save_hr_menu(phone, raw, hint, conversational=False, recipient=None):
    key = f"hr_menu:{phone}"
    state = json.loads(db.get_flag(key) or "{}")
    if not raw:
        raw = state.get("raw")
        recipient = recipient or state.get("recipient")
    if raw:
        raw = _copied_menu_dishes(raw)
    if not raw or not ai.dish_lines(raw):
        return "Please paste the dishes for this menu."
    if state.get("replace"):
        _clear_replacement(phone, state["replace"])
    day = resolve_lunch_date(hint, _now())
    if day:
        return _save_hr_menu(phone, raw, day, conversational=conversational, recipient=recipient)
    db.set_flag(key, json.dumps({"raw": raw, "recipient": recipient}))
    return ("Which day is this menu for? Use today, tomorrow, a weekday, or a date."
            if not hint else "That date is past or invalid. Which day is this menu for?")


def _save_hr_menu(phone, raw, day, replace=False, conversational=False, recipient=None):
    try:
        set_menu(raw, day, replace=replace)
    except MenuHasOrders as exc:
        db.set_flag(f"confirm_replace:{day}", json.dumps({"phone": phone, "raw": raw, "recipient": recipient}))
        db.set_flag(f"hr_menu:{phone}", json.dumps({"replace": day}))
        count = exc.args[0]
        return (f"This will replace the menu for {format_day(day)} and clear "
                f"{count} {'order' if count == 1 else 'orders'}. Reply Yes to continue or No to cancel.")
    db.set_flag(f"hr_menu:{phone}", "")
    count = len(db.get_menu(day)["items"])
    saved = f"Menu saved for {format_day(day)} ({count} {'dish' if count == 1 else 'dishes'})."
    if conversational:
        db.set_flag(f"hr_state:{phone}", json.dumps({"day": day, "awaiting": "cutoff", "recipient": recipient}))
        if recipient:
            return (f"{saved} When should orders close? "
                    f"Say Send to send it just to {recipient} without setting a cutoff.")
        return (f"{saved} When should orders close? Try 45 minutes, 1 hour, or at 10:45. "
                f"Reply Send to use {WINDOW_MIN} minutes.")
    return f"{saved} Reply Send to message staff and start the {WINDOW_MIN}-minute order window."


def _copied_menu_dishes(raw):
    lines = [
        line.strip() for line in raw.splitlines()
        if line.strip() and not re.match(
            r"^\s*(?:\(protein:|reply with |orders close |popular so far:)", line, re.I
        )
    ]
    return "\n".join(re.sub(r"^\d+\.\s+(?:option\s+\d+:\s*)?", "", line, flags=re.I)
                     for line in lines)


def handle_hr_menu(phone, text, conversational=False):
    """Handle date and replacement follow-ups for a specific HR sender."""
    key = f"hr_menu:{phone}"
    state = json.loads(db.get_flag(key) or "{}")
    head, _, rest = text.strip().partition("\n")
    match = re.fullmatch(r"menu(?:\s+(?:(?:for|on)\s+)?([^:]+?))?\s*(?::(.*))?", head, re.I)
    dated_heading = re.fullmatch(r"(today|tomorrow)['’]?s menu\s*:\s*(.*)", head, re.I)
    if dated_heading:
        hint, first_dish = dated_heading.groups()
        raw = "\n".join((first_dish, rest))
        return save_hr_menu(phone, raw, hint, conversational)
    if match and (":" in head or rest):
        hint, first_dish = match.groups()
        raw = "\n".join((first_dish or "", rest)).strip()
        if not raw:
            return "Paste the dishes after Menu:"
        return save_hr_menu(phone, raw, hint, conversational)
    if "raw" in state:
        if text.strip().lower() == "no":
            db.set_flag(key, "")
            return "Menu setup cancelled."
        day = resolve_lunch_date(date_answer(text), _now())
        if day:
            return _save_hr_menu(phone, state["raw"], day, conversational=conversational,
                                 recipient=state.get("recipient"))
        if not conversational:
            return "Which day is this menu for? Use today, tomorrow, a weekday, or a future date."
    if "replace" in state:
        day = state["replace"]
        answer = text.strip().lower()
        if answer == "no":
            _clear_replacement(phone, day)
            db.set_flag(key, "")
            return "Menu replacement cancelled."
        if answer == "yes":
            pending = json.loads(db.get_flag(f"confirm_replace:{day}") or "{}")
            if pending.get("phone") != phone:
                db.set_flag(key, "")
                return "That replacement request expired. Please send the menu again."
            if day < today():
                _clear_replacement(phone, day)
                db.set_flag(key, "")
                return "That lunch date has passed. Please send the menu with a new date."
            return _save_hr_menu(phone, pending["raw"], day, replace=True, conversational=conversational,
                                 recipient=pending.get("recipient"))
    return None


def _clear_replacement(phone, day):
    key = f"confirm_replace:{day}"
    if json.loads(db.get_flag(key) or "{}").get("phone") == phone:
        db.set_flag(key, "")


def hr_day_command(text):
    return re.fullmatch(
        rf"(send|summary|extend\s+\d+)(?:\s+(?:(?:for|on)\s+)?({DATE_HINT}))?",
        text, re.I,
    )


def _missing(item, choices):
    return [
        o for o in (item.get("options") or [])
        if o.get("required", True) and not choices.get(o["label"])
    ]


def _first_missing(lines, by_id):
    """First line (index, item, missing options) that still needs an answer."""
    for i, ln in enumerate(lines):
        item = by_id.get(ln.get("item_id"))
        if item:
            m = _missing(item, ln.get("choices") or {})
            if m:
                return i, item, m
    return None


def _question(item, missing):
    o = missing[0]
    return f"{item['name']}: which {o['label']}? {' / '.join(o['choices'])}"


def _line_label(ln, by_id):
    item = by_id.get(ln.get("item_id"))
    if not item:
        return ln.get("custom", "").strip()
    name = item["name"]
    choices = ln.get("choices") or {}
    for opt in item.get("options") or []:
        picked = choices.get(opt["label"])
        if not picked:
            continue
        # "fish/grilled chicken" inside the dish name becomes just the chosen one
        pattern = r"\s*/\s*".join(re.escape(c) for c in opt["choices"])
        new_name, n = re.subn(pattern, picked, name, count=1, flags=re.IGNORECASE)
        name = new_name if n else f"{name} + {picked}"
    return name


def _is_custom(ln, by_id):
    return ln.get("item_id") not in by_id


def popular_picks(day, by_id) -> str:
    """Return the most ordered menu choices, without identifying staff."""
    orders = [o for o in db.get_orders(day) if o["status"] == "complete"]
    if len(orders) < POPULAR_MIN_ORDERS:
        return ""
    counts = Counter()
    for order in orders:
        for ln in order["lines"]:
            if not _is_custom(ln, by_id):
                counts[(ln["item_id"], _line_label(ln, by_id))] += 1
    top = sorted(counts, key=lambda k: (-counts[k], k[0], k[1]))[:POPULAR_TOP]
    if not top:
        return ""
    return "Popular so far: " + ", ".join(
        f"{label} ({counts[(item_id, label)]})" for item_id, label in top)


def _match_choice(item, text):
    t = text.strip().lower()
    for o in _missing(item, {}):
        for c in o["choices"]:
            if t == c.lower():
                return {o["label"]: c}
    return None


def _custom_mix(items, text):
    """Recognize a literal list of current menu components from different dishes."""
    parts = re.split(r"\s*(?:[+,&]|\b(?:and|with)\b)\s*", text.strip().rstrip(".!"), flags=re.I)
    keys = [" ".join(part.casefold().split()) for part in parts]
    if len(keys) < 2 or not all(keys) or len(set(keys)) != len(keys):
        return None

    available = {}
    standalone = set()
    requested = set(keys)
    for item in items:
        name = re.sub(r"^option\s+\d+\s*:\s*", "", item["name"], flags=re.I)
        standalone.add(" ".join(name.casefold().split()))
        components = [
            *name.split("+"), *(item.get("includes") or []),
            *(choice for option in item.get("options") or [] for choice in option["choices"]),
        ]
        by_key = {" ".join(part.casefold().split()): part.strip() for part in components}
        if requested <= by_key.keys():
            # A single dish already offers these parts. Use the regular order parser.
            return None
        available.update(by_key)

    if requested <= available.keys() and not requested <= standalone:
        return " + ".join(available[key] for key in keys)
    return None


def is_simple_staff_reply(phone, text, day=None):
    body, hint = split_day(text)
    lower = body.casefold()
    if lower in MENU_WORDS or lower in SKIP_WORDS or lower.isdigit() or asks_about_custom_orders(body):
        return True
    if hint and day is None:
        day = resolve_lunch_date(hint, _now(), allow_past=True)
        if not day:
            return False
    days = [day] if day else open_days()
    for day in days:
        menu = db.get_menu(day)
        if not menu:
            continue
        by_id = {item["id"]: item for item in menu["items"]}
        if any(item["name"].casefold() == lower for item in menu["items"]):
            return True
        if _custom_mix(menu["items"], body):
            return True
        order = db.get_order(day, phone)
        if order and order["status"] == "pending":
            missing = _first_missing(order["lines"], by_id)
            if missing and _match_choice(missing[1], body):
                return True
    return False


def handle_staff_reply(phone, name, text, day=None, parse_order=None):
    body, _ = split_day(text)
    if asks_about_custom_orders(body):
        return CUSTOM_ORDER_HELP
    if day is None:
        day, text, question = resolve_order_day(phone, text)
        if question:
            return question
    dated = day and (day != today() or len(open_days()) > 1)
    date_phrase = f" for {format_day(day)}" if dated else ""
    menu_title = f"Menu{date_phrase}" if dated else "Today's menu"
    menu = db.get_menu(day) if day else None
    if not menu:
        return "No menu has been posted yet. Please check back soon."
    if orders_closed(day):
        cutoff = get_close(day)
        when = f" {format_cutoff(cutoff)}" if cutoff is not None else ""
        return f"Orders{date_phrase} closed{when}. Please speak to HR."

    items = menu["items"]
    by_id = {i["id"]: i for i in items}
    existing = db.get_order(day, phone)
    t = text.strip()
    parsed = None

    # Cheap fast paths so simple replies never need an AI call.
    if t.lower() in MENU_WORDS:
        popular = popular_picks(day, by_id)
        return (f"{menu_title}:\n" + format_menu(items)
                + "\n\nReply with a number or the dish name. Reply NONE if you're not eating."
                + _close_note(day) + ("\n" + popular if popular else ""))
    if t.lower() in SKIP_WORDS:
        db.save_order(day, phone, name, [], "", "skipped")
        return f"Noted, no lunch{date_phrase or ' today'}."
    if t.lower() == "cancel":
        db.delete_order(day, phone)
        return f"Your order{date_phrase} has been cancelled."
    if t.isdecimal() and len(t) <= len(str(len(items))) and int(t) in by_id:
        parsed = {"intent": "order", "notes": "",
                  "lines": [{"item_id": int(t), "choices": {}, "custom": ""}]}
    elif existing and existing["status"] == "pending":
        fm = _first_missing(existing["lines"], by_id)
        if fm:
            i, item, _ = fm
            match = _match_choice(item, t)
            if match:
                lines = [dict(l) for l in existing["lines"]]
                lines[i]["choices"] = {**(lines[i].get("choices") or {}), **match}
                parsed = {"intent": "order", "lines": lines, "notes": existing["notes"]}

    if parsed is None:
        matches = [item for item in items if item["name"].casefold() == t.casefold()]
        if len(matches) == 1:
            parsed = {"intent": "order", "lines": [{"item_id": matches[0]["id"], "choices": {}}]}
    if parsed is None and (mix := _custom_mix(items, t)):
        parsed = {"intent": "order", "lines": [{"item_id": None, "custom": mix}]}
    if parsed is None:
        try:
            parser = ai.parse_order if parse_order is None else parse_order
            parsed = parser(items, existing, t)
        except Exception as exc:
            print("ORDER PARSE ERROR", type(exc).__name__)
            parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}

    intent = parsed.get("intent")
    if intent == "cancel":
        db.delete_order(day, phone)
        return f"Your order{date_phrase} has been cancelled."
    if intent == "menu":
        popular = popular_picks(day, by_id)
        return (f"{menu_title}:\n" + format_menu(items) + "\n\nReply with a number or the dish name."
                + _close_note(day) + ("\n" + popular if popular else ""))

    not_on_menu = parsed.get("not_on_menu") or []
    if not isinstance(not_on_menu, list) or not all(isinstance(part, str) for part in not_on_menu):
        return "I couldn't read that order. Please reply with a menu number."
    if not_on_menu:
        return ("Sorry, " + ", ".join(not_on_menu) + " isn't on today's menu.\n\n"
                + format_menu(items) + "\n\nWhat would you like instead?")

    lines = []
    candidate_lines = parsed.get("lines") or []
    if not isinstance(candidate_lines, list):
        candidate_lines = []
    for ln in candidate_lines:
        if not isinstance(ln, dict):
            lines = []
            break
        item_id = ln.get("item_id")
        custom = ln.get("custom")
        if type(item_id) is int and item_id in by_id:
            item = by_id[item_id]
            options = {opt["label"]: opt["choices"] for opt in item.get("options", [])}
            choices = ln.get("choices", {})
            if isinstance(choices, dict) and all(
                choice in options.get(label, []) for label, choice in choices.items()
            ):
                lines.append(ln)
                continue
        elif item_id is None and isinstance(custom, str) and custom.strip():
            lines.append(ln)
            continue
        lines = []
        break
    if intent != "order" or not lines:
        return f"Sorry, I didn't catch that. {menu_title}:\n" + format_menu(items) + "\n\nReply with a number."

    notes = parsed.get("notes") or ""
    if not isinstance(notes, str):
        return "I couldn't read that order. Please reply with a menu number."
    fm = _first_missing(lines, by_id)
    if fm:
        _, item, missing = fm
        q = _question(item, missing)
        db.save_order(day, phone, name, lines, notes, "pending", q)
        return f"{format_day(day)} — {q}" if dated else q

    db.save_order(day, phone, name, lines, notes, "complete")
    what = "; ".join(_line_label(l, by_id) for l in lines)
    msg = f"Order saved{date_phrase}: {what}"
    if notes:
        msg += f" ({notes})"
    if any(_is_custom(l, by_id) for l in lines):
        msg += "\n(This is a custom mix, so HR will confirm it with the kitchen.)"
    return msg + "\nTo change it, just send a new choice."


def build_summary(day=None):
    day = day or today()
    menu = db.get_menu(day)
    if not menu:
        return "No menu was posted for this day."
    by_id = {i["id"]: i for i in menu["items"]}
    orders = db.get_orders(day)
    done = [o for o in orders if o["status"] == "complete"]
    skipped = [o for o in orders if o["status"] == "skipped"]
    pending = [o for o in orders if o["status"] == "pending"]

    standard, custom = Counter(), Counter()
    for o in done:
        for ln in o["lines"]:
            (custom if _is_custom(ln, by_id) else standard)[_line_label(ln, by_id)] += 1
    meals = sum(standard.values()) + sum(custom.values())

    title = format_day(day)
    people = f"{len(done)} person" if len(done) == 1 else f"{len(done)} people"
    lines = [f"Lunch orders – {title}: {people}, {meals} meal(s)", ""]
    for label, n in sorted(standard.items(), key=lambda x: -x[1]):
        lines.append(f"• {label}: {n}")
    if custom:
        lines += ["", "Custom mixes (confirm with the cook):"]
        for label, n in sorted(custom.items(), key=lambda x: -x[1]):
            lines.append(f"• {label}: {n}")

    lines += ["", "By person:"]
    for o in sorted(done, key=lambda o: (o["name"] or "").lower()):
        what = "; ".join(_line_label(l, by_id) for l in o["lines"])
        note = f" ({o['notes']})" if o["notes"] else ""
        lines.append(f"- {o['name'] or o['phone']}: {what}{note}")

    if pending:
        lines += ["", "Incomplete (still need an answer):"]
        lines += [f"- {o['name'] or o['phone']}: {o['question']}" for o in pending]
    if skipped:
        lines += ["", "Not eating: " + ", ".join(sorted(o["name"] or o["phone"] for o in skipped))]
    ordered = {o["phone"] for o in orders}
    silent = [s["name"] for s in db.get_staff() if s["phone"] not in ordered]
    if silent:
        lines += ["", "No reply yet: " + ", ".join(sorted(silent))]
    return "\n".join(lines)


def staff_command(text):
    """HR staff-list commands. Returns a reply, or None if the text is not one of them."""
    t = text.strip()
    low = t.lower()
    if low == "staff":
        rows = sorted(db.get_staff(), key=lambda s: (s["name"] or "").lower())
        if not rows:
            return "No staff yet. Add someone like this:\nAdd Ama 0241234567"
        return f"{len(rows)} staff:\n" + "\n".join(f"- {s['name']} ({s['phone']})" for s in rows)
    if low.startswith("add "):
        m = re.match(r"^(.*?)[\s:,]+(\+?\d[\d\s\-()]{7,})$", t[4:].strip())
        phone = normalize_phone(m.group(2)) if m else ""
        name = m.group(1).strip() if m else ""
        if not name or not (11 <= len(phone) <= 15):
            return "Use: Add Ama 0241234567 (name, then phone number)"
        db.upsert_staff(phone, name)
        return f"Added {name} ({phone})."
    if low.startswith("remove "):
        target = t[7:].strip()
        found = db.find_staff(target)
        if not found and normalize_phone(target):
            found = db.find_staff(normalize_phone(target))
        if not found:
            return f"I couldn't find '{target}'. Send 'Staff' to see the list."
        if len(found) > 1:
            return "More than one match, please use the phone number:\n" + "\n".join(
                f"- {s['name']} ({s['phone']})" for s in found)
        db.remove_staff(found[0]["phone"])
        return f"Removed {found[0]['name']} ({found[0]['phone']})."
    return None


def all_replied(day=None, exclude=()):
    """True when every staff member (except `exclude`, e.g. HR) has a finished order or said NONE."""
    day = day or today()
    staff = [s for s in db.get_staff() if s["phone"] not in exclude]
    if not staff or not db.get_menu(day):
        return False
    done = {o["phone"] for o in db.get_orders(day) if o["status"] in ("complete", "skipped")}
    return all(s["phone"] in done for s in staff)


def is_hr_command(text):
    """True only for exact HR commands, so HR can also order lunch like anyone else."""
    t = text.strip()
    low = t.lower()
    lines = [l for l in low.splitlines() if l.strip()]
    first = lines[0].strip() if lines else ""
    if first.startswith("menu:") or (first == "menu" and len(lines) > 1):
        return True
    if low in ("send", "summary", "staff"):
        return True
    if re.match(r"^extend\s+\d{1,3}$", low):
        return True
    if re.match(r"^add\s+.+?[\s:,]+\+?\d[\d\s\-()]{7,}$", low):
        return True
    if low.startswith("remove "):
        target = t[7:].strip()
        return bool(db.find_staff(target) or (normalize_phone(target) and db.find_staff(normalize_phone(target))))
    return False

def outstanding_staff(day=None):
    """Staff with no finished order and no NONE reply (includes people with a pending question)."""
    day = day or today()
    done = {o["phone"] for o in db.get_orders(day) if o["status"] in ("complete", "skipped")}
    return [s for s in db.get_staff() if s["phone"] not in done]
 
 
def reminder_due(day=None):
    """True once per day: HR has sent the menu, and closing is within REMINDER_BEFORE_MIN minutes."""
    day = day or today()
    close = get_close(day)
    if not close or not db.get_menu(day):
        return False
    if not db.get_flag(f"broadcast_done:{day}") or db.get_flag(f"reminder_sent:{day}"):
        return False
    sent_at = db.get_flag(f"broadcast_at:{day}")
    if sent_at and _ts() - int(sent_at) < 300:  # never remind within 5 minutes of the prompt itself
        return False
    left = close - _ts()
    return 0 < left <= REMINDER_BEFORE_MIN * 60
