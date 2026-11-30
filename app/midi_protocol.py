"""VEXT's 7-bit-safe MIDI commands and navigation ticks."""
import json
import re

PREFIX = b'\xf0\x7dVEXT\x01'
TICK_PREFIX = b'\xf0\x7dVEXT\x02'
_REQUEST_ID = re.compile(r'[0-9a-f]{32}\Z')


def command(request_id: str, payload=None) -> bytes:
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise ValueError('Invalid VEXT MIDI request ID.')
    body = json.dumps(payload, ensure_ascii=True, separators=(',', ':')).encode('ascii') if payload is not None else b''
    message = PREFIX + request_id.encode('ascii') + body + b'\xf7'
    if len(message) > 60000:
        raise ValueError('FL request is too large for MIDI.')
    return message


def tick(request_id):
    command(request_id)
    return TICK_PREFIX + request_id.encode('ascii') + b'\xf7'


def request_id(message: bytes) -> str | None:
    if len(message) < 40 or message[:7] not in (PREFIX, TICK_PREFIX) or message[-1:] != b'\xf7':
        return None
    if any(value > 127 for value in message[1:-1]):
        return None
    try:
        value = message[7:39].decode('ascii')
    except UnicodeDecodeError:
        return None
    return value if _REQUEST_ID.fullmatch(value) else None
