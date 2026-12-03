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
  network namespace, with the RoCE stack of the kernel (rxe) on the other side.
- ``eni:IFNAME``: as ``raw``, the card's port taking the MAC and IPv4 of the interface (a network
  interface of a cloud instance, whose network drops frames from any other address). RoCE frames
  to the interface go in with the card's address, and the card's frames go out with the
  interface's: addresses, IP checksum and ICRC rewritten. Other frames stay with the host (ARP:
  the kernel answers for the interface). The host must not answer the RoCE port itself: drop
  UDP 4791 in its firewall (the frames still reach this socket).
"""

import fcntl
import select
import socket
import struct

from exiom.roce import roce_icrc, ROCE_PORT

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

def _checksum(header):
    total = sum(int.from_bytes(header[i:i + 2], "big") for i in range(0, len(header), 2))
    while total >> 16:
        total = (total & 0xffff) + (total >> 16)
    return (~total) & 0xffff

def interface_identity(ifname):
    """(MAC, IPv4) of a network interface, as integers."""
    mac = int(open(f"/sys/class/net/{ifname}/address").read().strip().replace(":", ""), 16)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        info = fcntl.ioctl(s.fileno(), 0x8915, struct.pack("256s", ifname.encode()[:15])) # SIOCGIFADDR
    finally:
        s.close()
    return mac, int.from_bytes(info[20:24], "big")

def rewrite_roce(frame, src=None, dst=None):
    """A RoCEv2 frame (IPv4) with its source and/or destination (MAC, IPv4) replaced, IP checksum
    and ICRC computed again, UDP checksum 0; None when the frame is not RoCEv2 over IPv4."""
    f = bytearray(frame)
    if len(f) < 58 or f[12:14] != b"\x08\x00" or (f[14] >> 4) != 4 or f[23] != 17:
        return None
    ihl = 4*(f[14] & 0xf)
    udp = 14 + ihl
    if int.from_bytes(f[udp + 2:udp + 4], "big") != ROCE_PORT:
        return None
    end = 14 + int.from_bytes(f[16:18], "big")
    del f[end:] # Ethernet padding.
    if src is not None:
        f[6:12]  = src[0].to_bytes(6, "big")
        f[26:30] = src[1].to_bytes(4, "big")
    if dst is not None:
        f[0:6]   = dst[0].to_bytes(6, "big")
        f[30:34] = dst[1].to_bytes(4, "big")
    f[24:26] = bytes(2)
    f[24:26] = _checksum(bytes(f[14:udp])).to_bytes(2, "big")
    f[udp + 6:udp + 8] = bytes(2)
    f[-4:] = bytes(roce_icrc(list(f[:-4])))
    return bytes(f)

class IdentityLink:
    """``RawLink`` for a card port taking the address of its interface (see ``eni:``)."""
    def __init__(self, ifname, card):
        self.raw  = RawLink(ifname)
        self.own  = interface_identity(ifname)
        self.card = card # (MAC, IPv4) of the card, set by the emulator.

    def send(self, frame):
        f = rewrite_roce(frame, src=self.own)
        if f is not None:
            self.raw.send(f)

    def recv(self):
        while True:
            f = self.raw.recv()
            if f is None:
                return None
            if int.from_bytes(f[0:6], "big") != self.own[0] or len(f) < 34 or \
               int.from_bytes(f[30:34], "big") != self.own[1]:
                continue
            f = rewrite_roce(f, dst=self.card)
            if f is not None:
                return f

    def wait(self, timeout):
        self.raw.wait(timeout)

    def close(self):
        self.raw.close()

def _address(text):
    host, port = text.rsplit(":", 1)
    return host, int(port)

def open_link(spec, card=None):
    kind, rest = spec.split(":", 1)
    if kind == "udp":
        local, peer = rest.split(">")
        return UdpLink(_address(local), _address(peer))
    if kind == "raw":
        return RawLink(rest)
    if kind == "eni":
        return IdentityLink(rest, card)
    raise ValueError(f"Unknown link {spec!r}.")
