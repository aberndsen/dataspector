"""Vectorized NumPy columnar decoders for high-throughput COBOL record streaming."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal

import numpy as np
import pandas as pd

from dataspector.coboller.codecs import is_ebcdic
from dataspector.coboller.constants import (
    ASCII_OVERPUNCH_NEG,
    ASCII_OVERPUNCH_POS,
    FIXED_BINARY_SIZES,
    DataCategory,
    SignMode,
    Usage,
)

# Single-byte encodings where every byte 0x00..0xFF maps to a single Unicode code point
_SINGLE_BYTE_ENCODINGS: frozenset[str] = frozenset(
    {
        "ascii",
        "latin1",
        "latin-1",
        "iso-8859-1",
        "iso8859-1",
        "cp037",
        "cp500",
        "cp1140",
        "cp1141",
        "cp1142",
        "cp1143",
        "cp1144",
        "cp1145",
        "cp1146",
        "cp1147",
        "cp1148",
        "cp1149",
        "cp1252",
        "ebcdic-cp-be",
        "ebcdic-cp-ch",
        "ebcdic-cp-us",
    }
)


@dataclass(frozen=True, slots=True)
class DecodeConfig:
    """Immutable decoding options shared across a COBOL chunk decode pass.

    Attributes
    ----------
    encoding
        Character encoding for ``USAGE DISPLAY`` items.
    float_format
        Floating-point representation for ``COMP-1``/``COMP-2`` (``'ieee'`` or ``'ibm'``).
    byteorder
        Byte order for binary fields (``'big'`` or ``'little'``).
    as_decimal
        Preserve exact precision with :class:`decimal.Decimal` for fixed-point numbers.
    convert_compressed
        Decode binary/compressed items; retain hex representation if ``False``.
    drop_converters
        Keep all items as raw decoded strings / hex without numeric casting.
    dbcs_encoding
        Character encoding for ``PIC G`` / ``DISPLAY-1`` DBCS items.
    decimal_comma
        Whether ``DECIMAL-POINT IS COMMA`` is active for numeric-edited fields.
    """

    encoding: str
    float_format: Literal["ieee", "ibm"] = "ieee"
    byteorder: Literal["big", "little"] = "big"
    as_decimal: bool = False
    convert_compressed: bool = True
    drop_converters: bool = False
    dbcs_encoding: str = "utf-16-be"
    decimal_comma: bool = False

    @property
    def ebcdic(self) -> bool:
        """Whether ``encoding`` is an EBCDIC code page."""
        return is_ebcdic(self.encoding)


@lru_cache(maxsize=32)
def _single_byte_unicode_lut(encoding: str) -> np.ndarray | None:
    """Build a 256-entry ``uint32`` Unicode codepoint LUT for single-byte *encoding*.

    Parameters
    ----------
    encoding
        Single-byte character encoding name (e.g., ``'cp500'``, ``'ascii'``).

    Returns
    -------
    numpy.ndarray or None
        1-D ``uint32`` array of length 256 mapping each byte value to its
        Unicode code point, or ``None`` if *encoding* is not a supported
        single-byte codec.
    """
    if encoding.lower().replace("_", "-") not in _SINGLE_BYTE_ENCODINGS:
        return None
    codes = np.empty(256, dtype=np.uint32)
    for b in range(256):
        ch = bytes([b]).decode(encoding, errors="replace")
        if len(ch) != 1:
            return None
        codes[b] = ord(ch)
    return codes


@lru_cache(maxsize=1)
def _ascii_overpunch_luts() -> tuple[np.ndarray, np.ndarray]:
    """Return ``(digit_lut, sign_lut)`` of length 256 for ASCII overpunch bytes.

    ``digit_lut[b]`` is ``0..9`` for valid ASCII digits/overpunches or ``-1`` otherwise.
    ``sign_lut[b]`` is ``+1`` for positive/unsigned, ``-1`` for negative overpunch, or ``0`` if invalid.

    Returns
    -------
    tuple[numpy.ndarray, numpy.ndarray]
        Pair of ``int8`` lookup tables ``(digit_lut, sign_lut)`` of length 256.
    """
    digit_lut = np.full(256, -1, dtype=np.int8)
    sign_lut = np.zeros(256, dtype=np.int8)
    for d in range(10):
        b = ord("0") + d
        digit_lut[b] = d
        sign_lut[b] = 1
    for ch, d_str in ASCII_OVERPUNCH_POS.items():
        digit_lut[ord(ch)] = int(d_str)
        sign_lut[ord(ch)] = 1
    for ch, d_str in ASCII_OVERPUNCH_NEG.items():
        digit_lut[ord(ch)] = int(d_str)
        sign_lut[ord(ch)] = -1
    return digit_lut, sign_lut


def _blank_row_mask(mat: np.ndarray, blank_bytes: tuple[int, ...]) -> np.ndarray:
    """Return a boolean mask of rows filled entirely with any single byte in *blank_bytes*.

    Parameters
    ----------
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)``.
    blank_bytes
        Byte values treated as blank/zero fill (e.g., ``(0x00, 0x40, 0x20)``).

    Returns
    -------
    numpy.ndarray
        1-D boolean array of length ``n_rows``.
    """
    mask = (mat == blank_bytes[0]).all(axis=1)
    for b in blank_bytes[1:]:
        mask |= (mat == b).all(axis=1)
    return mask


def _scale_int_array(arr: np.ndarray, exponent: int) -> np.ndarray | None:
    """Apply COBOL ``10 ** exponent`` scaling to an integer NumPy array.

    Parameters
    ----------
    arr
        Unscaled integer values decoded from raw COBOL bytes.
    exponent
        Base-10 exponent from the ``PICTURE`` clause (negative for implied
        decimal places, positive for trailing ``P`` scaling, zero for unscaled).

    Returns
    -------
    numpy.ndarray or None
        Scaled integer array (when ``exponent >= 0``), ``float64`` array
        (when ``exponent < 0``), or ``None`` if positive scaling would overflow
        ``int64`` (triggering arbitrary-precision scalar fallback).
    """
    if exponent == 0:
        return arr
    if exponent > 0:
        if exponent > 18 or arr.dtype == np.uint64:
            return None
        scale = 10**exponent
        if len(arr) > 0:
            limit = ((1 << 63) - 1) // scale
            if int(arr.min()) < -limit or int(arr.max()) > limit:
                return None
        return arr * scale
    return arr.astype(np.float64) / (10.0 ** (-exponent))


def _decode_binary_col(
    mat: np.ndarray,
    signed: bool,
    byteorder: Literal["big", "little"],
    exponent: int,
) -> np.ndarray | None:
    """Vectorized decode of 1-, 2-, 4-, or 8-byte binary integer fields.

    Parameters
    ----------
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    signed
        Whether the binary integer uses two's-complement signed representation.
    byteorder
        Byte order for binary fields (``'big'`` or ``'little'``).
    exponent
        Base-10 scaling exponent from the field's ``PICTURE`` clause.

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D numeric column, or ``None`` if the field width is not
        1, 2, 4, or 8 bytes.
    """
    width = mat.shape[1]
    if width not in (1, 2, 4, 8):
        return None
    dtype = np.dtype(f"{'>' if byteorder == 'big' else '<'}{'i' if signed else 'u'}{width}")
    vals = np.ascontiguousarray(mat).view(dtype).ravel()
    if width < 8 or signed or len(vals) == 0 or int(vals.max()) < (1 << 63):
        vals = vals.astype(np.int64, copy=False)
    return _scale_int_array(vals, exponent)


def _decode_float_col(
    mat: np.ndarray,
    byteorder: Literal["big", "little"],
) -> np.ndarray | None:
    """Vectorized decode of 4- or 8-byte IEEE 754 floating-point fields.

    Parameters
    ----------
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    byteorder
        Byte order for binary fields (``'big'`` or ``'little'``).

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D ``float64`` column, or ``None`` if the field width is not
        4 or 8 bytes.
    """
    width = mat.shape[1]
    if width not in (4, 8):
        return None
    dtype = np.dtype(f"{'>' if byteorder == 'big' else '<'}f{width}")
    return np.ascontiguousarray(mat).view(dtype).ravel().astype(np.float64, copy=False)


def _decode_comp3_col(mat: np.ndarray, exponent: int) -> np.ndarray | None:
    """Vectorized decode of ``COMP-3`` / ``PACKED-DECIMAL`` up to 9 bytes (17 digits).

    Parameters
    ----------
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    exponent
        Base-10 scaling exponent from the field's ``PICTURE`` clause.

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D numeric column, or ``None`` if the field exceeds 9 bytes or
        contains invalid BCD nibbles (triggering scalar fallback).
    """
    n_rows, n_bytes = mat.shape
    if n_bytes == 0 or n_bytes > 9:
        return None

    is_blank = _blank_row_mask(mat, (0x00, 0x40, 0x20))
    hi = (mat >> 4) & 0x0F
    lo = mat & 0x0F
    sign_nibble = lo[:, -1]

    non_blank = ~is_blank
    if non_blank.any():
        if (hi[non_blank] > 9).any() or (sign_nibble[non_blank] < 0x0A).any():
            return None
        if n_bytes > 1 and (lo[non_blank, :-1] > 9).any():
            return None

    acc = np.zeros(n_rows, dtype=np.int64)
    for col_idx in range(n_bytes - 1):
        acc = acc * 100 + hi[:, col_idx].astype(np.int64) * 10 + lo[:, col_idx].astype(np.int64)
    acc = acc * 10 + hi[:, -1].astype(np.int64)

    acc = np.where((sign_nibble == 0x0D) | (sign_nibble == 0x0B), -acc, acc)
    if is_blank.any():
        acc = np.where(is_blank, 0, acc)
    return _scale_int_array(acc, exponent)


def _decode_comp6_col(mat: np.ndarray, exponent: int) -> np.ndarray | None:
    """Vectorized decode of unsigned ``COMP-6`` packed decimal up to 9 bytes (18 digits).

    Parameters
    ----------
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    exponent
        Base-10 scaling exponent from the field's ``PICTURE`` clause.

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D numeric column, or ``None`` if the field exceeds 9 bytes or
        contains invalid BCD nibbles (triggering scalar fallback).
    """
    n_rows, n_bytes = mat.shape
    if n_bytes == 0 or n_bytes > 9:
        return None

    is_blank = _blank_row_mask(mat, (0x00, 0x40, 0x20))
    hi = (mat >> 4) & 0x0F
    lo = mat & 0x0F

    non_blank = ~is_blank
    if non_blank.any() and ((hi[non_blank] > 9).any() or (lo[non_blank] > 9).any()):
        return None

    acc = np.zeros(n_rows, dtype=np.int64)
    for col_idx in range(n_bytes):
        acc = acc * 100 + hi[:, col_idx].astype(np.int64) * 10 + lo[:, col_idx].astype(np.int64)

    if is_blank.any():
        acc = np.where(is_blank, 0, acc)
    return _scale_int_array(acc, exponent)


def _decode_ebcdic_zoned_col(
    mat: np.ndarray,
    signed: bool,
    sign_mode: SignMode,
    exponent: int,
) -> np.ndarray | None:
    """Vectorized decode of EBCDIC ``USAGE DISPLAY`` zoned decimal up to 18 bytes.

    Parameters
    ----------
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    signed
        Whether the field carries an EBCDIC overpunch sign nibble.
    sign_mode
        Sign placement mode from the ``SIGN`` clause.
    exponent
        Base-10 scaling exponent from the field's ``PICTURE`` clause.

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D numeric column, or ``None`` if the field uses separate sign,
        exceeds 18 bytes, or contains non-standard bytes (triggering scalar fallback).
    """
    n_rows, n_bytes = mat.shape
    if n_bytes == 0 or n_bytes > 18:
        return None
    if signed and sign_mode in (SignMode.LEADING_SEPARATE, SignMode.TRAILING_SEPARATE):
        return None

    is_blank = _blank_row_mask(mat, (0x00, 0x40))
    sign_idx = 0 if sign_mode is SignMode.LEADING_OVERPUNCH else n_bytes - 1

    non_blank = ~is_blank
    if non_blank.any():
        nb = mat[non_blank]
        if (nb == 0x40).any() or ((nb & 0x0F) > 9).any():
            return None
        if signed and (((nb[:, sign_idx] >> 4) & 0x0F) < 0x0A).any():
            return None

    digits = (mat & 0x0F).astype(np.int64)
    acc = np.zeros(n_rows, dtype=np.int64)
    for col_idx in range(n_bytes):
        acc = acc * 10 + digits[:, col_idx]

    if signed:
        zones = (mat[:, sign_idx] >> 4) & 0x0F
        acc = np.where((zones == 0x0D) | (zones == 0x0B), -acc, acc)
    if is_blank.any():
        acc = np.where(is_blank, 0, acc)
    return _scale_int_array(acc, exponent)


def _decode_ascii_zoned_col(
    mat: np.ndarray,
    signed: bool,
    sign_mode: SignMode,
    exponent: int,
) -> np.ndarray | None:
    """Vectorized decode of ASCII ``USAGE DISPLAY`` zoned decimal up to 18 bytes.

    Parameters
    ----------
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    signed
        Whether the field carries an ASCII overpunch sign character.
    sign_mode
        Sign placement mode from the ``SIGN`` clause.
    exponent
        Base-10 scaling exponent from the field's ``PICTURE`` clause.

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D numeric column, or ``None`` if the field uses separate sign,
        exceeds 18 bytes, or contains non-standard bytes (triggering scalar fallback).
    """
    n_rows, n_bytes = mat.shape
    if n_bytes == 0 or n_bytes > 18:
        return None
    if signed and sign_mode in (SignMode.LEADING_SEPARATE, SignMode.TRAILING_SEPARATE):
        return None

    is_blank = _blank_row_mask(mat, (0x00, 0x20))
    non_blank = ~is_blank
    if not non_blank.any():
        return _scale_int_array(np.zeros(n_rows, dtype=np.int64), exponent)

    digit_lut, sign_lut = _ascii_overpunch_luts()
    sign_idx = (0 if sign_mode is SignMode.LEADING_OVERPUNCH else n_bytes - 1) if signed else -1
    nb = mat[non_blank]

    for col_idx in range(n_bytes):
        col_b = nb[:, col_idx]
        if col_idx == sign_idx:
            if (digit_lut[col_b] < 0).any():
                return None
        elif ((col_b < 0x30) | (col_b > 0x39)).any():
            return None

    acc = np.zeros(n_rows, dtype=np.int64)
    for col_idx in range(n_bytes):
        col_digits = (
            digit_lut[mat[:, col_idx]].astype(np.int64)
            if col_idx == sign_idx
            else mat[:, col_idx].astype(np.int64) - 0x30
        )
        acc = acc * 10 + col_digits

    if signed:
        acc = np.where(sign_lut[mat[:, sign_idx]] < 0, -acc, acc)
    if is_blank.any():
        acc = np.where(is_blank, 0, acc)
    return _scale_int_array(acc, exponent)


def _decode_text_col(mat: np.ndarray, encoding: str) -> np.ndarray | None:
    """Vectorized decode of fixed-width single-byte text fields with right-strip.

    Parameters
    ----------
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    encoding
        Single-byte character encoding name (e.g., ``'cp500'``, ``'ascii'``).

    Returns
    -------
    numpy.ndarray or None
        1-D Unicode string array with trailing whitespace stripped, or ``None``
        if *encoding* does not have a single-byte LUT.
    """
    width = mat.shape[1]
    if width == 0:
        return np.full(mat.shape[0], "", dtype=object)
    lut = _single_byte_unicode_lut(encoding)
    if lut is None:
        return None
    u32 = np.ascontiguousarray(lut[mat])
    return np.char.rstrip(u32.view(f"<U{width}").ravel())


def _decode_binary_field_vectorized(
    field: Any,
    mat: np.ndarray,
    config: DecodeConfig,
) -> np.ndarray | None:
    """Dispatch a binary COBOL field to its matching vectorized NumPy decoder.

    Parameters
    ----------
    field
        Elementary COBOL item with ``field.is_binary`` equal to ``True``.
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    config
        Active chunk decoding configuration.

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D column array, or ``None`` if the field requires scalar decoding.
    """
    usage = field.usage
    if usage is Usage.COMP_3:
        return _decode_comp3_col(mat, field.exponent)
    if usage is Usage.COMP_6:
        return _decode_comp6_col(mat, field.exponent)
    if usage in (Usage.COMP, Usage.COMP_5, Usage.COMP_X) or usage in FIXED_BINARY_SIZES:
        return _decode_binary_col(mat, field.signed, config.byteorder, field.exponent)
    if (usage in (Usage.COMP_1, Usage.COMP_2) and config.float_format == "ieee") or usage in (
        Usage.FLOAT_SHORT,
        Usage.FLOAT_LONG,
    ):
        return _decode_float_col(mat, config.byteorder)
    if usage in (Usage.POINTER, Usage.PROCEDURE_POINTER, Usage.FUNCTION_POINTER):
        return _decode_binary_col(mat, False, config.byteorder, 0)
    if usage is Usage.INDEX:
        return _decode_binary_col(mat, True, config.byteorder, 0)
    return None


def _decode_display_field_vectorized(
    field: Any,
    mat: np.ndarray,
    config: DecodeConfig,
) -> np.ndarray | None:
    """Dispatch a ``USAGE DISPLAY`` COBOL field to its vectorized NumPy decoder.

    Parameters
    ----------
    field
        Non-binary elementary COBOL item.
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for one field.
    config
        Active chunk decoding configuration.

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D column array, or ``None`` if the field requires scalar decoding.
    """
    kind = field.kind
    if kind in (DataCategory.ALPHANUMERIC, DataCategory.ALPHABETIC):
        return _decode_text_col(mat, config.encoding)
    if kind in (DataCategory.INTEGER, DataCategory.DECIMAL):
        if config.ebcdic:
            return _decode_ebcdic_zoned_col(mat, field.signed, field.sign_mode, field.exponent)
        if config.encoding.lower() in ("ascii", "utf-8", "utf8", "latin-1", "latin1"):
            return _decode_ascii_zoned_col(mat, field.signed, field.sign_mode, field.exponent)
    return None


def _try_decode_field_vectorized(
    rf: Any,
    mat: np.ndarray,
    config: DecodeConfig,
) -> np.ndarray | None:
    """Attempt vectorized decoding for a single resolved COBOL field.

    Parameters
    ----------
    rf
        Resolved field layout entry containing ``field`` and ``is_redefines``.
    mat
        2-D ``uint8`` slice of shape ``(n_rows, byte_length)`` for the field.
    config
        Active chunk decoding configuration.

    Returns
    -------
    numpy.ndarray or None
        Decoded 1-D column array, or ``None`` when scalar fallback is needed.
    """
    if rf.is_redefines:
        return None
    field = rf.field
    if config.drop_converters:
        return None if field.is_binary else _decode_text_col(mat, config.encoding)
    if config.as_decimal:
        return None
    if field.is_binary:
        if not config.convert_compressed:
            return None
        return _decode_binary_field_vectorized(field, mat, config)
    return _decode_display_field_vectorized(field, mat, config)


def _decode_field_scalar(
    raw_mv: memoryview,
    n_rows: int,
    rec_len: int,
    rf: Any,
    config: DecodeConfig,
) -> list[Any]:
    """Decode one column row-by-row via :meth:`ElementaryItem.decode_bytes`.

    Used as the fallback for exotic types, ``as_decimal=True``, ``REDEFINES``
    overlays (which yield ``None`` on ``ValueError``), or malformed numeric bytes.

    Parameters
    ----------
    raw_mv
        Memory view over the contiguous raw chunk bytes.
    n_rows
        Number of fixed-length records in the chunk.
    rec_len
        Fixed byte length of each COBOL record.
    rf
        Resolved field layout entry containing ``field``, ``offset``,
        ``byte_length``, and ``is_redefines``.
    config
        Active chunk decoding configuration.

    Returns
    -------
    list[Any]
        Decoded scalar values for all *n_rows* records.
    """
    field = rf.field
    start = rf.offset
    end = rf.offset + rf.byte_length
    vals: list[Any] = []
    for r in range(n_rows):
        base = r * rec_len
        raw_slice = bytes(raw_mv[base + start : base + end])
        try:
            vals.append(
                field.decode_bytes(
                    raw_slice,
                    encoding=config.encoding,
                    float_format=config.float_format,
                    byteorder=config.byteorder,
                    as_decimal=config.as_decimal,
                    convert_compressed=config.convert_compressed,
                    drop_converters=config.drop_converters,
                    dbcs_encoding=config.dbcs_encoding,
                    decimal_comma=config.decimal_comma,
                )
            )
        except ValueError:
            if rf.is_redefines:
                vals.append(None)
            else:
                raise
    return vals


def decode_chunk_vectorized(
    chunk_bytes: bytes | bytearray | memoryview,
    n_rows: int,
    rec_len: int,
    resolved: list[Any],
    col_names: list[str],
    config: DecodeConfig,
) -> pd.DataFrame:
    """Decode *n_rows* contiguous fixed-length COBOL records into a :class:`pandas.DataFrame`.

    Uses zero-copy NumPy columnar decoding for standard COBOL types (``COMP``,
    ``COMP-1``/``COMP-2`` IEEE, ``COMP-3``, ``COMP-6``, EBCDIC/ASCII zoned
    decimals, and single-byte ``PIC X``/``PIC A`` text), seamlessly falling back
    to scalar :meth:`~dataspector.coboller.copybook.ElementaryItem.decode_bytes`
    for exotic or ``as_decimal=True`` fields.

    Parameters
    ----------
    chunk_bytes
        Contiguous raw byte buffer holding at least ``n_rows * rec_len`` bytes.
    n_rows
        Number of fixed-length records contained in *chunk_bytes*.
    rec_len
        Fixed byte length of each COBOL record.
    resolved
        Resolved field layout entries from :meth:`~dataspector.coboller.copybook.Copybook.layout`.
    col_names
        Deduplicated output column names aligned with *resolved*.
    config
        Active chunk decoding configuration.

    Returns
    -------
    pandas.DataFrame
        Decoded chunk with columns matching *col_names*.
    """
    buf = np.frombuffer(chunk_bytes, dtype=np.uint8, count=n_rows * rec_len).reshape(
        n_rows, rec_len
    )
    raw_mv: memoryview | None = None
    columns: dict[str, Any] = {}

    try:
        for col_name, rf in zip(col_names, resolved, strict=True):
            mat = buf[:, rf.offset : rf.offset + rf.byte_length]
            vec_col = _try_decode_field_vectorized(rf, mat, config)
            if vec_col is not None:
                columns[col_name] = vec_col
            else:
                if raw_mv is None:
                    raw_mv = memoryview(chunk_bytes)
                columns[col_name] = _decode_field_scalar(raw_mv, n_rows, rec_len, rf, config)
    finally:
        if raw_mv is not None:
            raw_mv.release()

    return pd.DataFrame(columns, copy=False)
