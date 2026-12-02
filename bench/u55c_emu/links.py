#
# This file is part of exiom-native-fiber.
#
# Copyright (c) 2026 RoCEPool
# SPDX-License-Identifier: Apache-2.0

"""
The cables of the emulated cluster: Ethernet frames (no FCS) between a port of an emulated card
and a port of a GPU server.

- ``udp:LHOST:LPORT>PHOST:PPORT``: each frame in one UDP datagram, from the local address to the
  peer's (a cable between two processes, on one host or across a network; no privileges).
- ``raw:IFNAME``: the frames of a network interface (Linux ``AF_PACKET``, root): a veth of a
  network namespace, or a NIC of a cloud instance, with the RoCE stack of the kernel (rxe) on the
  other side.
"""

import select
import socket

ETH_P_ALL        = 0x0003
PACKET_OUTGOING  = 4

class UdpLink:
    def __init__(self, local, peer):
        self.peer = peer
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        self.sock.bind(local)
        self.sock.setblocking(False)

    def send(self, frame):
        try:
            self.sock.sendto(bytes(frame), self.peer)
        except OSError:
            pass # The peer is not there (a cable unplugged): the frame is lost.

    def recv(self):
        try:
            data, _ = self.sock.recvfrom(65536)
            return data
        except (BlockingIOError, ConnectionRefusedError):
            return None

    def wait(self, timeout):
        select.select([self.sock], [], [], timeout)

    def close(self):
        self.sock.close()

class RawLink:
    def __init__(self, ifname):
        self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)
        self.sock.bind((ifname, 0))
        self.sock.setblocking(False)

    def send(self, frame):
        self.sock.send(bytes(frame))

    def recv(self):
        while True:
            try:
                data, address = self.sock.recvfrom(65536)
            except BlockingIOError:
                return None
            if address[2] != PACKET_OUTGOING: # Not the frames this socket (or the host) sent.
                return data

    def wait(self, timeout):
        select.select([self.sock], [], [], timeout)

    def close(self):
        self.sock.close()

def _address(text):
    host, port = text.rsplit(":", 1)
    return host, int(port)

def open_link(spec):
    kind, rest = spec.split(":", 1)
    if kind == "udp":
        local, peer = rest.split(">")
        return UdpLink(_address(local), _address(peer))
    if kind == "raw":
        return RawLink(rest)
    raise ValueError(f"Unknown link {spec!r}.")
