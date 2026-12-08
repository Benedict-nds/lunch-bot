"""Standalone popular-picks checks: python test_popular.py."""
import os
import tempfile


def main():
    with tempfile.TemporaryDirectory() as directory:
        os.environ["DB_PATH"] = os.path.join(directory, "popular.sqlite")
        os.environ.pop("DATABASE_URL", None)
        os.environ["POPULAR_MIN_ORDERS"] = "3"

        import ai
        import db
        import logic

        items = [
            {"id": 1, "name": "Rice with fish/chicken", "options": [
                {"label": "protein", "choices": ["fish", "chicken"], "required": True}
            ]},
            {"id": 2, "name": "Beef wraps", "options": []},
            {"id": 3, "name": "Tuna wraps", "options": []},
            {"id": 4, "name": "Salad", "options": []},
        ]
        ai.parse_menu = lambda raw: items
        ai.parse_order = lambda *args: {"intent": "menu"}
        db.init()
        logic.set_menu("Stubbed menu")
        day = logic.today()
        by_id = {item["id"]: item for item in items}
        # Keep timing independent of the machine's ORDER_WINDOW_MIN setting.
        db.set_flag(f"close_at:{day}", str(logic._ts() + 3600))

        def line(item_id, protein=None):
            return {"item_id": item_id, "choices": {"protein": protein} if protein else {},
                    "custom": "Secret custom mix" if item_id is None else ""}

        def save(phone, name, lines, status="complete"):
            db.save_order(day, phone, name, lines, "", status)

        save("233000000001", "Staff Alpha", [line(1, "fish"), line(1, "fish")])
        save("233000000002", "Staff Beta", [line(2)])
        save("233000000003", "Staff Gamma", [line(3)] * 5, "pending")
        save("233000000004", "Staff Delta", [line(4)] * 5, "skipped")
        assert logic.popular_picks(day, by_id) == ""
        reply = logic.handle_staff_reply("233000000001", "Staff Alpha", "view menu")
        assert "Popular so far:" not in reply
        assert reply.endswith(logic._close_note(day))
        print("PASS: threshold counts complete people, not lines or unfinished orders")

        save("233000000005", "Staff Epsilon", [line(None), line(2), line(3), line(4)])
        expected = "Popular so far: Rice with fish (2), Beef wraps (2), Tuna wraps (1)"
        assert logic.popular_picks(day, by_id) == expected
        assert "Secret custom mix" not in expected
        # The viewer's two fish meals must contribute to the displayed count.
        reply = logic.handle_staff_reply("233000000001", "Staff Alpha", "view menu")
        assert reply.endswith(logic._close_note(day) + "\n" + expected)
        for order in db.get_orders(day):
            assert order["name"] not in reply
            assert order["phone"] not in reply
        print("PASS: per-line counts, proteins, custom exclusion, top 3 and privacy")

        # Insert the later menu item first and reverse alphabetical protein order.
        db.run("DELETE FROM orders")
        save("233000000001", "Staff Alpha", [line(2)])
        save("233000000002", "Staff Beta", [line(1, "fish")])
        save("233000000005", "Staff Epsilon", [line(1, "chicken")])
        expected = "Popular so far: Rice with chicken (1), Rice with fish (1), Beef wraps (1)"
        assert logic.popular_picks(day, by_id) == expected
        assert logic.popular_picks(day, by_id) == expected
        print("PASS: ties use menu id, then alphabetical label")

        reply = logic.handle_staff_reply("viewer", "Viewer Name", "show available food")
        assert reply.endswith(logic._close_note(day) + "\n" + expected)
        db.set_flag(f"close_at:{day}", "")
        for text in ("view menu", "show available food"):
            reply = logic.handle_staff_reply("viewer", "Viewer Name", text)
            assert "Orders close at" not in reply
            assert reply.endswith("\n" + expected)
        print("PASS: both menu paths append picks with and without a close note")

        db.delete_order(day, "233000000005")
        assert "Popular so far:" not in logic.handle_staff_reply("viewer", "Viewer Name", "show available food")
        # Complete custom-only orders satisfy the people threshold but yield no picks.
        db.run("DELETE FROM orders")
        for n in range(3):
            save(str(n), "Custom Person", [line(None)])
        assert logic.popular_picks(day, by_id) == ""
        print("PASS: no line below threshold or for custom-only orders")

    assert not os.path.exists(os.environ["DB_PATH"])
    print("All popular-picks tests passed; temporary database deleted.")


if __name__ == "__main__":
    main()
