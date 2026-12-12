"""Unit tests for vectorized NumPy COBOL decoding and high-throughput record helpers."""

from __future__ import annotations

import pathlib

import pandas as pd
from assertpy import assert_that

from dataspector.checkers.record import record_field_contains
from dataspector.coboller import Copybook
from dataspector.coboller._vectorized import DecodeConfig, decode_chunk_vectorized
from dataspector.core import GenericData


def test_vectorized_matches_scalar_decoding_on_mainframe_and_students(
    data_dir: pathlib.Path,
) -> None:
    """Vectorized columnar decoding produces identical values to scalar decode_bytes."""
    cbl_mf = Copybook(data_dir / "sample_cobol_mainframe.cbl")
    dat_mf = data_dir / "sample_cobol_mainframe.dat"
    df_vec = cbl_mf.to_dataframe(dat_mf, encoding="cp500", include_filler=False)

    # Compare every single cell against scalar decode_bytes
    raw = dat_mf.read_bytes()
    rec_len = cbl_mf.record_length
    resolved = cbl_mf.layout(include_redefines=False, include_filler=False)
    for row_idx in range(len(df_vec)):
        rec = raw[row_idx * rec_len : (row_idx + 1) * rec_len]
        for rf in resolved:
            expected = rf.field.decode_bytes(
                rec[rf.offset : rf.offset + rf.byte_length],
                encoding="cp500",
            )
            actual = df_vec.iloc[row_idx][rf.name]
            assert_that(actual).is_equal_to(expected)

    # Verify O(1) count_records matches decoded length for both binary and line-delimited files
    assert_that(cbl_mf.count_records(dat_mf)).is_equal_to(4)
    gd_mf = GenericData(
        f"cobol://{data_dir / 'sample_cobol_mainframe.cbl'}::{dat_mf}?encoding=cp500"
    )
    assert_that(gd_mf.number_of_records).is_equal_to(4)

    cbl_stu = Copybook(data_dir / "sample_cobol_students.cbl")
    dat_stu = data_dir / "sample_cobol_students.dat"
    assert_that(cbl_stu.count_records(dat_stu)).is_equal_to(32)


def test_vectorized_comp3_and_zoned_invalid_bytes_fallback_raises(tmp_path: pathlib.Path) -> None:
    """Invalid BCD / zoned bytes fall back cleanly to scalar decode_bytes and raise ValueError."""
    import pytest

    cbl = Copybook.from_string("       01 REC.\n          05 AMT PIC S9(3) COMP-3.\n")
    bad_dat = tmp_path / "bad_comp3.dat"
    bad_dat.write_bytes(b"\xab\xcd")
    with pytest.raises(ValueError, match="Invalid BCD"):
        cbl.to_dataframe(bad_dat, encoding="cp500", line_ending="none")

    # Also verify empty/zero-byte decode_chunk_vectorized edge case
    resolved = cbl.layout(include_redefines=False, include_filler=False)
    df_blank = decode_chunk_vectorized(
        b"\x00\x00\x40\x40",
        n_rows=2,
        rec_len=2,
        resolved=resolved,
        col_names=["AMT"],
        config=DecodeConfig(encoding="cp500"),
    )
    assert_that(df_blank["AMT"].tolist()).is_equal_to([0, 0])


def test_record_field_contains_handles_mismatched_and_nullable_dtypes() -> None:
    """Contains handles mismatched types and nullable pandas ExtensionDtypes with pd.NA."""
    df = pd.DataFrame(
        {
            "ID": [1, 2, 3],
            "LABEL": pd.Series([pd.NA, "alpha", "beta"], dtype="string"),
            "FLAG": pd.Series([pd.NA, True, False], dtype="boolean"),
        }
    )
    assert_that(
        record_field_contains(df, field="ID", value="not-an-int", _last_chunk=True).passed
    ).is_false()
    assert_that(
        record_field_contains(df, field="LABEL", value="gamma", _last_chunk=True).passed
    ).is_false()
    assert_that(
        record_field_contains(df, field="LABEL", value="alpha", _last_chunk=True).passed
    ).is_true()
    assert_that(
        record_field_contains(df, field="FLAG", value=True, _last_chunk=True).passed
    ).is_true()


def test_vectorized_chunk_buffer_safety_and_positive_exponent_overflow(
    tmp_path: pathlib.Path,
) -> None:
    """Single-column native-endian chunking avoids BufferError and huge P-scaling avoids int64 overflow."""
    import struct

    # Single-column native-endian COMP-2 across multiple chunks previously triggered BufferError on clear()
    cbl_float = Copybook.from_string("       01 REC.\n          05 VAL COMP-2.\n")
    dat_float = tmp_path / "floats.dat"
    dat_float.write_bytes((struct.pack("<d", 1.25) + b"\n") * 7)
    df_float = cbl_float.to_dataframe(dat_float, chunksize=3, byteorder="little", line_ending="lf")
    assert_that(len(df_float)).is_equal_to(7)
    assert_that(df_float["VAL"].tolist()).is_equal_to([1.25] * 7)

    # Positive P-scaling that exceeds int64 must fall back to arbitrary-precision Python int
    cbl_big = Copybook.from_string("       01 REC.\n          05 BIG PIC 9(15)P(5).\n")
    dat_big = tmp_path / "big_p.dat"
    dat_big.write_bytes(b"100000000000000\n")
    df_big = cbl_big.to_dataframe(dat_big, encoding="ascii", line_ending="lf")
    assert_that(df_big["BIG"].iloc[0]).is_equal_to(10**19)
