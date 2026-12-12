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


def test_record_field_contains_handles_mismatched_dtype() -> None:
    """Searching for a string in a numeric column returns False cleanly without crashing."""
    df = pd.DataFrame({"ID": [1, 2, 3]})
    outcome = record_field_contains(df, field="ID", value="not-an-int", _last_chunk=True)
    assert_that(outcome.passed).is_false()
