#!/usr/bin/env python3
"""Export this Mac's trackpad acceleration as a Trackpad Plus pointer profile.

Run on macOS with the system python3; no permissions or extra packages are needed:

    python3 tools/macos/export-profile.py            # writes <model>.json
    python3 tools/macos/export-profile.py --list     # shows the trackpads that can be exported
    python3 tools/macos/export-profile.py --preview PROFILE --units-per-mm 98.65 --hyprland-scale 2

The profile copies Apple's own curves from `ioreg` (HIDAccelCurves) and the current tracking
speed. See tools/macos/README.md for the math and the 30-second check (probe.swift).
"""
import argparse
import datetime
import json
import math
from pathlib import Path
import plistlib
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pointer_profiles as pp  # noqa: E402

CURVE_KEYS = {'index': 'HIDAccelIndex', 'linear': 'HIDAccelGainLinear', 'parabolic': 'HIDAccelGainParabolic',
              'cubic': 'HIDAccelGainCubic', 'quartic': 'HIDAccelGainQuartic',
              'tangent_linear': 'HIDAccelTangentSpeedLinear',
              'tangent_root': 'HIDAccelTangentSpeedParabolicRoot'}
DISPLAY_SCRIPT = '''
ObjC.import("AppKit"); ObjC.import("CoreGraphics");
var screens = $.NSScreen.screens, out = [];
for (var i = 0; i < screens.count; i++) {
  var screen = screens.objectAtIndex(i);
  var id = screen.deviceDescription.objectForKey("NSScreenNumber").unsignedIntValue;
  out.push({builtin: !!$.CGDisplayIsBuiltin(id), points: screen.frame.size.width,
            mm: $.CGDisplayScreenSize(id).width});
}
JSON.stringify(out);
'''
PREVIEW_SPEEDS = [2, 5, 10, 20, 50, 100, 200, 300, 500, 800]
CHECK_BANDS = [(8, 15), (15, 30), (30, 64), (64, 127), (127, 254), (254, 508)]  # finger mm/s
MIN_WINDOWS = 50  # steady 7-event windows a band needs before it counts toward the gate


def run(*command):
    return subprocess.run(command, check=True, capture_output=True, timeout=30).stdout


def ioreg(*arguments):
    raw = run('ioreg', '-a', '-r', *arguments, '-d', '1')
    return plistlib.loads(raw) if raw.strip() else []


def trackpads():
    """Multitouch devices that publish parametric curves, built-in first."""
    devices = [d for d in ioreg('-c', 'AppleMultitouchDevice') if d.get('HIDAccelCurves')]
    return sorted(devices, key=lambda d: not d.get('MT Built-In'))


def tracking_speed():
    """The live HIDTrackpadAcceleration (16.16) that the HID event system uses."""
    for service in ioreg('-k', 'HIDEventServiceProperties'):
        value = (service.get('HIDEventServiceProperties') or {}).get('HIDTrackpadAcceleration')
        if isinstance(value, int):
            return value / pp.FIXED
    scaling = float(run('defaults', 'read', '-g', 'com.apple.trackpad.scaling'))
    return round(scaling * pp.FIXED) / pp.FIXED


def scroll_speed():
    """The live HIDTrackpadScrollAcceleration (16.16), or None when the Mac does not publish one."""
    services = [service.get('HIDEventServiceProperties') or {} for service in ioreg('-k', 'HIDEventServiceProperties')]
    # The trackpad's own setting wins over a generic one any service, such as a mouse, publishes.
    for key in ('HIDTrackpadScrollAcceleration', 'HIDScrollAcceleration'):
        for properties in services:
            if isinstance(properties.get(key), int):
                return properties[key] / pp.FIXED
    return None


def scroll_curves(device):
    """Apple's trackpad scroll curves, as IOHIDPointerScrollFilter sets them up, or None."""
    curves = device.get('HIDScrollAccelCurves')
    resolution = device.get('HIDScrollResolutionY', device.get('HIDScrollResolution'))
    speed = scroll_speed()
    if not curves or not isinstance(resolution, int) or resolution <= 0 or speed is None or speed < 0:
        return None
    rate = device.get('HIDScrollReportRate')
    return {'curves': [{key: int(curve.get(field, 0)) for key, field in CURVE_KEYS.items()} for curve in curves],
            'speed': speed, 'resolution_dpi': resolution / pp.FIXED,
            # setupScrollAcceleration defaults the rate to FRAME_RATE when the device sets none.
            'rate_hz': rate / pp.FIXED if isinstance(rate, int) and rate else pp.FRAME_RATE}


def builtin_display():
    screens = json.loads(run('osascript', '-l', 'JavaScript', '-e', DISPLAY_SCRIPT))
    screen = next((s for s in screens if s['builtin']), None)
    if screen is None:
        raise SystemExit('No built-in display found; open the lid and try again.')
    panels = json.loads(run('system_profiler', 'SPDisplaysDataType', '-json'))['SPDisplaysDataType']
    pixels = next(int(d['_spdisplays_pixels'].split(' x ')[0]) for gpu in panels
                  for d in gpu.get('spdisplays_ndrvs', [])
                  if d.get('spdisplays_connection_type') == 'spdisplays_internal')
    return {'points_wide': round(screen['points'], 3), 'pixels_wide': pixels,
            'width_mm': round(screen['mm'], 2)}


def export(device):
    speed = tracking_speed()
    if speed < 0:
        raise SystemExit('Trackpad acceleration is turned off on this Mac; there is no curve to export.')
    hardware = json.loads(run('system_profiler', 'SPHardwareDataType', '-json'))['SPHardwareDataType'][0]
    chip = hardware.get('chip_type', '').removeprefix('Apple ')
    # The tracking speed is only the default; Trackpad Plus offers the same slider.
    name = f"{hardware.get('machine_name', 'Mac')} ({chip})" if chip else hardware.get('machine_name', 'Mac')
    resolution = device['HIDPointerResolution'] / pp.FIXED
    rate = device['HIDPointerReportRate']
    version = run('sw_vers', '-productVersion').decode().strip()
    build = run('sw_vers', '-buildVersion').decode().strip()
    scroll = scroll_curves(device)
    profile = {
        'format': pp.FORMAT, 'version': 2 if scroll else 1, 'kind': 'apple-parametric', 'name': name[:80],
        'tracking_speed': speed,
        # Keep the device's order: IOHIDFamily walks the array as stored.
        'curves': [{key: int(curve.get(field, 0)) for key, field in CURVE_KEYS.items()}
                   for curve in device['HIDAccelCurves']],
        'driver': {'resolution_dpi': resolution, 'report_rate_hz': rate, 'event_rate_hz': rate,
                   'counts_per_inch': resolution, 'deltas': 'ideal', 'verified': ''},
        'display': builtin_display(),
        'source': {'os': f'macOS {version} ({build})', 'model': hardware.get('machine_model', ''),
                   'device': device.get('Product', 'Trackpad'), 'transport': device.get('Transport', ''),
                   'exported': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                   'exporter': 2},
    }
    if scroll:
        profile['scroll'] = scroll
    return pp.validate_profile(profile)


def preview(profile, units_per_mm, monitor):
    f = pp.apple_function(pp.apple_parameters(profile))
    result = pp.convert(profile, units_per_mm, pp.px_per_point(pp.mm_per_point(profile), monitor))
    mm_per_point = pp.mm_per_point(profile)
    print(f"{profile['name']}\n")
    print(' finger mm/s   macOS pt/mm   cursor mm per finger mm')
    for speed in PREVIEW_SPEEDS:
        points = pp.cursor_speed(f, speed / 25.4, profile['driver']) / speed
        print(f'{speed:12g}   {points:11.2f}   {points * mm_per_point:23.3f}')
    print(f"\nlibinput: {units_per_mm:g} units/mm, {result['px_per_point']:g} px per macOS point")
    print('Largest difference from macOS by finger speed (mm/s): '
          + ', '.join(f'{band} {error:.1f} %' for band, error in result['error_bands'].items()))
    print(f"\naccel_profile = \"{result['native']}\"")
    if 'scroll' in profile:
        preview_scroll(profile, units_per_mm, monitor)


def preview_scroll(profile, units_per_mm, monitor):
    """Apple's scroll curve on the Linux panel, relative to the finger's own travel."""
    px_per_mm = pp.panel_px_per_mm(monitor)
    result = pp.convert_scroll(profile, units_per_mm, px_per_mm)
    gain = pp.scroll_gain(profile)
    scroll = profile['scroll']
    tick = scroll.get('event_rate_hz', 2 * profile['driver']['report_rate_hz'])
    measured = 'measured' if 'event_rate_hz' in scroll else 'assumed: twice the report rate'
    print(f"\nScrolling at speed {scroll['speed']:g}, {tick:g} Hz tick ({measured})\n")
    print(' finger mm/s   content per finger mm')
    for speed in PREVIEW_SPEEDS:
        print(f'{speed:12g}   {gain(speed):21.2f}×')
    print(f"\nlibinput: {units_per_mm:g} units/mm, {px_per_mm:.3f} px per finger mm at 1×")
    print('Largest difference from the model by finger speed (mm/s): '
          + ', '.join(f'{band} {error:.1f} %' for band, error in result['error_bands'].items()))
    print(f"\nscroll_points = \"{result['native']}\"")


def read_probe(path):
    """Pointer rows from probe.swift: (timestamp, x, y, unaccelerated x, y, fractional?)."""
    bounds, rows, touches = None, [], []
    for line in path.read_text().splitlines():
        fields = line.split(',')
        if line.startswith('# global_bounds,'):
            bounds = [float(v) for v in fields[1:5]]
        elif fields[0] == 'P':
            t, _, x, y, _, _, ux, uy, uxd, uyd = map(float, fields[1:11])
            rows.append((t, x, y, uxd, uyd, uxd != round(uxd) or uyd != round(uyd)))
        elif fields[0] == 'N':
            touches.append((float(fields[1]), int(fields[4]), float(fields[6]), float(fields[7]),
                            float(fields[8]), float(fields[9])))
    if bounds is None or len(rows) < 200:
        raise SystemExit(f'{path} has too few pointer events; record again for the full 30 seconds.')
    return bounds, rows, touches


def check_probe(profile, bounds, rows, touches):
    """Compare a recording with Apple's accelerator and the static curve libinput receives."""
    f = pp.apple_function(pp.apple_parameters(profile))
    driver = dict(profile['driver'])
    inside = lambda row: bounds[0] + 0.5 < row[1] < bounds[2] - 1 and bounds[1] + 0.5 < row[2] < bounds[3] - 1
    gaps = sorted(b[0] - a[0] for a, b in zip(rows, rows[1:]) if 0 < b[0] - a[0] < 0.03)
    if not gaps:
        raise ValueError('The probe contains no usable positive event timing; record again.')
    driver['event_rate_hz'] = round(1 / gaps[len(gaps) // 2], 1)
    fractional = any(r[5] for r in rows)
    # 1. Every event against IOHIDPointerAccelerator: the curve and its constants.
    errors = []
    for a, b in zip(rows, rows[1:]):
        if (b[3] or b[4]) and inside(a) and inside(b) and b[0] - a[0] < 0.1:
            px, py = pp.apple_event(f, b[3], b[4], (b[0] - a[0]) * 1000, driver)
            errors.append(abs(math.hypot(b[1] - a[1], b[2] - a[2]) / math.hypot(px, py) - 1) * 100)
    errors.sort()
    if not errors:
        raise ValueError('No usable movement events were recorded inside the selected display; record again there.')
    # 2. Seven-event windows of steady motion against the static curve libinput will get. The
    #    delta model that best reproduces them is kept; whole counts allow ideal or integer.
    windows = []
    for k in range(6, len(rows)):
        segment = rows[k - 6:k + 1]
        if all(0 < b[0] - a[0] < 0.012 for a, b in zip(segment, segment[1:])) and all(map(inside, segment)):
            seconds = segment[-1][0] - segment[0][0]
            counts = sum(math.hypot(r[3], r[4]) for r in segment[1:])
            moved = sum(math.hypot(b[1] - a[1], b[2] - a[2]) for a, b in zip(segment, segment[1:]))
            windows.append((counts / driver['counts_per_inch'] / seconds, moved / seconds))
    fits = {}
    for model in ['fractional'] if fractional else ['ideal', 'integer']:
        candidate = dict(driver, deltas=model)
        bands = []
        for low, high in CHECK_BANDS:
            ratios = sorted(measured / pp.cursor_speed(f, finger, candidate)
                            for finger, measured in windows if low <= finger * 25.4 < high)
            if ratios:
                bands.append((low, high, len(ratios), ratios[len(ratios) // 2]))
        trusted = [band for band in bands if band[2] >= MIN_WINDOWS]
        fits[model] = (sum((band[3] - 1) ** 2 for band in trusted), bands)
    driver['deltas'] = min(fits, key=lambda model: fits[model][0])
    # 3. NSTouch scale: Apple reports positions on the same count grid, in its own millimetres.
    touch_cpi = None
    if touches:
        moved = sum(math.hypot((b[2] - a[2]) * b[4], (b[3] - a[3]) * b[5]) / 72
                    for a, b in zip(touches, touches[1:]) if a[1] == b[1] == 1 and b[0] - a[0] < 0.03)
        counts = sum(math.hypot(r[3], r[4]) for r in rows)
        touch_cpi = counts / moved if moved else None
    return {'driver': driver, 'fractional': fractional, 'events': len(errors),
            'median_error': errors[len(errors) // 2],
            'within_half_percent': sum(e < 0.5 for e in errors) / len(errors),
            'bands': fits[driver['deltas']][1], 'fits': {model: fit[1] for model, fit in fits.items()},
            'touch_counts_per_inch': touch_cpi}


SCROLL_BANDS = [(5, 15), (15, 30), (30, 60), (60, 120), (120, 250), (250, 600)]  # finger mm/s
GATED_SCROLL_SPEED = 250  # mm/s; above it Apple's 9-event running average lags short flicks
MIN_SCROLL_SEGMENTS = 20  # segments a band needs before it counts toward the gate
SCROLL_TOLERANCE = 0.10   # per band, relative to the bands' common level


def read_scroll_probe(path):
    """In-contact scroll events and two-finger centroids from probe.swift --scroll.

    Scroll rows keep the CGEvent point delta, which apps receive and macOS rounds up to a whole
    point per tick, and the fixed-point delta in lines (×10 for points), which carries
    IOHIDScrollAccelerator's output without that rounding.
    """
    scrolls, touches = [], []
    for line in path.read_text().splitlines():
        fields = line.split(',')
        if fields[0] == 'S':
            # NSEvent.Phase began (1) or changed (4), with no momentum: fingers are on the pad.
            if int(fields[3]) in (1, 4) and int(fields[4]) == 0 and int(fields[5]):
                scrolls.append((float(fields[1]), float(fields[8]), float(fields[9])))
        elif fields[0] == 'T' and int(fields[3]) == 2:
            touches.append((float(fields[1]), fields[4], float(fields[6]), float(fields[8])))
    if len(scrolls) < 200 or len(touches) < 200:
        raise SystemExit(f'{path} has too few two-finger scroll events; record again for the full 30 seconds.')
    return scrolls, touches


def finger_position(touches, t):
    """(centroid height in mm, touch set) at time t, within one unchanged two-finger touch set."""
    low, high = 0, len(touches) - 1
    while low < high:  # first frame at or after t
        middle = (low + high) // 2
        if touches[middle][0] < t:
            low = middle + 1
        else:
            high = middle
    if low == 0 or touches[low][0] < t:
        return None
    a, b = touches[low - 1], touches[low]
    if a[1] != b[1] or not 0 < b[0] - a[0] <= 0.03:
        return None
    y = a[2] + (b[2] - a[2]) * (t - a[0]) / (b[0] - a[0])
    return y * b[3] / 72 * 25.4, b[1]  # normalised height × trackpad height in points → mm


def scroll_segments(scrolls, touches):
    """(finger mm/s, accelerated points/s) between consecutive nonzero fixed-point deltas.

    Apple accumulates small fixed-point deltas until they are worth sending, so each nonzero
    one covers the finger travel since the previous nonzero one.
    """
    moving = [row for row in scrolls if row[2]]
    segments = []
    for a, b in zip(moving, moving[1:]):
        seconds = b[0] - a[0]
        if not 0 < seconds <= 0.2 or (a[2] > 0) != (b[2] > 0):
            continue
        start, end = finger_position(touches, a[0]), finger_position(touches, b[0])
        if start is None or end is None or start[1] != end[1] or start[0] == end[0]:
            continue  # both ends must lie in one stroke
        segments.append((abs(end[0] - start[0]) / seconds, 10 * abs(b[2]) / seconds))
    return segments


def slow_app_points_per_mm(scrolls, touches):
    """Median point deltas per finger mm over seven-event stretches at 5–15 mm/s, within one stroke."""
    ratios = []
    for k in range(len(scrolls) - 6):
        a, b = scrolls[k], scrolls[k + 6]
        seconds = b[0] - a[0]
        if not 0 < seconds <= 0.2:
            continue
        start, end = finger_position(touches, a[0]), finger_position(touches, b[0])
        if start is None or end is None or start[1] != end[1] or start[0] == end[0]:
            continue
        travel = abs(end[0] - start[0])
        if 5 <= travel / seconds < 15:
            # Each event's delta covers the time since the previous one: events k+1 … k+6.
            ratios.append(sum(abs(row[1]) for row in scrolls[k + 1:k + 7]) / travel)
    ratios.sort()
    return ratios[len(ratios) // 2] if ratios else None


def scroll_fit(profile, segments, scale=1.0):
    """Per-band medians of measured ÷ (finger speed × the model's relative gain), and their spread."""
    gain = pp.scroll_gain(profile)
    bands = []
    for low, high in SCROLL_BANDS:
        ratios = sorted(points / (finger * gain(finger * scale)) for finger, points in segments if low <= finger < high)
        if ratios:
            bands.append((low, high, len(ratios), ratios[len(ratios) // 2]))
    trusted = [band for band in bands if band[2] >= MIN_SCROLL_SEGMENTS and band[1] <= GATED_SCROLL_SPEED]
    if not trusted:
        return bands, trusted, None, math.inf
    level = sorted(band[3] for band in trusted)[len(trusted) // 2]
    return bands, trusted, level, max(abs(band[3] / level - 1) for band in trusted)


def check_scroll(profile, scrolls, touches):
    """Compare in-contact macOS scrolling with the profile's scroll model at the measured tick rate."""
    if 'scroll' not in profile:
        raise ValueError('This profile has no scroll curves; export it again with the current exporter')
    # Touch frames arrive at the multitouch tick that feeds IOHIDScrollAccelerator; scroll
    # events reach apps at the display rate, carrying one or more ticks each.
    gaps = sorted(b[0] - a[0] for a, b in zip(touches, touches[1:]) if 0 < b[0] - a[0] < 0.03)
    if not gaps:
        raise ValueError('The recording contains no usable touch timing; record again.')
    tick = round(1 / gaps[len(gaps) // 2], 1)
    profile = dict(profile, scroll=dict(profile['scroll'], event_rate_hz=tick))
    segments = scroll_segments(scrolls, touches)
    bands, trusted, level, worst = scroll_fit(profile, segments)
    best_scale, best_worst = 1.0, worst
    for step in range(-40, 41):  # would a different input scale (counts per inch) fit better?
        scale = 2 ** (step / 20)
        candidate = scroll_fit(profile, segments, scale)[3]
        if candidate < best_worst - 1e-9:
            best_scale, best_worst = scale, candidate
    display = profile['display']
    return {'event_rate_hz': tick, 'segments': len(segments), 'bands': bands, 'trusted': trusted,
            'level': level, 'worst': worst, 'best_scale': best_scale, 'best_worst': best_worst,
            'slow_points_per_mm': level * pp.scroll_gain(profile)(1) if level else None,
            # What apps receive: point deltas macOS rounds up to whole points, at slow speed.
            'slow_app_points_per_mm': slow_app_points_per_mm(scrolls, touches),
            'display_points_per_mm': display['points_wide'] / display['width_mm']}


def report_scroll_check(result):
    per_mm = result['display_points_per_mm']
    print(f"Scroll ticks: {result['event_rate_hz']} Hz (touch frames); {result['segments']} accelerated segments.")
    print('Measured ÷ model (finger mm/s, segments), relative to the gated bands\' level:')
    for low, high, count, ratio in result['bands']:
        relative = f"{ratio / result['level']:6.3f}" if result['level'] else '     –'
        note = '' if count >= MIN_SCROLL_SEGMENTS else '   (too few to judge)'
        if high > GATED_SCROLL_SPEED:
            note += '   (not gated: short flicks)'
        print(f"  {low:4g}–{high:<4g} {count:7d}  {relative}{note}")
    if result['slow_points_per_mm']:
        print(f"Slow scrolling, accelerated curve: {result['slow_points_per_mm']:.2f} points per finger mm, "
              f"{result['slow_points_per_mm'] / per_mm:.2f}× the finger's own travel ({per_mm:.2f} points per mm).")
    if result['slow_app_points_per_mm']:
        print(f"Slow scrolling as apps receive it (whole points per tick) at 5–15 mm/s: "
              f"{result['slow_app_points_per_mm'] / per_mm:.2f}× the finger's travel; Trackpad Plus does not copy this floor.")
    if result['best_scale'] != 1.0:
        print(f"An input scale of {result['best_scale']:.3f}× would fit within ±{result['best_worst'] * 100:.1f} %.")
    passed = len(result['trusted']) >= 3 and result['worst'] <= SCROLL_TOLERANCE
    print(f"\n{'PASS' if passed else 'FAIL'}: scroll curve within ±{SCROLL_TOLERANCE * 100:g} % "
          f"(worst band {result['worst'] * 100:.1f} % across {len(result['trusted'])} bands up to "
          f"{GATED_SCROLL_SPEED} mm/s with ≥{MIN_SCROLL_SEGMENTS} segments).")
    return passed


def report_check(result):
    driver = result['driver']
    print(f"Pointer events: {driver['event_rate_hz']} Hz; counts are "
          f"{'fractional' if result['fractional'] else 'whole numbers'}.")
    print(f"Apple's accelerator, event by event: median error {result['median_error']:.2f} % over "
          f"{result['events']} events ({result['within_half_percent']:.0%} within 0.5 %).")
    if result['touch_counts_per_inch']:
        print(f"Touch positions: {result['touch_counts_per_inch']:.1f} counts per inch on Apple's own scale.")
    print('Physical counts per inch remain an input assumption; this check does not calibrate them.')
    models = list(result['fits'])
    print('Static curve vs measured strokes, measured ÷ model (finger mm/s, windows):')
    print('              windows  ' + '  '.join(f'{model:>10}' for model in models))
    for index, (low, high, count, _) in enumerate(result['bands']):
        ratios = '  '.join(f"{result['fits'][model][index][3]:10.3f}" for model in models)
        print(f"  {low:4g}–{high:<4g} {count:7d}  {ratios}{'' if count >= MIN_WINDOWS else '   (too few to judge)'}")
    trusted = [band for band in result['bands'] if band[2] >= MIN_WINDOWS]
    worst = max((abs(ratio - 1) for *_, ratio in trusted), default=1)
    passed = result['median_error'] <= 1 and worst <= 0.03 and len(trusted) >= 3
    print(f"\n{'PASS' if passed else 'FAIL'}: accelerator ≤1 % and the {driver['deltas']} curve within ±3 % "
          f"(worst band {worst * 100:.1f} % across {len(trusted)} bands with ≥{MIN_WINDOWS} windows).")
    return passed, worst, trusted


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    parser.add_argument('--list', action='store_true', help='list trackpads with parametric curves')
    parser.add_argument('--device', type=int, default=0, help='trackpad number from --list (default: built-in)')
    parser.add_argument('--output', type=Path, help='profile path (default: <model>.json)')
    parser.add_argument('--preview', type=Path, metavar='PROFILE', help='print the libinput curve for a profile')
    parser.add_argument('--units-per-mm', type=float, default=98.65,
                        help='Linux trackpad resolution (default: 98.65, MacBook Pro 14/16 M1 Pro/Max)')
    parser.add_argument('--hyprland-scale', type=float, help='Hyprland monitor scale (default: macOS scale)')
    parser.add_argument('--linux-width', type=int, help='Linux panel width in px (default: profile panel)')
    parser.add_argument('--linux-width-mm', type=float, help='Linux panel width in mm (default: profile panel)')
    parser.add_argument('--check', type=Path, metavar='PROBE_CSV', help='compare a probe.swift recording with --profile')
    parser.add_argument('--check-scroll', type=Path, metavar='SCROLL_CSV',
                        help='compare a probe.swift --scroll recording with --profile')
    parser.add_argument('--profile', type=Path, help='profile to check (and update with --write)')
    parser.add_argument('--write', action='store_true', help='store the measured driver constants in --profile')
    args = parser.parse_args()

    if args.check_scroll:
        if not args.profile:
            raise SystemExit('--check-scroll needs --profile PROFILE.json')
        profile = pp.load_profile(args.profile.read_bytes())
        try:
            result = check_scroll(profile, *read_scroll_probe(args.check_scroll))
        except ValueError as error:
            raise SystemExit(str(error)) from error
        passed = report_scroll_check(result)
        if args.write and passed:
            date = datetime.date.today().isoformat()
            trusted = result['trusted']
            profile['scroll'] = dict(profile['scroll'], event_rate_hz=result['event_rate_hz'], verified=(
                f"scroll probe {date}: curve within ±{result['worst'] * 100:.1f} % at "
                f"{trusted[0][0]:g}–{trusted[-1][1]:g} mm/s; slow {result['slow_points_per_mm']:.2f} pt/mm"))
            args.profile.write_text(json.dumps(pp.validate_profile(profile), indent=2, ensure_ascii=False) + '\n')
            print(f'Updated {args.profile}.')
        elif args.write:
            raise SystemExit('Not updating the profile because the check failed.')
        return

    if args.check:
        if not args.profile:
            raise SystemExit('--check needs --profile PROFILE.json')
        profile = pp.load_profile(args.profile.read_bytes())
        try:
            result = check_probe(profile, *read_probe(args.check))
        except ValueError as error:
            raise SystemExit(str(error)) from error
        passed, worst, trusted = report_check(result)
        if args.write and passed:
            date = datetime.date.today().isoformat()
            profile['driver'] = dict(result['driver'], verified=(
                f"probe {date}: accelerator median error {result['median_error']:.2f} %, "
                f"curve within ±{worst * 100:.1f} % at {trusted[0][0]:g}–{trusted[-1][1]:g} mm/s"))
            args.profile.write_text(json.dumps(pp.validate_profile(profile), indent=2, ensure_ascii=False) + '\n')
            print(f'Updated {args.profile}.')
        elif args.write:
            raise SystemExit('Not updating the profile because the check failed.')
        return

    if args.preview:
        profile = pp.load_profile(args.preview.read_bytes())
        display = profile['display']
        monitor = {'width': args.linux_width or display['pixels_wide'],
                   'scale': args.hyprland_scale or display['pixels_wide'] / display['points_wide'],
                   'physicalWidth': args.linux_width_mm or display['width_mm']}
        preview(profile, args.units_per_mm, monitor)
        return

    devices = trackpads()
    if not devices:
        raise SystemExit('No trackpad with parametric acceleration curves (HIDAccelCurves) was found.')
    if args.list:
        for number, device in enumerate(devices):
            kind = 'built-in' if device.get('MT Built-In') else device.get('Transport', 'external')
            print(f"{number}: {device.get('Product', 'Trackpad')} ({kind}), "
                  f"{len(device['HIDAccelCurves'])} curves")
        return
    if not 0 <= args.device < len(devices):
        raise SystemExit(f'Choose --device 0 to {len(devices) - 1}; see --list.')
    profile = export(devices[args.device])
    stem = re.sub(r'[^A-Za-z0-9.]+', '-', profile['source']['model'] or 'mac')
    output = args.output or Path(f'{stem}.json')
    output.write_text(json.dumps(profile, indent=2, ensure_ascii=False) + '\n')
    scroll = f", {len(profile['scroll']['curves'])} scroll curves" if 'scroll' in profile else ', no scroll curves'
    print(f"Wrote {output} — {profile['name']}, {len(profile['curves'])} curves{scroll}.")
    where = 'Pointer feel → macOS and Scroll acceleration → macOS' if 'scroll' in profile else 'Pointer feel → macOS'
    print(f'Copy it to ~/.config/trackpad-plus/profiles/ on Omarchy and choose it under {where}.')


if __name__ == '__main__':
    main()
