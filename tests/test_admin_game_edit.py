from __future__ import annotations

import json
import tempfile
import unittest
import zipfile
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path

from bitcade.app import BitcadeApp, game_input_script, read_metadata


def p5js_zip() -> bytes:
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("index.html", '<!doctype html><script src="libraries/p5.min.js"></script><script src="sketch.js"></script>')
        archive.writestr("sketch.js", "function setup() { createCanvas(400, 300); }")
        archive.writestr("libraries/p5.min.js", "window.p5 = function() {};")
    return buffer.getvalue()


class EditFormValues(HTMLParser):
    """Collects what a browser would submit from the admin edit form, as the server's form dict."""

    def __init__(self) -> None:
        super().__init__()
        self.form: dict[str, list[str]] = {}
        self.options: dict[str, list[str]] = {}
        self.in_form = False
        self.select: str | None = None
        self.select_first: str | None = None
        self.textarea: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "form" and "/edit" in str(attributes.get("action")):
            self.in_form = True
        if not self.in_form:
            return
        name = attributes.get("name")
        if tag == "input" and name and attributes.get("type") != "file":
            if attributes.get("type") == "checkbox":
                if "checked" in attributes:
                    self.form[name] = ["on"]
            else:
                self.form[name] = [attributes.get("value") or ""]
        elif tag == "textarea" and name:
            self.textarea = name
            self.form[name] = [""]
        elif tag == "select" and name:
            self.select = name
            self.select_first = None
            self.options[name] = []
        elif tag == "option" and self.select:
            value = attributes.get("value") or ""
            self.options[self.select].append(value)
            if self.select_first is None:
                self.select_first = value
            if "selected" in attributes:
                self.form[self.select] = [value]

    def handle_endtag(self, tag: str) -> None:
        if tag == "form":
            self.in_form = False
        elif tag == "textarea":
            self.textarea = None
        elif tag == "select" and self.select:
            self.form.setdefault(self.select, [self.select_first or ""])
            self.select = None

    def handle_data(self, data: str) -> None:
        if self.textarea:
            self.form[self.textarea][0] += data


class AdminGameEditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.app = BitcadeApp(
            {
                "BITCADE_DATA_DIR": str(root / "data"),
                "BITCADE_DATABASE": str(root / "data" / "bitcade.db"),
                "BITCADE_SEED_SAMPLES": False,
                "BITCADE_SECRET_KEY": "test-secret",
            }
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def student_game(self, **form: str) -> str:
        return self.app.install_uploaded_package(
            BytesIO(p5js_zip()),
            "maze.zip",
            student_form={"title": "Maze", "authors": "Ada", "description": "A maze.", **form},
        )

    def edit_page(self, game_id: str) -> EditFormValues:
        parser = EditFormValues()
        parser.feed(self.app.render_edit_game(game_id).decode("utf-8"))
        return parser

    def controls(self, game_id: str) -> dict:
        return read_metadata(self.app.games_dir / game_id)["controls"]

    def test_edit_page_shows_the_keys_and_input_the_student_chose(self) -> None:
        game_id = self.student_game(p1_a="Space", p1_b="F", supports_gamepad="on", allows_shared_keyboard="on")

        page = self.edit_page(game_id)

        self.assertEqual(page.form["p1_a"], ["Space"])
        self.assertEqual(page.form["p1_b"], ["F"])
        self.assertEqual(page.form["p1_up"], ["ArrowUp"])
        self.assertEqual(page.form["supports_gamepad"], ["on"])
        self.assertEqual(page.form["allows_shared_keyboard"], ["on"])
        # A one-player upload stores no Player 2 keys, so they read as unused.
        self.assertEqual(page.form["p2_a"], [""])
        self.assertNotIn("p2_start", page.form)
        self.assertIn("Z", page.options["p1_a"])

    def test_saving_the_edit_form_unchanged_keeps_the_controls(self) -> None:
        game_id = self.student_game(p1_a="Space", max_players="2", p2_a="F")
        before = self.controls(game_id)

        self.app.update_game_metadata(game_id, self.edit_page(game_id).form)

        self.assertEqual(self.controls(game_id), before)

    def test_admin_can_fix_keys_and_gamepad_support_after_upload(self) -> None:
        game_id = self.student_game(p1_a="ArrowUp")
        form = self.edit_page(game_id).form
        form.update(
            {
                "p1_a": ["Z"],
                "p1_b": [""],
                "max_players": ["2"],
                "p2_up": ["W"],
                "p2_down": ["S"],
                "p2_left": ["A"],
                "p2_right": ["D"],
                "p2_a": ["Q"],
                "supports_gamepad": ["on"],
            }
        )
        form.pop("requires_keyboard", None)

        self.app.update_game_metadata(game_id, form)

        controls = self.controls(game_id)
        self.assertEqual(controls["player1"]["a"], "Z")
        self.assertNotIn("b", controls["player1"])
        self.assertEqual(controls["player2"], {"up": "W", "down": "S", "left": "A", "right": "D", "a": "Q"})
        metadata = read_metadata(self.app.games_dir / game_id)
        self.assertTrue(metadata["input"]["supportsGamepad"])
        self.assertFalse(metadata["input"]["requiresKeyboard"])
        with self.app.connect() as conn:
            row = conn.execute("SELECT supports_gamepad, requires_keyboard, max_players FROM games WHERE id = ?", (game_id,)).fetchone()
        self.assertEqual(tuple(row), (1, 0, 2))

        script = game_input_script(self.app.cabinet_profile(), controls, "/play")
        self.assertIn('"p1.a": {"key": "z", "code": "KeyZ"', script)
        self.assertNotIn('"p1.b"', script)
        self.assertIn('"p2.a": {"key": "q", "code": "KeyQ"', script)

    def test_clearing_every_player_2_key_removes_player_2_controls(self) -> None:
        game_id = self.student_game(max_players="2")
        form = self.edit_page(game_id).form
        for button in ("up", "down", "left", "right", "a", "b"):
            form[f"p2_{button}"] = [""]

        self.app.update_game_metadata(game_id, form)

        self.assertNotIn("player2", self.controls(game_id))

    def test_package_keys_and_extra_controls_survive_an_edit(self) -> None:
        game_id = self.student_game()
        metadata_path = self.app.games_dir / game_id / "bitcade.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["controls"]["player1"]["a"] = "Control"
        metadata["controls"]["player1"]["c"] = "C"
        metadata["controls"]["editable"] = True
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")

        page = self.edit_page(game_id)
        self.assertEqual(page.form["p1_a"], ["Control"])
        page.form["p1_b"] = ["R"]
        self.app.update_game_metadata(game_id, page.form)

        controls = self.controls(game_id)
        self.assertEqual(controls["player1"]["a"], "Control")
        self.assertEqual(controls["player1"]["b"], "R")
        self.assertEqual(controls["player1"]["c"], "C")
        self.assertTrue(controls["editable"])
        self.assertEqual(controls["system"], {"exit": "Escape", "menu": "Escape"})

    def test_keys_outside_the_list_are_refused(self) -> None:
        game_id = self.student_game()
        form = self.edit_page(game_id).form
        form["p1_b"] = ["Control"]

        with self.assertRaisesRegex(ValueError, "Player 1 Second action"):
            self.app.update_game_metadata(game_id, form)

        self.assertEqual(self.controls(game_id)["player1"]["b"], "Shift")

    def test_key_names_cannot_end_the_game_page_script(self) -> None:
        attack = "</script><script>alert(1)</script>"

        game_id = self.student_game(p1_up=attack)
        self.assertEqual(self.controls(game_id)["player1"]["up"], "ArrowUp")

        script = game_input_script(self.app.cabinet_profile(), {"player1": {"a": attack}}, "/play")
        self.assertNotIn("</script><script>", script)
        self.assertIn("\\u003c/script\\u003e", script)


if __name__ == "__main__":
    unittest.main()
