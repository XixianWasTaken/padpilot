import os
import struct
import sys
import tempfile
import time
import unittest
import json
import socket
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PADPILOT_HOME", tempfile.mkdtemp(prefix="padpilot-test-"))
# Never read the real ~/.claude (transcripts, keybindings).
os.environ["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="padpilot-claude-")

from padpilot import config as C  # noqa: E402
from padpilot.controls import ControlTracker  # noqa: E402
from padpilot.daemon import Daemon, Target  # noqa: E402
from padpilot.dualsense import (PLAYER_PATTERNS, InputState, OutputState, build_bt_report,  # noqa: E402
                               build_usb_report, parse_input, trigger_feedback, trigger_weapon)
from padpilot.effects import RumblePlayer, light_at  # noqa: E402
from padpilot.keys import encode_key, split_action, to_items  # noqa: E402
from padpilot.macos import CMD, CTRL, SHIFT, key_event  # noqa: E402
from padpilot.bindings import ACTIONS, Resolver, normalize_keystroke, parse_accelerator  # noqa: E402
from padpilot.daemon import _can  # noqa: E402
from pathlib import Path  # noqa: E402


def make_resolver(kb=None, desktop=None):
    """Resolver on temp files (never the real user's settings)."""
    tmp = Path(tempfile.mkdtemp(prefix="padpilot-kb-"))
    if kb is not None:
        (tmp / "keybindings.json").write_text(kb if isinstance(kb, str) else json.dumps(kb))
    if desktop is not None:
        (tmp / "desk.json").write_text(desktop if isinstance(desktop, str) else json.dumps(desktop))
    r = Resolver(claude_path_fn=lambda: tmp / "keybindings.json", desktop_path_fn=lambda: tmp / "desk.json",
                 encodable=lambda k: _can(encode_key, k), desktop_encodable=lambda k: _can(key_event, k))
    r.tmp = tmp
    return r


def check_mapping_steps(validate):
    for prof in [C.DEFAULTS["mapping"]] + list(C.DEFAULTS["profiles"].values()):
        for action in prof.values():
            for st in split_action(action):
                if st.startswith("act:"):
                    assert st[4:].rstrip("?") in ACTIONS, st
                elif not st.startswith("@") and not st.startswith("text:"):
                    validate(st)

# A real USB input report captured from the controller (sticks centred, nothing pressed).
USB_IDLE = bytes.fromhex("01807e7f7c0000220800000019befeb9") + bytes(37) + bytes([0x29]) + bytes(10)


def usb_report(b0=0x08, b1=0, b2=0, lx=128, ly=128, rx=128, ry=128, l2=0, r2=0, touch=None):
    r = bytearray(64)
    r[0] = 0x01
    r[1], r[2], r[3], r[4], r[5], r[6] = lx, ly, rx, ry, l2, r2
    r[8], r[9], r[10] = b0, b1, b2
    if touch is None:
        r[33] = 0x80
    else:
        x, y = touch
        r[33] = 0x01
        r[34] = x & 0xFF
        r[35] = ((x >> 8) & 0x0F) | ((y & 0x0F) << 4)
        r[36] = (y >> 4) & 0xFF
    r[37] = 0x80
    r[53] = 0x15  # 55 %, charging
    return bytes(r)


class ProtocolTest(unittest.TestCase):
    def test_parse_captured_idle(self):
        s = parse_input(USB_IDLE)
        self.assertIsNotNone(s)
        self.assertFalse(any(s.buttons.values()))
        self.assertEqual(s.battery, 100)
        self.assertEqual(s.charging, "full")

    def test_parse_buttons(self):
        s = parse_input(usb_report(b0=0x20 | 0x02, b1=0x01 | 0x20, b2=0x01))
        on = {k for k, v in s.buttons.items() if v}
        self.assertEqual(on, {"cross", "right", "l1", "options", "ps"})
        self.assertEqual(s.battery, 55)
        self.assertEqual(s.charging, "charging")

    def test_parse_touch(self):
        s = parse_input(usb_report(touch=(1500, 900)))
        self.assertTrue(s.touches[0].active)
        self.assertEqual((s.touches[0].x, s.touches[0].y), (1500, 900))
        self.assertFalse(s.touches[1].active)

    def test_parse_bt_full_and_simple(self):
        usb = usb_report(b0=0x40)
        bt = bytes([0x31, 0x00]) + usb[1:] + bytes(78 - 1 - 63)
        self.assertTrue(parse_input(bt[:78]).buttons["circle"])
        simple = bytes([0x01, 128, 128, 128, 128, 0x88, 0x00, 0x00, 0, 0])
        s = parse_input(simple)
        self.assertTrue(s.buttons["triangle"])
        self.assertFalse(s.full_report)

    def test_usb_output_layout(self):
        o = OutputState(rgb=(1, 2, 3), rumble_left=40, rumble_right=50, player_leds=0b00100, mic_led=1,
                        trigger_right=trigger_weapon(3, 6, 7))
        r = build_usb_report(o)
        self.assertEqual(len(r), 48)
        self.assertEqual(r[0], 0x02)
        self.assertEqual(r[3], 50)   # motor right
        self.assertEqual(r[4], 40)   # motor left
        self.assertEqual(r[9], 1)    # mic led
        self.assertEqual(r[11], 0x25)  # right trigger mode
        self.assertEqual(r[44], 0b00100)
        self.assertEqual(tuple(r[45:48]), (1, 2, 3))

    def test_bt_output_crc(self):
        r = build_bt_report(OutputState(rgb=(9, 8, 7)), seq=5)
        self.assertEqual(len(r), 78)
        self.assertEqual(r[0], 0x31)
        self.assertEqual(r[1], 0x50)
        self.assertEqual(tuple(r[3 + 44:3 + 47]), (9, 8, 7))
        crc = struct.unpack("<I", r[74:78])[0]
        self.assertEqual(crc, zlib.crc32(b"\xa2" + r[:74]) & 0xFFFFFFFF)

    def test_trigger_encodings(self):
        w = trigger_weapon(3, 6, 7)
        self.assertEqual(w[:4], bytes([0x25, 0x48, 0x00, 6]))
        f = trigger_feedback(2, 3)
        self.assertEqual(f[0], 0x21)
        self.assertEqual(f[1] | f[2] << 8, 0b1111111100)
        self.assertEqual(len(f), 11)


class KeysTest(unittest.TestCase):
    def test_encode(self):
        self.assertEqual(encode_key("enter"), "\r")
        self.assertEqual(encode_key("shift+tab"), "\x1b[Z")
        self.assertEqual(encode_key("up"), "\x1b[A")
        self.assertEqual(encode_key("up", app_cursor=True), "\x1bOA")
        self.assertEqual(encode_key("ctrl+c"), "\x03")
        self.assertEqual(encode_key("ctrl+o"), "\x0f")
        with self.assertRaises(KeyError):
            encode_key("hyper+q")
        self.assertEqual(encode_key("esc", kitty_flags=1), "\x1b[27u")
        self.assertEqual(encode_key("ctrl+c", kitty_flags=1), "\x1b[99;5u")
        self.assertEqual(encode_key("enter", kitty_flags=1), "\r")
        self.assertEqual(encode_key("shift+tab", kitty_flags=1), "\x1b[Z")

    def test_split_action_and_to_items(self):
        self.assertEqual(split_action(None), [])
        self.assertEqual(split_action(""), [])
        self.assertEqual(split_action("esc"), ["esc"])
        self.assertEqual(split_action(["esc", "", None, 3, "enter"]), ["esc", "enter"])
        # Built-in "@" steps are skipped; "text:" keeps the rest verbatim, colons included.
        self.assertEqual(to_items(["@mic", "text:a:b", "enter"]),
                         [{"text": "a:b"}, {"key": "enter"}])
        with self.assertRaises(KeyError):
            to_items(["hyper+q"])

    def test_default_mapping_is_valid(self):
        check_mapping_steps(encode_key)  # raises on unknown keys / actions


class ControlsTest(unittest.TestCase):
    def make(self, holds=("ps",)):
        return ControlTracker(C.DEFAULTS, lambda n: n in holds)

    def feed(self, tr, report, t):
        return tr.update(parse_input(report), t)

    def test_press_once(self):
        tr = self.make()
        self.assertEqual(self.feed(tr, usb_report(b0=0x28), 0.0), ["cross"])
        self.assertEqual(self.feed(tr, usb_report(b0=0x28), 0.1), [])
        self.assertEqual(self.feed(tr, usb_report(), 0.2), [])

    def test_dpad_repeat(self):
        tr = self.make()
        self.assertEqual(self.feed(tr, usb_report(b0=0x00), 0.0), ["up"])
        self.assertEqual(self.feed(tr, usb_report(b0=0x00), 0.2), [])
        self.assertEqual(self.feed(tr, usb_report(b0=0x00), 0.36), ["up"])
        self.assertEqual(self.feed(tr, usb_report(b0=0x00), 0.44), ["up"])

    def test_hold_vs_tap(self):
        tr = self.make()
        self.assertEqual(self.feed(tr, usb_report(b2=0x01), 0.0), [])
        self.assertEqual(self.feed(tr, usb_report(), 0.1), ["ps"])
        self.assertEqual(self.feed(tr, usb_report(b2=0x01), 1.0), [])
        self.assertEqual(self.feed(tr, usb_report(b2=0x01), 1.7), ["ps_hold_ready"])
        self.assertEqual(self.feed(tr, usb_report(b2=0x01), 1.8), [])
        self.assertEqual(self.feed(tr, usb_report(), 1.9), ["ps_hold"])

    def test_modifier_and_button_in_one_report(self):
        tr = self.make()
        self.assertEqual(self.feed(tr, usb_report(b0=0x28, b1=0x02), 0.0), ["r1+cross"])
        self.assertEqual(self.feed(tr, usb_report(), 0.1), [])  # no R1 tap (/) afterwards

    def test_wheel_takes_a_stick_already_pushed(self):
        tr = self.make()
        self.assertEqual(self.feed(tr, usb_report(ly=0), 0.0), ["stick_up"])
        out = []
        for i, t in enumerate((0.1, 0.5, 0.6, 0.7, 0.8)):
            out += self.feed(tr, usb_report(b0=0x88, ly=0), t)  # △ held, stick still up
        self.assertNotIn("stick_up", out)  # no arrow repeats while it steers the wheel
        self.assertEqual(self.feed(tr, usb_report(ly=0), 0.9), ["wheel_pick:0"])
        self.assertEqual(self.feed(tr, usb_report(), 1.0), [])

    def test_r1_triangle_combo_does_not_steer_the_wheel(self):
        tr = self.make()
        self.feed(tr, usb_report(b1=0x02), 0.0)
        self.assertEqual(self.feed(tr, usb_report(b0=0x88, b1=0x02), 0.1), ["r1+triangle"])
        self.assertEqual(self.feed(tr, usb_report(b0=0x88), 0.2), [])          # R1 up, △ held
        self.assertEqual(self.feed(tr, usb_report(b0=0x88, rx=255), 0.3), ["rstick_right"])
        self.assertEqual(self.feed(tr, usb_report(), 0.4), [])
        self.assertIsNone(tr.wheel)

    def test_combos(self):
        tr = self.make()
        self.assertEqual(self.feed(tr, usb_report(b2=0x01), 0.0), [])             # PS down
        self.assertEqual(self.feed(tr, usb_report(b0=0x00, b2=0x01), 0.1), ["ps+up"])
        self.assertEqual(self.feed(tr, usb_report(b0=0x00, b2=0x01), 0.5), ["ps+up"])  # repeats
        self.assertEqual(self.feed(tr, usb_report(b2=0x01), 0.6), [])
        self.assertEqual(self.feed(tr, usb_report(b2=0x01), 1.5), [])             # no hold after a combo
        self.assertEqual(self.feed(tr, usb_report(), 1.6), [])                    # nor a tap
        self.assertEqual(self.feed(tr, usb_report(b1=0x02), 2.0), [])             # R1 down
        self.assertEqual(self.feed(tr, usb_report(b0=0x28, b1=0x02), 2.1), ["r1+cross"])
        self.assertEqual(self.feed(tr, usb_report(b1=0x02), 2.2), [])
        self.assertEqual(self.feed(tr, usb_report(), 2.3), [])
        self.assertEqual(self.feed(tr, usb_report(b1=0x02), 3.0), [])
        self.assertEqual(self.feed(tr, usb_report(), 3.1), ["r1"])                # plain tap
        self.assertEqual(self.feed(tr, usb_report(b1=0x01), 4.0), [])             # L1 down
        self.assertEqual(self.feed(tr, usb_report(b0=0x18, b1=0x01), 4.1), ["l1+square"])
        self.assertEqual(self.feed(tr, usb_report(), 4.2), [])
        self.assertEqual(self.feed(tr, usb_report(b1=0x01), 5.0), [])
        self.assertEqual(self.feed(tr, usb_report(), 5.1), ["l1"])
        # Right stick left/right (session switching) does not repeat.
        self.assertEqual(self.feed(tr, usb_report(rx=255), 6.0), ["rstick_right"])
        self.assertEqual(self.feed(tr, usb_report(rx=255), 7.0), [])
        self.assertEqual(self.feed(tr, usb_report(), 7.1), [])

    def test_prompt_wheel(self):
        tr = self.make()
        tri = 0x88
        self.assertEqual(self.feed(tr, usb_report(b0=tri), 0.0), [])
        self.assertEqual(self.feed(tr, usb_report(b0=tri, ry=0), 0.1), ["wheel:0"])
        self.assertEqual(self.feed(tr, usb_report(b0=tri, rx=255), 0.2), ["wheel:2"])
        self.assertEqual(self.feed(tr, usb_report(b0=tri, rx=255), 0.3), [])
        self.assertEqual(self.feed(tr, usb_report(b0=tri), 0.4), [])              # stick back: keep 2
        self.assertEqual(self.feed(tr, usb_report(), 0.5), ["wheel_pick:2"])
        self.assertEqual(self.feed(tr, usb_report(b0=tri), 1.0), [])
        self.assertEqual(self.feed(tr, usb_report(), 1.1), ["triangle"])          # tap = continue
        # The left stick steers too (and sends no arrow keys meanwhile).
        self.assertEqual(self.feed(tr, usb_report(b0=tri), 2.0), [])
        self.assertEqual(self.feed(tr, usb_report(b0=tri, lx=255), 2.1), ["wheel:2"])
        self.assertEqual(self.feed(tr, usb_report(b0=tri, lx=255), 2.6), [])
        self.assertEqual(self.feed(tr, usb_report(b0=tri), 2.7), [])
        self.assertEqual(self.feed(tr, usb_report(), 2.8), ["wheel_pick:2"])
        self.assertEqual(self.feed(tr, usb_report(), 2.9), [])
        # Held without picking: tick at hold_ms, release cancels (no "continue").
        self.assertEqual(self.feed(tr, usb_report(b0=tri), 3.0), [])
        self.assertEqual(self.feed(tr, usb_report(b0=tri), 3.7), ["triangle_hold_ready"])
        self.assertEqual(self.feed(tr, usb_report(), 4.9), [])

    def test_push_to_talk(self):
        tr = self.make()
        self.assertEqual(self.feed(tr, usb_report(b2=0x04), 0.0), ["mic"])
        self.assertEqual(self.feed(tr, usb_report(), 0.2), [])                    # tap: toggle only
        self.assertEqual(self.feed(tr, usb_report(b2=0x04), 1.0), ["mic"])
        self.assertEqual(self.feed(tr, usb_report(), 1.8), ["mic_up"])            # held: stop on release

    def test_trigger_full_and_stick(self):
        tr = self.make()
        self.assertEqual(self.feed(tr, usb_report(r2=250), 0.0), ["r2_full"])
        self.assertEqual(self.feed(tr, usb_report(r2=200), 0.1), [])  # hysteresis keeps it held
        self.assertEqual(self.feed(tr, usb_report(r2=10), 0.2), [])
        self.assertEqual(self.feed(tr, usb_report(ly=0), 0.3), ["stick_up"])
        self.assertEqual(self.feed(tr, usb_report(rx=255), 0.4), ["rstick_right"])

    def test_swipe(self):
        tr = self.make()
        self.feed(tr, usb_report(touch=(200, 500)), 0.0)
        self.feed(tr, usb_report(touch=(900, 520)), 0.05)
        self.assertEqual(self.feed(tr, usb_report(), 0.1), ["swipe_right"])


class EffectsTest(unittest.TestCase):
    def test_light(self):
        self.assertEqual(light_at({"kind": "solid", "color": [1, 2, 3]}, 5), (1, 2, 3))
        b0 = light_at({"kind": "breathe", "color": [0, 0, 200], "period": 2, "min": 0.2}, 0)
        b1 = light_at({"kind": "breathe", "color": [0, 0, 200], "period": 2, "min": 0.2}, 1)
        self.assertEqual(b0, (0, 0, 200))
        self.assertEqual(b1, (0, 0, 40))

    def test_rumble(self):
        p = RumblePlayer()
        p.play([[100, 0, 100], [0, 50, 100]], 10.0)
        self.assertEqual(p.at(10.05), (100, 0))
        self.assertEqual(p.at(10.15), (0, 50))
        self.assertEqual(p.at(10.25), (0, 0))
        self.assertFalse(p.active)


class FakeConn:
    def __init__(self):
        self.sent = []

    def sendall(self, data):
        self.sent.append(data)


NO_DESKTOP = (lambda: None, lambda prompt=False: False, lambda items, gap: None)


class DaemonLogicTest(unittest.TestCase):
    def setUp(self):
        self.d = Daemon(C.load_config(), None, desktop=NO_DESKTOP, mic_probe=lambda: False,
                        resolver=make_resolver())

    def ev(self, event, **data):
        self.d.handle_event({"op": "event", "source": "claude", "event": event, "session": "s1",
                             "cwd": "/tmp/proj", "wrapper": data.pop("wrapper", None), "data": data})

    def test_done_survives_idle_prompt_and_late_events(self):
        self.ev("UserPromptSubmit")
        self.ev("Stop")
        s = self.d.sessions["claude:s1"]
        self.ev("Notification", notification_type="idle_prompt")
        self.ev("PostToolUse")
        self.assertEqual(s.state, "done")

    def test_compact_keeps_the_turn_busy(self):
        self.ev("UserPromptSubmit")
        self.ev("SessionStart", source="compact")
        self.assertEqual(self.d.sessions["claude:s1"].state, "thinking")

    def test_odd_config_values_keep_the_defaults(self):
        cfg = C.deep_merge(C.DEFAULTS, {"mapping": None, "listening": None, "states": {"done": None},
                                        "idle_shutdown_minutes": None, "sounds": "loud"})
        self.assertEqual(cfg["mapping"], C.DEFAULTS["mapping"])
        self.assertEqual(cfg["states"]["done"], C.DEFAULTS["states"]["done"])
        self.assertEqual(cfg["idle_shutdown_minutes"], C.DEFAULTS["idle_shutdown_minutes"])
        self.assertEqual(cfg["sounds"], C.DEFAULTS["sounds"])
        self.assertEqual(C.deep_merge(C.DEFAULTS, [1]), C.DEFAULTS)
        # null still unbinds a control
        self.assertIsNone(C.deep_merge(C.DEFAULTS, {"mapping": {"cross": None}})["mapping"]["cross"])

    def test_config_values_of_the_wrong_kind_keep_the_defaults_and_are_reported(self):
        problems = []
        cfg = C.deep_merge(C.DEFAULTS, {
            "hold_ms": "600",            # text where a number belongs: this used to leave every button dead
            "idle_light": 1,             # a number where true or false belongs
            "brightness": 0.5, "repeat_rate_ms": 50.5, "rumble_levels": [0, 0.5, 1],  # fine
            "progress_leds": [1, "x"],   # a list of numbers stays one
            "approve_buttons": "cross",
            "hold_m": 5,                 # a typo
            "_note": "mine",             # a comment
            "sounds": {"volume": "loud", "cues": {"done": "Hero"}},
            "mapping": {"cross": 5, "circle": None, "square": ["esc", "esc"], "my_combo": "enter"},
            "profiles": {"codex": {"cross": 7, "circle": "ctrl+c"}, "mine": "x", "vim": {"cross": ":w"}},
        }, problems=problems)
        D = C.DEFAULTS
        self.assertEqual((cfg["hold_ms"], cfg["idle_light"], cfg["progress_leds"], cfg["approve_buttons"]),
                         (D["hold_ms"], D["idle_light"], D["progress_leds"], D["approve_buttons"]))
        self.assertEqual((cfg["brightness"], cfg["repeat_rate_ms"], cfg["rumble_levels"]), (0.5, 50.5, [0, 0.5, 1]))
        self.assertEqual((cfg["sounds"]["volume"], cfg["sounds"]["cues"]["done"]), (D["sounds"]["volume"], "Hero"))
        self.assertEqual(cfg["mapping"]["cross"], D["mapping"]["cross"])
        self.assertIsNone(cfg["mapping"]["circle"])
        self.assertEqual((cfg["mapping"]["square"], cfg["mapping"]["my_combo"]), (["esc", "esc"], "enter"))
        self.assertEqual(cfg["profiles"]["codex"], {"circle": "ctrl+c"})
        self.assertEqual(cfg["profiles"]["vim"], {"cross": ":w"})
        self.assertNotIn("mine", cfg["profiles"])
        text = "\n".join(problems)
        for needle in ('"hold_ms" should be a number, not text: using the default',
                       '"idle_light" should be true or false, not a number',
                       '"progress_leds" should be a list of numbers',
                       '"approve_buttons" should be a list of text, not text',
                       '"hold_m" is not a setting',
                       '"sounds.volume" should be a number, not text',
                       '"mapping.cross" should be text, a list of text, or null, not a number: using the default',
                       '"profiles.codex.cross" should be text, a list of text, or null, not a number: left out',
                       '"profiles.mine" should be an object, not text: left out'):
            self.assertIn(needle, text)
        self.assertEqual(len(problems), 9, problems)
        # The same from the file, the way the daemon and `padpilot doctor` read it.
        C.CONFIG_PATH.write_text('{"hold_ms": "600", "rumble_scale": 0.6}')
        try:
            problems = []
            cfg = C.load_config(problems)
            self.assertEqual((cfg["hold_ms"], cfg["rumble_scale"], len(problems)), (D["hold_ms"], 0.6, 1))
            C.CONFIG_PATH.write_text("{ not json")
            problems = []
            self.assertEqual(C.load_config(problems)["hold_ms"], D["hold_ms"])
            self.assertIn("cannot be read", problems[0])
        finally:
            C.CONFIG_PATH.unlink()
        self.assertEqual(C.load_config([]), C.DEFAULTS)  # and nothing to report without a file

    def test_a_fault_that_repeats_is_logged_once_a_minute(self):
        import logging
        from padpilot import daemon as D
        records = []

        class Keep(logging.Handler):
            def emit(self, r):
                records.append(r.getMessage())
        h = Keep()
        D.log.addHandler(h)
        try:
            D._errors.clear()
            self.d.cfg["hold_ms"] = "600"  # as if a wrong value had got past the checks
            st = InputState()
            st.buttons["cross"] = True
            for _ in range(250):  # one second of input reports with a button held
                self.d._handle_input(st, time.monotonic())
            self.assertEqual(len(records), 1)
            for seen in D._errors.values():
                seen[0] -= 61  # a minute later
            self.d._handle_input(st, time.monotonic())
            self.assertEqual(len(records), 2)
            self.assertIn("249 more like it", records[1])
        finally:
            D.log.removeHandler(h)
            D._errors.clear()

    def test_a_bad_message_does_not_end_the_connection(self):
        from padpilot.daemon import _serve_conn
        import threading
        ours, theirs = socket.socketpair()
        th = threading.Thread(target=_serve_conn, args=(self.d, theirs), daemon=True)
        th.start()
        try:
            f = ours.makefile("rb")
            ours.sendall(b'[1, 2]\n"text"\n{"op": "rumble", "pattern": [1]}\n')  # not objects; a name that is a list
            self.assertEqual(json.loads(f.readline()), {"ok": False})
            ours.sendall(b'{"op": "attach"}\n')  # no wrapper id
            self.assertEqual(json.loads(f.readline()), {"ok": False})
            ours.sendall(b'{"op": "ping"}\n')
            self.assertTrue(json.loads(f.readline())["ok"])
            self.assertEqual(self.d.targets, [])
        finally:
            ours.close()
            th.join(2)

    def test_odd_tool_kinds_and_a_failing_context_read_do_not_stop_events(self):
        self.d.cfg["tool_kinds"] = ["Bash", ["^Read$"], [5, {"color": [1, 2, 3]}], ["^Bash$", {"color": [9, 9, 9]}]]
        self.ev("UserPromptSubmit")
        self.ev("PreToolUse", tool_name="Bash")
        self.assertEqual(self.d._tool_kind("Bash"), {"color": [9, 9, 9]})
        self.d.frame(time.monotonic())

        def broken(s):
            raise ValueError("a transcript of another shape")
        self.d._update_context = broken
        self.ev("Stop")
        self.assertEqual(self.d.sessions["claude:s1"].state, "done")

    def test_a_bad_mapping_does_not_kill_the_input_loop(self):
        self.d.cfg["mapping"]["cross"] = 5
        self.assertIsNone(self.d._guarded(self.d.handle_control, "cross"))

    def test_controller_shared_only_when_configured(self):
        self.assertFalse(self.d._want_shared())  # exclusive: macOS must not see the PS button
        self.d.practice = Target("watch", "watch", "", FakeConn())
        self.assertFalse(self.d._want_shared())  # practice too: the page reads the daemon
        self.d.practice = None
        self.d.cfg["share_controller"] = True
        self.assertTrue(self.d._want_shared())

    def test_set_shared_open_without_the_c_switch_is_harmless(self):
        from padpilot.dualsense import set_shared_open
        class NoLib: __file__ = "/nonexistent/hid.so"
        self.assertFalse(set_shared_open(NoLib, True))

    def test_lost_controller_forgets_held_buttons(self):
        self.d.tracker.down["ps"] = 0.0
        self.d._controller_lost()
        self.assertEqual(self.d.tracker.down, {})

    def test_locked_pad_leaves_approvals_to_the_screen(self):
        self.d.dev = object()
        self.d.locked = True
        t = time.monotonic()
        self.assertIsNone(self.d.request_approval({"op": "approval", "source": "claude", "session": "s1",
                                                   "timeout": 5, "data": {"tool_name": "Bash"}}))
        self.assertLess(time.monotonic() - t, 1)

    def test_target_that_stops_reading_is_dropped(self):
        a, b = socket.socketpair()
        try:
            t = Target("w", "claude", "x", a)
            start = time.monotonic()
            ok = all(t.send({"op": "type", "items": [{"text": "x" * 20000}]}) for _ in range(40))
            self.assertFalse(ok)
            self.assertLess(time.monotonic() - start, 3)
        finally:
            a.close()
            b.close()

    def test_lifecycle(self):
        self.ev("SessionStart", source="startup")
        s = self.d.sessions["claude:s1"]
        self.assertEqual(s.state, "idle")
        self.ev("UserPromptSubmit")
        self.assertEqual(s.state, "thinking")
        self.ev("PreToolUse", tool_name="Bash")
        self.assertEqual(s.state, "tool")
        self.ev("PermissionRequest", tool_name="Bash")
        self.assertEqual(s.state, "permission")
        o = self.d.frame(s.since + 0.01)
        self.assertEqual(o.trigger_right[0], 0x25)
        self.assertGreater(o.rumble_left, 0)  # attention rumble
        self.ev("PostToolUse")
        self.assertEqual(s.state, "thinking")
        self.ev("Stop")
        self.assertEqual(s.state, "done")
        self.d.frame(s.since + 21)
        self.assertEqual(s.state, "done")  # stays green until a button is pressed
        self.assertFalse(s.reminded)
        self.d.frame(s.since + 601)
        self.assertTrue(s.reminded)  # one reminder
        self.d.handle_control("l3")
        self.assertEqual(s.state, "idle")
        self.ev("SessionEnd")
        self.assertNotIn("claude:s1", self.d.sessions)

    def test_stale_hook_sessions_expire(self):
        self.ev("UserPromptSubmit")
        s = self.d.sessions["claude:s1"]
        self.d.frame(s.updated + 11 * 60)
        self.assertEqual(s.state, "idle")
        self.d.frame(s.updated + 31 * 60)
        self.assertNotIn("claude:s1", self.d.sessions)

    def test_a_finished_session_and_its_card_wait_for_you(self):
        self.ev("UserPromptSubmit", prompt="do it")
        self.ev("PreToolUse", tool_name="mcp__ccd_turn__wrap_up", tool_input={"actions": [{"label": "Yes"}]})
        self.ev("Stop")
        s = self.d.sessions["claude:s1"]
        self.d.frame(s.updated + 31 * 60)  # back from lunch: still green
        self.assertEqual(self.d.sessions["claude:s1"].state, "done")
        self.d.handle_control("l3")  # any button: acknowledged
        self.assertEqual(s.state, "idle")
        self.d.frame(s.updated + 31 * 60)  # the card can still be answered
        self.assertEqual(self.d.sessions["claude:s1"].replies(), 1)
        self.d.frame(s.updated + 13 * 3600)  # but not for ever
        self.assertNotIn("claude:s1", self.d.sessions)

    def test_an_agent_started_inside_a_wrapped_session_is_not_that_session(self):
        self.d.attach(Target("w-a", "claude", "a", FakeConn()))

        def ev(event, session, **data):
            self.d.handle_event({"op": "event", "source": "claude", "event": event, "session": session,
                                 "cwd": "/tmp/proj", "wrapper": "w-a", "data": data})
        ev("SessionStart", "outer", source="startup")
        ev("UserPromptSubmit", "outer", prompt="the real task")
        ev("PreToolUse", "outer", tool_name="Bash")  # it runs `claude -p ...`, which inherits the wrapper id
        ev("SessionStart", "inner", source="startup")
        ev("UserPromptSubmit", "inner", prompt="nested prompt")
        ev("PreToolUse", "inner", tool_name="Read")
        ev("Stop", "inner")
        ev("SessionEnd", "inner")
        s = self.d.sessions["w-a"]
        self.assertEqual((s.state, s.last_prompt, s.tools), ("tool", "the real task", 1))
        ev("PostToolUse", "outer", tool_name="Bash")
        ev("Stop", "outer")
        self.assertEqual(s.state, "done")
        # The wrapped agent itself changing session id is followed: /clear ...
        ev("SessionEnd", "outer", reason="clear")
        ev("SessionStart", "outer2", source="clear")
        ev("UserPromptSubmit", "outer2", prompt="after clear")
        self.assertEqual(self.d.sessions["w-a"].state, "thinking")
        # ... /resume, even in the middle of a turn ...
        ev("SessionStart", "outer3", source="resume")
        ev("UserPromptSubmit", "outer3", prompt="resumed")
        self.assertEqual(self.d.sessions["w-a"].last_prompt, "resumed")
        # ... and a fresh start while the session rests (the agent was restarted in its shell).
        ev("Stop", "outer3")
        ev("SessionStart", "outer4", source="startup")
        ev("UserPromptSubmit", "outer4", prompt="restarted")
        self.assertEqual(self.d.sessions["w-a"].last_prompt, "restarted")
        self.d.detach("w-a")
        self.assertEqual((self.d.wrapper_owner, self.d.nested), ({}, set()))

    def test_a_reconnected_wrapper_survives_the_cleanup_of_its_old_connection(self):
        from padpilot.daemon import _serve_conn
        import threading
        links = []
        for _ in range(2):  # the same wrapper attaches twice: it reconnected
            ours, theirs = socket.socketpair()
            th = threading.Thread(target=_serve_conn, args=(self.d, theirs), daemon=True)
            th.start()
            ours.sendall(b'{"op": "attach", "wrapper": "w-x", "agent": "claude", "label": "x"}\n')
            self.assertEqual(json.loads(ours.makefile("rb").readline())["ok"], True)
            links.append((ours, th))
        self.ev("PermissionRequest", wrapper="w-x")
        new = self.d.targets[-1]
        links[0][0].close()  # only now is the old connection cleaned up
        links[0][1].join(2)
        self.assertEqual(self.d.targets, [new])
        self.assertEqual((self.d.focus, self.d.sessions["w-x"].state), ("w-x", "permission"))
        links[1][0].close()  # the wrapper itself ends
        links[1][1].join(2)
        self.assertEqual((self.d.targets, self.d.focus), ([], None))
        self.assertNotIn("w-x", self.d.sessions)
        # By id, as before.
        self.d.attach(Target("w-y", "claude", "y", FakeConn()))
        self.d.detach("w-y")
        self.assertEqual(self.d.targets, [])

    def test_housekeeping_does_not_need_a_controller(self):
        import threading
        self.ev("UserPromptSubmit")
        s = self.d.sessions["claude:s1"]
        for _ in range(50):  # every tool call adds a flash
            self.d._flash("tool_start")
        s.updated = time.monotonic() - 11 * 60  # no event for 11 minutes
        th = threading.Thread(target=self.d.device_loop, daemon=True)  # no controller: no frame is drawn
        th.start()
        try:
            for _ in range(60):
                if s.state == "idle" and not self.d.flashes:
                    break
                time.sleep(0.05)
            self.assertEqual((s.state, self.d.flashes), ("idle", []))
            s.updated = time.monotonic() - 31 * 60
            for _ in range(60):
                if "claude:s1" not in self.d.sessions:
                    break
                time.sleep(0.05)
            self.assertNotIn("claude:s1", self.d.sessions)
        finally:
            self.d.running = False
            th.join(2)

    def test_controls_go_to_focused_wrapper(self):
        a, b = FakeConn(), FakeConn()
        self.d.attach(Target("w-a", "claude", "a", a))
        self.d.attach(Target("w-b", "codex", "b", b))
        self.assertEqual(self.d.focus, "w-b")
        self.d.handle_control("cross")
        self.assertIn(b'"key": "enter"', b.sent[-1])
        self.assertEqual(a.sent, [])
        self.d.handle_control("options")  # codex profile overrides options
        self.assertIn(b'"ctrl+t"', b.sent[-1])
        self.d.handle_control("create")   # cycle focus
        self.assertEqual(self.d.focus, "w-a")
        self.d.handle_control("triangle")
        self.assertIn(b'"text": "continue"', a.sent[-1])

    def test_permission_steals_focus_and_esc_resets(self):
        a, b = FakeConn(), FakeConn()
        self.d.attach(Target("w-a", "claude", "a", a))
        self.d.attach(Target("w-b", "claude", "b", b))
        self.ev("PermissionRequest", wrapper="w-a")
        self.assertEqual(self.d.focus, "w-a")
        self.d.handle_control("circle")
        self.assertEqual(self.d.sessions["w-a"].state, "idle")

    def test_mic_lock(self):
        a = FakeConn()
        self.d.attach(Target("w-a", "claude", "a", a))
        self.d.handle_control("ps+mic")
        self.d.handle_control("cross")
        self.assertEqual(a.sent, [])
        self.assertEqual(self.d.frame(0).mic_led, 1)
        self.d.handle_control("ps+mic")
        self.d.handle_control("cross")
        self.assertEqual(len(a.sent), 1)

    def test_hook_approval(self):
        import threading
        self.d.dev = object()  # pretend a controller is connected
        self.d.last_input = time.monotonic()  # ... and in use
        result = {}
        th = threading.Thread(target=lambda: result.update(
            d=self.d.request_approval({"source": "claude", "session": "s9", "timeout": 5, "data": {}})))
        th.start()
        for _ in range(100):
            if self.d.approvals:
                break
            threading.Event().wait(0.01)
        self.d.approvals[0].created -= 1  # the request has been there for a moment
        self.d.handle_control("r2_full")
        th.join(2)
        self.assertEqual(result.get("d"), "allow")
        self.d.dev = None
        self.assertIsNone(self.d.request_approval({"source": "claude", "session": "s9", "timeout": 5}))

    def ask(self, d=None, timeout=5, **data):
        """Start a hook approval request in a thread; returns (thread, result dict)."""
        import threading
        d = d or self.d
        d.last_input = time.monotonic()  # the controller is in use
        result = {}
        th = threading.Thread(target=lambda: result.update(
            d=d.request_approval({"source": "claude", "session": "s9", "timeout": timeout, "data": data})))
        th.start()
        for _ in range(200):
            if d.approvals or not th.is_alive():
                break
            time.sleep(0.005)
        return th, result

    def test_a_request_is_held_only_while_the_controller_is_in_use(self):
        self.d.dev = object()
        other = [None]  # seconds since keyboard or mouse were used; None: cannot be told
        self.d.keyboard_idle = lambda: other[0]

        def held():
            t = time.monotonic()
            self.d.request_approval({"source": "claude", "session": "s9", "timeout": 0.3, "data": {}})
            return time.monotonic() - t > 0.25
        self.assertFalse(held())  # plugged in, never touched: the dialog comes at once
        self.d.last_input = time.monotonic() - 60  # pressed a minute ago
        self.assertTrue(held())
        self.d.last_input = time.monotonic() - 1200  # 20 minutes ago ...
        other[0] = 30.0  # ... and the keyboard since: at the computer
        self.assertFalse(held())
        other[0] = 3000.0  # ... and nothing else since: still on the couch, watching a long turn
        self.assertTrue(held())
        other[0] = None  # where that cannot be told, only the time counts
        self.assertFalse(held())
        self.d.cfg["hook_approval_pad_idle_s"] = 0  # 0: always held
        self.assertTrue(held())
        # A press on the controller counts as use; a scripted one does not.
        self.d.cfg["hook_approval_pad_idle_s"] = 300
        self.d.last_input = -1e12
        self.d.handle_control("ps", injected=True)
        self.assertFalse(held())
        st = InputState()
        st.buttons["ps"] = True
        self.d._handle_input(st, time.monotonic())
        self.assertTrue(held())
        self.d.dev = None  # (status() reads the real controller's transport)
        self.assertLess(self.d.status()["pad_idle_s"], 2)

    def test_a_press_made_as_the_request_appears_does_not_answer_it(self):
        self.d.dev = object()
        th, result = self.ask()
        self.d.handle_control("cross")  # already on its way when the request appeared
        self.assertEqual(len(self.d.approvals), 1)
        self.assertEqual(self.d.flashes[-1].color, [255, 0, 0])  # the "denied" buzz
        self.d.handle_control("triangle")  # handing it to the screen is harmless: no wait
        th.join(2)
        self.assertEqual(result, {"d": None})
        th, result = self.ask()
        self.d.approvals[0].created -= 1  # a moment later the same press counts
        self.d.handle_control("cross")
        th.join(2)
        self.assertEqual(result, {"d": "allow"})

    def test_a_scripted_press_does_not_answer_a_request(self):
        self.d.dev = object()
        th, result = self.ask()
        self.d.approvals[0].created -= 1
        self.d.handle_control("cross", injected=True)  # `padpilot press cross`
        self.assertEqual(len(self.d.approvals), 1)
        self.d.cfg["scripted_input_answers_permission"] = True  # test scripts may opt in
        self.d.handle_control("cross", injected=True)
        th.join(2)
        self.assertEqual(result, {"d": "allow"})

    def test_practice_mode_hands_requests_to_the_screen(self):
        self.d.dev = object()
        th, result = self.ask()
        w = Target("watch", "", "", FakeConn())
        self.d.add_watcher(w, practice=True)  # a request already waiting goes to the screen
        th.join(2)
        self.assertEqual(result, {"d": None})
        t = time.monotonic()  # and a new one is not held at all
        self.assertIsNone(self.d.request_approval({"source": "claude", "session": "s9", "timeout": 5, "data": {}}))
        self.assertLess(time.monotonic() - t, 0.5)

    def ev9(self, event, **data):
        """An event of the session `ask` asks for."""
        self.d.handle_event({"op": "event", "source": "claude", "event": event, "session": "s9",
                             "cwd": "/tmp/proj", "wrapper": None, "data": data})

    def test_a_request_answered_on_screen_is_let_go(self):
        # The agent's own dialog is up while a request is held. Answered there, the tool runs
        # and the hook is left waiting: the next ✕ must not go to a request that is gone.
        self.d.dev = object()
        self.ev9("PreToolUse", tool_name="Bash", call="k1", tool_use_id="t1")
        th, result = self.ask(tool_name="Bash", call="k1")
        self.assertEqual(self.d.approvals[0].call, "t1")  # a request names no call; its PreToolUse did
        self.ev9("PostToolUse", tool_name="Read", tool_use_id="t0")  # another call of the session ends
        self.assertEqual(len(self.d.approvals), 1)
        self.ev9("PostToolUse", tool_name="Bash", tool_use_id="t1")  # allowed on screen: it has run
        th.join(2)
        self.assertEqual((result, self.d.approvals), ({"d": None}, []))
        s = self.d.sessions["claude:s9"]
        self.assertEqual((s.state, s.calls), ("thinking", {}))
        # The same for a call that failed, and calls denied on screen do not pile up.
        self.ev9("PreToolUse", tool_name="Bash", call="k2", tool_use_id="t2")
        th, result = self.ask(tool_name="Bash", call="k2")
        self.ev9("PostToolUseFailure", tool_name="Bash", tool_use_id="t2")
        th.join(2)
        self.assertEqual((result, self.d.approvals), ({"d": None}, []))
        for i in range(200):
            self.ev9("PreToolUse", tool_name="Bash", call=f"k{i}", tool_use_id=f"t{i}")
        self.assertEqual(len(s.calls), 64)
        self.assertIn("k199", s.calls)
        self.ev9("PreToolUse", tool_name="Bash", call="", tool_use_id="t999")  # an input the hook could not name
        self.assertNotIn("", s.calls)
        th, result = self.ask(tool_name="Bash", call="")
        self.assertEqual(self.d.approvals[0].call, "")
        self.ev9("Stop")
        th.join(2)

    def test_the_end_of_a_turn_lets_its_requests_go(self):
        self.d.dev = object()
        for event, data in (("Stop", {}), ("StopFailure", {}), ("UserPromptSubmit", {}),
                            ("SessionStart", {"source": "resume"}), ("SessionEnd", {})):
            th, result = self.ask(tool_name="Bash", call="k1")  # (its PreToolUse was not seen)
            self.assertEqual(self.d.approvals[0].call, "")
            self.ev9("PostToolUse", tool_name="Bash", tool_use_id="t1")  # ... so this says nothing
            self.ev("Stop")  # nor does another session,
            self.ev9("SessionStart", source="compact")  # or compacting: the turn goes on
            self.assertEqual(len(self.d.approvals), 1, event)
            self.ev9(event, **data)
            th.join(2)
            self.assertEqual((result, self.d.approvals), ({"d": None}, []), event)

    def test_no_controller_does_not_delay_a_request(self):
        d = Daemon(C.load_config(), object(), desktop=NO_DESKTOP, mic_probe=lambda: False,
                   resolver=make_resolver())  # hidapi is there, the controller is not
        d.started -= 10  # not the daemon's first seconds
        t = time.monotonic()
        self.assertIsNone(d.request_approval({"source": "claude", "session": "s9", "timeout": 45, "data": {}}))
        self.assertLess(time.monotonic() - t, 0.5)

    def test_enter_does_not_confirm_a_prompt_that_just_appeared(self):
        a, b = FakeConn(), FakeConn()
        self.d.attach(Target("w-a", "claude", "a", a))
        self.d.attach(Target("w-b", "claude", "b", b))
        self.ev("PermissionRequest", wrapper="w-a")  # focus jumps to a
        self.d.handle_control("cross")  # ✕ was meant for b
        self.assertEqual((a.sent, b.sent), ([], []))
        self.d.handle_control("down")  # other keys still reach the prompt
        self.assertIn(b'"down"', a.sent[-1])
        self.d.sessions["w-a"].since -= 1  # a moment later
        n = len(a.sent)
        self.d.handle_control("cross", injected=True)  # a scripted press is no answer either
        self.assertEqual(len(a.sent), n)
        self.d.handle_control("cross")
        self.assertIn(b'"enter"', a.sent[-1])
        self.assertEqual(self.d.sessions["w-a"].state, "tool")

    def test_socket_presses_and_text_do_not_answer_a_request(self):
        from padpilot.daemon import _serve_conn
        import threading
        conn = FakeConn()
        self.d.attach(Target("w-a", "claude", "a", conn))
        self.ev("PermissionRequest", wrapper="w-a")
        self.d.sessions["w-a"].since -= 1
        ours, theirs = socket.socketpair()
        th = threading.Thread(target=_serve_conn, args=(self.d, theirs), daemon=True)
        th.start()
        try:
            f = ours.makefile("rb")
            ours.sendall(b'{"op": "send", "text": "1"}\n')
            self.assertEqual(json.loads(f.readline()), {"ok": False})
            ours.sendall(b'{"op": "control", "name": "cross"}\n')
            self.assertEqual(json.loads(f.readline()), {"ok": True})
            self.assertEqual(conn.sent, [])
            self.ev("PostToolUse", wrapper="w-a")  # answered on the keyboard: text goes through again
            ours.sendall(b'{"op": "send", "text": "hi"}\n')
            self.assertEqual(json.loads(f.readline()), {"ok": True})
            self.assertIn(b'"text": "hi"', conn.sent[-1])
        finally:
            ours.close()
            th.join(2)


class DesktopKeysTest(unittest.TestCase):
    CLAUDE = "com.anthropic.claudefordesktop"

    def setUp(self):
        self.front = self.CLAUDE
        self.trusted = True
        self.posted = []
        fake = (lambda: self.front, lambda prompt=False: self.trusted,
                lambda items, gap: self.posted.append(items))
        self.d = Daemon(C.load_config(), None, desktop=fake, resolver=make_resolver())

    def wait_posted(self, n):
        for _ in range(100):
            if len(self.posted) >= n:
                return
            time.sleep(0.01)

    def test_key_events(self):
        self.assertEqual(key_event("enter"), (36, 0))
        self.assertEqual(key_event("shift+tab"), (48, SHIFT))
        self.assertEqual(key_event("ctrl+c"), (8, CTRL))
        self.assertEqual(key_event("cmd+l"), (37, CMD))
        self.assertEqual(key_event("/"), (44, 0))
        self.assertEqual(key_event("up"), (126, 0))
        with self.assertRaises(KeyError):
            key_event("hyper+x")

    def test_all_default_keys_have_keycodes(self):
        check_mapping_steps(key_event)
        r = make_resolver()
        for a in ACTIONS:
            for k in r.resolve(a, "desktop") or []:
                key_event(k)
            for dest in ("claude", "codex"):
                for k in r.resolve(a, dest) or []:
                    if not k.startswith("text:"):
                        encode_key(k)

    def test_buttons_go_to_allowed_frontmost_app(self):
        self.d.handle_control("cross")
        self.d.handle_control("triangle")
        self.wait_posted(2)
        self.assertEqual(self.posted, [[{"key": "enter"}], [{"text": "continue"}, {"key": "enter"}]])

    def test_message_box_gets_focus_before_typing_not_before_arrows(self):
        calls = []
        fake = (lambda: self.front, lambda prompt=False: True,
                lambda items, gap: self.posted.append((list(calls), items)))
        d = Daemon(C.load_config(), None, desktop=fake, resolver=make_resolver(),
                   desktop_focus=lambda app: calls.append(app) or "focused (was AXButton)")
        d.handle_control("down")       # arrows act on whatever has focus (menus, lists)
        d.handle_control("triangle")   # typed text and Enter belong in the message box
        d.handle_control("square")
        d.handle_control("circle")     # Esc interrupts only from the message box
        self.wait_posted(4)
        self.assertEqual(self.posted, [
            ([], [{"key": "down"}]),
            ([self.CLAUDE], [{"text": "continue"}, {"key": "enter"}]),
            ([self.CLAUDE, self.CLAUDE], [{"key": "cmd+a"}, {"key": "backspace"}]),
            ([self.CLAUDE] * 3, [{"key": "esc"}]),
        ])

    def test_question_box_options_and_submit(self):
        calls = []
        fake = (lambda: self.front, lambda prompt=False: True, lambda items, gap: self.posted.append(items))
        d = Daemon(C.load_config(), None, desktop=fake, resolver=make_resolver(),
                   desktop_question=lambda app, qs, pick: calls.append((app, qs, pick)) or "ok")
        qs = [{"multiSelect": False, "options": ["A", "B", "C"]}]
        d.handle_event({"op": "event", "source": "claude", "event": "PreToolUse", "session": "s1",
                        "data": {"tool_name": "AskUserQuestion", "tool_input": {"questions": qs}}})
        d.handle_control("r1+circle")   # option 2
        d.handle_control("cross")       # Submit
        for _ in range(100):
            if len(calls) >= 2:
                break
            time.sleep(0.01)
        self.assertEqual(calls, [(self.CLAUDE, qs, 2), (self.CLAUDE, qs, None)])
        # The box's permission request is not an approval to answer with ✕.
        d.handle_event({"op": "event", "source": "claude", "event": "PermissionRequest", "session": "s1",
                        "data": {"tool_name": "AskUserQuestion"}})
        self.assertEqual(d.sessions["claude:s1"].state, "waiting")
        self.assertEqual(self.posted, [])  # no key went to the message box
        # Answered: the box is gone, so ✕ is a plain Enter again.
        d.handle_event({"op": "event", "source": "claude", "event": "PostToolUse", "session": "s1",
                        "data": {"tool_name": "AskUserQuestion"}})
        d.handle_control("cross")
        for _ in range(100):
            if self.posted:
                break
            time.sleep(0.01)
        self.assertEqual(self.posted, [[{"key": "enter"}]])
        self.assertEqual(len(calls), 2)

    def test_a_press_queued_behind_a_submit_is_dropped(self):
        calls = []

        def answer(app, qs, pick):  # like the real one: a submit takes a moment
            calls.append(pick)
            time.sleep(0.15)
            return "option 1 ticked (press)" if pick == 9 else "submitted"
        fake = (lambda: self.front, lambda prompt=False: True, lambda items, gap: self.posted.append(items))
        d = Daemon(C.load_config(), None, desktop=fake, resolver=make_resolver(), desktop_question=answer)
        qs = [{"multiSelect": False, "options": ["A", "B"]}, {"multiSelect": False, "options": ["C", "D"]}]
        d.handle_event({"op": "event", "source": "claude", "event": "PreToolUse", "session": "s1",
                        "data": {"tool_name": "AskUserQuestion", "tool_input": {"questions": qs}}})
        d.handle_control("cross")  # page 1
        d.handle_control("cross")  # an impatient second press: it must not submit page 2
        time.sleep(0.5)
        self.assertEqual(calls, [None])
        d.handle_control("cross")  # page 2 is on screen now: this one is for it
        time.sleep(0.3)
        self.assertEqual(calls, [None, None])
        # Ticking several options of a multiple-choice question in a row is not a submit.
        d.cfg["mapping"]["r1+cross"] = "@choose:9"
        d.handle_control("r1+cross")
        d.handle_control("r1+cross")
        time.sleep(0.5)
        self.assertEqual(calls, [None, None, 9, 9])

    def test_a_question_box_that_is_not_on_screen_does_not_swallow_presses(self):
        calls, answer = [], ["question box not found"]
        fake = (lambda: self.front, lambda prompt=False: True, lambda items, gap: self.posted.append(items))
        d = Daemon(C.load_config(), None, desktop=fake, resolver=make_resolver(),
                   desktop_question=lambda app, qs, pick: calls.append(pick) or answer[0])

        def ev(event, session, **data):
            d.handle_event({"op": "event", "source": "claude", "event": event, "session": session, "data": data})

        def wait(n):
            for _ in range(100):
                if len(self.posted) >= n:
                    break
                time.sleep(0.01)
            time.sleep(0.05)
        qs = [{"multiSelect": False, "options": ["A", "B"]}]
        ev("PreToolUse", "s1", tool_name="AskUserQuestion", tool_input={"questions": qs})
        # The box went away and no event said so (or s1 is not the session on screen).
        d.handle_control("cross")
        wait(1)
        self.assertEqual((calls, self.posted), ([None], [[{"key": "enter"}]]))  # ✕ is Enter again
        self.assertEqual(d.sessions["claude:s1"].questions, qs)  # still known, for when it is on screen
        d.handle_control("r1+cross")  # no card anywhere: refused, as without a question box
        time.sleep(0.2)
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(d.flashes[-1].color, [255, 0, 0])
        ev("PreToolUse", "s2", tool_name="mcp__ccd_turn__wrap_up", tool_input={"actions": [{"label": "Yes"}]})
        d.handle_control("r1+cross")  # another session's card: its reply button is pressed
        wait(2)
        self.assertEqual(self.posted[1][2:], [{"text": "Yes"}, {"key": "enter"}])
        # A terminal session is in use: the press meant for the missing box goes back to it.
        conn = FakeConn()
        d.attach(Target("w-a", "claude", "a", conn))
        d.handle_control("cross")
        time.sleep(0.2)
        self.assertIn(b'"enter"', conn.sent[-1])
        self.assertEqual(len(self.posted), 2)
        # Another session's box is on screen: nothing is sent anywhere.
        d.detach("w-a")
        answer[0] = "another question box is on screen"
        d.handle_control("cross")
        time.sleep(0.2)
        self.assertEqual(len(self.posted), 2)

    def test_desktop_keys_belong_to_sessions_in_the_desktop_app(self):
        calls = []
        fake = (lambda: self.front, lambda prompt=False: True, lambda items, gap: self.posted.append(items))
        d = Daemon(C.load_config(), None, desktop=fake, resolver=make_resolver(),
                   desktop_question=lambda app, qs, pick: calls.append(pick) or "submitted")

        def ev(event, session, entry, attended=True, **data):
            d.handle_event({"op": "event", "source": "claude", "event": event, "session": session,
                            "entry": entry, "attended": attended, "data": data})

        def wait(n):
            for _ in range(100):
                if len(self.posted) >= n:
                    break
                time.sleep(0.01)
            time.sleep(0.05)
        ev("UserPromptSubmit", "desk", "claude-desktop", prompt="typed in the app")
        ev("Stop", "desk", "claude-desktop")
        # Later, so these are the latest sessions: one in a terminal (not under `padpilot run`),
        # with a question open there, and a background run that was let in.
        ev("UserPromptSubmit", "term", "cli", prompt="typed in a terminal")
        ev("PreToolUse", "term", "cli", tool_name="AskUserQuestion",
           tool_input={"questions": [{"multiSelect": False, "options": ["A", "B"]}]})
        ev("PermissionRequest", "term", "cli", tool_name="Bash")
        ev("UserPromptSubmit", "bg", "claude-desktop", attended=False, prompt="a background run")
        d.sessions["claude:term"].since -= 1
        d.handle_control("cross")  # not the app's question box, not the app's permission prompt: Enter
        wait(1)
        self.assertEqual((calls, self.posted), ([], [[{"key": "enter"}]]))
        self.assertEqual(d.sessions["claude:term"].state, "permission")  # and not taken for answered
        d.handle_control("r3")  # retry: what was typed in the app
        wait(2)
        self.assertEqual(self.posted[1][-1], {"text": "typed in the app"})
        where = {s["key"]: (s["entry"], s["attended"]) for s in d.status()["sessions"]}
        self.assertEqual(where, {"claude:desk": ("claude-desktop", True), "claude:term": ("cli", True),
                                 "claude:bg": ("claude-desktop", False)})

    def test_actions_the_app_lacks_send_nothing(self):
        self.d.handle_control("l1")
        self.d.handle_control("swipe_left")
        time.sleep(0.05)
        self.assertEqual(self.posted, [])
        self.assertEqual(self.d.flashes[-1].color, [255, 0, 0])

    def test_only_the_message_box_itself_keeps_focus(self):
        from padpilot.macos import _is_message_box
        self.assertTrue(_is_message_box("AXTextArea", "Prompt", False))
        self.assertFalse(_is_message_box("AXTextArea", "Terminal input", False))  # another text area
        self.assertFalse(_is_message_box("AXTextField", None, False))  # the browser pane's address bar
        self.assertFalse(_is_message_box("AXButton", "Prompt", False))
        # Where the message box has no "Prompt" label, a text area with focus is taken for it.
        self.assertTrue(_is_message_box("AXTextArea", "Eingabe", True))
        self.assertFalse(_is_message_box("AXTextField", None, True))

    def test_keys_go_to_the_app_alone_and_stop_when_it_leaves_the_front(self):
        from padpilot import macos
        sent = []

        class FakeQuartz:
            def key(self, name, pid=None):
                sent.append(("key", name, pid))

            def text(self, s, pid=None, ok=None):
                sent.append(("text", s, pid))
                return ok is None or ok()
        saved = (macos._quartz, macos._app_pid)
        macos._quartz, macos._app_pid = FakeQuartz(), lambda bundle_id: 4242 if bundle_id == "the.app" else None
        try:
            items = [{"key": "enter"}, {"key": "esc"}, {"text": "hi"}, {"key": "tab"}]
            self.assertTrue(macos.post_items(items[:2], 1, "the.app"))
            self.assertEqual(sent, [("key", "enter", 4242), ("key", "esc", 4242)])  # to that process only
            del sent[:]
            answers = iter([True, True, False])  # asked before items 2 and 3, then inside the text
            self.assertFalse(macos.post_items(items, 1, "the.app", lambda: next(answers)))
            self.assertEqual([x[:2] for x in sent], [("key", "enter"), ("key", "esc"), ("text", "hi")])
            self.assertFalse(macos.post_items(items, 1, "gone.app"))  # the app has quit: nothing is posted
            self.assertEqual(len(sent), 3)
            del sent[:]
            self.assertTrue(macos.post_items(items[:1], 1))  # no app named: system-wide, as before
            self.assertEqual(sent, [("key", "enter", None)])
        finally:
            macos._quartz, macos._app_pid = saved
        # Inside a long text: asked every TEXT_CHECK chunks, and the typing ends at the first no.
        q = macos._Quartz.__new__(macos._Quartz)
        posts = []
        q._post = lambda code, flags, down, text=None, pid=None: posts.append((text, pid))
        answers = iter([True, False])
        chunks = 2 * macos.TEXT_CHECK + 10
        self.assertFalse(q.text("x" * 16 * chunks, 77, lambda: next(answers)))
        self.assertEqual(len(posts), 2 * 2 * macos.TEXT_CHECK)  # a down and an up for each chunk typed
        self.assertEqual({p[1] for p in posts}, {77})
        self.assertTrue(q.text("short", 77, lambda: False))  # too short to be worth asking

    def test_character_keys_follow_the_keyboard_layout(self):
        from padpilot.macos import layout_key_event
        french = {"plain": {"a": 12, "q": 0, "z": 13, "w": 6, "d": 2}, "cmd": {"a": 12, "q": 0, "z": 13, "w": 6, "d": 2}}
        self.assertEqual(layout_key_event("cmd+a", french), (12, CMD))  # where "a" is on that keyboard
        self.assertEqual(layout_key_event("cmd+z", french), (13, CMD))
        self.assertEqual(layout_key_event("cmd+shift+d", french), (2, CMD | SHIFT))
        self.assertEqual(layout_key_event("enter", french), (36, 0))  # not a character key
        self.assertEqual(layout_key_event("cmd+enter", french), (36, CMD))
        self.assertEqual(layout_key_event("cmd+k", french), (40, CMD))  # not in the layout: the US position
        russian = {"plain": {"\u0444": 0}, "cmd": {"a": 0, "z": 6}}
        self.assertEqual(layout_key_event("cmd+a", russian), (0, CMD))  # Cmd shortcuts are Latin there
        self.assertEqual(layout_key_event("a", russian), (0, 0))
        dvorak_qwerty_cmd = {"plain": {"d": 4}, "cmd": {"d": 2}}
        self.assertEqual(layout_key_event("cmd+d", dvorak_qwerty_cmd), (2, CMD))
        self.assertEqual(layout_key_event("d", dvorak_qwerty_cmd), (4, 0))
        self.assertEqual(layout_key_event("cmd+a", {}), (0, CMD))  # layout unknown: as before

    @unittest.skipUnless(sys.platform == "darwin", "macOS keyboard layouts")
    def test_layouts_are_read_from_the_system(self):
        from padpilot import macos
        fr = macos.read_layout("com.apple.keylayout.French")
        if fr is None:
            self.skipTest("no keyboard layouts in this session")
        self.assertEqual([fr["plain"][c] for c in "aqzw"], [12, 0, 13, 6])
        dq = macos.read_layout("com.apple.keylayout.DVORAK-QWERTYCMD")
        self.assertEqual((dq["plain"]["d"], dq["cmd"]["d"]), (4, 2))
        ru = macos.read_layout("com.apple.keylayout.Russian")
        self.assertNotIn("a", ru["plain"])
        self.assertEqual(ru["cmd"]["a"], 0)
        # The layout in use, the way the daemon asks for it: in a child process.
        macos._layout.update(at=-1e9, maps=None)
        cur = macos.layout_maps()
        self.assertEqual(sorted(cur), ["cmd", "id", "plain"])
        self.assertIn("a", cur["cmd"])
        self.assertIs(macos.layout_maps(), cur)  # not asked again within LAYOUT_TTL_S

    def test_square_clears_the_message_box(self):
        self.d.handle_control("square")
        self.wait_posted(1)
        self.assertEqual(self.posted, [[{"key": "cmd+a"}, {"key": "backspace"}]])
        self.assertEqual(key_event("cmd+a"), (0, CMD))
        self.assertEqual(key_event("backspace"), (51, 0))

    def test_other_app_or_no_permission_gets_nothing(self):
        self.front = "com.google.Chrome"
        self.d.handle_control("cross")
        self.front, self.trusted = self.CLAUDE, False
        self.d.handle_control("cross")
        time.sleep(0.05)
        self.assertEqual(self.posted, [])
        self.assertEqual(self.d.status()["desktop"]["trusted"], False)

    def test_wrapper_wins_over_desktop(self):
        conn = FakeConn()
        self.d.attach(Target("w-a", "claude", "a", conn))
        self.d.handle_control("cross")
        time.sleep(0.05)
        self.assertEqual(self.posted, [])
        self.assertIn(b'"enter"', conn.sent[-1])

    def test_question_box_in_front_takes_its_buttons_from_the_terminal(self):
        calls = []
        fake = (lambda: self.front, lambda prompt=False: True, lambda items, gap: self.posted.append(items))
        d = Daemon(C.load_config(), None, desktop=fake, resolver=make_resolver(),
                   desktop_question=lambda app, qs, pick: calls.append(pick) or "ok")
        conn = FakeConn()
        d.attach(Target("w-a", "claude", "a", conn))
        qs = [{"multiSelect": False, "options": ["A", "B"]}]
        d.handle_event({"op": "event", "source": "claude", "event": "PreToolUse", "session": "s1",
                        "data": {"tool_name": "AskUserQuestion", "tool_input": {"questions": qs}}})
        d.handle_control("r1+circle")  # option 2 of the box
        d.handle_control("cross")      # its Submit
        d.handle_control("down")       # other buttons stay with the terminal
        for _ in range(100):
            if len(calls) >= 2:
                break
            time.sleep(0.01)
        self.assertEqual(calls, [2, None])
        self.assertEqual(len(conn.sent), 1)
        self.assertIn(b'"down"', conn.sent[0])
        # Another app in front: the terminal gets ✕.
        self.front = "com.apple.Terminal"
        d.handle_control("cross")
        self.assertIn(b'"enter"', conn.sent[-1])
        # The terminal session asking itself keeps its buttons.
        self.front = self.CLAUDE
        d.handle_event({"op": "event", "source": "claude", "event": "PermissionRequest", "session": "s2",
                        "wrapper": "w-a", "data": {"tool_name": "Bash"}})
        d.sessions["w-a"].since -= 1  # the prompt has been up for a moment
        n = len(conn.sent)
        d.handle_control("cross")
        self.assertEqual(len(conn.sent), n + 1)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.posted, [])

    def test_esc_resets_desktop_session(self):
        self.d.handle_event({"op": "event", "source": "claude", "event": "UserPromptSubmit", "session": "s9",
                             "cwd": "/tmp/p", "data": {}})
        self.assertEqual(self.d.sessions["claude:s9"].state, "thinking")
        self.d.handle_control("circle")
        self.assertEqual(self.d.sessions["claude:s9"].state, "idle")
        self.wait_posted(1)
        self.assertEqual(self.posted, [[{"key": "esc"}]])


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        self.mic = False
        self.posted = []
        fake = (lambda: "com.anthropic.claudefordesktop", lambda prompt=False: True,
                lambda items, gap: self.posted.append(items))
        self.d = Daemon(C.load_config(), None, desktop=fake, mic_probe=lambda: self.mic,
                        resolver=make_resolver())

    def ev(self, event, **data):
        self.d.handle_event({"op": "event", "source": "claude", "event": event, "session": "s1",
                             "cwd": "/tmp/p", "data": data})

    def test_tool_kind_colors_the_tool_state(self):
        self.ev("UserPromptSubmit")
        self.ev("PreToolUse", tool_name="Bash")
        self.assertEqual(self.d.flashes[-1].color, [255, 130, 0])
        self.d.flashes = []
        s = self.d.sessions["claude:s1"]
        o = self.d.frame(s.since)  # breathe starts at full brightness
        self.assertEqual(o.rgb, (255, 130, 0))
        self.ev("PreToolUse", tool_name="mcp__github__get_issue")
        self.assertEqual(self.d.flashes[-1].color, [0, 255, 150])
        self.ev("PreToolUse", tool_name="SomethingNew")
        self.assertEqual(self.d.flashes[-1].color, [255, 255, 255])

    def test_progress_leds_and_busy_trigger(self):
        o = self.d.frame(time.monotonic())
        self.assertEqual(o.player_leds, 0)
        self.assertEqual(o.trigger_left, bytes(11))
        self.ev("UserPromptSubmit")
        for _ in range(4):
            self.ev("PreToolUse", tool_name="Read")
            self.ev("PostToolUse", tool_name="Read")
        o = self.d.frame(time.monotonic())
        self.assertEqual(o.player_leds, PLAYER_PATTERNS[2])
        self.assertEqual(o.trigger_left[0], 0x21)  # feedback: pull L2 through to interrupt
        self.ev("UserPromptSubmit")
        self.assertEqual(self.d.frame(time.monotonic()).player_leds, 0)

    def test_long_turn_celebrates(self):
        self.ev("UserPromptSubmit")
        self.ev("Stop")
        self.assertFalse(any(f.kind == "rainbow" for f in self.d.flashes))
        self.ev("UserPromptSubmit")
        self.d.sessions["claude:s1"].turn_start -= 120
        self.ev("Stop")
        self.assertTrue(any(f.kind == "rainbow" for f in self.d.flashes))
        self.assertEqual(self.d.sessions["claude:s1"].state, "done")

    def test_listening(self):
        now = time.monotonic()
        self.mic = True
        self.d.poll_mic(now)
        self.assertTrue(self.d.listening)
        o = self.d.frame(now)
        self.assertEqual(o.mic_led, 1)
        self.assertEqual(o.rgb, (255, 255, 255))
        self.mic = False
        self.d.poll_mic(now + 0.1)  # rate limited
        self.assertTrue(self.d.listening)
        self.d.poll_mic(now + 1)
        self.assertFalse(self.d.listening)
        self.assertEqual(self.d.frame(now + 1).mic_led, 0)

    def test_mic_button_starts_claude_dictation(self):
        self.d.handle_control("mic")
        for _ in range(100):
            if self.posted:
                break
            time.sleep(0.01)
        self.assertEqual(self.posted, [[{"key": "cmd+d"}]])
        self.d.handle_control("mic_up")  # held past ptt_ms: toggle dictation off again
        for _ in range(100):
            if len(self.posted) == 2:
                break
            time.sleep(0.01)
        self.assertEqual(self.posted, [[{"key": "cmd+d"}], [{"key": "cmd+d"}]])
        self.d.handle_control("ps+mic")
        self.assertTrue(self.d.locked)
        self.d.handle_control("mic")  # locked: nothing posted
        time.sleep(0.05)
        self.assertEqual(len(self.posted), 2)
        self.d.handle_control("ps+mic")
        self.assertFalse(self.d.locked)

    def test_low_battery_warns_once_per_interval(self):
        self.d.battery, self.d.charging = 10, "discharging"
        now = time.monotonic()
        self.d.frame(now)
        self.d.frame(now + 1)
        self.assertEqual(sum(1 for f in self.d.flashes if f.color == [255, 0, 0]), 1)
        first = self.d.last_low_battery
        self.d.charging = "charging"
        self.d.frame(now + 400)
        self.assertEqual(self.d.last_low_battery, first)


class BindingsTest(unittest.TestCase):
    def test_claude_defaults(self):
        r = make_resolver()
        self.assertEqual(r.resolve("submit", "claude"), ["enter"])
        self.assertEqual(r.resolve("cancel", "claude"), ["esc"])
        self.assertEqual(r.resolve("clear_input", "claude"), ["kill_input"])  # Ctrl+L does not clear
        self.assertEqual(r.resolve("cycle_mode", "claude"), ["shift+tab"])
        self.assertEqual(r.resolve("transcript", "claude"), ["ctrl+o"])
        self.assertEqual(r.resolve("interrupt", "claude"), ["ctrl+c"])
        self.assertEqual(r.resolve("rewind", "claude"), ["esc", "esc"])
        self.assertIsNone(r.resolve("dictation", "claude"))
        self.assertEqual(r.resolve("transcript", "codex"), ["ctrl+t"])
        self.assertIsNone(r.resolve("clear_input", "codex"))

    def test_user_rebinds(self):
        r = make_resolver({"bindings": [
            {"context": "Chat", "bindings": {"escape": None, "ctrl+q": "chat:cancel",
                                             "enter": "chat:newline", "ctrl+s": "chat:submit",
                                             "ctrl+l": None, "ctrl+x ctrl+l": "chat:clearInput",
                                             "ctrl+o": "chat:stash"}},
            {"context": "Global", "bindings": {"ctrl+y": "app:toggleTranscript"}},
        ]})
        self.assertEqual(r.resolve("cancel", "claude"), ["ctrl+q"])
        self.assertEqual(r.resolve("submit", "claude"), ["ctrl+s"])
        self.assertEqual(r.resolve("clear_input", "claude"), ["ctrl+x", "ctrl+l"])
        self.assertEqual(r.resolve("transcript", "claude"), ["ctrl+y"])  # ctrl+o shadowed in Chat
        # Permission prompts use the Confirmation context, which the user did not touch.
        self.assertEqual(r.resolve("submit", "claude", permission=True), ["enter"])
        self.assertEqual(r.resolve("cancel", "claude", permission=True), ["esc"])

    def test_unsendable_binding_and_reload(self):
        r = make_resolver({"bindings": [{"context": "Chat", "bindings": {"Escape": None, "cmd+e": "chat:cancel"}}]})
        self.assertIsNone(r.resolve("cancel", "claude"))  # terminals cannot send cmd
        p = r.tmp / "keybindings.json"
        p.write_text(json.dumps({"bindings": [{"context": "Chat", "bindings": {"Escape": None, "Ctrl+K": "chat:cancel"}}]}))
        os.utime(p, ns=(1, 1))  # make sure the mtime changes
        self.assertEqual(r.resolve("cancel", "claude"), ["ctrl+k"])
        p.write_text("{broken")
        os.utime(p, ns=(2, 2))
        self.assertEqual(r.resolve("cancel", "claude"), ["esc"])  # broken file -> defaults
        self.assertIn("keybindings.json", r.describe()["claude_keybindings_error"])

    def test_desktop_dictation(self):
        self.assertEqual(make_resolver().resolve("dictation", "desktop"), ["cmd+d"])
        off = make_resolver(desktop={"preferences": {"dictationShortcut": "off"}})
        self.assertIsNone(off.resolve("dictation", "desktop"))
        custom = make_resolver(desktop={"preferences": {"dictationShortcut": {"accelerator": "CommandOrControl+Shift+D"}}})
        self.assertEqual(custom.resolve("dictation", "desktop"), ["cmd+shift+d"])
        self.assertEqual(custom.describe()["desktop_dictation"], "cmd+shift+d")
        self.assertEqual(make_resolver().resolve("clear_input", "desktop"), ["cmd+a", "backspace"])
        self.assertIsNone(make_resolver().resolve("transcript", "desktop"))

    def test_parsers(self):
        self.assertEqual(normalize_keystroke("Ctrl+Shift+Tab"), "ctrl+shift+tab")
        self.assertEqual(normalize_keystroke("meta+p"), "alt+p")
        self.assertEqual(normalize_keystroke("escape"), "esc")
        self.assertIsNone(normalize_keystroke("ctl+x"))
        self.assertEqual(parse_accelerator("Cmd+Alt+Space"), "cmd+alt+space")
        self.assertEqual(parse_accelerator("Control+Shift+K"), "ctrl+shift+k")
        self.assertIsNone(parse_accelerator("Cmd+"))

    def test_same_layout_everywhere(self):
        cfg = C.load_config()
        for prof in cfg["profiles"].values():
            self.assertEqual(prof, {})

    def test_daemon_uses_user_bindings(self):
        r = make_resolver({"bindings": [{"context": "Chat", "bindings": {"escape": None, "ctrl+q": "chat:cancel"}}]},
                          desktop={"preferences": {"dictationShortcut": {"accelerator": "Ctrl+Shift+D"}}})
        posted = []
        d = Daemon(C.load_config(), None, desktop=(lambda: "com.anthropic.claudefordesktop", lambda prompt=False: True,
                                                    lambda items, gap: posted.append(items)),
                   mic_probe=lambda: False, resolver=r)
        conn = FakeConn()
        d.attach(Target("w-a", "claude", "a", conn))
        d.handle_control("circle")
        self.assertIn(b'"ctrl+q"', conn.sent[-1])
        d.detach("w-a")
        d.handle_control("mic")
        d.handle_control("l1")  # no mode cycling in the desktop app: red flash, nothing sent
        for _ in range(100):
            if posted:
                break
            time.sleep(0.01)
        time.sleep(0.05)
        self.assertEqual(posted, [[{"key": "ctrl+shift+d"}]])
        self.assertEqual(d.flashes[-1].color, [255, 0, 0])


class InteractionTest(unittest.TestCase):
    """Next-step card replies, retry, prompt wheel, PS settings layer."""

    def setUp(self):
        self.posted = []
        fake = (lambda: "com.anthropic.claudefordesktop", lambda prompt=False: True,
                lambda items, gap: self.posted.append(items))
        self.tmp = Path(tempfile.mkdtemp(prefix="padpilot-set-"))
        self.d = Daemon(C.load_config(), None, desktop=fake, mic_probe=lambda: False,
                        resolver=make_resolver(), settings_path=self.tmp / "config.json")

    def ev(self, event, session="s1", **data):
        self.d.handle_event({"op": "event", "source": "claude", "event": event, "session": session,
                             "cwd": "/tmp/p", "wrapper": data.pop("wrapper", None), "data": data})

    def wait(self, n):
        for _ in range(200):
            if len(self.posted) >= n:
                return
            time.sleep(0.01)

    def card(self, *actions, session="s1"):
        self.ev("UserPromptSubmit", session=session, prompt="hi")
        self.ev("PreToolUse", session=session, tool_name="mcp__ccd_turn__wrap_up",
                tool_input={"actions": list(actions)})
        self.ev("Stop", session=session)

    def test_spoken_cues(self):
        said = []
        d = Daemon(C.load_config(), None, desktop=self.d.desktop, mic_probe=lambda: False,
                   resolver=make_resolver(), settings_path=self.tmp / "config.json",
                   speak=lambda sound, **kw: said.append(sound))
        ev = lambda e, **kw: d.handle_event({"op": "event", "source": "claude", "event": e,
                                             "session": "s1", "cwd": "/tmp/p", "wrapper": None,
                                             "data": kw})
        ev("UserPromptSubmit", prompt="hi")
        ev("PermissionRequest", tool_name="Bash")
        ev("PostToolUse", tool_name="Bash")
        ev("Stop")
        self.assertEqual(said, ["Ping", "Glass"])
        d.handle_control("ps+triangle")  # PS + △: off, saved
        self.assertFalse(d.cfg["sounds"]["enabled"])
        self.assertEqual(json.loads((self.tmp / "config.json").read_text())["sounds"], {"enabled": False})
        ev("UserPromptSubmit", prompt="again")
        ev("Stop")
        self.assertEqual(said, ["Ping", "Glass"])
        d.handle_control("ps+triangle")  # on again, and says so
        self.assertEqual(said[-1], "Pop")
        self.assertIn("cues", d.cfg["sounds"])  # the rest of the defaults is kept

    def test_practice_does_not_change_settings(self):
        # The tutorial asks for PS + △ ("sounds off"); that must not switch the real sounds off.
        d = Daemon(C.load_config(), None, desktop=self.d.desktop, mic_probe=lambda: False,
                   resolver=make_resolver(), settings_path=self.tmp / "config.json",
                   speak=lambda sound, **kw: None)
        d.practice = Target("watch", "", "", FakeConn())
        d.watchers.append(d.practice)
        before = {k: d.cfg.get(k) for k in ("sounds", "brightness", "rumble_scale", "idle_light")}
        for combo in ("ps+triangle", "ps+up", "ps+down", "ps+left", "ps+right", "ps+square"):
            d.handle_control(combo)
        self.assertEqual({k: d.cfg.get(k) for k in before}, before)
        self.assertFalse((self.tmp / "config.json").exists())
        self.assertEqual(d.flashes[-1].color, d.cfg["flashes"]["setting"]["color"])  # still shows the press

    def test_speaker_on_only_while_a_cue_plays(self):
        # Closing the audio stream makes a noise; the speaker is off by then.
        d = Daemon(C.load_config(), None, desktop=self.d.desktop, mic_probe=lambda: False,
                   resolver=make_resolver(), settings_path=self.tmp / "config.json",
                   speak=lambda sound, **kw: None)
        now = time.monotonic()
        self.assertEqual(d.frame(now).speaker_volume, 0)
        d._cue("done")
        self.assertEqual(d.frame(time.monotonic()).speaker_volume, 100)
        self.assertEqual(d.frame(time.monotonic() + 3).speaker_volume, 0)
        d.cfg["sounds"] = dict(d.cfg["sounds"], enabled=False)
        self.assertIsNone(d.frame(time.monotonic()).speaker_volume)

    def test_card_kept_when_the_reply_could_not_be_sent(self):
        self.card({"label": "Yes"})
        front = ["other.app"]
        self.d.desktop = (lambda: front[0], lambda prompt=False: True,
                          lambda items, gap: self.posted.append(items))
        self.d.handle_control("r1+cross")  # app not in front: denied, card kept
        front[0] = "com.anthropic.claudefordesktop"
        self.d.handle_control("r1+cross")
        self.wait(1)
        self.assertEqual(self.posted[0][2], {"text": "Yes"})

    def test_typing_stops_when_another_app_comes_forward(self):
        fronts = iter(["com.anthropic.claudefordesktop"] * 2 + ["other.app"] * 10)
        self.d.desktop = (lambda: next(fronts), lambda prompt=False: True,
                          lambda items, gap: self.posted.append(items))
        self.d.cfg["sequence_gap_ms"] = 1
        self.d._run("test", ["text:a"] * 20, None)
        time.sleep(0.2)
        self.assertEqual(sum(len(p) for p in self.posted), 8)  # the first batch only

    def test_reply_buttons(self):
        self.card({"label": "先做第一批"}, {"label": "全部做"})
        self.assertEqual(self.d.frame(time.monotonic()).player_leds, PLAYER_PATTERNS[2])
        self.d.handle_control("r1+circle")
        self.wait(1)
        self.assertEqual(self.posted, [[{"key": "cmd+a"}, {"key": "backspace"}, {"text": "全部做"},
                                        {"key": "enter"}]])
        self.d.handle_control("r1+cross")  # used up
        time.sleep(0.05)
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(self.d.flashes[-1].color, [255, 0, 0])

    def test_app_action_buttons_are_skipped(self):
        self.card({"action": "commit", "label": "Commit"}, {"label": "Not now"})
        self.d.handle_control("r1+cross")
        self.d.handle_control("r1+square")
        time.sleep(0.05)
        self.assertEqual(self.posted, [])
        self.d.handle_control("r1+circle")
        self.wait(1)
        self.assertEqual(self.posted[0][2], {"text": "Not now"})

    def test_card_cleared_by_next_prompt(self):
        self.card({"label": "Yes"})
        self.ev("UserPromptSubmit", prompt="something else")
        self.d.handle_control("r1+cross")
        time.sleep(0.05)
        self.assertEqual(self.posted, [])

    def test_retry(self):
        self.d.handle_control("r3")  # nothing to retry yet
        self.ev("UserPromptSubmit", prompt="修一下\n然后跑测试")
        self.d.handle_control("r3")  # still working: refused...
        time.sleep(0.05)
        self.assertEqual(self.posted, [])
        self.d.handle_control("circle")  # stop it (Esc) -> idle
        self.wait(1)
        self.d.handle_control("r3")
        self.wait(2)
        # Desktop: filled in, not sent (the app does not say which session is on screen).
        self.assertEqual(self.posted[1], [{"key": "cmd+a"}, {"key": "backspace"}, {"text": "修一下"},
                                          {"key": "shift+enter"}, {"text": "然后跑测试"}])

    def test_retry_twice_forces_when_state_looks_busy(self):
        self.ev("UserPromptSubmit", prompt="again")
        for s in self.d.sessions.values():
            s.updated -= 30  # no hook event for a while: the state may be stale
        self.d.handle_control("r3")
        self.d.handle_control("r3")
        self.wait(1)
        self.assertEqual(self.posted[0][-1], {"text": "again"})

    def test_retry_never_forced_while_the_session_is_still_active(self):
        # Prompt from a session that is still working (maybe not the one on screen): pressing
        # twice must not type it into whatever window is in front.
        self.ev("UserPromptSubmit", prompt="from another window")
        self.d.handle_control("r3")
        self.d.handle_control("r3")
        self.d.handle_control("r3")
        time.sleep(0.05)
        self.assertEqual(self.posted, [])

    def test_retry_in_terminal(self):
        conn = FakeConn()
        self.d.attach(Target("w-a", "claude", "a", conn))
        self.ev("UserPromptSubmit", wrapper="w-a", prompt="line1\nline2")
        self.ev("Stop", wrapper="w-a")
        self.d.handle_control("r3")
        msg = json.loads(conn.sent[-1])
        self.assertEqual(msg["items"], [{"key": "kill_input"}, {"text": "line1\nline2"}, {"key": "enter"}])

    def test_wheel_types_a_preset_without_sending(self):
        self.d.handle_control("wheel:1")
        self.d.handle_control("wheel_pick:1")
        self.wait(1)
        self.assertEqual(self.posted, [[{"key": "cmd+a"}, {"key": "backspace"},
                                        {"text": C.DEFAULTS["prompt_wheel"][1]}]])

    def test_ps_layer_settings_are_saved(self):
        (self.tmp / "config.json").write_text(json.dumps({"hold_ms": 700}))
        self.d.handle_control("ps+up")  # already at full brightness
        self.assertEqual(self.d.flashes[-1].color, [255, 0, 0])
        self.d.handle_control("ps+down")
        self.d.handle_control("ps+left")
        self.d.handle_control("ps+square")
        saved = json.loads((self.tmp / "config.json").read_text())
        self.assertEqual(saved, {"hold_ms": 700, "brightness": 0.8, "rumble_scale": 0.6, "idle_light": False})
        self.assertEqual(self.d.cfg["brightness"], 0.8)
        self.d.flashes = []
        self.assertEqual(self.d.frame(time.monotonic()).rgb, (0, 0, 0))  # idle light off
        self.assertEqual(self.posted, [])

    def test_new_actions_per_destination(self):
        r = make_resolver()
        self.assertEqual(r.resolve("review", "desktop"), ["cmd+shift+d"])
        self.assertEqual(r.resolve("new_session", "desktop"), ["cmd+n"])
        self.assertEqual(r.resolve("menu", "desktop"), ["cmd+k"])
        self.assertEqual(r.resolve("review", "claude"), ["ctrl+o"])
        self.assertEqual(r.resolve("new_session", "claude"), ["text:/clear", "enter"])
        self.assertIsNone(r.resolve("menu", "claude"))
        self.assertEqual(r.resolve("rewind", "desktop"), ["esc", "esc"])
        # L1 layer
        self.assertEqual(r.resolve("queue_submit", "claude"), ["ctrl+x", "enter"])
        self.assertEqual(r.resolve("kill_agents", "claude"), ["ctrl+x", "ctrl+k"])
        self.assertEqual(r.resolve("undo", "claude"), ["ctrl+_"])
        self.assertEqual(r.resolve("model_picker", "claude"), ["alt+p"])
        self.assertEqual(r.resolve("thinking", "claude"), ["alt+t"])
        self.assertEqual(r.resolve("queue_submit", "desktop"), ["cmd+enter"])
        self.assertEqual(r.resolve("undo", "desktop"), ["cmd+z"])
        self.assertEqual(r.resolve("model_picker", "desktop"), ["cmd+shift+i"])
        self.assertEqual(r.resolve("thinking", "desktop"), ["cmd+shift+e"])
        self.assertIsNone(r.resolve("kill_agents", "desktop"))
        self.assertEqual(r.resolve("next_session", "desktop"), ["cmd+shift+]"])
        self.assertEqual(key_event("cmd+shift+["), (33, CMD | SHIFT))
        self.assertEqual(r.resolve("review", "codex"), ["ctrl+t"])
        self.assertEqual(r.resolve("new_session", "codex"), ["text:/new", "enter"])

    def test_codex_retry_and_new_session_skip_the_missing_clear(self):
        conn = FakeConn()
        self.d.attach(Target("w-c", "codex", "c", conn))
        self.ev("UserPromptSubmit", wrapper="w-c", prompt="again")
        self.ev("Stop", wrapper="w-c")
        self.d.handle_control("r3")
        self.assertEqual(json.loads(conn.sent[-1])["items"], [{"text": "again"}, {"key": "enter"}])
        self.d.handle_control("create_hold")
        self.assertEqual(json.loads(conn.sent[-1])["items"], [{"text": "/new"}, {"key": "enter"}])

    def test_ptt_release_ignored_when_press_failed(self):
        conn = FakeConn()
        self.d.attach(Target("w-a", "claude", "a", conn))
        self.d.handle_control("mic")     # no dictation in the terminal: denied
        self.d.handle_control("mic_up")  # so nothing to toggle back
        self.assertEqual(conn.sent, [])

    def test_practice_mode_reports_instead_of_sending(self):
        w = FakeConn()
        self.d.practice = Target("watch", "", "", w)
        self.d.watchers.append(self.d.practice)
        self.d.handle_control("cross")
        self.d.handle_control("l1")
        time.sleep(0.05)
        self.assertEqual(self.posted, [])
        msgs = [json.loads(x) for x in w.sent]
        self.assertIn({"op": "would_send", "name": "cross", "dest": "desktop", "items": [{"key": "enter"}]}, msgs)
        self.assertEqual(msgs[-1]["op"], "denied")

    def test_right_stick_switches_sessions(self):
        self.d.handle_control("rstick_right")
        self.d.handle_control("rstick_left")
        self.wait(2)
        self.assertEqual(self.posted, [[{"key": "cmd+shift+]"}], [{"key": "cmd+shift+["}]])
        a, b = FakeConn(), FakeConn()
        self.d.attach(Target("w-a", "claude", "a", a))
        self.d.handle_control("rstick_right")  # one terminal session: nothing to switch to
        self.assertEqual(self.d.flashes[-1].color, [255, 0, 0])
        self.d.attach(Target("w-b", "claude", "b", b))
        self.d.handle_control("rstick_right")
        self.assertEqual(self.d.focus, "w-a")
        self.d.handle_control("rstick_left")
        self.assertEqual(self.d.focus, "w-b")

    def write_transcript(self, entries, name="sess-1"):
        d = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / "-tmp-proj"
        d.mkdir(parents=True, exist_ok=True)
        p = d / (name + ".jsonl")
        p.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
        return p

    def test_card_and_retry_are_not_read_from_transcripts(self):
        # A transcript with a card and a prompt, but no hook event since the daemon started:
        # padpilot does not read messages from transcripts, so there is nothing to send.
        p = self.write_transcript([
            {"type": "user", "message": {"role": "user", "content": "做第一批"}},
            {"type": "last-prompt", "lastPrompt": "做第一批"},
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "mcp__ccd_turn__wrap_up",
                 "input": {"actions": [{"label": "做第二批"}, {"label": "先调手感"}]}}]}},
        ])
        try:
            self.d.handle_control("r1+circle")
            self.d.handle_control("r3")
            time.sleep(0.1)
            self.assertEqual(self.posted, [])
            self.assertEqual(self.d.flashes[-1].color, [255, 0, 0])
            self.assertEqual(self.d.sessions, {})
        finally:
            p.unlink()

    def test_context_usage(self):
        p = self.write_transcript([
            {"type": "assistant", "message": {"model": "claude-sonnet-x", "usage": {
                "input_tokens": 10, "cache_read_input_tokens": 170000, "output_tokens": 990}}}], name="ctx")
        try:
            self.ev("UserPromptSubmit", prompt="x", transcript_path=str(p))
            self.ev("Stop")
            s = self.d.sessions["claude:s1"]
            self.assertAlmostEqual(s.context, 0.855)
            o = self.d.frame(s.since + 1.5)  # fade: half way to amber
            self.assertNotEqual(o.rgb, (0, 255, 60))
            self.d.battery = 80
            self.d.handle_control("ps")
            self.assertEqual(self.d.frame(time.monotonic()).player_leds, 0b11111)  # 86 % -> 5 of 5
        finally:
            p.unlink()


class DaemonUpdateTest(unittest.TestCase):
    """client.start_daemon replaces a daemon that runs older code than this package."""

    NAMES = ("code_id", "_newest_mtime", "__version__", "request", "_spawn_daemon", "_importable", "PKG_ROOT",
             "daemon_alive")

    def setUp(self):
        from padpilot import client
        self.c = client
        self.saved = {k: getattr(client, k) for k in self.NAMES}
        client.code_id = lambda: "new"
        client._newest_mtime = lambda: 1000.0
        client.__version__ = "0.4.1"

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(self.c, k, v)

    def test_which_running_daemon_is_outdated(self):
        old = self.c._outdated
        same = {"ok": True, "pid": 1, "version": "0.4.1", "code": "new", "started": 2000.0, "approvals": 0}
        self.assertFalse(old(same))
        self.assertTrue(old({"ok": True, "pid": 1}))  # from before daemons reported their code
        self.assertTrue(old(dict(same, code="old", version="0.4.0")))  # a plugin update
        self.assertFalse(old(dict(same, code="other", version="0.5.0")))  # never back to older code
        self.assertTrue(old(dict(same, code="old", started=500.0)))  # files changed since it started
        self.assertFalse(old(dict(same, code="other")))  # another copy, not newer: no taking turns
        self.assertFalse(old(dict(same, code="new", started=500.0)))  # touched, same content
        self.assertFalse(old(dict(same, code="old", version="0.4.0", approvals=1)))  # a request is held

    def test_an_outdated_daemon_is_replaced_if_the_new_code_imports(self):
        c, calls = self.c, []
        daemon = {"reply": {"ok": True, "pid": 1}}  # an old daemon is running

        def request(msg, timeout=0.5, wait_reply=True):
            calls.append(msg["op"])
            if msg["op"] == "shutdown":
                daemon["reply"] = None
                return {"ok": True}
            return daemon["reply"]

        def spawn():
            calls.append("spawn")
            daemon["reply"] = {"ok": True, "pid": 2, "version": "0.4.1", "code": "new", "started": 2000.0}
        c.request, c._spawn_daemon = request, spawn
        c._importable = lambda: False  # a half-saved edit: the working daemon stays
        self.assertTrue(c.start_daemon(wait=0.5))
        self.assertEqual(set(calls), {"ping"})
        c._importable = lambda: True
        self.assertTrue(c.start_daemon(wait=0.5))
        self.assertEqual([x for x in calls if x != "ping"], ["shutdown", "spawn"])
        del calls[:]
        self.assertTrue(c.start_daemon(wait=0.5))  # up to date now: left alone
        self.assertEqual(calls, ["ping"])
        daemon["reply"] = None  # not running at all: started, as always
        self.assertTrue(c.start_daemon(wait=0.5))
        self.assertEqual(calls[-2:], ["spawn", "ping"])

    def test_a_new_daemon_is_not_started_while_the_old_one_is_still_exiting(self):
        # A daemon stops answering before it has closed the controller and let go of its lock.
        # A new one started in between finds it "already running" and gives up: none is left.
        c, calls = self.c, []
        old = {"answers": True, "exiting": 0}

        def request(msg, timeout=0.5, wait_reply=True):
            if msg["op"] == "shutdown":
                old.update(answers=False, exiting=4)  # silent from now on, but still there
                return {"ok": True}
            return {"ok": True, "pid": 1} if old["answers"] else None

        def alive():
            calls.append("alive?")
            old["exiting"] -= 1
            return old["exiting"] > 0

        def spawn():
            calls.append("spawn")
            old["answers"] = True
        c.request, c._spawn_daemon, c._importable, c.daemon_alive = request, spawn, lambda: True, alive
        self.assertTrue(c.start_daemon(wait=0.5))
        self.assertEqual(calls, ["alive?"] * 4 + ["spawn"])

    @unittest.skipIf(os.name == "nt", "the daemon's lock is a flock")
    def test_a_daemon_that_is_shutting_down_still_counts_as_there(self):
        import fcntl
        import threading
        from padpilot.daemon import _acquire_singleton
        c = self.c
        self.assertFalse(c.daemon_alive())  # nobody holds the lock (or there is no pid file yet)
        fd = _acquire_singleton()  # what a daemon holds from its start to its exit
        try:
            self.assertTrue(c.daemon_alive())
            self.assertFalse(c.wait_gone(0.2))
            self.assertIsNone(_acquire_singleton())  # a second daemon gives up ...
            threading.Timer(0.3, lambda: fcntl.flock(fd, fcntl.LOCK_UN)).start()  # (the first one exits)
            t = time.monotonic()
            fd2 = _acquire_singleton(wait=3.0)  # ... unless it waits a moment, as run_daemon does
            self.assertIsNotNone(fd2)
            self.assertLess(time.monotonic() - t, 2.0)
            self.assertEqual(Path(C.PID_PATH).read_text(), str(os.getpid()))
            os.close(fd2)
        finally:
            os.close(fd)
        self.assertFalse(c.daemon_alive())
        self.assertTrue(c.wait_gone(0.2))

    def test_staged_code_reports_the_same_id_and_is_checked_before_use(self):
        c = self.c
        c.code_id = self.saved["code_id"]
        root = c._stage_package()
        self.assertEqual(os.path.basename(root), c.code_id())
        self.assertTrue(c._importable())  # this package's daemon imports from its staged copy
        c.PKG_ROOT = root  # the daemon runs the staged copy and reports its id from there
        self.assertEqual(c.code_id(), os.path.basename(root))
        broken = Path(tempfile.mkdtemp(prefix="padpilot-broken-"))
        (broken / "padpilot").mkdir()
        (broken / "padpilot" / "__init__.py").write_text("")
        (broken / "padpilot" / "daemon.py").write_text("def (:\n")
        c.PKG_ROOT = str(broken)
        self.assertFalse(c._importable())
        self.assertIn("does not import", (C.HOME / "daemon.stderr").read_text())


class LauncherTest(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "the launcher is a shell script")
    def test_the_launcher_runs_its_own_package_whatever_the_current_directory_holds(self):
        import subprocess
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        other = Path(tempfile.mkdtemp(prefix="padpilot-cwd-"))  # a folder with a "padpilot" of its own
        (other / "padpilot").mkdir()
        (other / "padpilot" / "__init__.py").write_text("")
        (other / "padpilot" / "__main__.py").write_text("print('THE WRONG PACKAGE')\n")
        (other / "padpilot" / "cli.py").write_text("def main():\n    print('THE WRONG PACKAGE')\n    return 0\n")
        env = dict(os.environ, PYTHONPATH=str(other))  # even when something put that folder on the path
        r = subprocess.run([os.path.join(root, "bin", "padpilot"), "help"], cwd=str(other), env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("padpilot - drive"), r.stdout[:80])
        r = subprocess.run([os.path.join(root, "bin", "padpilot"), "nonsense"], cwd=str(other), env=env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)  # arguments still reach the command line


class HookTest(unittest.TestCase):
    def run_hook(self, payload):
        from padpilot import hook
        sent = []
        orig = (hook.client.request, hook.client.start_daemon)
        hook.client.request = lambda msg, timeout=0: sent.append(msg)
        hook.client.start_daemon = lambda: None
        env = {k: os.environ.pop(k, None) for k in self.WHERE}  # wherever these tests are run from
        try:
            hook._dispatch("claude", payload)
        finally:
            hook.client.request, hook.client.start_daemon = orig
            os.environ.update({k: v for k, v in env.items() if v is not None})
        return sent[0]

    WHERE = ("CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ATTENDED")

    def test_a_background_run_does_not_reach_the_daemon(self):
        from padpilot import hook
        sent = []
        orig = (hook.client.request, hook.client.start_daemon, hook.C.load_config)
        hook.client.request = lambda msg, timeout=0: sent.append(msg)
        hook.client.start_daemon = lambda: sent.append("start")
        env = {k: os.environ.get(k) for k in self.WHERE}
        try:
            # `claude -p` started inside a desktop session: it inherits that entry point.
            os.environ.update(CLAUDE_CODE_ENTRYPOINT="claude-desktop", CLAUDE_CODE_SESSION_ATTENDED="0")
            hook._dispatch("claude", {"hook_event_name": "SessionStart", "session_id": "s"})
            hook._dispatch("claude", {"hook_event_name": "PermissionRequest", "session_id": "s", "tool_name": "Bash"})
            self.assertEqual(sent, [])  # the daemon is not even started for it
            hook.C.load_config = lambda: dict(C.DEFAULTS, background_sessions=True, hook_approval_timeout_s=0)
            hook._dispatch("claude", {"hook_event_name": "Stop", "session_id": "s"})
            self.assertEqual((sent[-1]["entry"], sent[-1]["attended"]), ("claude-desktop", False))
            hook.C.load_config = orig[2]
            os.environ["CLAUDE_CODE_SESSION_ATTENDED"] = "1"  # a session in the desktop app
            hook._dispatch("claude", {"hook_event_name": "Stop", "session_id": "s"})
            self.assertEqual((sent[-1]["entry"], sent[-1]["attended"]), ("claude-desktop", True))
            for k in self.WHERE:  # an agent that does not say
                os.environ.pop(k, None)
            hook._dispatch("codex", {"hook_event_name": "Stop", "session_id": "s"})
            self.assertEqual((sent[-1]["entry"], sent[-1]["attended"]), ("", None))
        finally:
            hook.client.request, hook.client.start_daemon, hook.C.load_config = orig
            for k, v in env.items():
                os.environ.pop(k, None)
                if v is not None:
                    os.environ[k] = v

    def test_forwards_prompt_and_card_buttons_only(self):
        m = self.run_hook({"hook_event_name": "UserPromptSubmit", "session_id": "s", "prompt": "x" * 30000})
        self.assertEqual(len(m["data"]["prompt"]), 20000)
        m = self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "mcp__ccd_turn__wrap_up",
                           "tool_input": {"recap": "r", "ask": "?", "actions": [{"label": "Yes"},
                                                                                 {"action": "commit"}]}})
        self.assertEqual(m["data"]["tool_input"], {"actions": [{"label": "Yes", "action": None},
                                                               {"label": "", "action": "commit"}]})
        m = self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion",
                           "tool_input": {"questions": [{"question": "secret?", "header": "h", "multiSelect": True,
                                                         "options": [{"label": "A", "description": "d"}]}]}})
        self.assertEqual(m["data"]["tool_input"], {"questions": [{"multiSelect": True, "options": ["A"]}]})
        # Its permission request is passed on as a plain event, not held as an approval.
        m = self.run_hook({"hook_event_name": "PermissionRequest", "tool_name": "AskUserQuestion", "session_id": "s"})
        self.assertEqual(m["op"], "event")
        m = self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "Write",
                           "tool_input": {"content": "big"}})
        self.assertNotIn("tool_input", m["data"])

    def test_a_tool_call_is_named_without_passing_its_input_on(self):
        a = {"file_path": "/a", "content": "secret"}
        pre = self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "Write", "tool_use_id": "t1",
                             "tool_input": a})
        ask = self.run_hook({"hook_event_name": "PermissionRequest", "tool_name": "Write", "session_id": "s",
                             "tool_input": dict(reversed(list(a.items())))})  # a request has no tool_use_id
        self.assertEqual((pre["data"]["tool_use_id"], ask["data"].get("tool_use_id")), ("t1", None))
        self.assertRegex(pre["data"]["call"], "^[0-9a-f]{16}$")
        self.assertEqual(ask["data"]["call"], pre["data"]["call"])  # the same tool and input: the same call
        other = self.run_hook({"hook_event_name": "PreToolUse", "tool_name": "Write", "tool_use_id": "t2",
                               "tool_input": dict(a, file_path="/b")})
        self.assertNotEqual(other["data"]["call"], pre["data"]["call"])
        post = self.run_hook({"hook_event_name": "PostToolUse", "tool_name": "Write", "tool_use_id": "t1",
                              "tool_input": a, "tool_response": {"ok": True}})
        self.assertEqual(post["data"], {"tool_name": "Write", "tool_use_id": "t1"})
        self.assertNotIn("secret", json.dumps([pre, ask, other, post]))

    def answer(self, payload, decision):
        """What the hook prints when the daemon answers a held request with `decision`."""
        import contextlib
        import io
        from padpilot import hook
        orig = (hook.client.request, hook.client.start_daemon)
        hook.client.request = lambda msg, timeout=0: {"decision": decision}
        hook.client.start_daemon = lambda: None
        env = {k: os.environ.pop(k, None) for k in self.WHERE}
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                hook._dispatch("claude", dict(payload, hook_event_name="PermissionRequest", session_id="s"))
        finally:
            hook.client.request, hook.client.start_daemon = orig
            os.environ.update({k: v for k, v in env.items() if v is not None})
        return json.loads(out.getvalue())["hookSpecificOutput"]["decision"] if out.getvalue() else None

    def test_a_plan_is_approved_with_its_input_handed_back(self):
        # For leaving plan mode Claude Code ignores a bare "allow": the plan stays on screen.
        plan = {"plan": "1. do it", "planFilePath": "/p.md"}
        self.assertEqual(self.answer({"tool_name": "ExitPlanMode", "tool_input": plan}, "allow"),
                         {"behavior": "allow", "updatedInput": plan})
        self.assertEqual(self.answer({"tool_name": "ExitPlanMode", "tool_input": {}}, "allow"),
                         {"behavior": "allow", "updatedInput": {}})  # (the desktop app sends no input)
        self.assertEqual(self.answer({"tool_name": "ExitPlanMode"}, "allow"),
                         {"behavior": "allow", "updatedInput": {}})
        self.assertEqual(self.answer({"tool_name": "ExitPlanMode", "tool_input": plan}, "deny"),
                         {"behavior": "deny", "message": "Denied with the DualSense controller."})
        self.assertEqual(self.answer({"tool_name": "Bash", "tool_input": {"command": "ls"}}, "allow"),
                         {"behavior": "allow"})  # any other tool: as before
        self.assertIsNone(self.answer({"tool_name": "ExitPlanMode", "tool_input": plan}, None))


class IOHelpersTest(unittest.TestCase):
    def test_typed_text_chunks_count_utf16_units(self):
        from padpilot.macos import utf16_chunks
        s = "\U0001F600" * 20 + "ab"
        chunks = utf16_chunks(s)
        self.assertEqual("".join(chunks), s)
        self.assertTrue(all(len(c.encode("utf-16-le")) // 2 <= 16 for c in chunks))
        self.assertEqual(utf16_chunks("x" * 40), ["x" * 16, "x" * 16, "x" * 8])

    def test_transcript_tail_sees_past_one_long_line(self):
        from padpilot import transcript as T
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.jsonl")
            with open(p, "w") as f:
                f.write(json.dumps({"type": "assistant", "message": {"model": "claude-x", "usage": {
                    "input_tokens": 5, "cache_read_input_tokens": 1000, "output_tokens": 20}}}) + "\n")
                f.write(json.dumps({"type": "user", "message": {"content": [
                    {"type": "tool_result", "content": "z" * (T.TAIL_BYTES + 10)}]}}) + "\n")
            self.assertEqual(T.context_tokens(p), (1025, "claude-x"))

    def test_transcript_odd_message_shapes_are_skipped(self):
        from padpilot import transcript as T
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.jsonl")
            with open(p, "w") as f:
                for m in [{"type": "user", "message": {"content": "real"}},
                          {"type": "user", "message": "a string"},
                          {"type": "assistant", "message": ["x"]}]:
                    f.write(json.dumps(m) + "\n")
            self.assertEqual(T.context_tokens(p), (None, None))
            self.assertEqual(T.context_tokens(None), (None, None))
            self.assertFalse(hasattr(T, "last_prompt"))  # no message text is read

    def test_transcript_sidechain_requests_are_not_the_context(self):
        # A subagent's request (isSidechain) comes later but does not fill the main context.
        from padpilot import transcript as T
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.jsonl")
            with open(p, "w") as f:
                for m in [{"type": "assistant", "message": {"model": "claude-main", "usage": {
                              "input_tokens": 7, "cache_creation_input_tokens": 300, "output_tokens": 3}}},
                          {"type": "assistant", "isSidechain": True, "message": {"model": "claude-sub",
                              "usage": {"input_tokens": 99999, "output_tokens": 1}}}]:
                    f.write(json.dumps(m) + "\n")
            self.assertEqual(T.context_tokens(p), (310, "claude-main"))

    def test_terminal_modes_split_across_reads(self):
        from padpilot.wrapper import Wrapper
        w = Wrapper(["claude"])
        w._track_modes(b"hello\x1b[?")
        w._track_modes(b"1h world")
        self.assertTrue(w.app_cursor)
        w._track_modes(b"\x1b[>")
        w._track_modes(b"1u")
        self.assertEqual(w.kitty, [1])
        w._track_modes(b"more output")  # the push in the carried tail is not counted twice
        self.assertEqual(w.kitty, [1])
        w._track_modes(b"\x1b[<u\x1b[?1l")
        self.assertEqual(w.kitty, [])
        self.assertFalse(w.app_cursor)


if __name__ == "__main__":
    unittest.main()


class TutorialPageTest(unittest.TestCase):
    """The page the daemon serves: practice mode while it is open, own origin only."""

    def setUp(self):
        import http.client
        from padpilot import web
        self.http = http.client
        self.d = Daemon(C.load_config(), None, desktop=NO_DESKTOP, mic_probe=lambda: False,
                        resolver=make_resolver())
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.srv = web.start(self.d, self.port)
        self.origin = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.d.running = False
        self.srv.shutdown()
        self.srv.server_close()

    def _req(self, method, path, body=None, headers=None):
        c = self.http.HTTPConnection("127.0.0.1", self.port, timeout=3)
        c.request(method, path, body=body, headers=headers or {})
        try:
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()

    def test_page_is_served_in_standards_mode(self):
        code, body = self._req("GET", "/")
        self.assertEqual(code, 200)
        self.assertTrue(body.lower().startswith(b"<!doctype html>"))

    def test_pages_load_nothing_from_the_internet(self):
        import re
        for path in ("/", "/manual"):
            code, body = self._req("GET", path)
            html = body.decode("utf-8")
            # Links people click may point elsewhere; nothing the page loads by itself may.
            self.assertEqual(re.findall(r"<link[^>]*https?://|src=.https?://|url\(.?https?://|@import", html), [])
            fonts = re.findall(r'url\("(fonts/[^"]+)"\)', html)
            self.assertEqual(len(fonts), 3)
            for font in fonts:
                code, data = self._req("GET", "/" + font)
                self.assertEqual(code, 200, font)
                self.assertTrue(data.startswith(b"wOF2"), font)
        self.assertEqual(self._req("GET", "/fonts/../daemon.py")[0], 404)
        self.assertEqual(self._req("GET", "/fonts/missing.woff2")[0], 404)

    def test_manual_is_served_and_is_not_practice_mode(self):
        for path in ("/manual", "/manual.html"):
            code, body = self._req("GET", path)
            self.assertEqual(code, 200)
            self.assertTrue(body.lower().startswith(b"<!doctype html>"))
            self.assertIn(b"padpilot Manual", body)
        self.assertIsNone(self.d.practice)  # only the tutorial's event stream turns practice on
        self.assertEqual(self._req("GET", "/manual", headers={"Host": "evil.example"})[0], 403)

    def test_other_hosts_and_origins_are_refused(self):
        self.assertEqual(self._req("GET", "/", headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self._req("GET", "/events", headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self._req("POST", "/rumble", b'{"pattern":"tick"}')[0], 403)  # no Origin
        self.assertEqual(self._req("POST", "/rumble", b'{"pattern":"tick"}',
                                   {"Origin": self.origin})[0], 200)

    def test_open_page_is_practice_mode_and_gets_presses(self):
        c = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        c.sendall(f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: {self.origin}\r\n\r\n".encode())
        buf = b""
        while b'"hello"' not in buf:
            buf += c.recv(4096)
        self.assertIsNotNone(self.d.practice)
        self.assertTrue(self.d.web_light("thinking"))
        with self.d.lock:
            self.d._notify({"op": "raw", "name": "ps", "down": True, "held_s": 0})
        while b'"ps"' not in buf:
            buf += c.recv(4096)
        sent = []
        self.d._desktop_send = lambda items: sent.append(items) or True
        self.d.handle_control("cross")
        self.assertEqual(sent, [])  # practice: nothing reaches the app
        c.close()
        deadline = time.monotonic() + 5
        while self.d.practice is not None and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertIsNone(self.d.practice)  # closing the page ends practice
        self.assertIsNone(self.d.preview)
        self.assertEqual(self.d.watchers, [])

    def test_exit_practice_button_ends_practice_with_the_page_open(self):
        c = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        c.sendall(f"GET /events HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nOrigin: {self.origin}\r\n\r\n".encode())
        buf = b""
        while b'"hello"' not in buf:
            buf += c.recv(4096)
        hello = json.loads(buf.split(b"data: ", 1)[1].split(b"\n", 1)[0])
        self.assertIsNotNone(self.d.practice)
        post = lambda body, origin=self.origin: self._req("POST", "/leave", json.dumps(body).encode(),
                                                          {"Origin": origin} if origin else {})
        self.assertEqual(post({"id": hello["id"]}, origin=None)[0], 403)  # no Origin: refused
        self.assertEqual(post({"id": "not-a-page"})[0], 400)              # unknown page: nothing ends
        self.assertIsNotNone(self.d.practice)
        self.assertEqual(post({"id": hello["id"]})[0], 200)
        self.assertIsNone(self.d.practice)  # at once, while the page is still connected
        sent = []
        self.d._desktop_send = lambda items: sent.append(items) or True
        self.d.handle_control("cross")
        self.assertEqual(sent, [[{"key": "enter"}]])  # presses reach the app again
        c.close()


class RenameMigrationTest(unittest.TestCase):
    """0.4 renamed dualsense-agent to padpilot: the old home moves once, old Codex hooks are still ours."""

    def test_old_home_moves_to_the_new_one(self):
        from padpilot import config
        tmp = Path(tempfile.mkdtemp())
        old, new = tmp / ".dualsense-agent", tmp / ".padpilot"
        old.mkdir()
        (old / "config.json").write_text('{"brightness": 0.5}')
        saved = (config.HOME, config.OLD_HOME, os.environ.pop("PADPILOT_HOME", None))
        try:
            config.HOME, config.OLD_HOME = new, old
            config._migrate_old_home()
            self.assertFalse(old.exists())
            self.assertEqual((new / "config.json").read_text(), '{"brightness": 0.5}')
            old.mkdir()                       # a second run leaves both alone
            config._migrate_old_home()
            self.assertTrue(old.exists())
        finally:
            config.HOME, config.OLD_HOME = saved[0], saved[1]
            if saved[2] is not None:
                os.environ["PADPILOT_HOME"] = saved[2]

    def test_codex_hooks_from_before_the_rename_are_recognised(self):
        from padpilot.cli import _is_ours
        self.assertTrue(_is_ours({"hooks": [{"command": '"/x/dualsense-agent/bin/dsagent" hook codex'}]}))
        self.assertTrue(_is_ours({"hooks": [{"command": '"/x/padpilot/bin/padpilot" hook codex'}]}))
        self.assertFalse(_is_ours({"hooks": [{"command": "other-tool hook codex"}]}))
