import errno
import io
import unittest
import zipfile

from civil_workspaces.types import (
    INT_BOUNDS,
    TypedRangeError,
    TypedSyntaxError,
    check_partial_write,
    convert_value,
    default_bytes_for_type,
    extract_ref_targets,
    infer_type_from_filename,
    rename_conflicts_with_authoritative_type,
    validate_and_normalize,
)


class TestCivilTypes(unittest.TestCase):
    def test_suffix_inference(self):
        self.assertEqual(infer_type_from_filename("four.i32"), "i32")
        self.assertEqual(infer_type_from_filename("samples.i32.list"), "list<i32>")
        self.assertEqual(infer_type_from_filename("tags.str.set"), "set<str>")
        self.assertEqual(infer_type_from_filename("scores.f64.dict"), "dict<f64>")
        self.assertEqual(infer_type_from_filename("meta.record"), "record")
        self.assertEqual(infer_type_from_filename("link.ref"), "ref")
        self.assertEqual(infer_type_from_filename("Todos.cwapp"), "cwapp")
        self.assertIsNone(infer_type_from_filename("hello.sh"))
        self.assertIsNone(infer_type_from_filename(".four.i32.swp"))

    def test_all_integer_bounds(self):
        for tname, (lo, hi) in INT_BOUNDS.items():
            res_lo = validate_and_normalize(tname, f"{lo}\n".encode())
            res_hi = validate_and_normalize(tname, f"{hi}\n".encode())
            self.assertEqual(res_lo.value, lo)
            self.assertEqual(res_hi.value, hi)
            with self.assertRaises(TypedRangeError) as ctx_lo:
                validate_and_normalize(tname, f"{lo - 1}\n".encode())
            self.assertEqual(ctx_lo.exception.errno_code, errno.ERANGE)
            with self.assertRaises(TypedRangeError) as ctx_hi:
                validate_and_normalize(tname, f"{hi + 1}\n".encode())
            self.assertEqual(ctx_hi.exception.errno_code, errno.ERANGE)

    def test_scalars_temporal_locators(self):
        self.assertEqual(default_bytes_for_type("bool"), b"0")
        for raw_true in (b"1", b"1\n", b"true\n", b"TRUE", b"yes", b"Y", b"on", b"t"):
            res = validate_and_normalize("bool", raw_true)
            self.assertIs(res.value, True)
            self.assertEqual(res.canonical_bytes, b"1")
        for raw_false in (b"0", b"0\n", b"false\n", b"FALSE", b"no", b"N", b"off", b"f"):
            res = validate_and_normalize("bool", raw_false)
            self.assertIs(res.value, False)
            self.assertEqual(res.canonical_bytes, b"0")
        for raw_bad in (b"maybe", b"2", b"-1", b""):
            with self.assertRaises(TypedSyntaxError):
                validate_and_normalize("bool", raw_bad)

        self.assertAlmostEqual(validate_and_normalize("f32", b"3.5\n").value, 3.5)
        with self.assertRaises(TypedRangeError):
            validate_and_normalize("f32", b"1e50\n")
        self.assertEqual(validate_and_normalize("f64", b"2.25\n").value, 2.25)
        self.assertEqual(validate_and_normalize("dec", b"123.4500\n").canonical_bytes, b"123.4500\n")

        self.assertEqual(validate_and_normalize("date", b"2026-12-05\n").canonical_bytes, b"2026-12-05\n")
        self.assertEqual(validate_and_normalize("time", b"12:34:56Z\n").canonical_bytes, b"12:34:56Z\n")
        self.assertEqual(
            validate_and_normalize("datetime", b"2026-12-05T12:34:56Z\n").canonical_bytes,
            b"2026-12-05T12:34:56Z\n",
        )
        self.assertEqual(validate_and_normalize("duration", b"PT1H30M\n").value, "PT1H30M")
        self.assertEqual(
            validate_and_normalize("uuid", b"550e8400-e29b-41d4-a716-446655440000\n").value,
            "550e8400-e29b-41d4-a716-446655440000",
        )
        self.assertEqual(
            validate_and_normalize("uri", b"ws://home/550e8400-e29b-41d4-a716-446655440000\n").value,
            "ws://home/550e8400-e29b-41d4-a716-446655440000",
        )
        self.assertEqual(validate_and_normalize("path", b"/foo/bar\n").value, "/foo/bar")
        self.assertEqual(validate_and_normalize("bytes", b"\x00\xff\x01").value, b"\x00\xff\x01")
        self.assertEqual(validate_and_normalize("str", b"hello").value, "hello")

    def test_composites_and_refs(self):
        res = validate_and_normalize("list<i32>", b"[1, 2, 3]")
        self.assertEqual(res.value, [1, 2, 3])
        with self.assertRaises(TypedRangeError):
            validate_and_normalize("list<i32>", b"[1, 999999999999]")
        with self.assertRaises(TypedSyntaxError):
            validate_and_normalize("set<i32>", b"[1, 2, 2]")
        self.assertEqual(validate_and_normalize("dict<i32>", b'{"a": 4}').value, {"a": 4})
        self.assertEqual(validate_and_normalize("record", b'{"k": "v"}').value, {"k": "v"})
        self.assertEqual(
            validate_and_normalize("ref", b"ws://home/550e8400-e29b-41d4-a716-446655440000\n").value,
            "ws://home/550e8400-e29b-41d4-a716-446655440000",
        )
        self.assertEqual(validate_and_normalize("cwapp", b"").canonical_bytes, b"{}\n")
        self.assertEqual(validate_and_normalize("cwapp", b'{"folder": "Todos"}').value, {"folder": "Todos"})
        self.assertEqual(
            extract_ref_targets("cwapp", {"folder": "ws://home/550e8400-e29b-41d4-a716-446655440000"}),
            ["ws://home/550e8400-e29b-41d4-a716-446655440000"],
        )

        # Packed binary-native ZIP .cwapp validation
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("name.str", b"Demo")
            zf.writestr("done.bool", b"1")
        zip_bytes = buf.getvalue()
        res_zip = validate_and_normalize("cwapp", zip_bytes)
        self.assertEqual(res_zip.canonical_bytes, zip_bytes)
        self.assertTrue(res_zip.value.get("packed"))

        with self.assertRaises(TypedSyntaxError):
            validate_and_normalize("cwapp", b"PK\x03\x04corrupt")

        bad_buf = io.BytesIO()
        with zipfile.ZipFile(bad_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("../escape.str", b"bad")
        with self.assertRaises(TypedSyntaxError):
            validate_and_normalize("cwapp", bad_buf.getvalue())

    def test_partial_scalar_write_fast_fail(self):
        check_partial_write("i32", b"-")
        check_partial_write("i32", b"42")
        with self.assertRaises(TypedRangeError):
            check_partial_write("i32", b"999999999999\n")
        with self.assertRaises(TypedSyntaxError):
            check_partial_write("i32", b"abc")
        with self.assertRaises(TypedRangeError):
            check_partial_write("u8", b"-1")
        for ok_bool in (b"0", b"1", b"tr", b"ye", b"of"):
            check_partial_write("bool", ok_bool)
        for bad_bool in (b"2", b"maybe"):
            with self.assertRaises(TypedSyntaxError):
                check_partial_write("bool", bad_bool)

    def test_authoritative_rename_and_explicit_convert(self):
        self.assertFalse(rename_conflicts_with_authoritative_type("i32", "count.i32"))
        self.assertFalse(rename_conflicts_with_authoritative_type("i32", "four"))
        self.assertTrue(rename_conflicts_with_authoritative_type("i32", "four.f64"))

        conv = convert_value("i32", "f64", b"4\n")
        self.assertEqual(conv.value, 4.0)
        conv_str = convert_value("i32", "str", b"4\n")
        self.assertEqual(conv_str.value, "4\n")
        self.assertEqual(convert_value("i32", "bool", b"0\n").canonical_bytes, b"0")
        self.assertEqual(convert_value("str", "bool", b"yes").canonical_bytes, b"1")


if __name__ == "__main__":
    unittest.main()
