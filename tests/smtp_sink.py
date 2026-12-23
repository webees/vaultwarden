#!/usr/bin/env python3
"""Capture one STARTTLS alert from msmtp for the runtime test."""

import argparse
from base64 import b64encode
from email.parser import HeaderParser
from email.utils import getaddresses
from pathlib import Path
import re
import socket
import ssl
import sys


MAX_LINE_BYTES = 8 * 1024
MAX_MESSAGE_BYTES = 1024 * 1024
MAX_MESSAGE_LINES = 10_000
PLAIN_FIXTURE = b64encode(b"\0user\0secret").decode("ascii")


def _read_raw_line(reader):
    raw = reader.readline(MAX_LINE_BYTES + 1)
    if not raw:
        raise EOFError("client closed the connection")
    if len(raw) > MAX_LINE_BYTES:
        raise ValueError(f"line exceeds {MAX_LINE_BYTES} bytes")
    if not raw.endswith(b"\n"):
        raise EOFError("client sent an incomplete line")
    return raw


def _readline(reader):
    return _read_raw_line(reader).decode("utf-8", "replace").rstrip("\r\n")


def read_message(reader):
    lines = []
    total_bytes = 0
    while True:
        raw = _read_raw_line(reader)
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line == ".":
            return "\n".join(lines)
        if len(lines) >= MAX_MESSAGE_LINES:
            raise ValueError(f"message has too many lines; limit is {MAX_MESSAGE_LINES}")
        total_bytes += len(raw)
        if total_bytes > MAX_MESSAGE_BYTES:
            raise ValueError(f"message exceeds {MAX_MESSAGE_BYTES} bytes")
        lines.append(line.removeprefix("."))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1", help="listening interface (default: loopback)")
    parser.add_argument("--cert", required=True, help="PEM certificate chain")
    parser.add_argument("--key", required=True, help="PEM private key")
    parser.add_argument("--out", type=Path, required=True, help="where to write the message")
    parser.add_argument("--ready", type=Path, required=True, help="file holding the bound port")
    parser.add_argument("--port", type=int, default=0, help="0 picks a free port")
    parser.add_argument("--timeout", type=float, default=90.0)
    return parser.parse_args(argv)


def create_tls_context():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def receive_alert(reader, output, recipients, send):
    send("354 End data with <CR><LF>.<CR><LF>")
    message = read_message(reader)
    headers = HeaderParser().parsestr(message)
    subjects = headers.get_all("Subject", [])
    addresses = getaddresses(headers.get_all("To", []))
    if (
        headers.defects or len(subjects) != 1 or not subjects[0].strip()
        or {address for _, address in addresses} != recipients
        or not headers.get_payload().strip()
    ):
        send("554 Invalid alert")
        return False
    with output.open("x", encoding="utf-8") as stream:
        stream.write(message + "\n")
    send("250 OK queued")
    return True


def authenticate(line, reader, send):
    match = re.fullmatch(r"AUTH PLAIN(?: (\S+))?", line, re.I)
    if not match:
        send("530 Authentication required" if line.upper().startswith("MAIL ") else "503 Bad sequence")
        return False
    if not match[1]:
        send("334 ")
    valid = (match[1] or _readline(reader)) == PLAIN_FIXTURE
    send("235 Authentication succeeded" if valid else "535 Invalid fixture")
    return valid


def session(conn, reader, output, phase):
    def send(line):
        conn.sendall(line.encode() + b"\r\n")

    recipients = None  # MAIL opens an envelope. RSET and DATA close it.
    while True:
        try:
            line = _readline(reader)
        except (EOFError, ConnectionError, TimeoutError):
            if phase == "done":
                return
            raise
        verb = line.partition(" ")[0].upper()
        if verb == "QUIT":
            send("221 Bye")
            if phase != "done":
                raise EOFError("client left without sending a message")
            return
        if verb in ("EHLO", "HELO", "RSET"):
            recipients = None
        if verb in ("EHLO", "HELO"):
            send("250-sink")
            send("250 STARTTLS" if phase == "starttls" else "250 AUTH PLAIN")
            continue
        if verb in ("NOOP", "RSET"):
            send("250 OK")
            continue
        if phase == "starttls":
            if line.upper() == "STARTTLS":
                send("220 Ready to start TLS")
                return
            send("530 Must issue STARTTLS first")
            continue
        if phase == "auth":
            if authenticate(line, reader, send):
                phase = "mail"
            continue
        if phase == "mail" and recipients is None and re.fullmatch(r"MAIL FROM:\s*<[^<>\s]*>(?: .*)?", line, re.I):
            recipients = set()
            send("250 OK")
        elif recipients is not None and (match := re.fullmatch(r"RCPT TO:\s*<([^<>\s]+)>(?: .*)?", line, re.I)):
            recipients.add(match[1])
            send("250 OK")
        elif line.upper() == "DATA" and recipients:
            if receive_alert(reader, output, recipients, send):
                phase = "done"
            recipients = None
        else:
            send("503 Bad sequence")


def serve(server, context, output):
    with server.accept()[0] as conn:
        conn.settimeout(server.gettimeout())
        conn.sendall(b"220 sink ESMTP ready\r\n")
        with conn.makefile("rb") as reader:
            session(conn, reader, output, "starttls")
        with context.wrap_socket(conn, server_side=True) as tls, tls.makefile("rb") as reader:
            session(tls, reader, output, "auth")


def main():
    args = parse_args()
    context = create_tls_context()
    try:
        context.load_cert_chain(args.cert, args.key)
        with socket.create_server((args.bind, args.port), backlog=1) as server:
            server.settimeout(args.timeout)
            args.ready.write_text(str(server.getsockname()[1]), encoding="utf-8")
            serve(server, context, args.out)
    except (EOFError, OSError, ValueError) as exc:
        sys.exit(f"smtp sink: delivery failed ({type(exc).__name__})")
    print("smtp sink: message received")


if __name__ == "__main__":
    main()
