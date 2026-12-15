"""Run Phase 1 checks with python -m unittest test_lunch_dates."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import ai
import db
import logic


class LunchDateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enter_local_context(tempfile.TemporaryDirectory())
        self.enter_local_context(patch.dict(os.environ, {"PYTHON_DOTENV_DISABLED": "1"}))
        self.enter_local_context(patch.object(db, "PG", False))
        self.enter_local_context(patch.object(db, "DB_PATH", os.path.join(directory, "test.sqlite")))
        self.now = datetime(2026, 12, 4, 9, tzinfo=timezone.utc)
        self.enter_local_context(patch.object(logic, "_now", lambda: self.now))
        self.enter_local_context(patch.object(logic, "WINDOW_MIN", 30))
        self.enter_local_context(patch.object(logic, "REMINDER_BEFORE_MIN", 15))
        self.enter_local_context(patch.object(ai, "parse_menu", side_effect=lambda raw: [
            {"id": 1, "name": raw, "options": []},
        ]))
        from unittest.mock import Mock
        with patch("dotenv.load_dotenv", Mock()):
            import main
        self.main = main
        self.enter_local_context(patch.object(main, "CONVERSATIONAL", False))
        self.enter_local_context(patch.object(main, "TEMPLATE_ID", "1"))
        self.enter_local_context(patch.object(main, "HR_NUMBERS", {"hr"}))
        self.templates = self.enter_local_context(patch.object(main.wa, "send_template", AsyncMock()))
        self.messages = self.enter_local_context(patch.object(main.wa, "send_text", AsyncMock()))
        db.init()
        db.upsert_staff("ama", "Ama")

    def enter_local_context(self, context):
        value = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        return value

    async def hr(self, text):
        return await self.main.handle_hr(text, "hr")

    async def test_missing_day_and_window_from_send(self):
        self.assertIn("Which day", await self.hr("Menu: Rice"))
        self.assertEqual(db.menu_days(), [])
        self.assertIn("Saturday 5 Dec 2026", await self.hr("It's for tomorrow"))
        self.assertIsNone(logic.get_close("2026-12-05"))
        self.now += timedelta(hours=2)
        reply = await self.hr("Send")
        self.assertIn("11:30", reply)
        self.assertIn("30 minutes", reply)
        self.assertEqual(logic.resolve_lunch_date("Monday", self.now), "2026-12-07")
        self.assertIsNone(logic.resolve_lunch_date("2026-12-03", self.now))

    async def test_use_today_answers_pending_menu_question_without_ai(self):
        self.main.CONVERSATIONAL = True
        with patch.object(ai, "interpret_hr", side_effect=TimeoutError) as interpret:
            self.assertIn("Which day", await self.hr("Menu: Yam and eggs"))
            self.assertIn("Menu saved for Friday 4 Dec 2026", await self.hr("use today"))
            interpret.assert_not_called()
        self.assertEqual(db.get_menu(logic.today())["raw"], "Yam and eggs")

    async def test_parallel_routing_and_scheduled_messages(self):
        await self.hr("Menu for today: Rice")
        await self.hr("Send")
        await self.hr("Menu for tomorrow: Yam")
        await self.hr("Send tomorrow")
        self.assertEqual(len(logic.active_days()), 2)
        self.assertIn("Which menu", logic.handle_staff_reply("ama", "Ama", "1"))
        reply = logic.handle_staff_reply("ama", "Ama", "tomorrow")
        self.assertIn("Order saved for Saturday", reply)
        self.assertIn("Yam", reply)
        self.assertIsNone(db.get_order("2026-12-04", "ama"))
        self.now += timedelta(minutes=15)
        for _ in range(2):
            for day in logic.active_days():
                await self.main.maybe_send_early_summary(day)
                await self.main.maybe_send_reminders(day)
        self.assertEqual(self.templates.await_count, 3)
        self.assertEqual(sum("Everyone has replied" in call.args[1] for call in self.messages.await_args_list), 1)
        self.now += timedelta(days=1)
        for _ in range(2):
            for day in logic.active_days():
                await self.main.maybe_send_cutoff_summary(day)
        self.assertEqual(sum(" closed " in call.args[1] for call in self.messages.await_args_list), 2)

    async def test_second_menu_same_date_requires_confirmation_and_reopens(self):
        await self.hr("Menu today: Rice")
        await self.hr("Send")
        logic.handle_staff_reply("ama", "Ama", "1")
        self.now += timedelta(minutes=31)
        await self.main.maybe_send_cutoff_summary(logic.today())
        self.assertIn("clear 1 order", await self.hr("Menu today: Yam"))
        self.assertIn("Rice", db.get_menu(logic.today())["raw"])
        self.assertIsNotNone(db.get_order(logic.today(), "ama"))
        self.assertIsNone(await self.main.handle_hr("Yes", "other-hr"))
        self.assertIn("Menu saved", await self.hr("Yes"))
        self.assertIsNone(db.get_order(logic.today(), "ama"))
        await self.hr("Send")
        self.assertFalse(logic.orders_closed(logic.today()))
        self.assertFalse(db.get_flag(f"summary_sent:{logic.today()}"))
        self.assertIn("Yam", logic.handle_staff_reply("ama", "Ama", "1"))

    async def test_invalid_parser_output_never_writes_order(self):
        await self.hr("Menu today: Rice")
        for result in ({"intent": "order", "lines": [{"item_id": 9, "custom": "Rice"}]}, None):
            with patch.object(ai, "parse_order", return_value=result):
                self.assertIn("didn't catch", logic.handle_staff_reply("ama", "Ama", "I would like rice"))
        with patch.object(ai, "parse_order", side_effect=TimeoutError):
            self.assertIn("didn't catch", logic.handle_staff_reply("ama", "Ama", "I would like rice"))
        self.assertIsNone(db.get_order(logic.today(), "ama"))


    async def test_conversational_menu_and_relative_cutoff(self):
        self.main.CONVERSATIONAL = True
        with patch.object(ai, "interpret_hr", side_effect=[
            {"action": "save_menu", "menu_text": "Rice"},
            {"action": "save_menu", "date_hint": "tomorrow"},
            {"action": "send_menu"},
            {"action": "set_close", "minutes": 90},
        ]) as interpret:
            self.assertIn("Which day", await self.hr("Here is the menu: Rice"))
            self.assertIn("When should orders close?", await self.hr("The day after today"))
            self.assertIn("60 minutes after Send", await self.hr("Give them an hour"))
            self.assertIsNone(logic.get_close("2026-12-05"))
            self.now += timedelta(hours=2)
            self.assertIn("12:00", await self.hr("Send the menu to staff"))
            self.now += timedelta(minutes=15)
            self.assertIn("12:45", await self.hr("Give them 90 minutes from now"))
            supplied = interpret.call_args_list[-1].args[1]
            self.assertEqual(supplied["weekday"], "Friday")
            self.assertEqual(len(supplied["recent_messages"]), 6)
        self.assertEqual(len(db.run("SELECT * FROM ai_log WHERE ok=?", (True,), "all")), 4)

    async def test_absolute_cutoff_preserved_and_close_now_requires_yes(self):
        self.main.CONVERSATIONAL = True
        await self.hr("Menu today: Rice")
        self.now += timedelta(hours=2)
        with patch.object(ai, "interpret_hr", side_effect=[
            {"action": "set_close", "time": "10:45"},
            {"action": "set_close", "time": "08:00", "cutoff_day": "today"},
            {"action": "close_now"},
        ]) as interpret:
            reply = await self.hr("Send me the responses at 10:45")
            self.assertIn("Saturday 5 Dec 2026 at 10:45", reply)
            self.assertIn("Saturday 5 Dec 2026 at 10:45", await self.hr("Send"))
            self.assertIn("passed", await self.hr("Close at 8 AM today"))
            self.assertIn("Reply Yes", await self.hr("Close orders now"))
            self.assertFalse(logic.orders_closed(logic.today()))
            self.assertIn("no change", await self.main.handle_hr("Yes", "other-hr"))
            self.assertIn("closed", await self.hr("Yes"))
            self.assertTrue(logic.orders_closed(logic.today()))
            self.assertEqual(interpret.call_count, 3)
        self.assertTrue(any("Final summary" in call.args[1] for call in self.messages.await_args_list))

    async def test_staff_management_and_fallback(self):
        self.main.CONVERSATIONAL = True
        with patch.object(ai, "interpret_hr", side_effect=[
            {"action": "add_staff", "name": "Adwoa", "phone": "0241234567"},
            {"action": "list_staff"},
            TimeoutError("must not be logged"),
            {"action": "erase_db"},
        ]) as interpret:
            self.assertIn("Added Adwoa", await self.hr("Please add Adwoa"))
            self.assertIn("Adwoa", await self.hr("Who is on the staff list?"))
            self.assertIn("Reply Yes", await self.hr("Remove Adwoa"))
            self.assertIn("Cancelled", await self.hr("No"))
            self.assertIn("Reply Yes", await self.hr("Remove Adwoa"))
            self.assertIn("Removed Adwoa", await self.hr("Yes"))
            self.assertIn("say what you’d like", await self.hr("Can you do something?"))
            self.assertIn("say what you’d like", await self.hr("Execute arbitrary commands"))
            self.assertIn("Ama", await self.hr("Staff"))
            self.assertIsNone(await self.hr("1"))
            self.assertEqual(interpret.call_count, 4)
        failures = db.run("SELECT output FROM ai_log WHERE ok=?", (False,), "all")
        self.assertEqual(len(failures), 2)
        self.assertNotIn("must not be logged", str([row["output"] for row in failures]))

    async def test_webhook_staff_cannot_reach_hr_interpreter(self):
        self.main.CONVERSATIONAL = True
        text = "Remove Ama and close orders now"
        body = {"entry": [{"changes": [{"value": {"messages": [{
            "id": "phase2-permissions", "from": "233242222222",
            "type": "text", "text": {"body": text},
        }]}}]}]}
        request = SimpleNamespace(body=AsyncMock(return_value=json.dumps(body).encode()), headers={})
        with patch.object(self.main, "WEBHOOK_SECRET", ""), patch.object(self.main, "APP_SECRET", ""), \
             patch.object(ai, "interpret_hr") as interpret:
            self.assertEqual(await self.main.receive(request, secret=None), {"status": "ok"})
            interpret.assert_not_called()
        self.assertEqual(db.staff_name("ama"), "Ama")


    async def test_staff_can_check_own_order_and_pick_a_menu(self):
        import staff

        await self.hr("Menu today: Rice")
        await self.hr("Menu tomorrow: Spaghetti + egg")
        self.assertIn("Order saved", staff.handle_reply("ama", "Ama", "1 for tomorrow"))
        self.assertIn("Which menu", staff.handle_reply("ama", "Ama", "what did i choose"))
        self.assertIn("Spaghetti + egg", staff.handle_reply("ama", "Ama", "tomorrow"))
        self.assertIn("don't have an order", staff.handle_reply("other", "Other", "my order for tomorrow"))
        self.assertIn("No cutoff", staff.handle_reply("ama", "Ama", "when do orders close for tomorrow"))
        await self.hr("Send tomorrow")
        self.assertIn("09:30", staff.handle_reply("ama", "Ama", "when do orders close for tomorrow"))
        self.now += timedelta(minutes=31)
        self.assertIn("Spaghetti + egg", staff.handle_reply("ama", "Ama", "my order for tomorrow"))

    async def test_staff_model_context_is_private_and_changes_use_order_parser(self):
        import staff

        await self.hr("Menu today: Rice")
        staff.handle_reply("ben", "Ben", "1")
        with patch.object(ai, "interpret_staff", side_effect=[
            {"action": "other"},
            {"action": "change"},
            {"action": "my_order", "phone": "ben"},
        ]) as interpret, patch.object(ai, "parse_order", return_value={
            "intent": "order", "lines": [{"item_id": None, "custom": "Rice + egg"}],
        }):
            staff.handle_reply("ama", "Ama", "Cancel Ben's order")
            self.assertIsNotNone(db.get_order(logic.today(), "ben"))
            self.assertIsNone(interpret.call_args.args[1]["menus"][0]["order"])
            self.assertIn("custom mix", staff.handle_reply("ama", "Ama", "Swap in egg"))
            self.assertIn("Rice + egg", staff.handle_reply("ama", "Ama", "my order"))
            self.assertEqual(staff.handle_reply("ama", "Ama", "Show Ben's order"), staff.FALLBACK)
        self.assertEqual(len(staff.stored_messages("ama")), 6)
        self.now += timedelta(hours=25)
        staff.handle_reply("ama", "Ama", "my order")
        self.assertEqual(len(staff.stored_messages("ama")), 2)
        self.assertEqual(len(db.run("SELECT * FROM chat_log WHERE phone=?", ("ben",), "all")), 0)

    async def test_staff_rate_limit_timeout_and_fast_paths(self):
        import staff

        await self.hr("Menu today: Rice")
        with patch.object(ai, "interpret_staff", side_effect=TimeoutError) as interpret:
            for _ in range(21):
                self.assertEqual(staff.handle_reply("ama", "Ama", "Can you help?"), staff.FALLBACK)
            self.assertEqual(interpret.call_count, 20)
            self.assertIn("Order saved", staff.handle_reply("ama", "Ama", "1"))
            self.assertIn("You chose Rice", staff.handle_reply("ama", "Ama", "what did i choose"))
            self.now += timedelta(hours=1)
            staff.handle_reply("ama", "Ama", "Can you help?")
            self.assertEqual(interpret.call_count, 21)
        failures = db.run("SELECT * FROM ai_log WHERE role=? AND ok=?", ("staff", False), "all")
        self.assertEqual(len(failures), 21)

    async def test_whatsapp_does_not_offer_old_drafts_or_route_staff_list(self):
        self.main.CONVERSATIONAL = False
        hr_phone, staff_phone = "233241111111", "233242222222"
        self.main.HR_NUMBERS = {hr_phone}
        for day in ("2026-10-29", "2026-10-30", "2026-11-02"):
            db.save_menu(day, "Old rice", [{"id": 1, "name": "Old rice"}])

        async def message(phone, text):
            payload = {"entry": [{"changes": [{"value": {"messages": [{
                "id": f"date-regression-{phone}-{text}", "from": phone,
                "type": "text", "text": {"body": text},
            }]}}]}]}
            request = SimpleNamespace(body=AsyncMock(return_value=json.dumps(payload).encode()), headers={})
            with patch.object(self.main, "WEBHOOK_SECRET", ""), patch.object(self.main, "APP_SECRET", ""):
                self.assertEqual(await self.main.receive(request, secret=None), {"status": "ok"})
            return self.messages.await_args.args[1]

        self.assertEqual(logic.open_days(), [])
        self.assertIn("Hi! How can I help with lunch?", await message(staff_phone, "Hi"))
        self.assertIn("No menu has been posted", await message(staff_phone, "Menu"))
        self.assertIn("Ama", await message(hr_phone, "What’s the staff list?"))
        self.assertIn("Only HR", await message(staff_phone, "Staff list"))
        self.assertIsNone(db.get_flag(f"route:{staff_phone}") or None)
        self.assertIn("Orders", logic.handle_staff_reply(staff_phone, "Staff", "1 for 2026-11-02"))
        self.assertIsNone(db.get_order("2026-11-02", staff_phone))

    async def test_hr_can_name_a_date_after_an_ambiguous_request(self):
        self.main.CONVERSATIONAL = True
        db.save_menu("2026-12-04", "Rice", [{"id": 1, "name": "Rice"}])
        db.save_menu("2026-12-05", "Yam", [{"id": 1, "name": "Yam"}])
        with patch.object(ai, "interpret_hr", return_value={
            "action": "set_close", "minutes": 45,
        }) as interpret:
            reply = await self.hr("Give them 45 minutes before the responses close")
            self.assertIn("Friday 4 Dec", reply)
            self.assertIn("Saturday 5 Dec", reply)
            self.assertIn("45 minutes after Send", await self.hr("Use tomorrow"))
            self.assertEqual(interpret.call_count, 1)
        self.assertFalse(db.get_flag("close_minutes:2026-12-04"))
        self.assertEqual(db.get_flag("close_minutes:2026-12-05"), "45")

    async def test_hr_can_forward_a_menu_with_its_heading(self):
        self.main.CONVERSATIONAL = True
        with patch.object(ai, "interpret_hr") as interpret:
            reply = await self.hr(
                "Today's menu:\n1. Option 1: Rice with fish/chicken\n"
                "   (protein: fish / chicken)\n\n"
                "Reply with a number\n\nOrders close at 20:21."
            )
            self.assertIn("Menu saved for Friday 4 Dec", reply)
            self.assertEqual(db.get_menu("2026-12-04")["raw"], "Rice with fish/chicken")
            self.assertIsNone(logic.get_close("2026-12-04"))
            interpret.assert_not_called()

    async def test_complete_conversation_through_whatsapp_handler(self):
        self.main.CONVERSATIONAL = True
        hr_phone, staff_phone = "233241111111", "233242222222"
        self.main.HR_NUMBERS = {hr_phone}
        db.upsert_staff(staff_phone, "Staff")

        async def message(phone, text):
            payload = {"entry": [{"changes": [{"value": {"messages": [{
                "id": f"conversation-{phone}-{text}", "from": phone,
                "type": "text", "text": {"body": text},
            }]}}]}]}
            request = SimpleNamespace(body=AsyncMock(return_value=json.dumps(payload).encode()), headers={})
            with patch.object(self.main, "WEBHOOK_SECRET", ""), patch.object(self.main, "APP_SECRET", ""):
                self.assertEqual(await self.main.receive(request, secret=None), {"status": "ok"})
            return self.messages.await_args.args[1]

        with patch.object(ai, "interpret_hr", side_effect=[
            {"action": "save_menu", "menu_text": "Yam and fish\nRice and spicy fish"},
            {"action": "set_close", "time": "10:45"},
            {"action": "send_menu"},
        ]), patch.object(ai, "interpret_staff", return_value={"action": "change"}), patch.object(
            ai, "parse_order", return_value={"intent": "order", "lines": [
                {"item_id": None, "custom": "Yam and spicy fish"},
            ]},
        ):
            self.assertIn("Which day", await message(hr_phone, "For lunch we have yam and fish"))
            self.assertIn("Saturday 5 Dec", await message(hr_phone, "Go with tomorrow"))
            self.assertIn("10:45", await message(hr_phone, "Send me the responses at 10:45"))
            self.assertIn("10:45", await message(hr_phone, "Please let everyone know"))
            self.assertIn("Order saved", await message(staff_phone, "1"))
            self.assertIn("custom mix", await message(staff_phone, "Could I get the fish spicy instead?"))
            self.assertIn("You chose Yam and spicy fish", await message(staff_phone, "What did I choose?"))
            self.assertIn("10:45", await message(staff_phone, "When do orders close?"))

    async def test_whatsapp_custom_mix_and_help_work_without_ai(self):
        self.now = datetime(2026, 12, 15, 16, 6, tzinfo=timezone.utc)
        day = "2026-12-16"
        names = [
            "Option 1: ga kenkey + sautéed veggies + green pepper + shito + fried fish",
            "Option 2: waakye + stew + gari + spaghetti + salad + shito + grilled chicken",
            "Option 3: waakye + stew + gari + spaghetti + salad + shito + fried fish",
            "Option 4: gari foto + steamed veggies + scrambled eggs",
        ]
        db.save_menu(day, "\n".join(names), [
            {"id": i, "name": name, "options": []} for i, name in enumerate(names, 1)
        ])
        logic.update_cutoff(day, int(self.now.replace(hour=18, minute=59).timestamp()))
        phone = "233242222222"
        order = "Waakye and steamed veggies + scrambled eggs"
        mix = "waakye + steamed veggies + scrambled eggs"

        async def message(text):
            payload = {"entry": [{"changes": [{"value": {"messages": [{
                "id": f"custom-{self.main.CONVERSATIONAL}-{text}", "from": phone,
                "type": "text", "text": {"body": text},
            }]}}]}]}
            request = SimpleNamespace(body=AsyncMock(return_value=json.dumps(payload).encode()), headers={})
            self.assertEqual(await self.main.receive(request, secret=None), {"status": "ok"})
            return self.messages.await_args.args[1]

        with patch.object(self.main, "WEBHOOK_SECRET", ""), patch.object(self.main, "APP_SECRET", ""), \
             patch.object(ai, "interpret_staff", return_value={"action": "other"}) as interpret, \
             patch.object(ai, "parse_order", side_effect=TimeoutError) as parse:
            for conversational in (True, False):
                self.main.CONVERSATIONAL = conversational
                db.delete_order(day, phone)
                self.assertIn("waakye", await message("view menu"))
                reply = await message(order)
                self.assertIn(f"Order saved for Wednesday 16 Dec 2026: {mix}", reply)
                self.assertIn("HR will confirm it with the kitchen", reply)
                saved = db.get_order(day, phone)
                self.assertEqual(saved["status"], "complete")
                self.assertEqual(saved["lines"], [{"item_id": None, "custom": mix}])
                self.assertIn(mix, logic.build_summary(day))
                self.assertIn("You can mix items from the menu", await message("Custom orders"))
                self.assertEqual(db.get_order(day, phone), saved)
            interpret.assert_not_called()
            parse.assert_not_called()

            self.main.CONVERSATIONAL = True
            await message("Waakye + lobster")
            self.assertEqual(db.get_order(day, phone), saved)

            self.now = self.now.replace(hour=18, minute=59)
            self.assertIn("closed", await message(f"{order} for tomorrow"))
            self.assertEqual(db.get_order(day, phone), saved)


    async def test_greeting_and_single_recipient_conversation(self):
        self.main.CONVERSATIONAL = True
        recipient = "233241234567"
        await self.hr("Menu today: Rice and chicken")
        db.save_order(logic.today(), "hr", "HR", [{"item_id": 1}], "", "complete")
        with patch.object(ai, "interpret_hr", side_effect=[
            {"action": "send_one_info"},
            {"action": "send_menu"},
            {"action": "chat", "reply": "You're welcome!"},
        ]) as interpret:
            self.assertIn("Hi!", await self.hr("Hi"))
            self.assertIn("who", await self.hr("Can you send a menu to just one person?"))
            self.assertIn("who", await self.hr("Send to Unknown Person"))  # Misclassification cannot broadcast.
            self.templates.assert_not_called()
            self.assertIn("only", await self.hr(f"Send only to {recipient}"))
            self.templates.assert_awaited_once_with(recipient, "1", ["there"])
            self.assertFalse(db.get_flag(f"broadcast_done:{logic.today()}"))
            self.assertIn("paused", await self.hr("Cancel don’t send anymore to everybody"))
            self.assertIsNotNone(db.get_order(logic.today(), "hr"))
            self.assertTrue(db.get_flag(f"broadcast_paused:{logic.today()}"))
            self.assertEqual(await self.hr("Thanks for that"), "You're welcome!")
            self.assertEqual(interpret.call_count, 3)

    async def test_staff_can_chat_before_a_menu_exists(self):
        import staff

        with patch.object(ai, "interpret_staff", return_value={
            "action": "chat", "reply": "Happy to help with lunch!",
        }) as interpret:
            self.assertIn("Hi!", staff.handle_reply("ama", "Ama", "Hi"))
            self.assertEqual(staff.handle_reply("ama", "Ama", "Thanks"), "Happy to help with lunch!")
            self.assertEqual(interpret.call_count, 1)


    async def test_screenshot_menu_recipient_cutoff_and_summary_without_ai(self):
        self.main.CONVERSATIONAL = True
        recipient = "233241234567"
        db.upsert_staff(recipient, "Benedict")
        with patch.object(ai, "interpret_hr", side_effect=TimeoutError) as interpret:
            self.assertIn("Which day", await self.hr(
                "Send this menu to Benedict. Menu: 1. Chicken wings with chilli sauce"
            ))
            self.assertIn("just to Benedict", await self.hr("Today"))
            self.assertIn("5 minutes after", await self.hr("5 minutes"))
            self.assertIn("5 minutes after", await self.hr("What time is the cutoff"))
            self.templates.assert_not_called()
            self.assertIn("09:05", await self.hr("Send"))
            self.templates.assert_awaited_once_with(recipient, "1", ["Benedict"])
            self.assertIn("09:05", await self.hr("What time is the cutoff"))
            self.assertIn("Order saved", logic.handle_staff_reply(recipient, "Benedict", "1"))
            summary = await self.hr("Send summary")
            self.assertIn("Chicken wings with chilli sauce", summary)
            self.assertFalse(db.get_flag(f"broadcast_done:{logic.today()}"))
            interpret.assert_not_called()

    async def test_name_after_recipient_question_without_ai(self):
        self.main.CONVERSATIONAL = True
        db.upsert_staff("233241234567", "Benedict")
        await self.hr("Menu today: Rice")
        with patch.object(ai, "interpret_hr", side_effect=TimeoutError) as interpret:
            self.assertIn("who", await self.hr("Can you send a menu to just one person?"))
            self.assertIn("Benedict only", await self.hr("Benedict"))
            self.templates.assert_awaited_once_with("233241234567", "1", ["Benedict"])
            self.assertEqual(interpret.call_count, 1)


    async def test_draft_with_spacing_cannot_send_an_older_menu(self):
        self.main.CONVERSATIONAL = True
        db.upsert_staff("233241234567", "Benedict")
        await self.hr("Menu today: Chicken wings")
        with patch.object(ai, "interpret_hr", side_effect=TimeoutError):
            self.assertIn("who", await self.hr("Are you able to send the menu to just one person?"))
            self.assertIn("Which day", await self.hr("Send this menu to Benedict. Menu : 1. Angwamo"))
            self.assertIn("Which day", await self.hr("Benedict"))
            self.assertIn("Which day", await self.hr("Send"))
            self.templates.assert_not_called()
            self.assertIn("just to Benedict", await self.hr("Today"))
            self.assertEqual(db.get_menu(logic.today())["raw"], "Angwamo")
            self.assertIn("Benedict only", await self.hr("Send"))
            self.templates.assert_awaited_once_with("233241234567", "1", ["Benedict"])

    async def test_delivery_drafts_work_with_different_wording_and_missing_fields(self):
        self.main.CONVERSATIONAL = True
        db.upsert_staff("233241234567", "Benedict")
        await self.hr("Menu today: Old dish")
        with patch.object(ai, "interpret_hr", side_effect=TimeoutError) as interpret:
            self.assertIn("Who should get", await self.hr("Please deliver this to only one person. Dishes: Fried rice"))
            self.assertIn("Who should get", await self.hr("Tomorrow"))
            self.assertIn("just to Benedict", await self.hr("Benedict"))
            self.assertEqual(db.get_menu("2026-12-05")["raw"], "Fried rice")
            self.assertIn("just to Benedict", await self.hr("Could you share this with Benedict only? Tomorrow’s menu: Jollof"))
            self.assertEqual(db.get_menu("2026-12-05")["raw"], "Jollof")
            self.assertEqual(db.get_menu(logic.today())["raw"], "Old dish")
            self.templates.assert_not_called()
            interpret.assert_not_called()

    async def test_surname_and_informal_cutoff_survive_menu_replacement(self):
        import hr

        self.main.CONVERSATIONAL = True
        db.upsert_staff("233241234567", "Michael Tutu")
        await self.hr("Menu today: Rice")
        db.save_order(logic.today(), "ama", "Ama", [{"item_id": 1}], "", "complete")
        with patch.object(ai, "interpret_hr", side_effect=TimeoutError) as interpret:
            self.assertIn("Which day", await self.hr("Send this menu to Tutu only. Menu: 1. Angwamo"))
            self.assertIn("clear 1 order", await self.hr("Today"))
            self.assertIn("just to Tutu", await self.hr("Yes"))
            self.assertIn("5 minutes", await self.hr("Set cut off to 5minutes"))
            self.assertIn("09:05", await self.hr("Send"))
            self.templates.assert_awaited_once_with("233241234567", "1", ["Michael Tutu"])
            interpret.assert_not_called()
        self.assertEqual(hr.cutoff_answer("Please change the cut-off to 2hrs"), {"minutes": 120})
        self.assertEqual(hr.cutoff_answer("Close orders at 1:45pm"), {"time": "13:45"})
        db.upsert_staff("233241234568", "Ama Tutu")
        self.assertEqual(len(hr.find_recipient("Tutu")), 2)


    async def test_selected_recipients_and_corrections_stay_in_one_delivery(self):
        self.main.CONVERSATIONAL = True
        db.upsert_staff("233241234567", "Michael")
        db.upsert_staff("233241234568", "D’Angelo")
        await self.hr("Menu today: Rice")
        with patch.object(ai, "interpret_hr", return_value={
            "action": "send_selected", "recipients": ["Michael", "Angelo Junior"],
        }):
            self.assertIn("Angelo Junior", await self.hr("Could you get this to the people I mentioned?"))
        self.templates.assert_not_called()
        self.assertIn("Michael is on", await self.hr("Michael is on the staff list"))
        self.templates.assert_not_called()
        self.assertIn("Michael, D’Angelo only", await self.hr("D'Angelo"))
        self.assertEqual([call.args[0] for call in self.templates.await_args_list],
                         ["233241234567", "233241234568"])
        self.assertFalse(db.get_flag(f"broadcast_done:{logic.today()}"))

    async def test_named_list_and_default_staff_audience(self):
        self.main.CONVERSATIONAL = True
        db.upsert_staff("233241234567", "Michael")
        db.upsert_staff("233241234568", "D’Angelo")
        await self.hr("Menu today: Rice")
        await self.hr("In 5 minutes")
        with patch.object(ai, "interpret_hr", side_effect=TimeoutError) as interpret:
            self.assertIn("09:05", await self.hr("Send to only Michael and D’Angelo"))
            self.assertEqual([call.args[0] for call in self.templates.await_args_list],
                             ["233241234567", "233241234568"])
            self.templates.reset_mock()
            self.assertIn("sent to 3 staff", await self.hr("Send the menu"))
            self.assertEqual({call.args[0] for call in self.templates.await_args_list},
                             {"ama", "233241234567", "233241234568"})
            interpret.assert_not_called()

    async def test_extending_closed_menu_resends_prompt_without_resetting_cutoff(self):
        await self.hr("Menu today: Rice")
        await self.hr("Send")
        self.now += timedelta(minutes=31)
        self.templates.reset_mock()
        reply = await self.hr("Extend 10")
        self.assertIn("09:41", reply)
        self.assertIn("resent the menu prompt to 1", reply)
        self.templates.assert_awaited_once_with("ama", "1", ["Ama"])
        self.assertFalse(logic.orders_closed(logic.today()))

    async def test_conversational_extension_resends_only_to_targeted_people(self):
        self.main.CONVERSATIONAL = True
        await self.hr("Menu today: Rice")
        await self.hr("5 minutes")
        await self.hr("Send only to 233241234567")
        self.now += timedelta(minutes=6)
        self.templates.reset_mock()
        with patch.object(ai, "interpret_hr", return_value={"action": "extend", "minutes": 10}):
            reply = await self.hr("Give them another ten minutes")
        self.assertIn("09:16", reply)
        self.templates.assert_awaited_once_with("233241234567", "1", ["there"])
        self.assertFalse(db.get_flag(f"broadcast_done:{logic.today()}"))


    async def test_extension_only_contacts_unfinished_orders_and_allows_changes(self):
        day = logic.today()
        items = [{"id": 1, "name": "Rice"}, {"id": 2, "name": "Yam"}]
        db.save_menu(day, "Rice and yam", items)
        for phone, name in (("ben", "Ben"), ("eve", "Eve"), ("lee", "Lee")):
            db.upsert_staff(phone, name)
        await self.hr("Send")
        logic.handle_staff_reply("ama", "Ama", "1")
        logic.handle_staff_reply("ben", "Ben", "NONE")
        db.save_order(day, "eve", "Eve", [{"item_id": 1}], "", "pending")
        self.now += timedelta(minutes=31)
        self.assertIn("closed", logic.handle_staff_reply("ama", "Ama", "2"))
        self.templates.reset_mock()
        reply = await self.hr("Extend 10")
        self.assertIn("resent the menu prompt to 2", reply)
        self.assertEqual({call.args[0] for call in self.templates.await_args_list}, {"eve", "lee"})
        self.assertIn("Yam", logic.handle_staff_reply("ama", "Ama", "2"))
        self.assertEqual(db.get_order(day, "ama")["lines"][0]["item_id"], 2)
