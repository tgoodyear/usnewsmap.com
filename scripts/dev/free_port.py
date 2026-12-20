#!/usr/bin/env python3
"""Print a loopback port a Quickwit node can start on.

A node listens on three sockets: REST on TCP port P, gRPC on TCP P + 1 and
cluster gossip on UDP P. This asks the kernel for a free TCP port and prints
it once the other two are free as well. Another process can still take one of
them before the node binds, so a caller retries with a new port when the node
reports that an address is in use (scripts/dev/quickwit-fixtures.sh does).
"""
import socket
import sys

HOST = "127.0.0.1"
ATTEMPTS = 50


def free(kind: int, port: int) -> bool:
    with socket.socket(socket.AF_INET, kind) as s:
        try:
            s.bind((HOST, port))
        except OSError:
            return False
    return True


def kernel_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind((HOST, 0))
        return s.getsockname()[1]


def pick(candidate=kernel_port, attempts: int = ATTEMPTS) -> int:
    for _ in range(attempts):
        port = candidate()
        if port >= 65535:
            continue
        if free(socket.SOCK_STREAM, port) and free(socket.SOCK_STREAM, port + 1) and free(socket.SOCK_DGRAM, port):
            return port
    raise RuntimeError(f"no free port found in {attempts} attempts")


if __name__ == "__main__":
    try:
        print(pick())
    except RuntimeError as err:
        print(f"error: {err}", file=sys.stderr)
        sys.exit(1)
