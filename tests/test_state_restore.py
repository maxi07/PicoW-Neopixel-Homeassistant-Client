"""Host-side persistence tests using the real controller with stubbed LEDs."""
import importlib.util
import json
import pathlib
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import MagicMock, Mock, patch

from api_server import APIServer
from state_store import StateStore
from test_api_logs import Client


ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_controller():
    machine = types.ModuleType("machine")
    machine.Pin = Mock()
    neopixel = types.ModuleType("neopixel")
    neopixel.NeoPixel = Mock(side_effect=lambda *args, **kwargs: MagicMock())
    with patch.dict(sys.modules, {"machine": machine, "neopixel": neopixel}):
        spec = importlib.util.spec_from_file_location(
            "controller_under_test", ROOT / "neopixel_controller.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    module.logger = Mock()
    return module.NeoPixelController


class StateRestoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.controller_type = load_controller()

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = str(pathlib.Path(directory.name) / "state.json")
        self.controller = self.controller_type(28, 8)
        self.store = StateStore(self.path)
        self.server = APIServer(
            self.controller, {"name": "Test", "id": "test"}, state_store=self.store
        )
        for target in ("api_server.logger", "state_store.logger"):
            logger_patch = patch(target)
            logger_patch.start()
            self.addCleanup(logger_patch.stop)
        memory_patch = patch("gc.mem_free", return_value=100000, create=True)
        memory_patch.start()
        self.addCleanup(memory_patch.stop)
        sync_patch = patch("state_store.os.sync")
        sync_patch.start()
        self.addCleanup(sync_patch.stop)

    def control(self, command, status=200):
        request = b"POST /control HTTP/1.1\r\n\r\n" + json.dumps(command).encode()
        client = Client(request)
        self.server._handle_client(client)
        self.assertIn("HTTP/1.1 {} ".format(status).encode(), client.output)
        return json.loads(bytes(client.output).split(b"\r\n\r\n", 1)[1])

    def restarted(self):
        controller = self.controller_type(28, 8)
        controller.set_effect("breathing")
        controller.set_color_only(controller.COLOR_WIFI_CONNECTING)
        store = StateStore(self.path)
        restored = store.restore(controller)
        if not restored:
            controller.show_status("ready")
        return controller, store, restored

    def test_roundtrip_preserves_off_color_effect_speed_progress_and_zero_brightness(self):
        self.control({"color": {"r": 7, "g": 12, "b": 99}})
        self.control({
            "effect": "progress_bar", "speed": 23, "brightness": 0,
            "progress": 63, "color": {"r": 80, "g": 40, "b": 20},
        })
        self.control({"power": "off"})
        expected = self.controller.get_persistent_state()
        controller, store, restored = self.restarted()
        self.assertTrue(restored)
        self.assertTrue(store.enabled)
        self.assertEqual(controller.get_persistent_state(), expected)
        self.assertEqual(controller.effect_step, 0)
        self.assertEqual(controller._progress_display, 63.0)
        controller._render_effect()
        controller.strip.write.assert_not_called()

    def test_effect_color_matches_response_rendering_and_restored_state(self):
        for effect in ("static", "breathing", "progress_bar"):
            with self.subTest(effect=effect):
                self.control({"color": {"r": 40, "g": 5, "b": 0}})
                expected = {"r": 0, "g": 12, "b": 60}
                state = self.control({
                    "effect": effect, "color": expected, "brightness": 100,
                })["state"]
                self.assertEqual(state["color"], expected)
                self.assertEqual(self.controller.current_color, (0, 12, 60))
                self.assertEqual(self.controller.effect_color, (0, 12, 60))
                controller, _, restored = self.restarted()
                self.assertTrue(restored)
                self.assertEqual(controller.get_state()["color"], expected)
                if effect == "static":
                    controller._render_effect()
                    controller.strip.__setitem__.assert_any_call(0, (0, 12, 60))

    def test_legacy_snapshot_reports_the_color_used_by_its_renderer(self):
        self.controller.set_color(40, 5, 0)
        snapshot = dict(
            self.controller.get_persistent_state(),
            effect="breathing", effect_color=[0, 12, 60],
        )
        self.controller.restore_persistent_state(snapshot)
        self.store.save(self.controller)
        controller, _, restored = self.restarted()
        self.assertTrue(restored)
        controller._effect_pos_f = 0
        controller._render_effect()
        controller.strip.__setitem__.assert_any_call(0, (0, 6, 30))
        self.assertEqual(controller.get_state()["color"], {"r": 0, "g": 12, "b": 60})

    def test_one_shot_reports_live_state_without_changing_recovery_snapshot(self):
        self.control({"color": {"r": 40, "g": 5, "b": 0}})
        self.control({"power": "off"})
        expected = self.controller.get_persistent_state()
        state = self.control({
            "play_once": "breathing", "speed": 17,
            "color": {"r": 0, "g": 12, "b": 60},
        })["state"]
        self.assertTrue(state["is_on"])
        self.assertTrue(state["one_shot_active"])
        self.assertEqual(state["effect"], "breathing")
        self.assertEqual(state["speed"], 17)
        self.assertEqual(state["color"], {"r": 0, "g": 12, "b": 60})
        self.assertEqual(self.controller.get_persistent_state(), expected)
        self.controller._restore_state()
        self.assertFalse(self.controller.get_state()["is_on"])
        self.assertEqual(self.controller.get_state()["color"], {"r": 40, "g": 5, "b": 0})

    def test_fragmented_control_request_is_applied_only_after_complete_body(self):
        body = json.dumps({"color": {"r": 0, "g": 12, "b": 60}}).encode()
        request = (
            b"POST /control HTTP/1.1\r\nContent-Type: application/json\r\n"
            + "Content-Length: {}\r\n\r\n".format(len(body)).encode()
        )
        for chunks in (
            [request, body],
            [request[:12], request[12:], body[:5], body[5:]],
        ):
            with self.subTest(chunks=len(chunks)):
                self.controller.set_color(40, 5, 0)
                client = Client()
                client.recv = Mock(side_effect=chunks)
                self.server._handle_client(client)
                self.assertIn(b"HTTP/1.1 200 ", client.output)
                self.assertEqual(self.controller.current_color, (0, 12, 60))

    def test_incomplete_or_invalid_content_length_does_not_apply_command(self):
        body = b'{"power":"on"}'
        for length in ("100", "-1", "invalid", "100000"):
            with self.subTest(length=length):
                request = (
                    "POST /control HTTP/1.1\r\nContent-Length: {}\r\n\r\n".format(length).encode()
                    + body
                )
                client = Client()
                client.recv = Mock(side_effect=[request, b""])
                self.server._handle_client(client)
                self.assertIn(b"HTTP/1.1 400 ", client.output)
                self.assertFalse(self.controller.is_on)

    def test_preference_survives_restart_and_reenabling_saves_current_state(self):
        self.control({"color": {"r": 20, "g": 30, "b": 40}})
        result = self.control({"restore_last_state": False})
        self.assertFalse(result["state"]["restore_last_state"])
        with patch("state_store.os.rename") as rename:
            self.control({"brightness": 17})
            rename.assert_not_called()
        controller, store, restored = self.restarted()
        self.assertFalse(restored)
        self.assertFalse(store.enabled)
        self.assertEqual(controller.current_color, controller.COLOR_READY)
        self.control({"restore_last_state": True})
        controller, _, restored = self.restarted()
        self.assertTrue(restored)
        self.assertEqual(controller.brightness, 17)
        self.assertEqual(controller.current_color, (20, 30, 40))

    def test_unchanged_commands_and_animation_steps_do_not_write_flash(self):
        self.control({"effect": "rainbow", "speed": 27})
        self.controller.effect_step = 200
        self.controller._effect_pos_f = 200.5
        with patch("state_store.os.rename") as rename:
            self.control({"effect": "rainbow", "speed": 27})
            self.control({"speed": 27})
            rename.assert_not_called()

    def test_interrupted_one_shot_restores_normal_state_not_temporary_effect(self):
        self.control({"color": {"r": 12, "g": 34, "b": 56}})
        self.control({"power": "off"})
        expected = self.controller.get_persistent_state()
        self.control({"play_once": "chase", "color": {"r": 99, "g": 0, "b": 0}})
        self.assertTrue(self.controller._one_shot_active)
        controller, _, restored = self.restarted()
        self.assertTrue(restored)
        self.assertEqual(controller.get_persistent_state(), expected)
        self.assertFalse(controller._one_shot_active)

    def test_new_one_shot_waits_for_previous_completion(self):
        self.controller.set_color(12, 34, 56)
        expected = self.controller.get_persistent_state()
        self.controller.play_once("chase", color=(80, 0, 0))
        completion_paused = threading.Event()
        allow_completion = threading.Event()
        setup_attempted = threading.Event()
        allow_setup = threading.Event()
        original_lock = self.controller._state_lock
        original_tail = self.controller._get_effect_tail_length
        errors = []

        class ObservedLock:
            def acquire(self, *args):
                if threading.current_thread() is setup:
                    setup_attempted.set()
                return original_lock.acquire(*args)

            def release(self):
                original_lock.release()

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *args):
                self.release()

        class PausedState(dict):
            def __getitem__(self, key):
                if key == "is_on":
                    completion_paused.set()
                    if not allow_completion.wait(2):
                        raise TimeoutError("Completion was not released")
                return super().__getitem__(key)

        def tail(effect):
            setup_attempted.set()
            if not allow_setup.wait(2):
                raise TimeoutError("Setup was not released")
            return original_tail(effect)

        def run(function):
            try:
                function()
            except Exception as error:
                errors.append(error)

        completion = threading.Thread(
            target=run, args=(self.controller._restore_state,), daemon=True
        )
        setup = threading.Thread(
            target=run,
            args=(lambda: self.controller.play_once("twinkle", color=(0, 80, 0)),),
            daemon=True,
        )
        self.controller._state_lock = ObservedLock()
        self.controller._saved_state = PausedState(self.controller._saved_state)
        self.controller._get_effect_tail_length = tail
        completion.start()
        try:
            self.assertTrue(completion_paused.wait(2))
            setup.start()
            self.assertTrue(setup_attempted.wait(2))
            allow_completion.set()
            completion.join(2)
        finally:
            allow_completion.set()
            allow_setup.set()
            completion.join(2)
            if setup.ident is not None:
                setup.join(2)
        self.assertFalse(completion.is_alive())
        self.assertFalse(setup.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self.controller._one_shot_active)
        self.assertEqual(self.controller.current_effect, "twinkle")
        self.assertEqual(self.controller.get_persistent_state(), expected)

    def test_off_during_one_shot_cancels_it_and_survives_restart(self):
        self.control({"color": {"r": 12, "g": 34, "b": 56}})
        self.control({"play_once": "breathing", "speed": 1})
        state = self.control({"power": "off"})["state"]
        self.assertFalse(state["is_on"])
        self.assertFalse(state["one_shot_active"])
        controller, _, restored = self.restarted()
        self.assertTrue(restored)
        self.assertFalse(controller.is_on)
        self.assertEqual(controller.current_effect, "static")
        self.assertEqual(controller.current_color, (12, 34, 56))

    def test_normal_controls_replace_one_shot_without_persisting_temporary_state(self):
        cases = (
            ({"brightness": 17}, {"brightness": 17}),
            ({"speed": 27}, {"speed": 27}),
            ({"progress": 63}, {"progress": 63}),
            ({"color": {"r": 4, "g": 5, "b": 6}},
             {"color": [4, 5, 6], "effect_color": [4, 5, 6]}),
            ({"effect": "rainbow", "speed": 23}, {"effect": "rainbow", "speed": 23}),
        )
        for command, changes in cases:
            with self.subTest(command=command):
                self.control({
                    "color": {"r": 12, "g": 34, "b": 56},
                    "brightness": 40, "speed": 50, "progress": 0,
                })
                expected = dict(self.controller.get_persistent_state(), **changes)
                self.control({"play_once": "twinkle", "speed": 1,
                              "color": {"r": 99, "g": 0, "b": 0}})
                state = self.control(command)["state"]
                self.assertFalse(state["one_shot_active"])
                controller, _, restored = self.restarted()
                self.assertTrue(restored)
                self.assertEqual(controller.get_persistent_state(), expected)

    def test_restore_preference_alone_does_not_cancel_one_shot(self):
        self.control({"color": {"r": 12, "g": 34, "b": 56}})
        expected = self.controller.get_persistent_state()
        self.control({"play_once": "chase", "speed": 1})
        for enabled in (False, True):
            state = self.control({"restore_last_state": enabled})["state"]
            self.assertTrue(state["one_shot_active"])
            self.assertEqual(state["restore_last_state"], enabled)
        controller, _, restored = self.restarted()
        self.assertTrue(restored)
        self.assertEqual(controller.get_persistent_state(), expected)

    def test_one_shot_completion_saves_result_not_animation_frames(self):
        for effect, expected_on in (("fill_middle_out", True), ("unfill_outside_in", False)):
            with self.subTest(effect=effect):
                self.control({"color": {"r": 12, "g": 34, "b": 56}})
                self.control({"play_once": effect, "color": {"r": 77, "g": 88, "b": 99}})
                self.controller._restore_state()
                self.assertTrue(self.controller.persistent_state_changed)
                self.server.save_state()
                controller, _, restored = self.restarted()
                self.assertTrue(restored)
                self.assertEqual(controller.is_on, expected_on)
                self.assertEqual(controller.current_effect, "static")
                if expected_on:
                    self.assertEqual(controller.current_color, (77, 88, 99))

    def test_interrupted_commit_keeps_previous_state_and_returns_error(self):
        self.control({"color": {"r": 12, "g": 34, "b": 56}})
        expected = self.controller.get_persistent_state()
        with patch("state_store.os.rename", side_effect=OSError("Write failed")):
            self.control({"restore_last_state": False, "brightness": 10}, status=500)
        self.assertTrue(self.store.enabled)
        controller, store, restored = self.restarted()
        self.assertTrue(restored)
        self.assertTrue(store.enabled)
        self.assertEqual(controller.get_persistent_state(), expected)

    def test_invalid_preference_is_rejected_before_changing_lights(self):
        for value in ("true", 1, None):
            with self.subTest(value=value):
                self.control({"restore_last_state": value, "brightness": 10}, status=400)
                self.assertEqual(self.controller.brightness, 100)

    def test_missing_and_corrupt_state_fall_back_to_ready(self):
        controller, _, restored = self.restarted()
        self.assertFalse(restored)
        self.assertEqual(controller.current_color, controller.COLOR_READY)
        for content in (
            '{"partial":',
            '{"restore_last_state": "yes", "state": null}',
            '{"restore_last_state": true}',
            '{"restore_last_state": false}',
        ):
            with self.subTest(content=content):
                pathlib.Path(self.path).write_text(content)
                with patch("state_store.logger") as logger:
                    controller, _, restored = self.restarted()
                    logger.error.assert_called_once()
                self.assertFalse(restored)
                self.assertEqual(controller.current_color, controller.COLOR_READY)

    def test_invalid_snapshot_is_rejected_without_partial_restore(self):
        self.controller.set_color(12, 34, 56)
        state = self.controller.get_persistent_state()
        for changes in ({"effect": "unknown"}, {"effect_color": [256, 0, 0]}, {"speed": 0}):
            with self.subTest(changes=changes):
                with self.assertRaises(ValueError):
                    self.controller.restore_persistent_state(dict(state, **changes))
                self.assertEqual(self.controller.get_persistent_state(), state)

    def test_fractional_control_values_remain_restorable(self):
        self.control({"brightness": 12.5, "speed": 23.5, "progress": 63.5})
        controller, _, restored = self.restarted()
        self.assertTrue(restored)
        self.assertEqual(controller.brightness, 12.5)
        self.assertEqual(controller.effect_speed, 23.5)
        self.assertEqual(controller.progress_value, 63.5)

    def test_breathing_frame_neither_exposes_temporary_brightness_nor_overwrites_restore(self):
        self.controller.set_brightness(37)
        self.controller.set_effect("breathing")
        restored = dict(self.controller.get_persistent_state(), brightness=7)
        observed_brightness = []

        def restore_during_frame():
            observed_brightness.append(self.controller.get_persistent_state()["brightness"])
            self.controller.restore_persistent_state(restored)

        self.controller.strip.write.side_effect = restore_during_frame
        self.controller._effect_breathing()
        self.assertEqual(observed_brightness, [37])
        self.assertEqual(self.controller.brightness, 7)

    def run_boot(self, connected, server=None):
        modules = {
            "network_manager": types.SimpleNamespace(NetworkManager=Mock()),
            "mdns_service": types.SimpleNamespace(MDNSResponder=Mock()),
            "neopixel_controller": types.SimpleNamespace(NeoPixelController=self.controller_type),
        }
        with patch.dict(sys.modules, modules):
            spec = importlib.util.spec_from_file_location("main_under_test", ROOT / "main.py")
            main = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(main)
        events = []
        controller = self.controller_type(28, 8)
        controller.start_animation_loop = Mock()
        controller.stop_animation_loop = Mock()
        controller.show_status = Mock(wraps=controller.show_status)
        network = Mock()
        network.connect.side_effect = lambda: events.append("wifi") or connected
        if server is None:
            server = Mock()
            server.handle_requests.side_effect = KeyboardInterrupt
        server.controller = controller
        server.start.side_effect = lambda: events.append("api") or True
        config = Mock()
        config.get.side_effect = lambda section, key, default=None: (
            "test" if (section, key) == ("wifi", "ssid") else default
        )
        store = Mock(wraps=self.store)
        store.restore.side_effect = lambda target: events.append("restore") or self.store.restore(target)
        clock = Mock()
        clock.ticks_ms.return_value = 0
        clock.ticks_diff.return_value = 0
        with patch.multiple(
            main, Config=Mock(return_value=config), StateStore=Mock(return_value=store),
            NeoPixelController=Mock(return_value=controller),
            NetworkManager=Mock(return_value=network), APIServer=Mock(return_value=server),
            MDNSResponder=Mock(return_value=Mock(start=Mock(return_value=False))),
            time=clock, logger=Mock(),
        ):
            main.main()
        return events, controller, store

    def test_boot_connects_wifi_before_restoring_without_showing_white(self):
        self.control({"color": {"r": 12, "g": 34, "b": 56}})
        events, controller, _ = self.run_boot(connected=True)
        self.assertEqual(events, ["wifi", "restore", "api"])
        controller.show_status.assert_not_called()

    def test_failed_wifi_connection_never_restores_or_overwrites_saved_state(self):
        self.control({"color": {"r": 12, "g": 34, "b": 56}})
        events, controller, store = self.run_boot(connected=False)
        self.assertEqual(events, ["wifi"])
        store.restore.assert_not_called()
        store.save.assert_not_called()
        controller.show_status.assert_called_once_with("error")

    def test_completion_during_save_remains_pending_for_next_loop(self):
        server = Mock()
        requests = 0
        saved_colors = []

        def handle_request():
            nonlocal requests
            requests += 1
            controller = server.controller
            if requests == 1:
                controller.play_once("fill_middle_out", color=(12, 34, 56))
                controller._restore_state()
                controller.play_once("fill_outside_in", color=(77, 88, 99))
            elif requests == 3:
                raise KeyboardInterrupt

        def save_state():
            self.store.save(server.controller)
            saved_colors.append(self.store._document["state"]["color"])
            if len(saved_colors) == 1:
                server.controller._restore_state()

        server.handle_requests.side_effect = handle_request
        server.save_state.side_effect = save_state
        self.run_boot(connected=True, server=server)
        self.assertEqual(saved_colors, [[12, 34, 56], [77, 88, 99]])
        controller, _, restored = self.restarted()
        self.assertTrue(restored)
        self.assertEqual(controller.current_color, (77, 88, 99))

    def test_failed_completion_save_remains_pending_until_success(self):
        server = Mock()
        requests = 0

        def handle_request():
            nonlocal requests
            requests += 1
            if requests == 1:
                server.controller.play_once("fill_middle_out", color=(12, 34, 56))
                server.controller._restore_state()
            elif requests == 3:
                raise KeyboardInterrupt

        def save_state():
            if server.save_state.call_count == 1:
                raise OSError("Write failed")
            self.store.save(server.controller)

        server.handle_requests.side_effect = handle_request
        server.save_state.side_effect = save_state
        self.run_boot(connected=True, server=server)
        self.assertEqual(server.save_state.call_count, 2)
        controller, _, restored = self.restarted()
        self.assertTrue(restored)
        self.assertEqual(controller.current_color, (12, 34, 56))


if __name__ == "__main__":
    unittest.main()
