import contextlib
import importlib.util
import io
import json
import math
from pathlib import Path
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).parent
spec = importlib.util.spec_from_file_location('export_profile', HERE / 'export-profile.py')
e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e)
pp = e.pp
PROFILE = HERE / 'profiles' / 'MacBookPro18-3.json'


def recording(path, burst=0.0, rate=123.4, seed=7):
    """Synthesise a probe.swift CSV: steady strokes of whole counts, accelerated exactly as macOS does.

    `burst` > 0 makes counts alternate above and below the mean, like the attached driver.
    """
    profile = pp.load_profile(PROFILE.read_bytes())
    f = pp.apple_function(pp.apple_parameters(profile))
    driver = profile['driver']
    lines = ['# trackpad-plus probe 2', '# global_bounds,0.0,0.0,100000.0,100000.0']
    t, x, y = 1000.0, 50000.0, 50000.0
    period = 1 / rate
    for stroke, finger in enumerate([0.4, 0.7, 1.0, 1.5, 2.2, 3.0, 4.5, 6.5, 9.0] * 2):
        per_event, carried = 400 * finger / rate, 0.0
        angle = (stroke + seed) % 4 * math.pi / 2  # axis-aligned, so every |Δ| is a whole count
        for index in range(160):
            wobble = burst * per_event * (1 if index % 2 else -1)
            carried += per_event + wobble
            counts = math.floor(carried)
            carried -= counts
            t += period
            if not counts:
                continue
            ux, uy = round(counts * math.cos(angle)), round(counts * math.sin(angle))
            if not (ux or uy):
                continue
            dx, dy = pp.apple_event(f, ux, uy, period * 1000, driver)
            x, y = x + dx, y + dy
            lines.append(f'P,{t},{t},{x},{y},{round(dx)},{round(dy)},{ux},{uy},{float(ux)},{float(uy)},{round(dx)},{round(dy)}')
        t += 0.2
    path.write_text('\n'.join(lines) + '\n')


def fractional_recording(path, profile, gain_bias=1):
    """Record double raw counts with truncated integer columns, like the native probe."""
    f = pp.apple_function(pp.apple_parameters(profile))
    rate = 123.4
    period = 1 / rate
    timestamp, x = 1000.0, 1000000.0
    lines = ['# global_bounds,0,0,10000000,10000000']
    for speed in (12, 22, 47, 92, 180, 360):
        for index in range(800):
            raw = 400 * (speed / 25.4) / rate + ((index % 20 + 0.5) / 20 - 0.5)
            delta, _ = pp.apple_event(f, raw, 0, period * 1000, profile['driver'])
            timestamp += period
            x += delta * gain_bias
            lines.append(f'P,{timestamp},{timestamp},{x},1000000,{delta},0,{int(raw)},0,{raw},0,{delta},0')
        timestamp += 0.2
    path.write_text('\n'.join(lines) + '\n')


class CheckTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.profile = pp.load_profile(PROFILE.read_bytes())

    def check(self, **options):
        path = self.root / 'probe.csv'
        recording(path, **options)
        result = e.check_probe(self.profile, *e.read_probe(path))
        with contextlib.redirect_stdout(io.StringIO()):
            passed, worst, trusted = e.report_check(result)
        return result, passed, worst

    def test_native_strokes_pass_and_measure_the_event_rate(self):
        result, passed, worst = self.check()
        self.assertTrue(passed)
        self.assertAlmostEqual(result['driver']['event_rate_hz'], 123.4, places=1)
        self.assertFalse(result['fractional'])
        self.assertLess(result['median_error'], 0.01)
        self.assertLess(worst, 0.02)

    def test_fractional_recordings_verify_and_write_only_after_a_pass(self):
        probe, target = self.root / 'fractional.csv', self.root / 'profile.json'
        fractional_recording(probe, self.profile)
        bounds, rows, touches = e.read_probe(probe)
        result = e.check_probe(self.profile, bounds, rows, touches)
        self.assertTrue(result['fractional'])
        self.assertLess(result['median_error'], 0.01)
        target.write_bytes(PROFILE.read_bytes())
        args = ['export-profile.py', '--check', str(probe), '--profile', str(target), '--write']
        with mock.patch('sys.argv', args), contextlib.redirect_stdout(io.StringIO()):
            e.main()
        driver = json.loads(target.read_text())['driver']
        self.assertEqual(driver['deltas'], 'fractional')
        self.assertEqual(driver['event_rate_hz'], 123.4)
        self.assertEqual(driver['counts_per_inch'], self.profile['driver']['counts_per_inch'])
        before = target.read_bytes()
        fractional_recording(probe, self.profile, gain_bias=1.3)
        with mock.patch('sys.argv', args), contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            e.main()
        self.assertEqual(target.read_bytes(), before)

    def test_bursty_counts_like_the_attached_driver_fail(self):
        result, passed, worst = self.check(burst=0.6)
        self.assertLess(result['median_error'], 0.01)  # the accelerator itself still matches
        self.assertFalse(passed)
        self.assertGreater(worst, 0.03)

    def test_write_stores_measured_constants_only_after_a_pass(self):
        probe, target = self.root / 'probe.csv', self.root / 'profile.json'
        recording(probe, rate=125.0)
        target.write_bytes(PROFILE.read_bytes())
        with mock.patch('sys.argv', ['export-profile.py', '--check', str(probe), '--profile', str(target), '--write']), \
                contextlib.redirect_stdout(io.StringIO()):
            e.main()
        driver = json.loads(target.read_text())['driver']
        self.assertEqual(driver['event_rate_hz'], 125.0)
        self.assertIn('accelerator median error', driver['verified'])
        recording(probe, burst=0.6)
        before = target.read_text()
        with mock.patch('sys.argv', ['export-profile.py', '--check', str(probe), '--profile', str(target), '--write']), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            e.main()
        self.assertEqual(target.read_text(), before)

    def test_short_recordings_are_rejected(self):
        path = self.root / 'short.csv'
        path.write_text('# global_bounds,0,0,10,10\nP,1,1,1,1,0,0,1,0,1.0,0.0,0,0\n')
        with self.assertRaises(SystemExit):
            e.read_probe(path)

    def test_mismatched_display_bounds_are_rejected_with_a_clear_error(self):
        path = self.root / 'probe.csv'
        recording(path)
        _, rows, touches = e.read_probe(path)
        with self.assertRaisesRegex(ValueError, 'selected display'):
            e.check_probe(self.profile, (0, 0, 10, 10), rows, touches)

    def test_nonpositive_event_gaps_are_rejected_with_a_clear_error(self):
        path = self.root / 'probe.csv'
        recording(path)
        bounds, rows, touches = e.read_probe(path)
        rows = [(rows[0][0], *row[1:]) for row in rows]
        with self.assertRaisesRegex(ValueError, 'event timing'):
            e.check_probe(self.profile, bounds, rows, touches)

    def test_shipped_profile_is_valid_and_verified(self):
        self.assertEqual(self.profile['tracking_speed'], 0.875)
        self.assertEqual(len(self.profile['curves']), 10)
        self.assertTrue(self.profile['driver']['verified'].startswith('probe '))


SCROLL_CURVES = [(0, 65536, 0, 393216, 786432), (8192, 62259, 39322, 406323, 786432),
                 (32768, 58982, 58982, 419430, 786432), (45056, 55706, 78643, 432538, 786432),
                 (57344, 52429, 91750, 445645, 786432), (65536, 49152, 104858, 458752, 786432),
                 (98304, 45875, 117965, 471859, 786432), (131072, 42598, 131072, 484966, 786432),
                 (163840, 39322, 144179, 498074, 786432), (196608, 36045, 157286, 511181, 786432)]


def scroll_profile():
    profile = json.loads(PROFILE.read_text())
    profile['version'] = 2
    profile['scroll'] = {'curves': [dict(zip(('index', 'linear', 'parabolic', 'tangent_linear', 'tangent_root'), row),
                                         cubic=0, quartic=0) for row in SCROLL_CURVES],
                         'speed': 0.3125, 'resolution_dpi': 400, 'rate_hz': 67}
    return pp.validate_profile(profile)


def scroll_recording(path, gain, points_per_mm=4.6, tick=240.0, scale=1.0):
    """Synthesise probe.swift --scroll: two-finger strokes at a 240 Hz multitouch tick.

    Each event carries two ticks: fixed-point deltas (lines) follow `gain`, and point deltas
    round every moving tick up to a whole point, as macOS does.
    """
    height_pt = 230.0  # trackpad height in points; normalised y × this / 72 in = finger travel
    mm_per_unit = height_pt / 72 * 25.4
    lines = ['# trackpad-plus scroll probe 1']
    t, y = 1000.0, 0.5
    period = 1 / tick
    speeds = [6, 9, 12, 18, 22, 28, 35, 45, 55, 70, 90, 110, 140, 180, 220, 300] * 3
    for stroke, finger in enumerate(speeds):
        direction = 1 if stroke % 2 else -1
        ids = f"{stroke * 2};{stroke * 2 + 1}"
        for frame in range(120):
            t += period
            y += direction * finger * period / mm_per_unit
            lines.append(f'T,{t},{t},2,{ids},0.5,{y},300,{height_pt}')
            if frame % 2:
                points = points_per_mm * finger * gain(finger * scale) * 2 * period
                rounded = direction * 2 * max(1, round(points / 2))
                lines.append(f'S,{t},{t},{1 if frame == 1 else 4},0,1,0,{rounded},{rounded},'
                             f'{direction * points / 10},0,1')
        for frame in range(20):  # momentum after the lift must not count
            t += 2 * period
            lines.append(f'S,{t},{t},0,4,1,0,{direction * 50},{direction * 50},{direction * 5},0,1')
        t += 0.3
    path.write_text('\n'.join(lines) + '\n')


class ScrollCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.profile = scroll_profile()

    def check(self, **recording):
        path = self.root / 'scroll.csv'
        scroll_recording(path, pp.scroll_gain(self.profile), **recording)
        return e.check_scroll(self.profile, *e.read_scroll_probe(path))

    def test_a_recording_that_follows_the_model_passes(self):
        result = self.check()
        self.assertAlmostEqual(result['event_rate_hz'], 240, delta=0.5)  # from touch frames
        self.assertGreaterEqual(len(result['trusted']), 3)
        self.assertLessEqual(result['worst'], 0.02)
        # 4.6 points per finger mm at speed 0's slope; Apple's 0.3125 slope is 0.925 of that.
        self.assertAlmostEqual(result['slow_points_per_mm'], 4.6 * 0.925, delta=0.1)
        # Apps receive whole points per tick, so slow scrolling looks faster there.
        self.assertGreater(result['slow_app_points_per_mm'], 2 * 4.6)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertTrue(e.report_scroll_check(result))
        self.assertIn('PASS', output.getvalue())

    def test_a_different_curve_shape_fails(self):
        path = self.root / 'scroll.csv'
        scroll_recording(path, lambda finger: 1.0)  # no acceleration at all
        result = e.check_scroll(self.profile, *e.read_scroll_probe(path))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(e.report_scroll_check(result))

    def test_an_input_scale_mismatch_is_reported(self):
        result = self.check(scale=1.5)
        self.assertGreater(result['worst'], 0.05)
        self.assertAlmostEqual(result['best_scale'], 1.5, delta=0.1)
        self.assertLess(result['best_worst'], 0.03)

    def test_write_stores_the_measured_rate_only_after_a_pass(self):
        probe, target = self.root / 'scroll.csv', self.root / 'profile.json'
        target.write_text(json.dumps(self.profile))
        at_200 = dict(self.profile, scroll=dict(self.profile['scroll'], event_rate_hz=200))
        scroll_recording(probe, pp.scroll_gain(at_200), tick=200.0)  # Apple's estimate at 200 Hz
        with mock.patch('sys.argv', ['export-profile.py', '--check-scroll', str(probe), '--profile', str(target), '--write']), \
                contextlib.redirect_stdout(io.StringIO()):
            e.main()
        scroll = json.loads(target.read_text())['scroll']
        self.assertAlmostEqual(scroll['event_rate_hz'], 200, delta=0.5)
        self.assertTrue(scroll['verified'].startswith('scroll probe '))
        pp.validate_profile(json.loads(target.read_text()))
        scroll_recording(probe, lambda finger: 1.0)
        target.write_text(json.dumps(self.profile))
        with mock.patch('sys.argv', ['export-profile.py', '--check-scroll', str(probe), '--profile', str(target), '--write']), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            e.main()
        self.assertNotIn('verified', json.loads(target.read_text())['scroll'])

    def test_preview_prints_the_scroll_curve_for_version_2_profiles(self):
        path = self.root / 'scroll-profile.json'
        path.write_text(json.dumps(self.profile))
        with mock.patch('sys.argv', ['export-profile.py', '--preview', str(path), '--units-per-mm', '31',
                                     '--linux-width', '2560', '--linux-width-mm', '290', '--hyprland-scale', '2']), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            e.main()
        text = output.getvalue()
        self.assertIn('accel_profile = "custom ', text)
        self.assertIn('240 Hz tick (assumed: twice the report rate)', text)
        expected = pp.convert_scroll(self.profile, 31, 2560 / 2 / 290)['native']
        self.assertIn(f'scroll_points = "{expected}"', text)
        with mock.patch('sys.argv', ['export-profile.py', '--preview', str(PROFILE)]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            e.main()
        self.assertNotIn('scroll_points', output.getvalue())  # version 1: pointer only

    def test_short_recordings_are_rejected(self):
        path = self.root / 'scroll.csv'
        path.write_text('# trackpad-plus scroll probe 1\n')
        with self.assertRaises(SystemExit):
            e.read_scroll_probe(path)


class FingerPositionTests(unittest.TestCase):
    def test_duplicate_touch_timestamps_do_not_divide_by_zero(self):
        touches = [(1.0, 'a', 0.5, 230.0), (1.0, 'a', 0.5, 230.0), (1.004, 'a', 0.51, 230.0)]
        self.assertIsNone(e.finger_position(touches[:2] + [(1.0, 'a', 0.5, 230.0)], 1.0))
        position, touch_set = e.finger_position(touches, 1.002)
        self.assertEqual(touch_set, 'a')
        self.assertAlmostEqual(position, 0.505 * 230 / 72 * 25.4)

    def test_segments_and_slow_ratios_stay_within_one_stroke(self):
        # Two strokes 0.1 s apart with different touch sets must never be paired.
        touches = [(1 + i / 240, 'a', 0.5 + i / 2400, 230.0) for i in range(60)]
        touches += [(1.35 + i / 240, 'b', 0.2 + i / 2400, 230.0) for i in range(60)]
        scrolls = [(1 + i / 120, 2.0, 0.3) for i in range(1, 29)] + [(1.35 + i / 120, 2.0, 0.3) for i in range(1, 29)]
        for finger, _ in e.scroll_segments(scrolls, touches):
            self.assertLess(finger, 40)  # 10 normalised units/s ≈ 8.1 mm/s within a stroke
        bridging = [(1.24, 2.0, 0.3), (1.36, 2.0, 0.3)]
        self.assertEqual(e.scroll_segments(bridging, touches), [])
        self.assertIsNone(e.slow_app_points_per_mm(bridging * 4, touches))


class ScrollExportTests(unittest.TestCase):
    DEVICE = {'HIDScrollAccelCurves': [{'HIDAccelIndex': 0, 'HIDAccelGainLinear': 65536,
                                         'HIDAccelTangentSpeedLinear': 393216,
                                         'HIDAccelTangentSpeedParabolicRoot': 786432}],
              'HIDScrollResolution': 400 << 16}

    def export(self, device, properties, *others):
        services = [{'HIDEventServiceProperties': p} for p in (*others, properties)]
        with mock.patch.object(e, 'ioreg', lambda *args: services):
            return e.scroll_curves(device)

    def test_scroll_curves_read_the_live_speed_and_default_rate(self):
        scroll = self.export(self.DEVICE, {'HIDTrackpadScrollAcceleration': 20480})
        self.assertEqual(scroll['speed'], 0.3125)
        self.assertEqual((scroll['resolution_dpi'], scroll['rate_hz']), (400, 67))
        self.assertEqual(scroll['curves'][0], {'index': 0, 'linear': 65536, 'parabolic': 0, 'cubic': 0,
                                               'quartic': 0, 'tangent_linear': 393216, 'tangent_root': 786432})
        pp.validate_scroll(scroll)

    def test_scroll_curves_are_omitted_when_macos_has_none_to_apply(self):
        self.assertIsNone(self.export({'HIDScrollResolution': 400 << 16}, {'HIDTrackpadScrollAcceleration': 20480}))
        self.assertIsNone(self.export(self.DEVICE, {}))
        self.assertIsNone(self.export(self.DEVICE, {'HIDTrackpadScrollAcceleration': -65536}))
        self.assertIsNone(self.export(dict(self.DEVICE, HIDScrollResolution=0), {'HIDTrackpadScrollAcceleration': 20480}))

    def test_the_trackpads_setting_wins_over_a_mouse_listed_first(self):
        scroll = self.export(self.DEVICE, {'HIDTrackpadScrollAcceleration': 20480}, {'HIDScrollAcceleration': 65536})
        self.assertEqual(scroll['speed'], 0.3125)


if __name__ == '__main__':
    unittest.main()
