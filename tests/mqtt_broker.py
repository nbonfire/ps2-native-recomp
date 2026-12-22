#!/usr/bin/env python3
"""A minimal MQTT 3.1.1 broker (and subscriber) for testing the runner's event publisher (runtime/src/mqtt.cpp).

Python 3 standard library only, like the rest of the repo's test tooling. It speaks just enough of the protocol
to exercise the publisher: CONNECT/CONNACK, QoS 0 PUBLISH in and out, SUBSCRIBE/SUBACK, PINGREQ/PINGRESP,
DISCONNECT. Topic filters understand the + and # wildcards. Every PUBLISH the broker receives can be recorded
as JSON lines with --dump.

  broker, recording everything (this is what the dev cycle runs the game against):
    python3 tests/mqtt_broker.py --port 18883 --dump /tmp/mqtt.jsonl
  subscriber, in another terminal:
    python3 tests/mqtt_broker.py --client 127.0.0.1:18883 --filter 'ps2/hitz2002/events'

The publisher itself is configured with PS2_MQTT_BROKER=127.0.0.1:18883 (see scripts/mqtt-events.md).
"""
import argparse
import json
import os
import selectors
import socket
import struct
import sys
import time


def encode_remaining_length(length):
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length > 0:
            byte |= 0x80
        out.append(byte)
        if length == 0:
            return bytes(out)


def publish_packet(topic, payload):
    topic_bytes = topic.encode("utf-8")
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    rest = struct.pack(">H", len(topic_bytes)) + topic_bytes + payload
    return b"\x30" + encode_remaining_length(len(rest)) + rest


def connect_packet(client_id, keepalive=60):
    rest = struct.pack(">H", 4) + b"MQTT" + bytes([4, 0x02]) + struct.pack(">H", keepalive)
    rest += struct.pack(">H", len(client_id)) + client_id.encode("utf-8")
    return b"\x10" + encode_remaining_length(len(rest)) + rest


def subscribe_packet(pid, topic_filter, qos=0):
    filt = topic_filter.encode("utf-8")
    rest = struct.pack(">H", pid) + struct.pack(">H", len(filt)) + filt + bytes([qos])
    return b"\x82" + encode_remaining_length(len(rest)) + rest


def matches(topic_filter, topic):
    f = topic_filter.split("/")
    t = topic.split("/")
    for i, part in enumerate(f):
        if part == "#":
            return True
        if i >= len(t):
            return False
        if part != "+" and part != t[i]:
            return False
    return len(f) == len(t)


class PacketStream:
    """Buffers bytes from one connection and yields whole packets: (fixed_header_byte, payload)."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += data

    def next_packet(self):
        idx = 1
        length = 0
        mult = 1
        while True:
            if idx >= len(self.buf):
                return None
            byte = self.buf[idx]
            idx += 1
            length += (byte & 0x7F) * mult
            mult *= 128
            if mult > 128 ** 3:
                raise ValueError("remaining length overflow")
            if not byte & 0x80:
                break
        if len(self.buf) < idx + length:
            return None
        header = self.buf[0]
        payload = bytes(self.buf[idx : idx + length])
        del self.buf[: idx + length]
        return header, payload


def parse_connect(payload):
    """Returns the client id; skips the rest of the variable header the way a broker must."""
    pos = 0
    (proto_len,) = struct.unpack_from(">H", payload, pos)
    pos += 2 + proto_len
    pos += 2  # protocol level + flags
    (keepalive,) = struct.unpack_from(">H", payload, pos)
    pos += 2
    flags = payload[proto_len + 2 + 1]
    if flags & 0x04:  # will retain + will topic + will message
        (n,) = struct.unpack_from(">H", payload, pos)
        pos += 2 + n
        (n,) = struct.unpack_from(">H", payload, pos)
        pos += 2 + n
    if flags & 0x80:  # user name
        (n,) = struct.unpack_from(">H", payload, pos)
        pos += 2 + n
    if flags & 0x40:  # password
        (n,) = struct.unpack_from(">H", payload, pos)
        pos += 2 + n
    (client_len,) = struct.unpack_from(">H", payload, pos)
    pos += 2
    return payload[pos : pos + client_len].decode("utf-8", "replace"), keepalive


def parse_publish(header, payload):
    qos = (header >> 1) & 3
    (topic_len,) = struct.unpack_from(">H", payload, 0)
    topic = payload[2 : 2 + topic_len].decode("utf-8", "replace")
    pos = 2 + topic_len
    if qos > 0:
        pos += 2  # packet identifier; QoS 1 is answered with a PUBACK we do not implement
    return qos, topic, payload[pos:]


class Broker:
    def __init__(self, bind, port, dump_path, verbose):
        self.sel = selectors.DefaultSelector()
        self.bind = bind
        self.port = port
        self.dump_path = dump_path
        self.verbose = verbose
        self.dump = open(dump_path, "a", encoding="utf-8") if dump_path else None
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind((bind, port))
        self.server.listen(8)
        self.sel.register(self.server, selectors.EVENT_READ, "server")
        self.streams = {}  # conn -> PacketStream
        self.subscribers = {}  # conn -> [topic filters]

    def serve(self):
        print(f"[mqtt-broker] listening on {self.bind}:{self.port}" + (f", dumping to {self.dump_path}" if self.dump_path else ""),
              flush=True)
        try:
            while True:
                for key, _ in self.sel.select():
                    if key.data == "server":
                        self.accept()
                    else:
                        self.receive(key.fileobj)
        except KeyboardInterrupt:
            pass
        finally:
            if self.dump:
                self.dump.close()

    def accept(self):
        conn, addr = self.server.accept()
        conn.setblocking(False)
        self.streams[conn] = PacketStream()
        self.subscribers[conn] = []
        self.sel.register(conn, selectors.EVENT_READ, "client")
        if self.verbose:
            print(f"[mqtt-broker] connection from {addr[0]}:{addr[1]}", flush=True)

    def receive(self, conn):
        stream = self.streams.get(conn)
        if stream is None:
            return
        try:
            data = conn.recv(65536)
        except OSError:
            data = b""
        if not data:
            self.drop(conn)
            return
        stream.feed(data)
        try:
            while True:
                packet = stream.next_packet()
                if packet is None:
                    return
                self.handle(conn, *packet)
        except (ValueError, struct.error) as e:
            if self.verbose:
                print(f"[mqtt-broker] bad packet, closing: {e}", flush=True)
            self.drop(conn)

    def handle(self, conn, header, payload):
        ptype = header >> 4
        if ptype == 1:  # CONNECT
            client_id, keepalive = parse_connect(payload)
            if self.verbose:
                print(f"[mqtt-broker] CONNECT from {client_id!r} (keepalive {keepalive}s)", flush=True)
            self.send(conn, b"\x20\x02\x00\x00")  # CONNACK, accepted
        elif ptype == 3:  # PUBLISH
            qos, topic, body = parse_publish(header, payload)
            if self.dump:
                self.dump.write(json.dumps({"t": round(time.time(), 3), "topic": topic,
                                            "payload": body.decode("utf-8", "replace")}) + "\n")
                self.dump.flush()
            if self.verbose:
                print(f"[mqtt-broker] PUBLISH {topic} {body.decode('utf-8', 'replace')}", flush=True)
            self.fanout(topic, body)
        elif ptype == 8:  # SUBSCRIBE
            (pid,) = struct.unpack_from(">H", payload, 0)
            pos = 2
            codes = []
            filters = []
            while pos < len(payload):
                (n,) = struct.unpack_from(">H", payload, pos)
                pos += 2
                filters.append(payload[pos : pos + n].decode("utf-8", "replace"))
                pos += n
                codes.append(payload[pos])
                pos += 1
            self.subscribers[conn].extend(filters)
            # SUBACK: the packet identifier (2 bytes) plus one return code per filter.
            self.send(conn, b"\x90" + encode_remaining_length(2 + len(codes)) + struct.pack(">H", pid) + bytes(codes))
        elif ptype == 12:  # PINGREQ
            self.send(conn, b"\xd0\x00")
        elif ptype == 14:  # DISCONNECT
            self.drop(conn)

    def fanout(self, topic, body):
        for conn, filters in self.subscribers.items():
            if any(matches(f, topic) for f in filters):
                self.send(conn, publish_packet(topic, body))

    def send(self, conn, data):
        try:
            conn.sendall(data)
        except OSError:
            self.drop(conn)

    def drop(self, conn):
        try:
            self.sel.unregister(conn)
        except KeyError:
            pass
        try:
            conn.close()
        except OSError:
            pass
        self.streams.pop(conn, None)
        self.subscribers.pop(conn, None)


def subscribe_client(addr, topic_filter, out_path):
    host, _, port_str = addr.rpartition(":")
    conn = socket.create_connection((host, int(port_str)), timeout=10)
    conn.settimeout(None)
    conn.sendall(connect_packet(f"ps2sub-{os.getpid()}"))
    conn.sendall(subscribe_packet(1, topic_filter))
    out = open(out_path, "a", encoding="utf-8") if out_path else sys.stdout
    stream = PacketStream()
    last_ping = time.time()
    print(f"[mqtt-broker] subscribed to {topic_filter!r} on {host}:{port_str}", flush=True)
    try:
        while True:
            if time.time() - last_ping > 30:
                conn.sendall(b"\xc0\x00")
                last_ping = time.time()
            data = conn.recv(65536)
            if not data:
                break
            stream.feed(data)
            while True:
                packet = stream.next_packet()
                if packet is None:
                    break
                header, payload = packet
                if header >> 4 == 3:
                    _, topic, body = parse_publish(header, payload)
                    line = f"{topic} {body.decode('utf-8', 'replace')}"
                    print(line, flush=True)
                    if out_path:
                        out.write(line + "\n")
                        out.flush()
    except KeyboardInterrupt:
        pass
    finally:
        if out_path:
            out.close()
        conn.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bind", default="127.0.0.1", help="broker: address to listen on (default 127.0.0.1)")
    ap.add_argument("--port", type=int, default=18883, help="broker: TCP port (default 18883)")
    ap.add_argument("--dump", metavar="FILE", help="broker: record every PUBLISH here as JSON lines")
    ap.add_argument("-v", "--verbose", action="store_true", help="broker: log connections and messages")
    ap.add_argument("--client", metavar="HOST:PORT", help="client mode: subscribe to a broker instead of serving one")
    ap.add_argument("--filter", default="#", help="client mode: topic filter (default #)")
    ap.add_argument("--out", metavar="FILE", help="client mode: also write the messages here")
    args = ap.parse_args()
    if args.client:
        subscribe_client(args.client, args.filter, args.out)
    else:
        Broker(args.bind, args.port, args.dump, args.verbose).serve()
    return 0


if __name__ == "__main__":
    sys.exit(main())