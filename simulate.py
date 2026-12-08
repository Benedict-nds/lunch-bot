"""Run the lunch bot locally. Type /help for the available commands."""
import asyncio
import json
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

# Keep the simulator isolated from the production database, dotenv and WhatsApp.
os.environ["DATABASE_URL"] = ""
os.environ["PYTHON_DOTENV_DISABLED"] = "1"
os.environ["HR_NUMBERS"] = "233240000000"
os.environ["TEMPLATE_ID"] = "1"
os.environ["CONVERSATIONAL"] = "1"

import ai
import db
import logic
import staff


def stub_menu(raw):
    items = []
    for line in ai.dish_lines(raw):
        option = re.fullmatch(r"\(protein:\s*(.+)\)", line)
        if option and items:
            choices = [part.strip() for part in option[1].split("/") if part.strip()]
            if len(choices) > 1:
                items[-1]["options"].append({"label": "protein", "choices": choices, "required": True})
        elif not option:
            dish = re.sub(r"^\d+\.\s+", "", line)
            items.append({"id": len(items) + 1, "name": dish, "includes": [], "options": []})
    return items


def stub_staff(text, context):
    lower = text.lower()
    if lower in {"cancel my order", "cancel my lunch"}:
        return {"action": "cancel"}
    if lower.startswith(("swap ", "change ", "i want ")):
        return {"action": "change"}
    return {"action": "other"}


def stub_order(items, existing, text):
    for item in items:
        if item["name"].casefold() == text.casefold():
            return {"intent": "order", "lines": [{"item_id": item["id"], "choices": {}}]}
    return {"intent": "cancel" if text.casefold() == "cancel" else "unclear"}


MENU_FOOTER = re.compile(r"^(?:(?:re)?ply with |orders close |popular so far:)", re.I)


def read_pasted_menu(finish_on_blank=False):
    print("Paste the menu, then type /done on its own line. Use /cancel to discard it.")
    dishes = []
    while True:
        try:
            line = input().strip()
        except EOFError:
            return None
        if line == "/cancel":
            return None
        if line == "/done" or (finish_on_blank and dishes and (not line or MENU_FOOTER.match(line))):
            return "\n".join(dishes)
        if not line or re.match(
            r"^(?:today's )?menu(?: for [^:]+)?:",
            line, re.I,
        ) or MENU_FOOTER.match(line):
            continue
        dish = re.sub(r"^\d+\.\s+", "", line)
        dish = re.sub(r"^option\s+\d+\s*:\s*", "", dish, flags=re.I)
        if dish:
            dishes.append(dish)


async def print_text(phone, body):
    print(f"BOT -> {phone}: {body}")


async def print_template(phone, template_id, placeholders):
    print(f"BOT -> {phone}: [menu prompt for {placeholders[0]}]")


async def simulate():
    import main

    now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    next_action = None

    def stub_hr(text, context):
        nonlocal next_action
        result = next_action
        next_action = None
        if result is not None:
            return result
        post = re.fullmatch(
            rf"(?:post|broadcast)(?:\s+the menu)?(?:\s+(?:for\s+)?({logic.DATE_HINT}))?",
            text.strip(), re.I,
        )
        if post:
            return {"action": "send_menu", "day": post[1]}
        return {"action": "clarify", "question": "Try HR: paste today to save a menu, "
                "or type /action to see how to stub a conversational reply."}

    with patch.object(ai, "interpret_staff", stub_staff), patch.object(ai, "interpret_hr", stub_hr), patch.object(logic, "_now", lambda: now), patch.object(ai, "parse_menu", stub_menu), \
         patch.object(ai, "parse_order", stub_order), patch.object(main.wa, "send_text", print_text), \
         patch.object(main.wa, "send_template", print_template):
        print("Lunch bot simulator with a local database and stubbed AI. Type /help.")
        while True:
            try:
                line = input(f"[{now:%a %d %b %H:%M}] > ").strip()
            except EOFError:
                break
            line = re.sub(r"^\[[^\]\n]*\d{2}:\d{2}\]\s*>\s*", "", line)
            if MENU_FOOTER.match(line):
                continue
            today_menu = re.fullmatch(r"(?:HR:\s*)?today['’]?s menu:\s*(.*)", line, re.I)
            if today_menu:
                dishes = today_menu[1] or read_pasted_menu(finish_on_blank=True)
                if not dishes:
                    print("No dishes saved.")
                    continue
                line = "HR: Menu today:\n" + dishes
            if line == "/quit":
                break
            if line == "/help":
                print("HR: paste tomorrow (paste a menu, then type /done)\n"
                      "HR: paste (the bot asks which day)\n"
                      "HR: Menu: Rice | Yam\nHR: tomorrow\nHR: Send\nHR: Summary tomorrow\n"
                      "Ama: 1\nAma: what did I choose?\nAma: when do orders close?\nAma: tomorrow\n/advance 30 (minutes)\n"
                      '/action {"action":"set_close","minutes":60}\nHR: Give them an hour\n'
                      "Use /action before a conversational HR message to supply its AI result.\n/quit")
                continue
            if line == "/action":
                print('Use /action {"action":"set_close","minutes":60}, then enter an HR message. '
                      "To save a menu, use HR: paste today.")
                continue
            if line.startswith("/action "):
                try:
                    next_action = json.loads(line.partition(" ")[2])
                except ValueError:
                    print("Use /action followed by a JSON object.")
                continue
            if line.startswith("/advance "):
                try:
                    minutes = int(line.split()[1])
                except ValueError:
                    print("Use /advance followed by minutes.")
                    continue
                now += timedelta(minutes=minutes)
            else:
                name, separator, text = line.partition(":")
                if not separator or not name.strip() or not text.strip():
                    print("Use HR: message or Ama: message.")
                    continue
                name, text = name.strip(), text.strip().replace(" | ", "\n")
                if name.lower() == "hr":
                    paste = re.fullmatch(r"paste(?:\s+(.+))?", text, re.I)
                    if paste:
                        dishes = read_pasted_menu()
                        if dishes is None:
                            print("Paste cancelled.")
                            continue
                        if not dishes:
                            print("No dishes found. Try HR: paste again.")
                            continue
                        hint = f" for {paste[1]}" if paste[1] else ""
                        text = f"Menu{hint}:\n{dishes}"
                    phone = os.environ["HR_NUMBERS"]
                    reply = await main.handle_hr(text, phone)
                    if reply is None:
                        reply = staff.handle_reply(phone, name, text)
                else:
                    phone = name.lower()
                    db.upsert_staff(phone, name)
                    reply = staff.handle_reply(phone, name, text)
                print(f"BOT -> {name}: {reply}")
            for day in logic.active_days():
                await main.maybe_send_early_summary(day)
                await main.maybe_send_reminders(day)
                await main.maybe_send_cutoff_summary(day)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        db.DB_PATH = os.path.join(directory, "simulate.sqlite")
        asyncio.run(simulate())
