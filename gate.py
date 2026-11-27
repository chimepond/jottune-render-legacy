# Copyright (c) 2026 Nenad Micic
# SPDX-License-Identifier: Apache-2.0

"""Loopback HTTP proxy that decides where the stream decoder may connect.

The confined decoder resolves no names and reaches no outside address. It
asks this proxy, which resolves the name, checks every address and then
copies bytes without reading them. TLS stays between FFmpeg and the origin.

The stream's own host and port are accepted as typed. Any other target, for
example the target of a redirect, must resolve to public addresses only, so
a server cannot point the client at a loopback or private network service.
"""

import ipaddress
import select
import socket
import socketserver
import sys
from threading import Thread
from urllib.parse import urlsplit


TIMEOUT = 15
MAX_HEAD = 16384


class Refused(Exception):
    pass


def allowed(target, origin, addresses):
    """The origin as typed, or a target whose every address is public."""
    return target == origin or all(
        ipaddress.ip_address(address.partition("%")[0]).is_global for address in addresses)


def split_target(method, target):
    """Return (host, port, origin-form path or None) for a proxy request."""
    if method == "CONNECT":
        host, separator, port = target.rpartition(":")
        if not separator or not port.isdigit():
            raise ValueError("malformed CONNECT target")
        return host.strip("[]").lower(), int(port), None
    url = urlsplit(target)
    if method != "GET" or url.scheme != "http" or not url.hostname:
        raise ValueError("only CONNECT and plain HTTP GET are relayed")
    path = (url.path or "/") + ("?" + url.query if url.query else "")
    return url.hostname.lower(), url.port or 80, path


class Tunnel(socketserver.BaseRequestHandler):
    def handle(self):
        client = self.request
        client.settimeout(TIMEOUT)
        try:
            head, rest = self.read_head(client)
            line, _, headers = head.partition(b"\r\n")
            method, target, _version = line.decode("latin-1").split(" ")
            host, port, path = split_target(method, target)
        except (OSError, ValueError):
            return self.reply(b"400 Bad Request")
        try:
            upstream = self.server.connect(host, port)
        except Refused as reason:
            print(f"jottune-render: refused connection to {host}:{port}: {reason}",
                  file=sys.stderr)
            return self.reply(b"403 Forbidden")
        except OSError:
            return self.reply(b"502 Bad Gateway")
        with upstream:
            try:
                if path is None:
                    client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                else:
                    request = f"GET {path} HTTP/1.1".encode("latin-1")
                    upstream.sendall(request + b"\r\n" + headers + b"\r\n\r\n")
                upstream.sendall(rest)
                relay(client, upstream)
            except OSError:
                pass

    @staticmethod
    def read_head(client):
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = client.recv(4096)
            if not chunk or len(data) + len(chunk) > MAX_HEAD:
                raise ValueError("no request head")
            data += chunk
        head, _, rest = data.partition(b"\r\n\r\n")
        return head, rest

    def reply(self, status):
        try:
            self.request.sendall(b"HTTP/1.1 " + status
                                 + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        except OSError:
            pass


def relay(client, upstream):
    """Copy both ways until the client closes. Pacing is left to the peers."""
    client.settimeout(None)
    upstream.settimeout(None)
    watched = [client, upstream]
    while True:
        ready, _, _ = select.select(watched, [], [])
        for source in ready:
            data = source.recv(65536)
            if data:
                (upstream if source is client else client).sendall(data)
            elif source is client:
                return
            else:
                # The server is done. Let the client read what is already on its way.
                client.shutdown(socket.SHUT_WR)
                watched = [client]


class Gate(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, origin):
        super().__init__(("127.0.0.1", 0), Tunnel)
        self.origin = origin
        self.port = self.server_address[1]
        Thread(target=self.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    def close(self):
        self.shutdown()
        self.server_close()

    def connect(self, host, port):
        """Open a socket to an address that passed the check, not to a second lookup."""
        try:
            found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as error:
            raise OSError(f"cannot resolve {host}") from error
        if not allowed((host, port), self.origin, [item[4][0] for item in found]):
            raise Refused("it is not the stream's origin and not a public address")
        failure = OSError(f"no address for {host}")
        for family, kind, protocol, _, address in found:
            link = socket.socket(family, kind, protocol)
            link.settimeout(TIMEOUT)
            try:
                link.connect(address)
                return link
            except OSError as error:
                link.close()
                failure = error
        raise failure


def origin_of(url):
    """Validate a stream URL and return its (host, port)."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("stream input must be an http:// or https:// URL with a host")
    return parts.hostname.lower(), parts.port or (443 if parts.scheme == "https" else 80)
