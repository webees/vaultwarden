#!/usr/bin/env python3
"""Capture one STARTTLS alert from msmtp for the runtime test."""

import argparse
from contextlib import ExitStack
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
    parser.add_argument(
        "--bind", default="127.0.0.1", help="interface to listen on (default: loopback)"
    )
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


def valid_alert(message, recipients):
    headers = HeaderParser().parsestr(message)
    subjects = headers.get_all("Subject", [])
    addresses = getaddresses(headers.get_all("To", []))
    return (
        not headers.defects
        and len(subjects) == 1
        and bool(subjects[0].strip())
        and {address for _, address in addresses} == recipients
        and bool(headers.get_payload().strip())
    )


def receive_alert(reader, output, recipients, send):
    send("354 End data with <CR><LF>.<CR><LF>")
    message = read_message(reader)
    if not valid_alert(message, recipients):
        send("554 Invalid alert")
        return False
    with output.open("x", encoding="utf-8") as stream:
        stream.write(message + "\n")
    send("250 OK queued")
    return True


def serve(server, context, output):
    with ExitStack() as stack:
        conn = stack.enter_context(server.accept()[0])
        conn.settimeout(server.gettimeout())
        reader = stack.enter_context(conn.makefile("rb"))

        def send(line):
            conn.sendall(line.encode() + b"\r\n")

        send("220 sink ESMTP ready")
        tls = accepted = has_sender = False
        recipients = set()
        while True:
            try:
                line = _readline(reader)
            except (EOFError, ConnectionError, TimeoutError):
                if accepted:
                    return
                raise
            verb = line.partition(" ")[0].upper()
            if verb == "QUIT":
                send("221 Bye")
                if not accepted:
                    raise EOFError("client left without sending a message")
                return
            if verb in ("EHLO", "HELO", "RSET"):
                has_sender = False
                recipients.clear()
            if verb in ("EHLO", "HELO"):
                send("250-sink")
                send("250 AUTH PLAIN" if tls else "250 STARTTLS")
            elif verb in ("NOOP", "RSET"):
                send("250 OK")
            elif line.upper() == "STARTTLS" and not tls:
                send("220 Ready to start TLS")
                reader.close()
                conn = stack.enter_context(context.wrap_socket(conn, server_side=True))
                reader = stack.enter_context(conn.makefile("rb"))
                tls = True
            elif not tls:
                send("530 Must issue STARTTLS first")
            elif accepted or verb == "STARTTLS":
                send("503 Bad sequence of commands")
            elif line.upper().startswith("AUTH PLAIN"):
                if len(line.split()) == 2:
                    send("334 ")
                    _readline(reader)
                send("235 Authentication succeeded")
            elif not has_sender and re.fullmatch(r"MAIL FROM:\s*<[^<>\s]*>(?: .*)?", line, re.I):
                has_sender = True
                send("250 OK")
            elif has_sender and (match := re.fullmatch(r"RCPT TO:\s*<([^<>\s]+)>(?: .*)?", line, re.I)):
                recipients.add(match[1])
                send("250 OK")
            elif line.upper() == "DATA" and recipients:
                accepted = receive_alert(reader, output, recipients, send)
                has_sender = False
                recipients.clear()
            else:
                send("503 Bad sequence of commands")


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
