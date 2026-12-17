"""Lossless encoding for new HTTP response bodies. Existing TEXT stays readable."""
import sqlite3
import zlib

HEADER = b"WXZ1\x00"


def pack_body(value):
    if not isinstance(value, str) or len(value) < 512:
        return value
    raw = value.encode("utf-8")
    compressed = HEADER + zlib.compress(raw, 3)
    if len(compressed) >= len(raw):
        return value
    return compressed


def unpack_body(value):
    if isinstance(value, bytes) and value.startswith(HEADER):
        return zlib.decompress(value[len(HEADER):]).decode("utf-8")
    return value


def weather_row(cursor, values):
    if any(isinstance(v, bytes) for v in values):
        values = tuple(unpack_body(v) for v in values)
    return sqlite3.Row(cursor, values)
