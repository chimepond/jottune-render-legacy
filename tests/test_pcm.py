# Copyright (c) 2026 Nenad Micic
# SPDX-License-Identifier: Apache-2.0
"""Native PCM tests, independent of the media encoder and transport."""

import math
from pathlib import Path
import struct
import subprocess
import unittest


PCM = Path(__file__).resolve().parents[1] / "build" / "jottune-pcm"
COUNTER = PCM.with_name("pcm-counter")


def run_pcm(data, profile="lin30", route="stereo", gain="55"):
    return subprocess.run(
        [str(PCM), profile, route, gain],
        input=data,
        capture_output=True,
        timeout=10,
    )


class NativePcmTests(unittest.TestCase):
    def test_invalid_arguments(self):
        for profile, route, gain in (
            ("lin31", "stereo", "55"),
            ("lin30x-mirror", "stereo", "55"),
            ("lin100", "stereo", "55"),
            ("lin30", "atmos", "55"),
            ("lin30", "stereo", "0"),
            ("lin30", "stereo", "101"),
        ):
            with self.subTest(profile=profile, route=route, gain=gain):
                result = run_pcm(bytes(4), profile, route, gain)
                self.assertEqual(result.returncode, 2)
                self.assertFalse(result.stdout)

    def test_empty_and_partial_frames_fail(self):
        empty = run_pcm(b"")
        self.assertEqual(empty.returncode, 1)
        self.assertIn(b"no PCM frames", empty.stderr)
        for count in (1, 3, 7, 256 * 4 + 1):
            with self.subTest(bytes=count):
                partial = run_pcm(bytes(count))
                self.assertEqual(partial.returncode, 1)
                self.assertIn(b"incomplete stereo PCM frame", partial.stderr)
        one_frame = run_pcm(bytes(4))
        self.assertEqual(one_frame.returncode, 0, one_frame.stderr)
        self.assertEqual(one_frame.stdout, bytes(4))

    def test_route_dimensions_and_silence(self):
        frames = 513
        for route, channels in (("stereo", 2), ("binaural", 2), ("amb1", 4), ("amb3", 16)):
            with self.subTest(route=route):
                result = run_pcm(bytes(frames * 4), route=route)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, bytes(frames * channels * 2))

    def test_mirror_is_exact_for_dual_mono(self):
        signal = bytearray()
        for index in range(1025):
            sample = round(20000 * math.sin(math.tau * 1100 * index / 48000))
            signal.extend(struct.pack("<hh", sample, sample))
        plain = run_pcm(signal)
        mirror = run_pcm(signal, profile="lin30-mirror")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(mirror.returncode, 0, mirror.stderr)
        swapped = b"".join(
            struct.pack("<hh", right, left)
            for left, right in struct.iter_unpack("<hh", plain.stdout)
        )
        self.assertNotEqual(plain.stdout, mirror.stdout)
        self.assertEqual(mirror.stdout, swapped)

    def test_stereo_side_preserved_at_unity_gain(self):
        signal = bytearray()
        for index in range(1025):
            side = (index * 37341) % 65535 - 32767
            signal.extend(struct.pack("<hh", side, -side))
        for profile in ("lin30", "tanh90-mirror"):
            with self.subTest(profile=profile):
                result = run_pcm(signal, profile=profile, gain="100")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, signal)

    @unittest.skipUnless(COUNTER.is_file(), "make check builds the counter variant")
    def test_renumbering_the_sample_counter_changes_no_sample(self):
        signal = bytearray()
        for index in range(3000):
            left = (index * 7919) % 40001 - 20000
            right = round(15000 * math.sin(math.tau * 700 * index / 48000))
            signal.extend(struct.pack("<hh", left, right))

        def render(route, start):
            result = subprocess.run([str(COUNTER), "lin30", route, start], input=signal,
                                    capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        for route, channels in (("stereo", 2), ("binaural", 2), ("amb1", 4), ("amb3", 16)):
            with self.subTest(route=route):
                steady = render(route, "0x10000")
                self.assertEqual(len(steady), 3000 * channels * 2)
                self.assertTrue(any(steady))
                # 2**31 is passed after 64 and after 512 frames of the 3000.
                self.assertEqual(render(route, "0x7FFFFFC0"), steady)
                self.assertEqual(render(route, "0x7FFFFE00"), steady)
