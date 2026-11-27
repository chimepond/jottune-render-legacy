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
import pty
from queue import Queue
import select
import shutil
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from urllib.parse import quote
import wave


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import confine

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
        if self.path not in self.server.pages:
            self.send_error(404)
            return
        self.server.downloads.put(self.path)
        status, headers, body = self.server.pages[self.path]
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def do_PUT(self):
        self.connection.settimeout(10)
        if self.headers.get("Authorization") != TEST_AUTH:
            self.send_error(401)
            return
        # FFmpeg uses an Expect/100 handshake and an EOF-terminated PUT body.
        self.close_connection = True
        self.server.uploads.put((self.path, self.headers.get_content_type(), self.rfile.read()))


def page(body, media_type="audio/mpeg"):
    return 200, {"Content-Type": media_type}, body


@contextmanager
def loopback_radio(origin, **pages):
    """Serve origin as /mono.mp3 and each extra page as /NAME.mp3."""
    with ThreadingHTTPServer(("127.0.0.1", 0), RadioRequest) as server:
        server.pages = {"/mono.mp3": page(origin)}
        server.pages.update({f"/{name}.mp3": content for name, content in pages.items()})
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


def seconds(data, rate):
    """Length of the stereo audio in an encoded stream."""
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "s16le", "pipe:1"],
        input=data, capture_output=True, check=True, timeout=15,
    ).stdout
    return len(pcm) / 4 / rate


def run_cli(*args, env=None, data=None):
    return subprocess.run(
        [str(CLI), *map(str, args)],
        cwd=ROOT,
        env=env,
        input=data,
        capture_output=True,
        timeout=25,
    )


def run_in_terminal(*args, env=None, stdout=None):
    """Run the CLI on a terminal and return its status and what the terminal showed."""
    terminal, stage_side = pty.openpty()
    try:
        proc = subprocess.Popen([str(CLI), *map(str, args)], cwd=ROOT, env=env, stdin=stage_side,
                                stdout=stage_side if stdout is None else stdout, stderr=stage_side)
        shown = b""
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            if select.select([terminal], [], [], 0.1)[0]:
                shown += os.read(terminal, 4096)
            elif proc.poll() is not None:
                break
        else:
            proc.kill()
        return proc.wait(), shown
    finally:
        os.close(terminal)
        os.close(stage_side)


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

    def test_encoded_stdin_to_pcm_stdout(self):
        proc = run_cli("stream", "-", "-", "--format", "pcm", "--route", "amb1",
                       data=self.mono.read_bytes())
        self.assert_ok(proc)
        frames, partial = divmod(len(proc.stdout), 4 * 2)
        self.assertEqual(partial, 0)
        self.assertGreater(frames, RATE // 4)

    def test_icecast_host_name_is_resolved_before_the_encoder_starts(self):
        with loopback_radio(self.mono.read_bytes()) as radio:
            proc = run_cli(
                "stream", self.mono, f"icecast://source@localhost:{radio.server_port}/keys30.mp3",
                env={**os.environ, "JOTTUNE_ICECAST_PASSWORD": TEST_PASSWORD},
            )
            self.assert_ok(proc)
            self.assertEqual(radio.uploads.get(timeout=2)[0], "/keys30.mp3")

    def test_unconfined_run_is_still_available(self):
        proc = run_cli("stream", self.mono, "-", "--confine", "off")
        self.assert_ok(proc)
        self.assertEqual(probe_bytes(proc.stdout)["codec_name"], "mp3")

    def test_stream_server_cannot_send_the_client_to_another_local_service(self):
        with loopback_radio(self.mono.read_bytes()) as inner:
            private = f"http://127.0.0.1:{inner.server_port}/mono.mp3"
            playlist = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:10\n"
                        f"#EXTINF:10,\n{private}\n#EXT-X-ENDLIST\n").encode()
            pages = {
                "playlist": page(playlist, "application/vnd.apple.mpegurl"),
                "moved": (302, {"Location": private}, b""),
            }
            with loopback_radio(self.mono.read_bytes(), **pages) as radio:
                for name in pages:
                    with self.subTest(response=name):
                        proc = run_cli("stream", f"http://127.0.0.1:{radio.server_port}/{name}.mp3", "-")
                        self.assertNotEqual(proc.returncode, 0)
                        self.assertEqual(proc.stdout, b"")
                        self.assertEqual(radio.downloads.get(timeout=2), f"/{name}.mp3")
                        self.assertTrue(inner.downloads.empty())
                self.assertIn(b"refused connection to 127.0.0.1", proc.stderr)

    def test_network_stream_is_read_as_the_named_format_only(self):
        wav = self.mono.with_suffix(".wav").read_bytes()
        encodings = {"ogg": ["-c:a", "flac", "-f", "ogg"], "aac": ["-c:a", "aac", "-f", "adts"]}
        pages = {"wav": page(wav, "audio/mpeg")}
        for name, options in encodings.items():
            pages[name] = page(subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-i", self.mono, *options, "pipe:1"],
                capture_output=True, check=True, timeout=15,
            ).stdout)
        with loopback_radio(self.mono.read_bytes(), **pages) as radio:
            for name in pages:
                url = f"http://127.0.0.1:{radio.server_port}/{name}.mp3"
                with self.subTest(body=name, read_as="mp3"):
                    proc = run_cli("stream", url, "-")
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(proc.stdout, b"")
            for name in encodings:
                url = f"http://127.0.0.1:{radio.server_port}/{name}.mp3"
                with self.subTest(body=name, read_as=name):
                    proc = run_cli("stream", url, "-", "--input-format", name)
                    self.assert_ok(proc)
                    self.assertEqual(probe_bytes(proc.stdout)["codec_name"], "mp3")

    def test_local_file_is_read_as_the_named_format_only(self):
        wav, made = self.mono.with_suffix(".wav"), self.folder / "named-format.wav"
        refused = run_cli("convert", wav, made, "--input-format", "mp3")
        self.assertNotEqual(refused.returncode, 0)
        self.assertFalse(made.exists())
        self.assert_ok(run_cli("convert", self.mono, made, "--input-format", "mp3"))
        self.assertEqual(probe_bytes(made.read_bytes())["codec_name"], "pcm_s16le")

    def test_damaged_frame_does_not_end_a_stream(self):
        audio = bytearray(self.mono.read_bytes())
        middle = len(audio) // 2
        audio[middle:middle + 300] = bytes(300)
        with loopback_radio(self.mono.read_bytes(), damaged=page(bytes(audio))) as radio:
            host = f"http://127.0.0.1:{radio.server_port}"
            whole = run_cli("stream", f"{host}/mono.mp3", "-")
            damaged = run_cli("stream", f"{host}/damaged.mp3", "-")
        self.assert_ok(whole)
        self.assert_ok(damaged)
        self.assertGreater(seconds(damaged.stdout, 44100), 0.8 * seconds(whole.stdout, 44100))

    def test_audio_is_not_exchanged_with_a_terminal(self):
        status, shown = run_in_terminal("stream", self.mono, "-")
        self.assertEqual(status, 1)
        self.assertIn(b"standard output is a terminal", shown)
        status, shown = run_in_terminal("stream", "-", "-", stdout=subprocess.DEVNULL)
        self.assertEqual(status, 1)
        self.assertIn(b"standard input is a terminal", shown)

    def test_stages_never_hold_the_terminal(self):
        tools = self.folder / "tools"
        tools.mkdir()
        stage = tools / "ffmpeg"
        stage.write_text(
            "#!/bin/sh\n"
            "for stream in 0 1 2; do\n"
            "  if [ -t $stream ]; then echo \"stream $stream is a terminal\" >&2; fi\n"
            "done\n"
            "printf 'title \\033]0;taken\\007 colour \\033[31m done\\n' >&2\n"
            "exit 3\n")
        stage.chmod(0o755)
        env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}"}
        status, shown = run_in_terminal("convert", self.mono, self.folder / "never.mp3",
                                        "--confine", "off", env=env)
        self.assertEqual(status, 1)
        self.assertIn(b"title ?]0;taken? colour ?[31m done", shown)
        self.assertNotIn(b"is a terminal", shown)
        self.assertNotIn(b"\x1b", shown)
        self.assertNotIn(b"\x07", shown)
        self.assertFalse((self.folder / "never.mp3").exists())

    @unittest.skipUnless(confine.detect()[0], "no confinement backend on this system")
    def test_decoder_reads_only_the_named_input(self):
        folder = self.folder / "playlist"
        folder.mkdir()
        shutil.copy(self.mono, folder / "other.mp3")
        playlist = folder / "list.ffconcat"
        playlist.write_text("ffconcat version 1.0\nfile 'other.mp3'\n")
        open_run = run_cli("convert", playlist, folder / "open.mp3", "--confine", "off")
        self.assert_ok(open_run)
        proc = run_cli("convert", playlist, folder / "confined.mp3")
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((folder / "confined.mp3").exists())


if __name__ == "__main__":
    unittest.main()
