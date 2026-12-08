import asyncio
import csv
import hashlib
import hmac
import json
import os
import re
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool

load_dotenv()

import db  # noqa: E402
import logic  # noqa: E402
import hr  # noqa: E402
import staff  # noqa: E402
import wa  # noqa: E402

VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "")
APP_SECRET = os.getenv("APP_SECRET", "")          # only if the provider signs webhooks Meta-style
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")  # add ?secret=... to the callback URL
HR_NUMBERS = {wa.normalize_phone(n) for n in os.getenv("HR_NUMBERS", "").split(",") if n.strip()}
TEMPLATE_ID = os.getenv("TEMPLATE_ID", "")        
CONVERSATIONAL = os.getenv("CONVERSATIONAL", "1") == "1"
DEBUG = os.getenv("DEBUG_WEBHOOK", "1") == "1"    

app = FastAPI()
db.init()
_seen_ids = set()  # providers retry webhooks; don't process the same message twice


def load_staff_csv():
    path = next((p for p in ("staff.csv", "/etc/secrets/staff.csv") if os.path.exists(p)), None)
    if not path:
        return 0
    n = 0
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            phone = wa.normalize_phone(row.get("phone"))
            if phone:
                db.upsert_staff(phone, (row.get("name") or "").strip())
                n += 1
    return n


def valid_signature(raw_body: bytes, header: Optional[str]) -> bool:
    if not APP_SECRET:
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.split("=", 1)[1])


def _text_of(msg):
    t = msg.get("type")
    if t == "text":
        return (msg.get("text") or {}).get("body")
    if t == "button":  # tap on a template quick-reply button
        b = msg.get("button") or {}
        return b.get("text") or b.get("payload")
    if t == "interactive":
        i = msg.get("interactive") or {}
        r = i.get("button_reply") or i.get("list_reply") or {}
        return r.get("title") or r.get("id")
    return None


def extract_messages(data):
    """Reads Meta-style webhook payloads (what WhatsApp providers usually forward)."""
    out = []
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name") for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                sender = msg.get("from", "")
                out.append((msg.get("id", ""), sender, names.get(sender), _text_of(msg)))
    return out


async def _deliver_menu_prompt(day, phone, name):
    result = await wa.send_template(phone, TEMPLATE_ID, [name or "there"])
    status = getattr(result, "status_code", None)
    if isinstance(status, int) and not 200 <= status < 300:
        return False
    await run_in_threadpool(db.set_flag, f"menu_recipient:{day}:{phone}", name or "")
    return True


async def _update_cutoff_and_notify(day, update, *args, **kwargs):
    before = await run_in_threadpool(logic.get_close, day)
    reply = await run_in_threadpool(update, *args, **kwargs)
    after = await run_in_threadpool(logic.get_close, day)
    if after is None or (before is not None and after <= before):
        return reply
    if await run_in_threadpool(db.get_flag, f"broadcast_paused:{day}"):
        return reply + " Menu notifications are paused."
    recipients = await run_in_threadpool(db.menu_recipients, day)
    if not recipients and await run_in_threadpool(db.get_flag, f"broadcast_done:{day}"):
        recipients = await run_in_threadpool(db.get_staff)
    if not recipients:
        if await run_in_threadpool(db.get_flag, f"targeted_sent:{day}"):
            return reply + " This older targeted send has no saved recipient list. Tell me who should get the prompt."
        return reply
    orders = await run_in_threadpool(db.get_orders, day)
    finished = {order["phone"] for order in orders if order["status"] in {"complete", "skipped"}}
    recipients = [person for person in recipients if person["phone"] not in finished]
    if not recipients:
        return reply + " Everyone who received the menu already ordered or said they’re skipping."
    if not TEMPLATE_ID:
        return reply + " I couldn’t resend the menu prompt because the WhatsApp template is missing."
    sent = 0
    for person in recipients:
        if await run_in_threadpool(db.get_flag, f"broadcast_paused:{day}"):
            return reply + f" I resent the menu prompt to {sent} before notifications were paused."
        try:
            sent += await _deliver_menu_prompt(day, person["phone"], person["name"])
        except Exception as exc:
            print("EXTENSION PROMPT ERROR", type(exc).__name__)
    failed = len(recipients) - sent
    note = f" I resent the menu prompt to {sent}." if sent else ""
    if failed:
        note += f" WhatsApp delivery could not be confirmed for {failed}."
    return reply + note


async def broadcast_menu_prompt(day) -> str:
    if not await run_in_threadpool(db.get_menu, day):
        return "Save a menu first (Menu: ...), then reply Send."
    if not TEMPLATE_ID:
        return "The broadcast template isn't set up yet (TEMPLATE_ID). Staff can still text 'menu' to the bot."
    staff = await run_in_threadpool(db.get_staff)
    if not staff:
        return "No staff loaded yet. Add people with: Add Tutu 0241234567"
    await run_in_threadpool(db.set_flag, f"broadcast_paused:{day}", "")
    for s in staff:
        if await run_in_threadpool(db.get_flag, f"broadcast_paused:{day}"):
            return "I stopped sending the menu. Messages already sent are still delivered."
        await _deliver_menu_prompt(day, s["phone"], s["name"])
        await asyncio.sleep(0.2)
    if await run_in_threadpool(db.get_flag, f"broadcast_paused:{day}"):
        return "I stopped sending the menu. Messages already sent are still delivered."
    planned_minutes = await run_in_threadpool(db.get_flag, f"close_minutes:{day}")
    preset_cutoff = await run_in_threadpool(logic.get_close, day)
    close, first = await run_in_threadpool(logic.mark_broadcast, day)
    when = logic.format_cutoff(close)
    label = logic.format_day(day)
    if first:
        duration = f" ({planned_minutes or logic.WINDOW_MIN} minutes after Send)" if preset_cutoff is None else ""
        return f"Menu for {label} sent to {len(staff)} staff. Orders close {when}{duration}."
    return f"Menu for {label} re-sent to {len(staff)} staff. Orders still close {when}."


async def send_menu_to_one(day, recipient, admin_phone=""):
    if not TEMPLATE_ID:
        return "The WhatsApp menu template isn't configured yet."
    if logic.orders_closed(day):
        return f"Orders for {logic.format_day(day)} are closed. Reopen them before sending the menu."
    entries = hr.recipient_entries(recipient)
    people, unresolved = await run_in_threadpool(hr.resolve_recipients, entries)
    if not entries:
        return hr.SINGLE_SEND_HELP
    if unresolved:
        index, matches = unresolved[0]
        pending = await run_in_threadpool(hr.state, admin_phone)
        await run_in_threadpool(hr.set_state, admin_phone, {
            **pending, "recipient_request": {"day": day, "entries": entries, "index": index,
                                               "asked_at": logic._ts()},
        })
        if matches:
            return f"Which {entries[index]} did you mean: {' or '.join(matches)}?"
        return f"I couldn’t find {entries[index]}. What’s their WhatsApp number or full staff name?"
    pending = await run_in_threadpool(hr.state, admin_phone)
    if pending.pop("recipient_request", None):
        await run_in_threadpool(hr.set_state, admin_phone, pending)
    sent, failed = [], []
    for phone, name in people.items():
        try:
            delivered = await _deliver_menu_prompt(day, phone, name if name != phone else "")
            (sent if delivered else failed).append(name)
        except Exception:
            failed.append(name)
    failure = f" WhatsApp delivery could not be confirmed for {', '.join(failed)}." if failed else ""
    if not sent:
        return failure.strip()
    if not failed:
        current = await run_in_threadpool(hr.state, admin_phone)
        if current.get("day") == day and current.get("recipient"):
            current.pop("recipient")
            await run_in_threadpool(hr.set_state, admin_phone, current)
    await run_in_threadpool(db.set_flag, f"targeted_sent:{day}", "1")
    cutoff = await run_in_threadpool(logic.get_close, day)
    minutes = await run_in_threadpool(db.get_flag, f"close_minutes:{day}")
    if cutoff is None and minutes:
        cutoff = logic._ts() + int(minutes) * 60
        await run_in_threadpool(logic.update_cutoff, day, cutoff)
    note = f" Orders close {logic.format_cutoff(cutoff)}." if cutoff is not None else " No cutoff has been set."
    return f"I sent the menu prompt for {logic.format_day(day)} to {', '.join(sent)} only." + note + failure


async def pause_menu_sends(phone, day=None):
    days = [day] if day else await run_in_threadpool(logic.open_days)
    pending = await run_in_threadpool(hr.state, phone)
    if pending.get("recipient_request") or pending.get("recipient") or pending.get("awaiting_recipient") or pending.get("request", [None])[0] in {"send_one", "send_menu"}:
        pending.pop("request", None)
        pending.pop("asked_at", None)
        pending.pop("awaiting_recipient", None)
        pending.pop("recipient", None)
        pending.pop("recipient_request", None)
        await run_in_threadpool(hr.set_state, phone, pending)
    for value in days:
        await run_in_threadpool(db.set_flag, f"broadcast_paused:{value}", "1")
    if not days:
        return "Okay, I won't send anything. There’s no open menu broadcast to pause."
    return "Okay, I paused staff-wide sends and reminders for the menu. Lunch orders are unchanged."


def _digest(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


async def maybe_send_early_summary(day):
    """As soon as everyone on the staff list has replied (before closing), send HR the summary once."""
    key = f"early_sent:{day}"
    if await run_in_threadpool(logic.orders_closed, day) or await run_in_threadpool(db.get_flag, key):
        return
    if not await run_in_threadpool(logic.all_replied, day):
        return
    text = await run_in_threadpool(logic.build_summary, day)
    if not await run_in_threadpool(db.claim_flag, key, _digest(text)):
        return
    close = await run_in_threadpool(logic.get_close, day)
    until = f" until {logic.format_cutoff(close)}" if close else ""
    for hr in HR_NUMBERS:
        await wa.send_text(hr, "Everyone has replied. Here is the summary:\n\n" + text
                           + f"\n\n(Staff can still change orders{until}.)")


async def handle_hr(text: str, phone: str = ""):
    """Return None when HR is placing an order through the staff flow."""
    greeting = logic.greeting(text, admin=True)
    if greeting:
        if CONVERSATIONAL:
            await run_in_threadpool(hr.remember, phone, text, greeting)
        return greeting
    body, _ = logic.split_day(text)
    words = re.sub(r"[^\w ]", "", body.casefold())
    if words in {re.sub(r"[^\w ]", "", phrase) for phrase in staff.QUESTIONS["closing_time"]}:
        return await run_in_threadpool(staff.handle_reply, phone, "", text)
    if hr.asks_for_staff_list(text):
        reply = await run_in_threadpool(logic.staff_command, "Staff")
        if CONVERSATIONAL:
            await run_in_threadpool(hr.remember, phone, text, reply)
        return reply
    if not CONVERSATIONAL:
        if _broadcast_stop(text):
            return await pause_menu_sends(phone)
        if _restricted_audience(text):
            return "I can help send to one person when conversational mode is enabled."
        return await _handle_hr_command(text, phone)
    reply = await _handle_conversational_hr(text.strip(), phone)
    await run_in_threadpool(hr.remember, phone, text, reply)
    return reply


async def _send_hr_menu(day, phone, conversational):
    if conversational:
        pending = await run_in_threadpool(hr.state, phone)
        if pending.get("day") == day and pending.get("recipient"):
            return await send_menu_to_one(day, pending["recipient"], phone)
    reply = await broadcast_menu_prompt(day)
    if conversational and await run_in_threadpool(db.get_flag, f"broadcast_done:{day}"):
        pending = await run_in_threadpool(hr.state, phone)
        if pending.get("day") == day and pending.get("awaiting") == "cutoff":
            await run_in_threadpool(hr.set_state, phone, {"day": day})
    return reply


async def _handle_hr_command(text, phone, conversational=False):
    text = text.strip()
    shortcut = re.sub(r"^(?:send|show)(?: me)? (?:the )?summary\b", "summary", text, flags=re.I)
    if re.fullmatch(r"(?:please )?send (?:the )?menu[.!]?", shortcut, re.I):
        shortcut = "send"
    command = await run_in_threadpool(logic.hr_day_command, shortcut)
    if command:
        action, hint = command.groups()
        if action.lower() == "send":
            draft = await run_in_threadpool(db.get_flag, f"hr_menu:{phone}")
            draft = json.loads(draft or "{}")
            if draft.get("needs_recipient"):
                return "I have the new dishes. Who should get this menu?"
            if draft.get("raw"):
                return "Which day is the new menu for? I’ll use those dishes for this send."
        day = await run_in_threadpool(logic.latest_menu_day)
        if conversational and action.lower() == "send" and not hint:
            pending = await run_in_threadpool(hr.state, phone)
            if pending.get("recipient"):
                day = pending.get("day")
            elif "recipient" in pending and pending.get("awaiting") == "cutoff":
                day = pending.get("day") or day
        if hint:
            day = logic.resolve_lunch_date(hint, logic._now(), allow_past=True)
            if not day:
                return "Which lunch date did you mean? Use today, tomorrow, a weekday, or a future date."
        if not day:
            return "Save a menu first."
        action = action.lower()
        if action == "summary":
            return await run_in_threadpool(logic.build_summary, day)
        if action == "send":
            return await _send_hr_menu(day, phone, conversational)
        return await _update_cutoff_and_notify(day, logic.extend_orders, int(action.split()[1]), day)

    if conversational and text.lower().startswith("remove ") and await run_in_threadpool(logic.is_hr_command, text):
        return await run_in_threadpool(hr.request_removal, phone, text[7:].strip())
    if await run_in_threadpool(logic.is_hr_command, text) and not text.lower().startswith("menu"):
        return await run_in_threadpool(logic.staff_command, text)
    return await run_in_threadpool(logic.handle_hr_menu, phone, text, conversational)


def _broadcast_stop(text):
    text = text.casefold().replace("’", "'")
    return bool(re.search(r"\b(?:don't|do not|stop|cancel)\s+(?:send(?:ing)?|broadcast(?:ing)?|(?:the )?menu (?:send|broadcast))\b", text)
                or re.search(r"\bcancel\b.*\b(?:send|broadcast)\b", text))


def _restricted_audience(text):
    if not re.search(r"\b(?:send|forward|share|broadcast|deliver)\b", text, re.I):
        return False
    if re.search(r"\b(?:only|just|one person|single recipient)\b|\d{7,}", text, re.I):
        return True
    target = re.search(r"\bto\s+(.+)", text, re.I)
    return bool(target and not re.match(
        r"(?:all|everyone|everybody|staff|the staff|the team)\b", target[1], re.I
    ))


async def _staff_lookup(name):
    matches = await run_in_threadpool(hr.find_recipient, name)
    if not matches:
        return f"I couldn’t find {name} on the staff list."
    names = ", ".join(person["name"] for person in matches)
    return f"Yes, {names} {'is' if len(matches) == 1 else 'are'} on the staff list."


async def _hold_menu_delivery(text, phone):
    """Bind newly supplied dishes to their delivery request before selecting any existing menu."""
    heading = re.search(
        rf"\b(?:(today|tomorrow)['’]s\s+)?(?:menu|dishes)(?:\s+(?:for|on)\s+({logic.DATE_HINT}))?\s*:",
        text, re.I,
    )
    if not heading:
        return None
    request = text[:heading.start()].strip(" \t\n-–—:,.!?")
    if not re.search(r"\b(?:send|forward|share|deliver|broadcast)\b", request, re.I):
        return None
    dishes = text[heading.end():].strip()
    if not dishes:
        return "Please paste the dishes for the new menu."
    hint = heading[1] or heading[2]
    request, request_day = logic.split_day(request)
    hint = hint or request_day
    target = re.search(r"\b(?:to|with)\s+(.+?)\s*(?:\bonly)?$", request, re.I)
    recipient = target[1].strip(" .,!?") if target else ""
    recipient = re.sub(r"^only\s+|\s+only$", "", recipient, flags=re.I)
    if re.fullmatch(r"(?:just\s+)?(?:one person|a single person|a few people|some people)", recipient, re.I):
        recipient = ""
    if (not recipient and not _restricted_audience(request)) or recipient.casefold() in {"all", "everyone", "everybody", "staff", "the staff", "the team", "all staff"}:
        return await run_in_threadpool(logic.save_hr_menu, phone, dishes, hint, True)
    entries, unresolved = [], []
    if recipient:
        entries = hr.recipient_entries(recipient)
        _, unresolved = await run_in_threadpool(hr.resolve_recipients, entries)
        if entries and not unresolved:
            return await run_in_threadpool(logic.save_hr_menu, phone, dishes, hint, True, recipient)
    await run_in_threadpool(
        db.set_flag, f"hr_menu:{phone}",
        json.dumps({"raw": dishes, "needs_recipient": True, "date_hint": hint,
                    "entries": entries, "recipient_index": unresolved[0][0] if unresolved else None}),
    )
    if recipient:
        matches = await run_in_threadpool(hr.find_recipient, recipient)
        if matches:
            names = " or ".join(person["name"] for person in matches)
            return f"I have the new dishes. Did you mean {names}?"
        return f"I have the new dishes, but couldn’t find {recipient}. What’s their WhatsApp number?"
    return "I have the new dishes. Who should get this menu? A staff name or WhatsApp number works."


async def _handle_conversational_hr(text, phone):
    lower = text.lower()
    if _broadcast_stop(text):
        _, hint = logic.split_day(text)
        day = await run_in_threadpool(hr.target_day, phone, hint) if hint else None
        return await pause_menu_sends(phone, day)
    if lower in {"yes", "no"}:
        # A menu replacement uses its own Phase 1 confirmation.
        reply = await run_in_threadpool(logic.handle_hr_menu, phone, text, True)
        if reply is not None:
            return reply
        reply, closed_day = await run_in_threadpool(hr.confirm, phone, lower)
        if closed_day:
            await maybe_send_cutoff_summary(closed_day)
        return reply or "There's no change waiting for confirmation."

    if await run_in_threadpool(hr.waiting_for_confirmation, phone):
        return "Please reply Yes or No to confirm the pending change first."

    combined = await _hold_menu_delivery(text, phone)
    if combined is not None:
        return combined
    draft = json.loads(await run_in_threadpool(db.get_flag, f"hr_menu:{phone}") or "{}")
    if draft.get("needs_recipient") and lower != "no":
        date = logic.date_answer(text)
        if date:
            await run_in_threadpool(db.set_flag, f"hr_menu:{phone}", json.dumps({**draft, "date_hint": date}))
        else:
            entries = hr.recipient_entries(text)
            _, unresolved = await run_in_threadpool(hr.resolve_recipients, entries)
            if entries and not unresolved:
                if len(entries) == 1 and draft.get("recipient_index") is not None:
                    entries = list(draft["entries"])
                    entries[draft["recipient_index"]] = text
                _, unresolved = await run_in_threadpool(hr.resolve_recipients, entries)
                if not unresolved:
                    return await run_in_threadpool(
                        logic.save_hr_menu, phone, draft["raw"], draft.get("date_hint"),
                        True, ", ".join(entries)
                    )
                await run_in_threadpool(db.set_flag, f"hr_menu:{phone}", json.dumps({
                    **draft, "entries": entries, "recipient_index": unresolved[0][0],
                }))
                return f"Who did you mean by {entries[unresolved[0][0]]}?"
        return "I have the new dishes. Who should get this menu? A staff name or WhatsApp number works."
    known = await _handle_hr_command(text, phone, conversational=True)
    if known is not None:
        return known
    pending = await run_in_threadpool(hr.state, phone)
    repair = pending.get("recipient_request")
    if repair and logic.seconds_since(repair["asked_at"]) >= 86400:
        repair = None
    lookup = re.fullmatch(r"(?:is (.+?) on|(.+?) is on) the staff list[?.!]?", text, re.I)
    if lookup and (lookup[1] or lookup[2]).casefold() != "who":
        return await _staff_lookup(lookup[1] or lookup[2])
    entries = hr.recipient_entries(text)
    _, unknown = await run_in_threadpool(hr.resolve_recipients, entries)
    recipient_reply = bool(entries and not unknown and (
        repair or (pending.get("awaiting_recipient") is not None
                   and logic.seconds_since(pending["awaiting_recipient"]) < 86400)
    ))
    if repair and recipient_reply:
        if len(entries) == 1:
            entries = list(repair["entries"])
            entries[repair["index"]] = text
        return await send_menu_to_one(repair["day"], ", ".join(entries), phone)
    if not recipient_reply and await run_in_threadpool(logic.is_simple_staff_reply, phone, text):
        return None

    draft = json.loads(await run_in_threadpool(db.get_flag, f"hr_menu:{phone}") or "{}")
    if draft.get("recipient") and (
        recipient_reply or text.casefold() == draft["recipient"].casefold()
    ):
        return "I have the recipient and the new dishes. Which day is this menu for?"

    date_reply = logic.date_answer(text)
    explicit_cutoff = re.match(
        r"^(?:please\s+)?(?:set|change|move|make)\s+(?:the\s+)?(?:cut[\s-]*off|closing time)\b",
        text, re.I,
    )
    cutoff_reply = hr.cutoff_answer(text) if pending.get("awaiting") == "cutoff" or explicit_cutoff else None
    if cutoff_reply:
        action, args = "set_close", cutoff_reply
        if pending.get("day"):
            args["day"] = pending["day"]
    elif recipient_reply:
        action, args = "send_one", {"recipient": text}
    elif date_reply and pending.get("request") and logic.seconds_since(pending["asked_at"]) < 86400:
        action, args = pending["request"]
        args = {**args, "day": date_reply}
    else:
        direct = re.fullmatch(r"(?:send|forward|share)(?: (?:the )?menu)?(?: only)? (?:to|with) (?:only )?(.+)", text, re.I)
        if direct and _restricted_audience(text) and any(
            re.fullmatch(r"\+?\d[\d ().-]*", entry) or hr.find_recipient(entry)
            for entry in hr.recipient_entries(direct[1])
        ):
            action, args = "send_one", {"recipient": re.sub(r"\s+only$", "", direct[1], flags=re.I)}
        else:
            action, args = await run_in_threadpool(hr.interpret, phone, text)
    if action == "send_one_info" or (_restricted_audience(text) and action in {None, "send_menu", "order"}):
        await run_in_threadpool(hr.set_state, phone, {**pending, "awaiting_recipient": logic._ts()})
        return hr.SINGLE_SEND_HELP
    if action == "chat":
        return hr.redact(args["reply"][:400])
    if action == "stop_sending":
        hint = args.get("day")
        day = await run_in_threadpool(hr.target_day, phone, hint) if hint else None
        return await pause_menu_sends(phone, day)
    if action is None:
        return hr.HELP
    if action == "order":
        return None
    if action == "clarify":
        return hr.redact(args["question"])
    if action == "other":
        return "I can help with lunch menus, orders, closing times, and staff."
    if action == "send_one" and args.get("menu_text"):
        return await run_in_threadpool(
            logic.save_hr_menu, phone, args["menu_text"], args.get("day"), True, args["recipient"]
        )
    if action in {"send_one", "send_menu"} and draft.get("raw"):
        return "Which day is the new menu for? I’ll use those dishes for this send."
    if action == "save_menu":
        return await run_in_threadpool(
            logic.save_hr_menu, phone, args.get("menu_text"), args.get("date_hint"), True
        )
    if action == "staff_lookup":
        return await _staff_lookup(args["name"])
    if action == "list_staff":
        return await run_in_threadpool(logic.staff_command, "Staff")
    if action == "add_staff":
        if any(char in args["name"] for char in "\r\n") or not re.fullmatch(
            r"\+?\d[\d .()-]*", args["phone"]
        ):
            return "What is the staff member's name and phone number?"
        return await run_in_threadpool(logic.staff_command, f"Add {args['name']} {args['phone']}")
    if action == "remove_staff":
        return await run_in_threadpool(hr.request_removal, phone, args["target"])

    day = await run_in_threadpool(hr.target_day, phone, args.pop("day", None))
    if not day:
        available = await run_in_threadpool(logic.open_days)
        if not available:
            return "There is no open menu. Send me the dishes and tell me which lunch date they're for."
        await run_in_threadpool(hr.set_state, phone, {**pending, "request": [action, args], "asked_at": logic._ts()})
        options = " or ".join(logic.format_day(value) for value in reversed(available))
        return f"Which lunch date did you mean? {options}."
    if not await run_in_threadpool(db.get_menu, day):
        return f"No menu is saved for {logic.format_day(day)}. Please send the dishes first."
    followup = {"day": day}
    if pending.get("day") == day and pending.get("recipient"):
        followup["recipient"] = pending["recipient"]
    if action != "closing_time":
        await run_in_threadpool(hr.set_state, phone, followup)
    if action == "closing_time":
        return await run_in_threadpool(staff.answer, phone, day, "closing_time")
    if action == "send_one":
        return await send_menu_to_one(day, args["recipient"], phone)
    if action == "send_menu":
        return await _send_hr_menu(day, phone, True)
    if action == "summary":
        return await run_in_threadpool(logic.build_summary, day)
    if action == "extend":
        return await _update_cutoff_and_notify(day, logic.extend_orders, args["minutes"], day)
    if action == "close_now":
        return await run_in_threadpool(hr.cutoff_confirmation, phone, day)
    return await _update_cutoff_and_notify(day, hr.set_cutoff, phone, day, **args)


@app.get("/webhook")
async def verify(
    mode: Optional[str] = Query(None, alias="hub.mode"),
    token: Optional[str] = Query(None, alias="hub.verify_token"),
    challenge: Optional[str] = Query(None, alias="hub.challenge"),
):
    """Meta-style verification handshake (kept in case the provider uses it)."""
    if mode == "subscribe" and VERIFY_TOKEN and token == VERIFY_TOKEN and challenge:
        return Response(content=challenge, media_type="text/plain")
    raise HTTPException(status_code=403, detail="Verification failed")


@app.post("/webhook")
async def receive(request: Request, secret: Optional[str] = Query(None)):
    if WEBHOOK_SECRET and secret != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Bad secret")
    raw = await request.body()
    if not valid_signature(raw, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(status_code=403, detail="Bad signature")
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        return {"status": "ignored"}
    messages = extract_messages(data)
    if DEBUG:
        print("WEBHOOK messages:", len(messages))

    for msg_id, sender, profile_name, text in messages:
        if msg_id and msg_id in _seen_ids:
            continue
        _seen_ids.add(msg_id)
        ordering = False
        sender = wa.normalize_phone(sender)
        if not text:
            try:
                await wa.send_text(sender, "Sorry, I can only read text messages. Please type your order.")
            except Exception as exc:
                print("REPLY ERROR", type(exc).__name__)
            continue
        try:
            if sender in HR_NUMBERS:
                reply = await handle_hr(text, sender)
            elif hr.asks_for_staff_list(text):
                reply = "Only HR can view the staff list. I can help with your lunch order."
            else:
                reply = None
            if reply is None:
                ordering = True  # HR can order lunch too: anything that is not an exact command
                if sender not in HR_NUMBERS:
                    await run_in_threadpool(db.ensure_staff, sender, profile_name or sender)
                name = await run_in_threadpool(db.staff_name, sender) or profile_name or sender
                handler = staff.handle_reply if CONVERSATIONAL else logic.handle_staff_reply
                reply = logic.greeting(text) or await run_in_threadpool(handler, sender, name, text)
        except Exception as e:  # never let one bad message crash the webhook
            print("ERROR", repr(e))
            reply = "Erm, something went wrong on my side. Please try again or tell HR."
        try:
            await wa.send_text(sender, reply)
        except Exception as exc:
            print("REPLY ERROR", type(exc).__name__)
        if ordering:
            try:
                for day in await run_in_threadpool(logic.active_days):
                    await maybe_send_early_summary(day)
            except Exception as e:
                print("EARLY SUMMARY ERROR", repr(e))

    return {"status": "ok"}  # always answer 200 quickly or the provider retries

async def maybe_send_reminders(day):
    """Once per day, shortly before closing, resend the menu prompt to staff who haven't ordered."""
    if not TEMPLATE_ID or await run_in_threadpool(db.get_flag, f"broadcast_paused:{day}"):
        return
    if not await run_in_threadpool(logic.reminder_due, day):
        return
    if not await run_in_threadpool(db.claim_flag, f"reminder_sent:{day}", "1"):
        return
    todo = await run_in_threadpool(logic.outstanding_staff, day)
    for s in todo:
        if await run_in_threadpool(db.get_flag, f"broadcast_paused:{day}"):
            return
        await wa.send_template(s["phone"], TEMPLATE_ID, [s["name"] or "there"])
        await asyncio.sleep(0.2)
    if todo:
        close = await run_in_threadpool(logic.get_close, day)
        names = ", ".join(sorted(s["name"] or s["phone"] for s in todo))
        for hr in HR_NUMBERS:
            await wa.send_text(hr, f"Reminder sent to {len(todo)} staff who haven't ordered or declined yet: {names}. "
                                   f"Orders for {logic.format_day(day)} close {logic.format_cutoff(close)}.")

async def maybe_send_cutoff_summary(day):
    """When orders close, push the summary to HR (once per closing time)."""
    key = f"summary_sent:{day}"
    close = await run_in_threadpool(logic.get_close, day)
    if not close or logic.seconds_since(close) < 0:
        return
    if await run_in_threadpool(db.get_flag, key) or not await run_in_threadpool(db.get_menu, day):
        return
    if not await run_in_threadpool(db.claim_flag, key, "1"):
        return
    text = await run_in_threadpool(logic.build_summary, day)
    early = await run_in_threadpool(db.get_flag, f"early_sent:{day}")
    when = logic.format_cutoff(close)
    label = logic.format_day(day)
    if early and early == _digest(text):
        text = f"Orders for {label} closed {when}. No changes since the earlier summary, so that one is final."
    elif early:
        text = f"Orders for {label} closed {when}. FINAL summary (some orders changed since the earlier one):\n\n" + text
    else:
        text = f"Orders for {label} closed {when}. Final summary:\n\n" + text
    for hr in HR_NUMBERS:
        await wa.send_text(hr, text)


async def summary_scheduler():
    while True:
        await asyncio.sleep(30)
        try:
            for day in await run_in_threadpool(logic.active_days):
                await maybe_send_early_summary(day)
                await maybe_send_reminders(day)
                await maybe_send_cutoff_summary(day)
        except Exception as e:
            print("SCHEDULER ERROR", repr(e))


@app.on_event("startup")
async def startup():
    if db.count_staff() == 0:  # first run only; after that HR manages the list by text
        print("Staff imported from staff.csv:", load_staff_csv())
    print("Storage:", "Postgres" if db.PG else "SQLite file", "| staff:", db.count_staff())
    asyncio.create_task(summary_scheduler())


@app.get("/")
async def health():
    return {"ok": True}
