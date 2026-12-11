"""Version 1 of the private, newline-delimited local controller protocol."""

from contextlib import contextmanager
import json
import os
import re
import socket
import stat
import time

VERSION = 1
MAX_FRAME = 16384
IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,64}")


class ProtocolError(RuntimeError):
    pass


class Channel:
    def __init__(self, connection):
        self.connection = connection
        self.buffer = bytearray()
        self.connection.settimeout(0.1)

    def send(self, **message):
        line = json.dumps(message, separators=(",", ":")).encode()
        if len(line) > MAX_FRAME:
            raise ProtocolError("Outgoing message exceeds the frame limit.")
        self.connection.sendall(line + b"\n")

    def receive(self):
        if b"\n" not in self.buffer:
            try:
                chunk = self.connection.recv(4096)
            except TimeoutError:
                return None
            if not chunk:
                raise EOFError()
            self.buffer.extend(chunk)
            if b"\n" not in self.buffer:
                if len(self.buffer) > MAX_FRAME:
                    raise ProtocolError("Incoming message exceeds the frame limit.")
                return None
        line, _, remaining = self.buffer.partition(b"\n")
        self.buffer = remaining
        if len(line) > MAX_FRAME:
            raise ProtocolError("Incoming message exceeds the frame limit.")
        try:
            message = json.loads(line)
        except ValueError:
            raise ProtocolError("Invalid JSON frame.") from None
        if not isinstance(message, dict):
            raise ProtocolError("Expected a JSON object.")
        return message

    def handshake(self, conversation, token):
        self.send(type="hello", version=VERSION, conversation_id=conversation, token=token)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            message = self.receive()
            if message is None:
                continue
            if (type(message.get("version")) is int
                    and message == {"type": "hello_ack", "version": VERSION, "conversation_id": conversation}):
                return
            raise ProtocolError("Host did not acknowledge this conversation and protocol version.")
        raise ProtocolError("Host handshake timed out.")


@contextmanager
def connect(path, conversation, token):
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ProtocolError("A 32-byte lowercase hexadecimal handshake token is required.")
    if not path.is_absolute():
        raise ProtocolError("Socket path must be absolute.")
    parent = path.parent.lstat()
    endpoint = path.lstat()
    if (parent.st_uid != os.getuid() or not stat.S_ISDIR(parent.st_mode)
            or parent.st_mode & 0o077 or endpoint.st_uid != os.getuid()
            or not stat.S_ISSOCK(endpoint.st_mode)):
        raise ProtocolError("Socket must be owned by the user in a private directory.")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(5)
        connection.connect(str(path))
        channel = Channel(connection)
        try:
            channel.handshake(conversation, token)
        except EOFError:
            raise ProtocolError("Host disconnected during handshake.") from None
        yield channel
