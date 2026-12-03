"""Authenticated backup records with bounded read/write buffers."""
import base64
import hashlib
import hmac
import os
import struct
from pathlib import Path
from typing import BinaryIO

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

MAGIC = b"HINVENC2\n"
CHUNK_BYTES = 1 << 20
MAX_RECORD = 2 * CHUNK_BYTES
_NUMBER = struct.Struct(">I")


def _read_number(file: BinaryIO) -> int:
    data = file.read(_NUMBER.size)
    if len(data) != _NUMBER.size:
        raise ValueError("ساختار آرشیو رمزگذاری‌شده ناقص است.")
    return _NUMBER.unpack(data)[0]


def encrypt(source: Path, destination: Path, key_for_salt) -> None:
    salt = os.urandom(16)
    cipher = Fernet(key_for_salt(salt))
    with source.open("rb") as plain, destination.open("wb") as sealed:
        sealed.write(MAGIC + salt)
        index = 0
        while True:
            data = plain.read(CHUNK_BYTES)
            token = cipher.encrypt(_NUMBER.pack(index) + data)
            sealed.write(_NUMBER.pack(len(token)))
            sealed.write(token)
            if not data:
                break
            index += 1


def decrypt_legacy(source: Path, destination: Path, key_for_salt, work: Path) -> None:
    """Read the original single Fernet token with constant memory and authenticate before decrypting."""
    binary = work / "legacy-token"
    with source.open("rb") as encoded, binary.open("wb") as target:
        encoded.seek(len(MAGIC))
        salt = encoded.read(16)
        if len(salt) != 16:
            raise ValueError("ساختار آرشیو رمزگذاری‌شده ناقص است.")
        if (source.stat().st_size - encoded.tell()) % 4:
            raise ValueError("ساختار آرشیو رمزگذاری‌شده معتبر نیست.")
        while chunk := encoded.read(CHUNK_BYTES):
            target.write(base64.b64decode(chunk, altchars=b"-_", validate=True))

    key = base64.urlsafe_b64decode(key_for_salt(salt))
    payload_end = binary.stat().st_size - 32
    with binary.open("rb") as file:
        mac = hmac.new(key[:16], digestmod=hashlib.sha256)
        remaining = payload_end
        while remaining > 0:
            chunk = file.read(min(remaining, CHUNK_BYTES))
            mac.update(chunk)
            remaining -= len(chunk)
        if payload_end < 41 or not hmac.compare_digest(mac.digest(), file.read(32)):
            raise ValueError("گذرواژه نادرست است یا پشتیبان آسیب دیده است.")
        file.seek(0)
        header = file.read(25)
        if header[0] != 128:
            raise ValueError("نسخهٔ آرشیو معتبر نیست.")
        decryptor = Cipher(algorithms.AES(key[16:]), modes.CBC(header[9:])).decryptor()
        unpad = padding.PKCS7(128).unpadder()
        remaining = payload_end - len(header)
        with destination.open("wb") as plain:
            while remaining > 0:
                chunk = file.read(min(remaining, CHUNK_BYTES))
                plain.write(unpad.update(decryptor.update(chunk)))
                remaining -= len(chunk)
            plain.write(unpad.update(decryptor.finalize()) + unpad.finalize())


def decrypt(source: Path, destination: Path, key_for_salt, limit: int) -> None:
    with source.open("rb") as sealed, destination.open("wb") as plain:
        if sealed.read(len(MAGIC)) != MAGIC:
            raise ValueError("قالب آرشیو رمزگذاری‌شده معتبر نیست.")
        salt = sealed.read(16)
        if len(salt) != 16:
            raise ValueError("ساختار آرشیو رمزگذاری‌شده ناقص است.")
        cipher = Fernet(key_for_salt(salt))
        total = index = 0
        while True:
            size = _read_number(sealed)
            if not 0 < size <= MAX_RECORD:
                raise ValueError("اندازهٔ بخش رمزگذاری‌شده معتبر نیست.")
            token = sealed.read(size)
            try:
                payload = cipher.decrypt(token)
            except InvalidToken as exc:
                raise ValueError("گذرواژه نادرست است یا پشتیبان آسیب دیده است.") from exc
            if len(token) != size or len(payload) < _NUMBER.size or _NUMBER.unpack_from(payload)[0] != index:
                raise ValueError("ترتیب قطعه‌های آرشیو معتبر نیست.")
            data = payload[_NUMBER.size:]
            if not data:
                if sealed.read(1):
                    raise ValueError("آرشیو دادهٔ اضافه دارد.")
                break
            if len(data) > CHUNK_BYTES or total + len(data) > limit:
                raise ValueError("حجم آرشیو از حد مجاز بیشتر است.")
            plain.write(data)
            total += len(data)
            index += 1
