"""Behaviour of the home router's event loop, driven offline. Run: python -m unittest discover tests

Loads the real dashboard/home-router.py and replaces its Luna calls, subscriptions, clock, locks and
signals with fakes, so `run()` can be stepped through scripted foreground and power events. The
scenarios pin what the loop does today: when it launches HDMI Home, when it leaves a source alone,
and what it prints and writes to status.json.
"""
from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / 'dashboard' / 'home-router.py'
STOCK = 'com.webos.app.home'
HDMI2 = 'com.webos.app.hdmi2'
START = 1000.0  # monotonic clock at start; event and launch times are seconds after it


def load_router():
    """Import home-router.py as a fresh module; fcntl is POSIX-only, so stand in for it when absent."""
    added = 'fcntl' not in sys.modules
    if added:
        try:
            import fcntl  # noqa: F401
            added = False
        except ImportError:
            sys.modules['fcntl'] = types.SimpleNamespace(flock=None, LOCK_EX=2, LOCK_NB=4)
    try:
        spec = importlib.util.spec_from_file_location('home_router_under_test', str(SCRIPT))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        if added:
            del sys.modules['fcntl']
    return module


class Clock:
    def __init__(self):
        self.now = START

    def monotonic(self):
        return self.now

    def time(self):
        return 1.7e9 + self.now

    def sleep(self, seconds):
        self.now += seconds


class Harness:
    """Fakes for everything `run()` reaches outside the process, plus a scripted event timeline."""

    def __init__(self, router, directory):
        self.router = router
        self.clock = Clock()
        self.events = []          # (time, stream name, message dict or exception)
        self.actions = []         # (time, callable): outside changes, such as `stock-home` writing a bypass
        self.foreground_app = STOCK
        self.initial_power = {'state': 'Active', 'returnValue': True}
        self.snapshot_error = None
        self.launches = []
        self.launch_error = None
        self.busy_until = -1      # control lock refuses non-blocking callers before this time
        self.daemon_busy = False
        self.connect_errors = {}  # stream name -> failures left
        self.ready_errors = []    # errors check_tv raises before it succeeds
        self.stopped = []
        self.failures = []
        self.stop_at = None
        root = Path(directory)
        router.ROOT = root
        router.ENABLED = root / 'enabled'
        router.STATUS = root / 'status.json'
        router.BYPASS = root / 'bypass.json'
        router.ENABLED.write_text('enabled\n')
        router.RUNNING = True
        router.time = types.SimpleNamespace(monotonic=self.clock.monotonic, time=self.clock.time,
                                            sleep=self.sleep)
        router.signal = types.SimpleNamespace(SIGTERM=15, SIGINT=2, signal=lambda *args: None)
        router.fcntl = types.SimpleNamespace(flock=self.flock, LOCK_EX=2, LOCK_NB=4)
        router.select = types.SimpleNamespace(select=self.select)
        router.check_tv = self.check_tv
        router.check_app = lambda: None
        router.foreground = self.foreground
        router.request = self.request
        router.stop_child = self.stopped.append
        router.Subscription = self.subscription_class()

    # Locks
    def flock(self, fileno, flags):
        if not flags & 4:
            return
        name = self.open_locks.get(fileno, '')
        if name == 'daemon.lock' and self.daemon_busy:
            raise BlockingIOError()
        if name == 'control.lock' and self.clock.now < self.busy_until:
            raise BlockingIOError()

    # Startup
    def check_tv(self):
        if self.ready_errors:
            raise self.ready_errors.pop(0)

    # Luna
    def foreground(self):
        return self.foreground_app

    def request(self, service, method, payload):
        if method == 'power/getPowerState':
            if self.snapshot_error:
                raise self.snapshot_error
            return self.initial_power
        if method == 'launch':
            if self.launch_error:
                raise self.launch_error
            self.launches.append((round(self.clock.now - START, 1), payload['id']))
            return {'returnValue': True}
        raise AssertionError('unexpected request ' + method)

    # Subscriptions and select
    def subscription_class(self):
        harness = self

        class FakeSubscription:
            def __init__(self, name, uri):
                self.name, self.uri = name, uri
                self.proc, self.retry_at = None, 0

            def connect(self):
                if harness.connect_errors.get(self.name):
                    harness.connect_errors[self.name] -= 1
                    raise OSError(self.name + ' connect refused')
                self.proc = types.SimpleNamespace(stdout=self)

            def failed(self):
                harness.failures.append(self.name)
                self.proc = None
                self.retry_at = harness.clock.now + 1

            def read(self):
                due = [e for e in harness.events if e[1] == self.name and harness.reached(e[0])]
                for event in due:
                    harness.events.remove(event)
                for _, _, message in due:
                    if isinstance(message, Exception):
                        raise message
                    yield message

        return FakeSubscription

    def reached(self, offset):
        return START + offset <= self.clock.now

    def pending(self, pipes):
        return [pipe for pipe in pipes if any(e[1] == pipe.name and self.reached(e[0]) for e in self.events)]

    def select(self, pipes, _w, _x, timeout):
        self.tick()
        ready = self.pending(pipes)
        if not ready:
            self.clock.now += timeout
            ready = self.pending(pipes)
        return ready, [], []

    def sleep(self, seconds):
        self.clock.now += seconds
        self.tick()

    def tick(self):
        for action in [a for a in self.actions if self.reached(a[0])]:
            self.actions.remove(action)
            action[1]()
        if self.stop_at is not None and self.clock.now >= self.stop_at:
            self.router.RUNNING = False

    def run(self, until):
        """Run the loop until `until` seconds after start; returns printed lines."""
        self.stop_at = START + until
        self.open_locks = {}
        real_open = Path.open
        harness = self

        def tracking_open(path, *args, **kwargs):
            handle = real_open(path, *args, **kwargs)
            harness.open_locks[handle.fileno()] = path.name
            return handle

        out = io.StringIO()
        Path.open = tracking_open
        try:
            with redirect_stdout(out):
                self.router.run()
        finally:
            Path.open = real_open
        return out.getvalue().splitlines()

    def status(self):
        """The last heartbeat; it is written at start and every 10 s, so read it after 10 s or more."""
        return json.loads(self.router.STATUS.read_text())

    def bypass_at(self, offset, active=False):
        """`stock-home` writes a two-minute bypass at `offset` seconds."""
        value = {'until': self.clock.time() + 120 + offset, 'active': active}
        self.actions.append((offset, lambda: self.router.BYPASS.write_text(json.dumps(value))))
        return value

    def look_at(self, offset, read):
        """Record `read()` at `offset` seconds; returns the list it lands in."""
        seen = []
        self.actions.append((offset, lambda: seen.append(read())))
        return seen


class RouterLoopTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.router = load_router()
        self.tv = Harness(self.router, self.directory.name)

    def test_stock_home_event_redirects_once_after_the_delay(self):
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK})]
        lines = self.tv.run(until=11)
        self.assertEqual(self.tv.launches, [(1.4, 'com.local.hdmihome')])
        self.assertIn('Redirected LG Home to HDMI Home.', lines)
        self.assertEqual(lines[0], 'Home router started; HDMI startup/wake stays on the source.')
        self.assertEqual(lines[-1], 'Home router stopped.')
        status = self.tv.status()
        self.assertEqual((status['foreground'], status['power'], status['redirects']), (STOCK, 'active', 1))
        self.assertEqual(status['subscriptions'], {'foreground': True, 'power': True})
        self.assertEqual(len(self.tv.stopped), 2)

    def test_initial_snapshot_alone_does_not_redirect(self):
        lines = self.tv.run(until=3)
        self.assertEqual(self.tv.launches, [])
        self.assertNotIn('Redirected LG Home to HDMI Home.', lines)
        self.assertEqual(self.tv.status()['foreground'], STOCK)

    def test_cec_switch_before_the_recheck_wins(self):
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK})]
        self.tv.foreground_app = HDMI2  # the recheck sees the source CEC switched to
        self.tv.run(until=3)
        self.assertEqual(self.tv.launches, [])

    def test_hdmi_source_never_redirects(self):
        self.tv.foreground_app = HDMI2
        self.tv.events = [(1.0, 'foreground', {'appId': HDMI2}), (1.5, 'power', {'state': 'Active'})]
        self.tv.run(until=3)
        self.assertEqual(self.tv.launches, [])
        self.assertEqual(self.tv.status()['foreground'], HDMI2)

    def test_wake_on_stock_home_redirects(self):
        self.tv.initial_power = {'state': 'Suspend', 'returnValue': True}
        self.tv.events = [(1.0, 'power', {'state': 'Active'})]
        self.tv.run(until=3)
        self.assertEqual(self.tv.launches, [(1.4, 'com.local.hdmihome')])

    def test_startup_clears_a_stale_bypass(self):
        self.router.BYPASS.write_text(json.dumps({'until': self.tv.clock.time() + 120, 'active': False}))
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK})]
        self.tv.run(until=3)
        self.assertEqual(len(self.tv.launches), 1)

    def test_standby_cancels_a_pending_redirect_and_clears_the_bypass(self):
        self.tv.bypass_at(0.5)
        self.tv.events = [(1.0, 'foreground', {'appId': HDMI2}), (1.1, 'foreground', {'appId': STOCK}),
                          (1.1, 'power', {'state': 'Active Standby'})]
        seen = self.tv.look_at(1.0, self.router.BYPASS.exists)
        self.tv.run(until=11)
        self.assertEqual(seen, [True])
        self.assertEqual(self.tv.launches, [])
        self.assertFalse(self.router.BYPASS.exists())
        self.assertEqual(self.tv.status()['power'], 'active standby')

    def test_non_string_power_state_is_ignored(self):
        self.tv.events = [(1.0, 'power', {'state': None}), (1.0, 'power', {'subscribed': True})]
        self.tv.run(until=11)
        self.assertEqual(self.tv.status()['power'], 'active')

    def test_bypass_marks_itself_active_then_clears_on_leaving_home(self):
        value = self.tv.bypass_at(0.5)
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK}), (3.0, 'foreground', {'appId': HDMI2})]
        seen = self.tv.look_at(2.0, lambda: json.loads(self.router.BYPASS.read_text()))
        self.tv.actions.append((2.5, lambda: setattr(self.tv, 'foreground_app', HDMI2)))
        self.tv.run(until=4)
        self.assertEqual(self.tv.launches, [])
        self.assertEqual(seen, [dict(value, active=True)])
        self.assertFalse(self.router.BYPASS.exists())

    def test_inactive_bypass_survives_other_apps(self):
        self.tv.bypass_at(0.5)
        self.tv.foreground_app = HDMI2
        self.tv.events = [(1.0, 'foreground', {'appId': HDMI2})]
        self.tv.run(until=2)
        self.assertTrue(self.router.BYPASS.exists())

    def test_expired_bypass_does_not_block(self):
        self.tv.actions.append((0.5, lambda: self.router.BYPASS.write_text(
            json.dumps({'until': self.tv.clock.time() - 1, 'active': False}))))
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK})]
        self.tv.run(until=3)
        self.assertEqual(len(self.tv.launches), 1)

    def test_relaunch_waits_two_seconds(self):
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK}), (2.0, 'foreground', {'appId': STOCK}),
                          (4.0, 'foreground', {'appId': STOCK})]
        self.tv.run(until=11)
        self.assertEqual(self.tv.launches, [(1.4, 'com.local.hdmihome'), (4.4, 'com.local.hdmihome')])
        self.assertEqual(self.tv.status()['redirects'], 2)

    def test_busy_control_lock_retries_the_redirect(self):
        self.tv.busy_until = START + 2.0
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK})]
        self.tv.run(until=4)
        self.assertEqual(len(self.tv.launches), 1)
        self.assertGreaterEqual(self.tv.launches[0][0], 2.0)

    def test_failed_launch_is_reported_and_recorded(self):
        self.tv.launch_error = RuntimeError('launch refused')
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK})]
        lines = self.tv.run(until=11)
        self.assertIn('Redirect skipped: launch refused', lines)
        self.assertEqual(self.tv.status()['lastError'], 'launch refused')

    def test_foreground_stream_error_forgets_the_app(self):
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK}), (1.1, 'foreground', RuntimeError('foreground ended'))]
        lines = self.tv.run(until=11)
        self.assertIn('foreground ended', lines)
        self.assertEqual(self.tv.launches, [])
        self.assertIn('foreground', self.tv.failures)
        self.assertEqual(self.tv.status()['lastError'], 'foreground ended')

    def test_power_stream_error_keeps_the_pending_redirect(self):
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK}), (1.1, 'power', ValueError('bad power reply'))]
        self.tv.run(until=3)
        self.assertEqual(len(self.tv.launches), 1)
        self.assertEqual(self.tv.failures, ['power'])

    def test_connect_failure_backs_off_and_reconnects(self):
        self.tv.connect_errors = {'power': 1}
        self.tv.events = [(2.5, 'power', {'state': 'Screen Off'})]
        self.tv.run(until=11)
        self.assertEqual(self.tv.failures, ['power'])
        self.assertEqual(self.tv.status()['power'], 'screen off')

    def test_unavailable_snapshot_waits_for_subscriptions(self):
        self.tv.snapshot_error = RuntimeError('no power service')
        self.tv.events = [(1.0, 'power', {'state': 'Active'}), (1.2, 'foreground', {'appId': STOCK})]
        lines = self.tv.run(until=3)
        self.assertIn('Initial snapshot unavailable; waiting for subscriptions: no power service', lines)
        self.assertEqual(len(self.tv.launches), 1)

    def test_heartbeat_every_ten_seconds(self):
        writes = []
        real_write = self.router.write
        self.router.write = lambda path, value: (writes.append(path.name), real_write(path, value))
        self.tv.run(until=25)
        self.assertEqual(writes.count('status.json'), 3)

    def test_disabling_stops_the_loop(self):
        self.tv.events = [(1.0, 'foreground', {'appId': STOCK})]
        self.router.ENABLED.unlink()
        lines = self.tv.run(until=3)
        self.assertEqual(self.tv.launches, [])
        self.assertEqual(lines, ['Home router started; HDMI startup/wake stays on the source.', 'Home router stopped.'])

    def test_waits_for_startup_services(self):
        self.tv.ready_errors = [RuntimeError('settings service not ready')]
        lines = self.tv.run(until=1)
        self.assertEqual(lines[0], 'Waiting for startup services: settings service not ready')
        self.assertEqual(lines[1], 'Home router started; HDMI startup/wake stays on the source.')

    def test_unreviewed_tv_stops_at_once(self):
        self.tv.ready_errors = [RuntimeError('Unreviewed TV/firmware; routing not started: {}')]
        with self.assertRaisesRegex(RuntimeError, 'Unreviewed TV'):
            self.tv.run(until=1)
        self.assertEqual(self.tv.stopped, [])

    def test_startup_wait_gives_up_after_thirty_seconds(self):
        self.tv.ready_errors = [RuntimeError('not ready')] * 40
        with self.assertRaisesRegex(RuntimeError, 'not ready'):
            self.tv.run(until=100)
        self.assertEqual(len(self.tv.ready_errors), 40 - 16)

    def test_second_daemon_exits(self):
        self.tv.daemon_busy = True
        lines = self.tv.run(until=1)
        self.assertEqual(lines, ['Router is already running.'])


if __name__ == '__main__':
    unittest.main()
