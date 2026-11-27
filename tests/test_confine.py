# Copyright (c) 2026 Nenad Micic
# SPDX-License-Identifier: Apache-2.0
"""Check the connection gate's policy and what a confined stage can reach."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import confine
import gate

BACKEND = confine.detect()[0]


class Page(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_GET(self):
        self.server.seen.append(self.path)
        body = b"reached " + self.path.encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)


def web_server(test):
    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    server.seen = []
    Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server


def ask(port, request):
    with socket.create_connection(("127.0.0.1", port), 5) as link:
        link.sendall(request)
        return b"".join(iter(lambda: link.recv(4096), b""))


class GateTests(unittest.TestCase):
    def test_only_the_origin_or_public_addresses_are_reachable(self):
        origin = ("radio.example", 8000)
        self.assertTrue(gate.allowed(origin, origin, ["127.0.0.1"]))
        self.assertTrue(gate.allowed(("cdn.example", 443), origin, ["93.184.216.34"]))
        self.assertTrue(gate.allowed(("cdn.example", 443), origin, ["2606:2800:220:1::1"]))
        for address in ("127.0.0.1", "10.1.2.3", "192.168.1.1", "172.16.0.1", "169.254.169.254",
                        "100.64.0.1", "0.0.0.0", "::1", "fd00::1", "fe80::1%lo0",
                        "::ffff:127.0.0.1"):
            with self.subTest(address=address):
                self.assertFalse(gate.allowed(("cdn.example", 443), origin, [address]))
                self.assertFalse(gate.allowed(("cdn.example", 443), origin,
                                              ["93.184.216.34", address]))
        # The same host on another port is a different service.
        self.assertFalse(gate.allowed(("radio.example", 22), origin, ["127.0.0.1"]))

    def test_request_targets(self):
        self.assertEqual(gate.split_target("CONNECT", "Radio.Example:443"),
                         ("radio.example", 443, None))
        self.assertEqual(gate.split_target("CONNECT", "[::1]:8443"), ("::1", 8443, None))
        self.assertEqual(gate.split_target("GET", "http://radio.example/live.mp3?x=1"),
                         ("radio.example", 80, "/live.mp3?x=1"))
        for method, target in (("CONNECT", "radio.example"), ("GET", "/live.mp3"),
                               ("GET", "https://radio.example/"), ("POST", "http://radio.example/"),
                               ("GET", "file:///etc/passwd")):
            with self.subTest(method=method, target=target):
                with self.assertRaises(ValueError):
                    gate.split_target(method, target)

    def test_stream_urls(self):
        self.assertEqual(gate.origin_of("https://Radio.Example/live.mp3"), ("radio.example", 443))
        self.assertEqual(gate.origin_of("http://127.0.0.1:8000/a.mp3"), ("127.0.0.1", 8000))
        with self.assertRaises(ValueError):
            gate.origin_of("http:///live.mp3")

    def test_relays_the_origin_and_refuses_another_local_port(self):
        origin, other = web_server(self), web_server(self)
        with closing(gate.Gate(("127.0.0.1", origin.server_port))) as proxy:
            get = "GET http://127.0.0.1:{}/a.mp3 HTTP/1.1\r\nHost: test\r\n\r\n"
            reply = ask(proxy.port, get.format(origin.server_port).encode())
            self.assertTrue(reply.endswith(b"reached /a.mp3"), reply)
            tunnel = (f"CONNECT 127.0.0.1:{origin.server_port} HTTP/1.1\r\n\r\n"
                      "GET /b.mp3 HTTP/1.1\r\nHost: test\r\n\r\n")
            reply = ask(proxy.port, tunnel.encode())
            self.assertTrue(reply.startswith(b"HTTP/1.1 200 Connection established"), reply)
            self.assertTrue(reply.endswith(b"reached /b.mp3"), reply)
            with mock.patch("sys.stderr", io.StringIO()) as log:
                for request in (get.format(other.server_port),
                                f"CONNECT 127.0.0.1:{other.server_port} HTTP/1.1\r\n\r\n",
                                f"CONNECT localhost:{other.server_port} HTTP/1.1\r\n\r\n"):
                    self.assertTrue(ask(proxy.port, request.encode()).startswith(b"HTTP/1.1 403"))
                self.assertIn("refused connection", log.getvalue())
            self.assertTrue(ask(proxy.port, b"GET /a.mp3 HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 400"))
        self.assertEqual(origin.seen, ["/a.mp3", "/b.mp3"])
        self.assertEqual(other.seen, [])


class PolicyTests(unittest.TestCase):
    def test_stage_environment_is_an_allow_list(self):
        caller = {"PATH": "/bin", "HOME": "/home/me", "JOTTUNE_ICECAST_PASSWORD": "secret",
                  "FFREPORT": "file=report.log", "http_proxy": "http://proxy:3128",
                  "no_proxy": "*", "AWS_SECRET_ACCESS_KEY": "secret",
                  "LD_LIBRARY_PATH": "/opt/ffmpeg/lib", "TERM": "xterm"}
        with mock.patch.dict(os.environ, caller, clear=True):
            self.assertEqual(confine.environment(),
                             {"LD_LIBRARY_PATH": "/opt/ffmpeg/lib", "TERM": "xterm"})

    def test_required_confinement_fails_closed(self):
        with mock.patch.object(confine, "detect", return_value=(None, 0, "not here")):
            with self.assertRaisesRegex(RuntimeError, "required but unavailable: not here"):
                confine.Confinement("require")
            with mock.patch("sys.stderr", io.StringIO()) as log:
                box = confine.Confinement("best-effort")
            self.assertIn("less confinement: not here", log.getvalue())
            self.assertEqual(box.wrap(["/bin/cat", "x"]), ["/bin/cat", "x"])
        self.assertEqual(confine.Confinement("off").wrap(["/bin/cat", "x"]), ["/bin/cat", "x"])

    def test_old_kernel_cannot_be_required_to_limit_ports(self):
        with mock.patch.object(confine, "detect", return_value=("landlock", 3, "")):
            box = confine.Confinement("require")
            self.assertIn("--read", box.wrap(["/bin/cat"]))
            with self.assertRaisesRegex(RuntimeError, "cannot limit TCP ports"):
                box.wrap(["/bin/cat"], connect=[8000])

    def test_older_kernel_cannot_be_required_to_protect_readable_files(self):
        with mock.patch.object(confine, "detect", return_value=("landlock", 2, "")):
            with self.assertRaisesRegex(RuntimeError, "emptying the files it may read"):
                confine.Confinement("require")
            with mock.patch("sys.stderr", io.StringIO()) as log:
                box = confine.Confinement("best-effort")
            self.assertIn("less confinement", log.getvalue())
            self.assertIn("--partial", box.wrap(["/bin/cat"]))


@unittest.skipUnless(BACKEND, "no confinement backend on this system")
class ConfinedStageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        folder = TemporaryDirectory(prefix="jottune-confine-test-")
        cls.addClassCleanup(folder.cleanup)
        cls.folder = Path(folder.name).resolve()
        cls.note = cls.folder / "note.txt"
        cls.note.write_text("visible")
        cls.staging = cls.folder / "staging"
        cls.staging.mkdir()
        cls.box = confine.Confinement("require")

    def run_stage(self, command, **limits):
        return subprocess.run(self.box.wrap(command, **limits), capture_output=True,
                              env=confine.environment(), timeout=20)

    def test_reads_only_what_was_granted(self):
        granted = self.run_stage(["/bin/cat", self.note], read=[self.note])
        self.assertEqual((granted.returncode, granted.stdout), (0, b"visible"))
        self.assertNotEqual(self.run_stage(["/bin/cat", self.note]).returncode, 0)
        own_source = self.run_stage(["/bin/cat", ROOT / "jottune-render"], read=[self.note])
        self.assertNotEqual(own_source.returncode, 0)
        self.assertEqual(own_source.stdout, b"")

    def test_writes_only_below_the_granted_folder(self):
        inside, outside = self.staging / "made", self.folder / "made"
        limits = {"read": [self.note], "write": [self.staging]}
        copy = ["/bin/dd", f"if={self.note}"]
        self.assertEqual(self.run_stage([*copy, f"of={inside}"], **limits).returncode, 0)
        self.assertEqual(inside.read_text(), "visible")
        self.assertNotEqual(self.run_stage([*copy, f"of={outside}"], **limits).returncode, 0)
        self.assertFalse(outside.exists())

    def test_cannot_change_a_file_it_may_read(self):
        before = self.note.stat()
        for change in (["/usr/bin/touch", "-t", "200001010000", self.note],
                       ["/bin/chmod", "600", self.note], ["/bin/rm", self.note],
                       ["/bin/dd", "if=/dev/null", f"of={self.note}"]):
            with self.subTest(command=Path(change[0]).name):
                self.assertNotEqual(self.run_stage(change, read=[self.note]).returncode, 0)
        after = self.note.stat()
        self.assertEqual((after.st_mtime, after.st_mode), (before.st_mtime, before.st_mode))
        self.assertEqual(self.note.read_text(), "visible")

    def test_creates_regular_files_only(self):
        pointer, folder = self.staging / "pointer", self.staging / "folder"
        for command in (["/bin/ln", "-s", self.note, pointer], ["/bin/mkdir", folder]):
            with self.subTest(command=Path(command[0]).name):
                self.assertNotEqual(self.run_stage(command, write=[self.staging]).returncode, 0)
        self.assertFalse(pointer.is_symlink() or folder.exists())

    def test_cannot_start_another_program(self):
        proc = self.run_stage(["/bin/sh", "-c", f"/bin/cat {self.note}"], read=[self.note])
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout, b"")

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_connects_only_to_a_granted_port(self):
        server = web_server(self)
        fetch = [shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin",
                 "-protocol_whitelist", "http,tcp", "-f", "data",
                 "-i", f"http://127.0.0.1:{server.server_port}/x", "-map", "0", "-c", "copy",
                 "-f", "data", "pipe:1"]
        self.assertNotEqual(self.run_stage(fetch).returncode, 0)
        self.assertEqual(server.seen, [])
        granted = self.run_stage(fetch, connect=[server.server_port])
        self.assertEqual((granted.returncode, granted.stdout), (0, b"reached /x"))

    @unittest.skipUnless(shutil.which("ffmpeg"), "requires FFmpeg")
    def test_cannot_reach_a_local_socket(self):
        path = self.folder / "s"
        listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(listener.close)
        listener.bind(str(path))
        listener.listen()
        send = [shutil.which("ffmpeg"), "-hide_banner", "-loglevel", "error", "-nostdin",
                "-protocol_whitelist", "file,unix", "-f", "data", "-i", str(self.note),
                "-map", "0", "-c", "copy", "-f", "data"]
        free = subprocess.run([*send, f"unix:{path}"], capture_output=True,
                              env=confine.environment(), timeout=20)
        self.assertEqual(free.returncode, 0, free.stderr)
        listener.accept()[0].close()
        targets = [[f"unix:{path}"]]
        if Path("/var/run/syslog").is_socket():
            # The system log's socket, which macOS opens to sandboxed processes.
            targets.append(["-type", "datagram", "unix:/var/run/syslog"])
        for target in targets:
            with self.subTest(target=target[-1]):
                confined = self.run_stage(send + target, read=[self.folder])
                self.assertNotEqual(confined.returncode, 0)
        listener.settimeout(0)
        self.assertRaises(BlockingIOError, listener.accept)


if __name__ == "__main__":
    unittest.main()
