"""Stability wait and persistent adb shell, against a fake clock and a stub ``adb``.

The stub ``adb`` runs a local ``sh`` for ``adb shell`` (joining arguments with spaces
like real adb), and fake ``input``/``am``/``screencap``/``dumpsys`` binaries record
what the "device" received. No phone needed.
"""
import os
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

FW = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(FW))
from device.adb_shell import AdbShellError, PersistentAdbShell
from device.screen_wait import WaitConfig, parse_wait_config, wait_after_action


class FakeClock:
    def __init__(self, poll_cost=0.05):
        self.t = 0.0
        self.poll_cost = poll_cost
        self.sleeps = []

    def __call__(self):
        return self.t

    def sleep(self, seconds):
        assert seconds >= 0
        self.sleeps.append(seconds)
        self.t += seconds

    def probe(self, values, log=None):
        values = list(values)

        def call(timeout):
            assert timeout > 0
            self.t += self.poll_cost
            if log is not None:
                log.append(self.t)
            value = values.pop(0) if len(values) > 1 else values[0]
            if isinstance(value, Exception):
                raise value
            return value
        return call


class StableWaitTests(unittest.TestCase):
    config = WaitConfig(min_s=0.3, max_s=2.5, interval_s=0.25)

    def wait(self, clock, hashes, **kwargs):
        return wait_after_action(self.config, clock.probe(hashes, kwargs.pop('log', None)),
                                 sleep=clock.sleep, clock=clock, **kwargs)

    def test_returns_after_two_equal_hashes_but_not_before_min(self):
        clock, polled_at = FakeClock(), []
        result = self.wait(clock, ['a', 'a'], log=polled_at)
        self.assertEqual(result, {'reason': 'stable', 'polls': 2})
        self.assertGreaterEqual(polled_at[0], self.config.min_s)
        self.assertAlmostEqual(clock.t, 0.3 + 0.05 + 0.20 + 0.05)
        self.assertLess(clock.t, self.config.max_s)

    def test_changing_screen_is_capped_at_max(self):
        clock = FakeClock()
        result = self.wait(clock, [str(i) for i in range(100)])
        self.assertEqual(result['reason'], 'max')
        self.assertGreater(result['polls'], 2)
        self.assertAlmostEqual(clock.t, self.config.max_s)

    def test_slow_probe_never_pushes_total_past_max(self):
        clock = FakeClock(poll_cost=0.9)
        result = self.wait(clock, [str(i) for i in range(100)])
        self.assertEqual(result['reason'], 'max')
        self.assertLessEqual(clock.t, self.config.max_s + 1e-9)

    def test_probe_failure_or_exception_sleeps_out_the_old_wait(self):
        for bad in (None, '', RuntimeError('adb gone'), object()):
            with self.subTest(bad=bad):
                clock = FakeClock()
                result = self.wait(clock, ['a', bad])
                self.assertEqual(result['reason'], 'error')
                self.assertAlmostEqual(clock.t, self.config.max_s)
        clock = FakeClock()
        result = wait_after_action(self.config, None, sleep=clock.sleep, clock=clock)
        self.assertEqual(result['reason'], 'error')
        self.assertAlmostEqual(clock.t, self.config.max_s)

    def test_fixed_mode_is_the_original_sleep(self):
        clock = FakeClock()
        result = wait_after_action(WaitConfig(mode='fixed'), clock.probe(['a']), sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {'reason': 'fixed', 'polls': 0})
        self.assertEqual(clock.sleeps, [2.5])

    def test_launch_waits_for_focus_change_before_trusting_stability(self):
        clock = FakeClock()
        focus = clock.probe(['home', 'home', 'mCurrentFocus=null', 'app', 'app'])
        result = wait_after_action(self.config, clock.probe(['h']), focus=focus, focus_before='home',
                                   launch=True, sleep=clock.sleep, clock=clock)
        self.assertEqual(result, {'reason': 'stable', 'polls': 5})

    def test_launch_without_baseline_or_unchanged_focus_waits_full_max(self):
        clock = FakeClock()
        result = wait_after_action(self.config, clock.probe(['h']), focus=clock.probe(['home']),
                                   focus_before=None, launch=True, sleep=clock.sleep, clock=clock)
        self.assertEqual(result['reason'], 'no_baseline')
        self.assertAlmostEqual(clock.t, 2.5)
        clock = FakeClock()
        result = wait_after_action(self.config, clock.probe(['h']), focus=clock.probe(['home']),
                                   focus_before='home', launch=True, sleep=clock.sleep, clock=clock)
        self.assertEqual(result['reason'], 'max')
        self.assertAlmostEqual(clock.t, 2.5)

    def test_config_parsing_is_fail_safe(self):
        self.assertEqual(parse_wait_config(None), (WaitConfig(), None))
        config, error = parse_wait_config({'min_s': 0.5, 'max_s': 3, 'interval_s': 0.1})
        self.assertEqual((config, error), (WaitConfig('stable', 0.5, 3.0, 0.1), None))
        for raw in ({'min_s': 3, 'max_s': 1}, {'interval_s': 0}, {'mode': 'fast'}, {'max_s': 'x'},
                    {'typo': 1}, 'stable'):
            with self.subTest(raw=raw):
                config, error = parse_wait_config(raw)
                self.assertEqual((config.mode, config.max_s), ('fixed', 2.5))
                self.assertTrue(error)


def write_script(path, body):
    path.write_text('#!/bin/sh\n' + textwrap.dedent(body))
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


class StubAdb:
    """A temporary PATH with a stub ``adb`` and fake device binaries."""

    def __init__(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(self.dir.name)
        self.adb_log = root / 'adb.log'
        self.device_log = root / 'device.log'
        self.screen = root / 'screen.raw'
        self.focus = root / 'focus.txt'
        self.input_fail_once = root / 'input-fail-once'
        self.no_shell = root / 'no-interactive-shell'
        self.echo_input = root / 'echo-input'
        bin_dir = root / 'bin'
        bin_dir.mkdir()
        write_script(bin_dir / 'adb', f'''
            echo "$*" >> "{self.adb_log}"
            if [ "$1" = "-s" ]; then shift 2; fi
            case "$1" in
              get-state) echo device; exit 0;;
              shell) shift
                if [ $# -eq 0 ]; then
                  [ -f "{self.no_shell}" ] && exit 1
                  [ -f "{self.echo_input}" ] && exec sh -v
                  exec sh
                fi
                exec sh -c "$*";;
            esac
            exit 1
        ''')
        write_script(bin_dir / 'input', f'''
            echo "input $*" >> "{self.device_log}"
            if [ -f "{self.input_fail_once}" ]; then rm "{self.input_fail_once}"; exit 1; fi
        ''')
        write_script(bin_dir / 'am', f'''
            {{ printf 'am'; for a in "$@"; do printf ' [%s]' "$a"; done; echo; }} >> "{self.device_log}"
        ''')
        write_script(bin_dir / 'screencap', f'[ -f "{self.screen}" ] && cat "{self.screen}"\nexit 0\n')
        write_script(bin_dir / 'dumpsys', f'cat "{self.focus}"\n')
        self.env = patch.dict(os.environ, {'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'})

    def __enter__(self):
        self.env.start()
        return self

    def __exit__(self, *exc):
        self.env.stop()
        self.dir.cleanup()

    def adb_calls(self):
        return self.adb_log.read_text().splitlines() if self.adb_log.exists() else []

    def device_calls(self):
        return self.device_log.read_text(encoding='utf-8').splitlines() if self.device_log.exists() else []


class PersistentShellTests(unittest.TestCase):
    def test_sentinel_output_status_and_stdin_isolation(self):
        with StubAdb() as stub:
            shell = PersistentAdbShell('serial')
            try:
                self.assertEqual(shell.run('echo hello; printf partial', 5), (0, 'hello\npartial'))
                self.assertEqual(shell.run('echo 中文; (exit 3)', 5), (3, '中文\n'))
                self.assertEqual(shell.run('cat', 5), (0, ''))
                self.assertEqual(shell.run('echo err >&2', 5), (0, 'err\n'))
                self.assertEqual(shell.opens, 1)
                self.assertEqual(stub.adb_calls(), ['-s serial shell'])
            finally:
                shell.close()

    def test_reopens_after_disconnect_timeout_and_exit(self):
        with StubAdb():
            shell = PersistentAdbShell('serial')
            try:
                shell.run('true', 5)
                shell._proc.kill()
                shell._proc.wait()
                self.assertEqual(shell.run('echo back', 5), (0, 'back\n'))
                with self.assertRaises(AdbShellError):
                    shell.run('sleep 5', 0.3)
                self.assertFalse(shell.alive)
                self.assertEqual(shell.run('echo again', 5), (0, 'again\n'))
                with self.assertRaises(AdbShellError):
                    shell.run('exit 0', 5)
                self.assertEqual(shell.run('echo third', 5), (0, 'third\n'))
                self.assertEqual(shell.opens, 4)
            finally:
                shell.close()

    def test_echoed_request_lines_do_not_fake_the_sentinel(self):
        with StubAdb() as stub:
            stub.echo_input.touch()
            shell = PersistentAdbShell('serial')
            try:
                status, output = shell.run('echo out; (exit 4)', 5)
                self.assertEqual(status, 4)
                self.assertIn('out\n', output)
            finally:
                shell.close()

    def test_open_failure_raises(self):
        with StubAdb() as stub:
            stub.no_shell.touch()
            with self.assertRaises(AdbShellError):
                PersistentAdbShell('serial').run('true', 5)


class ControllerTests(unittest.TestCase):
    def controller(self, **kwargs):
        from device.adb_controller import ADBController
        return ADBController('serial', **kwargs)

    def test_actions_share_one_adb_process(self):
        with StubAdb() as stub:
            device = self.controller()
            try:
                self.assertTrue(device.tap(1, 2))
                self.assertTrue(device.swipe(1, 2, 3, 4))
                self.assertTrue(device.pressback())
                self.assertTrue(device.double_tap(5, 6))
                self.assertEqual(stub.adb_calls(), ['-s serial get-state', '-s serial shell'])
                self.assertEqual(stub.device_calls(), [
                    'input tap 1 2', 'input swipe 1 2 3 4 1000', 'input keyevent KEYCODE_BACK',
                    'input tap 5 6', 'input tap 5 6'])
                self.assertEqual(device.shell_stats['fallback'], 0)
            finally:
                device.close()

    def test_text_is_one_quoted_argument_on_both_paths(self):
        text = "hello world 'x' $(id); 中文"
        for persistent in (True, False):
            with self.subTest(persistent=persistent), StubAdb() as stub:
                device = self.controller(persistent_shell=persistent)
                try:
                    self.assertTrue(device.input_text(text))
                    self.assertEqual(stub.device_calls(), [
                        'am [broadcast] [-a] [ADB_CLEAR_TEXT]',
                        f'am [broadcast] [-a] [ADB_INPUT_TEXT] [--es] [msg] [{text}]'])
                    shell_processes = [c for c in stub.adb_calls() if c != '-s serial get-state']
                    self.assertEqual(len(shell_processes), 1 if persistent else 2)
                finally:
                    device.close()

    def test_reconnect_then_fallback_then_disable(self):
        with StubAdb() as stub:
            device = self.controller()
            try:
                self.assertTrue(device.tap(1, 1))
                device._shell._proc.kill()
                device._shell._proc.wait()
                self.assertTrue(device.tap(2, 2))
                self.assertEqual(device._shell.opens, 2)
                self.assertEqual(device.shell_stats['fallback'], 0)

                device._shell.close()
                stub.no_shell.touch()
                self.assertTrue(device.tap(3, 3))
                self.assertIsNotNone(device._shell)
                self.assertTrue(device.tap(4, 4))
                self.assertIsNone(device._shell)
                self.assertTrue(device.tap(5, 5))
                self.assertEqual(device.shell_stats['fallback'], 2)
                self.assertEqual(stub.adb_calls()[-5:], [
                    '-s serial shell', '-s serial shell input tap 3 3',
                    '-s serial shell', '-s serial shell input tap 4 4',
                    '-s serial shell input tap 5 5'])
                self.assertEqual(stub.device_calls(), [f'input tap {i} {i}' for i in range(1, 6)])
            finally:
                device.close()

    def test_nonzero_exit_retries_on_the_old_path(self):
        with StubAdb() as stub, patch('device.adb_controller.time.sleep'):
            device = self.controller()
            try:
                stub.input_fail_once.touch()
                self.assertTrue(device.tap(7, 8))
                self.assertEqual(stub.device_calls(), ['input tap 7 8', 'input tap 7 8'])
                self.assertEqual(stub.adb_calls()[-1], '-s serial shell input tap 7 8')
                self.assertIsNotNone(device._shell)
            finally:
                device.close()

    def test_screen_hash_and_foreground_window_probes(self):
        for persistent in (True, False):
            with self.subTest(persistent=persistent), StubAdb() as stub:
                device = self.controller(persistent_shell=persistent)
                try:
                    self.assertIsNone(device.screen_hash())
                    stub.screen.write_bytes(b'frame-1')
                    first = device.screen_hash()
                    self.assertRegex(first, r'^[0-9a-f]{32}$')
                    self.assertEqual(device.screen_hash(), first)
                    stub.screen.write_bytes(b'frame-2')
                    self.assertNotEqual(device.screen_hash(), first)
                    stub.focus.write_text('  mCurrentFocus=Window{1 u0 com.app/.Main}\n  other\n')
                    self.assertEqual(device.foreground_window(), 'mCurrentFocus=Window{1 u0 com.app/.Main}')
                    stub.focus.write_text('nothing\n')
                    self.assertIsNone(device.foreground_window())
                finally:
                    device.close()


class RunHandlerWaitTests(unittest.TestCase):
    def run_launch(self, ep_extra):
        import base64
        import gzip
        import io
        import pickle
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from PIL import Image
        import app.run_handler as run_handler

        buffer = io.BytesIO()
        Image.new('RGB', (20, 20)).save(buffer, 'PNG')
        device = MagicMock()
        device.screenshot.return_value = base64.b64encode(buffer.getvalue()).decode()
        device.launch_app.return_value = True
        device.screen_hash.return_value = 'a' * 32
        device.foreground_window.side_effect = ['home', 'home', 'app', 'app', 'app', 'app']
        device.shell_stats = {'fallback': 0}
        manager = MagicMock()
        manager.get_device.return_value = device
        replies = iter(['<action>LaunchApp(app="Settings")</action>', '<action>Finished(content="ok")</action>'])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(run_handler, 'DeviceManager', return_value=manager), \
                patch('policy.ui_venus_2_policy.OpenAI') as sdk, \
                patch.object(run_handler.time, 'sleep') as sleep:
            sdk.return_value.chat.completions.create.side_effect = lambda **_: SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=next(replies)))])
            handler = run_handler.RunHandler('fixture', directory, 'ui_venus_2', dict({'step_limit': 3}, **ep_extra),
                                             model_url='http://fixture/v1', model_name='m')
            handler.run('open settings')
            with gzip.open(next(Path(directory).glob('*/trajectory.pkl.gz')), 'rb') as file:
                trajectory = pickle.load(file)
        return trajectory['episode_data'][0]['timing'], manager, device, sleep

    def test_launch_uses_focus_baseline_and_default_persistent_shell(self):
        timing, manager, device, _ = self.run_launch({})
        manager.connect_device.assert_called_once_with('fixture', persistent_shell=True)
        self.assertEqual((timing['wait_reason'], timing['wait_polls']), ('stable', 3))
        self.assertIn('focus_probe_s', timing)
        self.assertEqual(timing['adb_fallbacks'], 0)
        device.launch_app.assert_called_once()

    def test_config_can_restore_old_behaviour_and_bad_config_is_fixed(self):
        for wait in ({'mode': 'fixed'}, {'min_s': 9, 'max_s': 1}):
            with self.subTest(wait=wait):
                timing, manager, device, sleep = self.run_launch(
                    {'adb': {'persistent_shell': False}, 'post_action_wait': wait})
                manager.connect_device.assert_called_once_with('fixture', persistent_shell=False)
                self.assertEqual(timing['wait_reason'], 'fixed')
                self.assertNotIn('focus_probe_s', timing)
                sleep.assert_called_once_with(2.5)
                device.screen_hash.assert_not_called()


if __name__ == '__main__':
    unittest.main()
