"""Cryptography of the BYD protocol.

Requests carry two nested layers:

1. an *inner* JSON payload, AES-CBC encrypted with a key derived from the
   password (login) or from the session token (everything else);
2. an *outer* signed JSON envelope, encoded with the table based ("white-box")
   AES of the official app, known as the Bangcle envelope.

MD5, SHA-1 and the all-zero IV are imposed by BYD's servers and are weak by
today's standards. They are used here for interoperability only: nothing in
this integration relies on them for confidentiality, which comes from TLS with
strict certificate validation.

The Bangcle part is adapted from pyBYD (MIT, (c) 2026 Joel Kåberg), see NOTICE.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, NamedTuple

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .exceptions import BydCryptoError

_ZERO_IV: Final = bytes(16)
_BLOCK: Final = 16

# --------------------------------------------------------------------------
# Hashes, checksums and signatures
# --------------------------------------------------------------------------


def md5_hex(value: str) -> str:
    """Return the MD5 of *value* in upper case hex."""
    return hashlib.md5(value.encode(), usedforsecurity=False).hexdigest().upper()


def login_key(password: str) -> str:
    """Return the AES key of the login payload."""
    return md5_hex(md5_hex(password))


def pin_hash(pin: str) -> str:
    """Return the control PIN in the form the cloud expects."""
    return md5_hex(pin)


def secrets_equal(left: str, right: str) -> bool:
    """Compare two secrets in constant time."""
    return hmac.compare_digest(left.encode(), right.encode())


def _sha1_mixed(value: str) -> str:
    """SHA-1 in hex with alternating case and the zeros at even indexes dropped."""
    digest = hashlib.sha1(value.encode(), usedforsecurity=False).digest()
    mixed = "".join(
        f"{byte:02X}" if index % 2 == 0 else f"{byte:02x}" for index, byte in enumerate(digest)
    )
    return "".join(char for index, char in enumerate(mixed) if char != "0" or index % 2)


def sign_fields(fields: Mapping[str, Any], key: str) -> str:
    """Return the request signature over *fields*."""
    joined = "&".join(
        f"{name}={'null' if fields[name] is None else fields[name]}" for name in sorted(fields)
    )
    return _sha1_mixed(f"{joined}&password={key}")


def compute_checkcode(payload: Mapping[str, Any]) -> str:
    """Return the checksum of the outer envelope."""
    text = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    digest = hashlib.md5(text.encode(), usedforsecurity=False).hexdigest()
    return digest[24:32] + digest[8:16] + digest[16:24] + digest[0:8]


# --------------------------------------------------------------------------
# Inner payload: AES-CBC, PKCS#7, hex
# --------------------------------------------------------------------------


def aes_encrypt_hex(plaintext: str, key_hex: str) -> str:
    """Encrypt *plaintext* and return upper case hex."""
    try:
        padder = padding.PKCS7(128).padder()
        padded = padder.update(plaintext.encode()) + padder.finalize()
        encryptor = Cipher(algorithms.AES(bytes.fromhex(key_hex)), modes.CBC(_ZERO_IV)).encryptor()
        return (encryptor.update(padded) + encryptor.finalize()).hex().upper()
    except ValueError as exc:
        raise BydCryptoError("AES encryption failed") from exc


def aes_decrypt_hex(cipher_hex: str, key_hex: str) -> str:
    """Decrypt hex ciphertext and return the text."""
    try:
        data = bytes.fromhex(cipher_hex)
        decryptor = Cipher(algorithms.AES(bytes.fromhex(key_hex)), modes.CBC(_ZERO_IV)).decryptor()
        padded = decryptor.update(data) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        return (unpadder.update(padded) + unpadder.finalize()).decode()
    except ValueError as exc:  # UnicodeDecodeError is a ValueError too
        raise BydCryptoError("AES decryption failed") from exc


# --------------------------------------------------------------------------
# Outer payload: Bangcle envelope
# --------------------------------------------------------------------------
#
# In the original white-box cipher every output byte of a round comes from four
# table bytes combined through three chained 256-entry "XOR" pages per nibble.
# Each page is a plain XOR of its inputs under fixed nibble permutations, so the
# permutations can be folded into the round tables once, after which a round is
# four look-ups XORed together. That is about a hundred times faster in Python.
# _fold() verifies the XOR structure of every page and refuses the file if a
# single entry does not fit.

_TABLES_PATH: Final = Path(__file__).with_name("bangcle_tables.bin")
_TABLES_SHA256: Final = "5d7577f6298441a393898a6283b043495f3918f80d86c41191d9cf48a1c99a1f"
_HEADER: Final = 72
_WORD_PAGE: Final = 1024
_XOR_PAGE: Final = 256
_XOR_PAGES_PER_ROUND: Final = 96
_ROUNDS: Final = 9

_LOW_NIBBLE: Final = bytes(value & 15 for value in range(256))
_IDENTITY: Final = bytes(range(256))
_XOR_WITH: Final = [bytes(value ^ v for value in range(256)) for v in range(16)]

_Lookup = tuple[int, bytes]
_Layer = tuple[tuple[_Lookup, ...], ...]
_StateTables = tuple[list[int], ...]


class _RawTables(NamedTuple):
    inv_round: bytes
    inv_xor: bytes
    inv_first: bytes
    round: bytes
    xor: bytes
    final: bytes
    perm_decrypt: bytes
    perm_encrypt: bytes


class _FoldedTables(NamedTuple):
    encrypt_rounds: tuple[_StateTables, ...]
    encrypt_last: _StateTables
    decrypt_rounds: tuple[_Layer, ...]
    decrypt_last: tuple[_Lookup, ...]


def _read_tables(raw: bytes) -> _RawTables:
    """Split the table file, after checking that it is the expected one."""
    if hashlib.sha256(raw).hexdigest() != _TABLES_SHA256:
        raise BydCryptoError("bangcle_tables.bin is corrupt; reinstall the integration")
    tables = []
    for index in range(8, _HEADER, 8):
        offset = int.from_bytes(raw[index : index + 4], "little")
        length = int.from_bytes(raw[index + 4 : index + 8], "little")
        tables.append(raw[offset : offset + length])
    return _RawTables(*tables)


def _byte_map(low: bytes, high: bytes) -> bytes:
    """Combine two nibble maps into a map of whole bytes."""
    return bytes(hi << 4 | lo for hi in high for lo in low)


def _invert(values: bytes) -> bytes:
    """Invert a permutation of the sixteen nibbles."""
    if len(set(values)) != 16:
        raise BydCryptoError("Unexpected Bangcle table structure")
    inverse = bytearray(16)
    for index, value in enumerate(values):
        inverse[value] = index
    return bytes(inverse)


def _coordinates(page: bytes) -> bytes:
    """Renumber the outputs of *page* so that the page becomes a plain XOR."""
    left = _invert(page[:16])
    right = _invert(page[::16])
    values = [page[0]]
    seen = {page[0]}
    for fresh in range(16):
        if fresh in seen:
            continue
        for value in values[:]:
            translated = page[left[value] + 16 * right[fresh]]
            if translated in seen:
                raise BydCryptoError("Unexpected Bangcle table structure")
            seen.add(translated)
            values.append(translated)
        if len(values) == 16:
            break
    return _invert(bytes(values))


def _split_page(page: bytes, decode: bytes) -> tuple[bytes, bytes]:
    """Write *page* as ``decode[out] == left[a] ^ right[b]``, checking every entry."""
    decoded = page.translate(decode * 16)
    left = decoded[:16]
    right = decoded[::16].translate(_XOR_WITH[left[0]])
    if decoded != b"".join(left.translate(_XOR_WITH[value]) for value in right):
        raise BydCryptoError("Unexpected Bangcle table structure")
    return left, right


def _split_chain(pages: list[bytes]) -> tuple[tuple[bytes, ...], bytes]:
    """Return the four operand maps of a chain and the inverse of its decoding."""
    page0, page1, page2 = (page.translate(_LOW_NIBBLE) for page in pages)
    decode = _coordinates(page2)
    carry, fourth = _split_page(page2, decode)
    carry, third = _split_page(page1, carry)
    first, second = _split_page(page0, carry)
    return (first, second, third, fourth), _invert(decode)


def _fold(
    rounds: range,
    words: bytes,
    xor: bytes,
    last: bytes,
    perm: bytes,
    last_shifts: tuple[int, int, int, int],
) -> tuple[tuple[_Layer, ...], tuple[_Lookup, ...]]:
    """Fold the XOR pages of one direction into its round tables."""
    shifts = [perm[operand * 2] & 3 for operand in range(4)]
    restore = [_IDENTITY] * 16
    folded: list[_Layer] = []

    for rnd in rounds:
        words_base = rnd * 16 * _WORD_PAGE
        xor_base = rnd * _XOR_PAGES_PER_ROUND * _XOR_PAGE
        previous, restore = restore, [_IDENTITY] * 16
        layer: list[tuple[_Lookup, ...]] = []
        for row in range(4):
            for col in range(4):
                first = xor_base + (row * 24 + col * 6) * _XOR_PAGE
                pages = [
                    xor[first + step * _XOR_PAGE : first + (step + 1) * _XOR_PAGE]
                    for step in range(6)
                ]
                low_maps, low_restore = _split_chain(pages[0::2])
                high_maps, high_restore = _split_chain(pages[1::2])
                restore[4 * row + col] = _byte_map(low_restore, high_restore)
                lookups: list[_Lookup] = []
                for operand in range(4):
                    position = 4 * ((row + shifts[operand]) & 3) + operand
                    start = words_base + position * _WORD_PAGE
                    column = words[start + col : start + _WORD_PAGE : 4]
                    column = column.translate(_byte_map(low_maps[operand], high_maps[operand]))
                    lookups.append((position, previous[position].translate(column)))
                layer.append(tuple(lookups))
        folded.append(tuple(layer))

    last_layer: list[_Lookup] = []
    for target in range(16):
        row, col = divmod(target, 4)
        position = 4 * ((row + last_shifts[col]) & 3) + col
        page = last[position * 256 : (position + 1) * 256]
        last_layer.append((position, restore[position].translate(page)))
    return tuple(folded), tuple(last_layer)


def _state_tables(layer: _Layer) -> _StateTables:
    """Merge the look-ups of a layer into one integer table per state byte."""
    tables = [[0] * 256 for _ in range(16)]
    for target, lookups in enumerate(layer):
        shift = 8 * target
        for position, table in lookups:
            tables[position] = [
                merged | value << shift
                for merged, value in zip(tables[position], table, strict=True)
            ]
    return tuple(tables)


def _build_tables() -> _FoldedTables:
    raw = _read_tables(_TABLES_PATH.read_bytes())
    enc_rounds, enc_last = _fold(
        range(_ROUNDS), raw.round, raw.xor, raw.final, raw.perm_encrypt, (0, 1, 2, 3)
    )
    dec_rounds, dec_last = _fold(
        range(_ROUNDS, 0, -1),
        raw.inv_round,
        raw.inv_xor,
        raw.inv_first,
        raw.perm_decrypt,
        (0, 3, 2, 1),
    )
    return _FoldedTables(
        tuple(_state_tables(layer) for layer in enc_rounds),
        _state_tables(tuple((lookup,) for lookup in enc_last)),
        dec_rounds,
        dec_last,
    )


class BangcleCodec:
    """Encode and decode the outer envelope."""

    def __init__(self) -> None:
        """Create a codec; the tables are loaded by :meth:`load`."""
        self._tables: _FoldedTables | None = None

    def load(self) -> None:
        """Load the tables. Reads a file, so call it from an executor."""
        if self._tables is None:
            self._tables = _build_tables()

    @property
    def tables(self) -> _FoldedTables:
        """Return the loaded tables."""
        if self._tables is None:
            raise BydCryptoError("The codec tables are not loaded")
        return self._tables

    def encode(self, plaintext: str) -> str:
        """Encode text as ``F`` + base64."""
        data = plaintext.encode()
        pad = _BLOCK - len(data) % _BLOCK
        data += bytes([pad]) * pad

        tables = self.tables
        result = bytearray()
        previous = 0
        for offset in range(0, len(data), _BLOCK):
            block = int.from_bytes(data[offset : offset + _BLOCK], "little")
            state = (block ^ previous).to_bytes(_BLOCK, "little")
            for layer in tables.encrypt_rounds:
                value = 0
                for table, byte in zip(layer, state, strict=True):
                    value ^= table[byte]
                state = value.to_bytes(_BLOCK, "little")
            previous = 0
            for table, byte in zip(tables.encrypt_last, state, strict=True):
                previous ^= table[byte]
            result += previous.to_bytes(_BLOCK, "little")
        return "F" + base64.b64encode(result).decode("ascii")

    def decode(self, envelope: str) -> str:
        """Decode an envelope back to text."""
        cleaned = "".join(envelope.split()).replace("-", "+").replace("_", "/")
        if not cleaned.startswith("F"):
            raise BydCryptoError("Unexpected envelope format")
        cleaned = cleaned[1:].rstrip("=")
        try:
            data = base64.b64decode(cleaned + "=" * (-len(cleaned) % 4), validate=True)
        except binascii.Error as exc:
            raise BydCryptoError("The envelope is not valid base64") from exc
        if not data or len(data) % _BLOCK:
            raise BydCryptoError("The envelope has an invalid length")

        # One column per state byte: a look-up then covers all blocks at once.
        tables = self.tables
        count = len(data) // _BLOCK
        columns = [data[position::_BLOCK] for position in range(_BLOCK)]
        for layer in tables.decrypt_rounds:
            following: list[bytes] = []
            for lookups in layer:
                value = 0
                for position, table in lookups:
                    value ^= int.from_bytes(columns[position].translate(table), "little")
                following.append(value.to_bytes(count, "little"))
            columns = following
        decrypted = bytearray(len(data))
        for target, (position, table) in enumerate(tables.decrypt_last):
            decrypted[target::_BLOCK] = columns[position].translate(table)
        chained = int.from_bytes(decrypted, "little") ^ int.from_bytes(
            _ZERO_IV + data[:-_BLOCK], "little"
        )
        plain = chained.to_bytes(len(data), "little")

        pad = plain[-1]
        if 0 < pad <= _BLOCK and plain.endswith(bytes([pad]) * pad):
            plain = plain[:-pad]
        try:
            return plain.decode()
        except UnicodeDecodeError as exc:
            raise BydCryptoError("The envelope did not decode to text") from exc
