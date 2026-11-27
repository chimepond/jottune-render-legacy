# Copyright (c) 2026 Nenad Micic
# SPDX-License-Identifier: Apache-2.0
"""Generate short MP3 fixtures and exercise the CLI over files and loopback."""

import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
from queue import Queue
import shutil
import struct
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import quote
import wave


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "jottune-render"
RATE = 48000
LOW, HIGH = 130, 1050
TEST_PASSWORD = "loopback-fixture/#?%25"
TEST_AUTH = "Basic " + base64.b64encode(
    f"source:{TEST_PASSWORD}".encode("ascii")
).decode("ascii")


class RadioRequest(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def handle_expect_100(self):
        if self.command == "PUT" and self.headers.get("Authorization") != TEST_AUTH:
            self.send_error(401)
            return False
        return super().handle_expect_100()

    def do_GET(self):
        if self.path != "/mono.mp3":
            self.send_error(404)
            return
        self.server.downloads.put(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Content-Length", str(len(self.server.origin)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(self.server.origin)
        self.close_connection = True

    def do_PUT(self):
        self.connection.settimeout(10)
        if self.headers.get("Authorization") != TEST_AUTH:
            self.send_error(401)
            return
        # FFmpeg uses an Expect/100 handshake and an EOF-terminated PUT body.
        self.close_connection = True
        self.server.uploads.put((self.path, self.headers.get_content_type(), self.rfile.read()))


@contextmanager
def loopback_radio(origin):
    with ThreadingHTTPServer(("127.0.0.1", 0), RadioRequest) as server:
        server.origin = origin
        server.downloads = Queue()
        server.uploads = Queue()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def make_mp3(directory, channels):
    wav = directory / f"input-{channels}.wav"
    mp3 = wav.with_suffix(".mp3")
    with wave.open(str(wav), "wb") as target:
        target.setparams((channels, 2, RATE, 0, "NONE", "not compressed"))
        frames = bytearray()
        for frame in range(RATE // 2):
            low = round(6200 * math.sin(math.tau * LOW * frame / RATE))
            high = round(6200 * math.sin(math.tau * HIGH * frame / RATE))
            if channels == 1:
                frames.extend(struct.pack("<h", low + high))
            else:
                frames.extend(struct.pack("<hh", low, high))
        target.writeframes(frames)
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(wav), str(mp3)],
        check=True,
        timeout=15,
    )
    return mp3


def probe_bytes(data):
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=codec_name,channels,sample_rate,channel_layout",
            "-of", "json", "-i", "pipe:0",
        ],
        input=data,
        capture_output=True,
        check=True,
        timeout=15,
    )
    return json.loads(proc.stdout)["streams"][0]


def band_amplitudes(data, frequency, rate):
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le", "pipe:1"],
        input=data,
        capture_output=True,
        check=True,
        timeout=15,
    ).stdout
    amplitudes = [0j, 0j]
    # Measure the interior of the fixture, away from codec/filter startup and end.
    for index, stereo in enumerate(struct.iter_unpack("<hh", pcm)):
        if rate // 8 <= index < 3 * rate // 8:
            phase = math.tau * frequency * index / rate
            basis = complex(math.cos(phase), math.sin(phase))
            for channel, sample in enumerate(stereo):
                amplitudes[channel] += sample * basis
    return tuple(abs(value) for value in amplitudes)


def run_cli(*args, env=None):
    return subprocess.run(
        [str(CLI), *map(str, args)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        timeout=25,
    )


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "requires FFmpeg and FFprobe")
class CliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture_folder = TemporaryDirectory(prefix="jottune-render-test-")
        cls.addClassCleanup(fixture_folder.cleanup)
        cls.folder = Path(fixture_folder.name)
        cls.mono = make_mp3(cls.folder, 1)
        cls.stereo = make_mp3(cls.folder, 2)

    def assert_ok(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="replace"))

    def test_mono_mp3_to_keys_stereo(self):
        outfile = self.folder / "mono-keys30.mp3"
        self.assert_ok(run_cli("convert", self.mono, outfile, "--profile", "keys30"))
        audio = outfile.read_bytes()
        info = probe_bytes(audio)
        self.assertEqual((info["codec_name"], info["channels"]), ("mp3", 2))
        low_left, low_right = band_amplitudes(audio, LOW, int(info["sample_rate"]))
        high_left, high_right = band_amplitudes(audio, HIGH, int(info["sample_rate"]))
        self.assertGreater(low_left, low_right * 1.02)
        self.assertGreater(high_right, high_left * 1.02)

    def test_stereo_mp3_to_keys_stereo(self):
        outfile = self.folder / "stereo-keys30.mp3"
        self.assert_ok(run_cli("convert", self.stereo, outfile, "--profile", "keys30"))
        audio = outfile.read_bytes()
        info = probe_bytes(audio)
        self.assertEqual((info["codec_name"], info["channels"]), ("mp3", 2))
        low_left, low_right = band_amplitudes(audio, LOW, int(info["sample_rate"]))
        high_left, high_right = band_amplitudes(audio, HIGH, int(info["sample_rate"]))
        self.assertGreater(low_left, low_right * 1.02)
        self.assertGreater(high_right, high_left * 1.02)

    def test_http_mono_to_icecast_stereo(self):
        with loopback_radio(self.mono.read_bytes()) as radio:
            host = f"127.0.0.1:{radio.server_port}"
            proc = run_cli(
                "stream", f"http://{host}/mono.mp3", f"icecast://source@{host}/keys30.mp3",
                "--profile", "keys30", "--realtime",
                env={**os.environ, "JOTTUNE_ICECAST_PASSWORD": TEST_PASSWORD},
            )
            self.assert_ok(proc)
            self.assertNotIn(TEST_PASSWORD.encode(), proc.stdout + proc.stderr)
            self.assertNotIn(quote(TEST_PASSWORD, safe="").encode(), proc.stdout + proc.stderr)
            self.assertEqual(radio.downloads.get(timeout=2), "/mono.mp3")
            mount, media_type, audio = radio.uploads.get(timeout=2)
            self.assertEqual((mount, media_type), ("/keys30.mp3", "audio/mpeg"))
            info = probe_bytes(audio)
            self.assertEqual((info["codec_name"], info["channels"]), ("mp3", 2))

    def test_icecast_rejection_is_reported(self):
        wrong_password = "rejected-loopback/#?%25"
        with loopback_radio(self.mono.read_bytes()) as radio:
            target = f"icecast://source@127.0.0.1:{radio.server_port}/keys30.mp3"
            proc = run_cli(
                "stream", self.mono, target, "--profile", "keys30",
                env={**os.environ, "JOTTUNE_ICECAST_PASSWORD": wrong_password},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b"401", proc.stderr)
            self.assertNotIn(wrong_password.encode(), proc.stderr)
            self.assertNotIn(quote(wrong_password, safe="").encode(), proc.stderr)
            self.assertTrue(radio.uploads.empty())

    def test_stream_to_stdout(self):
        proc = run_cli("stream", self.mono, "-", "--profile", "keys30")
        self.assert_ok(proc)
        info = probe_bytes(proc.stdout)
        self.assertEqual((info["codec_name"], info["channels"]), ("mp3", 2))

    def test_wav_routes_keep_channel_counts(self):
        for route, channels in (("binaural", 2), ("amb1", 4), ("amb3", 16), ("surround714", 12)):
            with self.subTest(route=route):
                outfile = self.folder / f"{route}.wav"
                self.assert_ok(run_cli("convert", self.mono, outfile, "--route", route))
                info = probe_bytes(outfile.read_bytes())
                self.assertEqual((info["codec_name"], info["channels"]), ("pcm_s16le", channels))
                self.assertEqual(int(info["sample_rate"]), RATE)
                if route == "surround714":
                    self.assertEqual(info["channel_layout"], "7.1.4")

    def test_mp3_rejects_multichannel(self):
        outfile = self.folder / "bad-surround.mp3"
        proc = run_cli("convert", self.mono, outfile, "--route", "surround714")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(outfile.exists())

    def test_invalid_input_does_not_publish_a_file(self):
        input_file = self.folder / "bad.mp3"
        input_file.write_bytes(b"this is not MPEG audio")
        output_file = self.folder / "failed-conversion.mp3"
        self.assertNotEqual(
            run_cli("convert", input_file, output_file, "--profile", "keys30").returncode, 0
        )
        self.assertFalse(output_file.exists())

    def test_existing_output_is_preserved(self):
        output_file = self.folder / "existing.mp3"
        original_bytes = b"already present"
        output_file.write_bytes(original_bytes)
        self.assertNotEqual(
            run_cli("convert", self.mono, output_file, "--profile", "keys30").returncode, 0
        )
        self.assertEqual(output_file.read_bytes(), original_bytes)


if __name__ == "__main__":
    unittest.main()
