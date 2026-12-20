"""Explicit server-owned network identity for the installed, stopped-write host."""

import ipaddress
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from starlette.requests import Request


@dataclass(frozen=True, slots=True)
class ReleaseReadProfile:
    """Binding a socket does not authorize a request or install a write capability."""

    listen_ip: str
    listen_port: int
    origin: str
    peers: tuple[str, ...]

    def __post_init__(self):
        bind = ipaddress.IPv4Address(self.listen_ip)
        origin = urlsplit(self.origin)
        if (
            bind.is_multicast
            or type(self.listen_port) is not int
            or not 1 <= self.listen_port <= 65535
            or origin.scheme not in {"http", "https"}
            or not origin.hostname
            or origin.username is not None
            or origin.password is not None
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", origin.hostname)
            or origin.port == 0
            or self.origin
            != f"{origin.scheme}://{origin.hostname}"
            + (f":{origin.port}" if origin.port is not None else "")
            or not isinstance(self.peers, tuple)
            or not self.peers
            or not all(
                isinstance(n, str)
                and isinstance(net := ipaddress.ip_network(n), ipaddress.IPv4Network)
                and net.prefixlen > 0
                for n in self.peers
            )
        ):
            raise ValueError("invalid release read profile")

    @property
    def listener(self):
        return self.listen_ip, self.listen_port

    @classmethod
    def load(cls, path: Path):
        def unique(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError("duplicate release setting")
            return obj

        if not path.is_absolute() or not path.is_file():
            raise ValueError("explicit absolute release profile required")
        obj = json.loads(path.read_bytes(), object_pairs_hook=unique)
        if (
            not isinstance(obj, dict)
            or set(obj) != {"listen_ip", "listen_port", "origin", "peers"}
            or not isinstance(obj["peers"], list)
        ):
            raise ValueError("invalid release read profile fields")
        return cls(
            obj["listen_ip"], obj["listen_port"], obj["origin"], tuple(obj["peers"])
        )

    def admits(self, request: Request):
        headers = request.headers
        if (
            request.method not in {"GET", "HEAD"}
            or headers.getlist("host") != [urlsplit(self.origin).netloc]
            or headers.getlist("origin") not in ([], [self.origin])
            or headers.getlist("content-length") not in ([], ["0"])
            or headers.getlist("sec-fetch-site") not in ([], ["same-origin"], ["none"])
            or any(
                key.startswith("x-forwarded-")
                or key
                in {
                    "authorization",
                    "forwarded",
                    "proxy-authorization",
                    "transfer-encoding",
                    "x-operator",
                    "x-operator-identity",
                    "x-real-ip",
                    "x-role",
                    "x-user",
                }
                for key in headers
            )
        ):
            return False
        try:
            peer = ipaddress.ip_address(request.client.host)
            return any(peer in ipaddress.ip_network(n) for n in self.peers)
        except AttributeError, ValueError:
            return False
