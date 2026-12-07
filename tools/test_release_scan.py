"""Behavior tests for the standard-library publication scanner."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

import release_scan


def png_chunk(kind, payload):
    return (len(payload).to_bytes(4, "big") + kind + payload
            + zlib.crc32(kind + payload).to_bytes(4, "big"))


def complete_png(*metadata):
    # A complete 1x1, 8-bit greyscale PNG, including a real image stream.
    header = b"\0\0\0\1\0\0\0\1\x08\0\0\0\0"
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header)
            + b"".join(metadata) + png_chunk(b"IDAT", zlib.compress(b"\0\0"))
            + png_chunk(b"IEND", b""))


def international_text(text, *, compressed=False, language=b"", translated=b""):
    payload = zlib.compress(text) if compressed else text
    return (b"Comment\0" + bytes([int(compressed), 0]) + language + b"\0"
            + translated + b"\0" + payload)


class PublicationScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="publication-scan-")
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def put(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else data.encode())

    def categories(self):
        return {f.category for f in release_scan.scan(self.root)}

    def test_blocks_runtime_files_even_when_no_secret_is_present(self):
        cases = {".env": "environment-file", ".env.local": "environment-file", "backup.sqlite3": "database-file", "app.db-wal": "database-file", "debug.log": "log-file", "request.jsonl": "log-file", "id_rsa": "private-key-file", "bundle.p12": "private-key-file"}
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.put(name, "synthetic fixture")
                self.assertIn(expected, self.categories())
                (self.root/name).unlink()

    def test_blocks_real_format_credentials_without_printing_them(self):
        tokens = ["gh" + "p_" + "A9b3C7d1E5f0"*3, "github_" + "pat_" + "A1b2C3d4_"*10, "s" + "k-" + "A9b3C7d1E5f0"*4, "AK" + "IA" + "A1B2C3D4E5F6G7H8"]
        self.put("source.py", "\n".join(tokens))
        found = release_scan.scan(self.root)
        self.assertEqual({f.category for f in found}, {"github-token", "provider-token", "aws-access-key"})
        output = json.dumps([f.as_dict() for f in found])
        for token in tokens:
            self.assertTrue(token not in output, "matching credential must not be emitted")

    def test_private_key_material_is_detected_inside_binary(self):
        header = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"
        self.put("picture.png", b"\x89PNG\r\n\x1a\n" + header.encode() + b"\x00")
        self.assertIn("private-key-content", self.categories())

    def test_compressed_png_text_metadata_is_scanned(self):
        token = ("gh" + "p_" + "B7c8D9e0" * 5).encode()
        payload = b"Comment\0\0" + zlib.compress(token)
        self.put("picture.png", complete_png(png_chunk(b"zTXt", payload)))
        self.assertIn("github-token", self.categories())

    def test_generic_private_paths_cover_slash_escaped_msys_and_unc(self):
        paths = [
            "D:" + "/Users/" + "demo-user/work/secrets",
            "D:" + "\\Users\\" + "sample-user\\work\\secrets",
            "D:" + "\\\\Users\\\\" + "example-user\\\\work\\\\secrets",
            "/d/" + "Users/" + "demo-user/work/secrets",
            "\\\\" + "demo-host\\Users\\" + "sample-user\\work\\secrets",
            "D:" + "/AI/" + "demo-project/secrets",
            "D:" + "\\AI\\" + "sample-project\\secrets",
            "/d/" + "AI/" + "demo-project/secrets",
            "/home/" + "demo-user/work/secrets",
        ]
        for index, path in enumerate(paths):
            with self.subTest(case=index):
                self.put("source.py", path)
                found = release_scan.scan(self.root)
                self.assertIn("private-host-path", {f.category for f in found})
                output = json.dumps([f.as_dict() for f in found])
                self.assertTrue(path not in output, "matching path must not be emitted")

    def test_generic_path_detection_accepts_arbitrary_synthetic_usernames(self):
        for index, name in enumerate(("a", "demo-user", "sample_user.42")):
            with self.subTest(case=index):
                self.put("source.py", "D:" + "/Users/" + name + "/notes")
                self.assertIn("private-host-path", self.categories())

    def test_private_ip_and_nonexample_email_are_detected(self):
        self.put("config.py", "host='10." + "25.34.56'\nmail='real.person@" + "company.invalid'")
        self.assertTrue({"private-ipv4", "email"} <= self.categories())

    def test_safe_examples_code_and_test_fixtures_pass(self):
        self.put(".env.example", "OPENAI_API_KEY=\nGITHUB_TOKEN=\n")
        self.put("app.py", "base='http://127.0.0.1:8010'\nroot=r'X:\\example-data\\project'\nunc=r'\\\\fileserver.example.test\\share'\nmail='maintainer@example.test'\nip='192.0.2.10'\n")
        self.put("backend/tests/fixtures/demo.jsonl", '{"sample": true}\n')
        self.put("paths.txt", "X:" + "/Workspace/" + "project\nD:" + "/Workspace/" + "demo-app\n/home/x\n")
        self.assertEqual(release_scan.scan(self.root), [])

    def test_symlink_is_rejected_without_following_it(self):
        try:
            (self.root/"link").symlink_to(Path(self.tmp.name).parent, target_is_directory=True)
        except OSError:
            self.skipTest("symlink creation unavailable to current user")
        self.assertIn("link-or-junction", self.categories())

    def test_cli_red_and_green_exit_codes_and_redacted_output(self):
        program = str(Path(release_scan.__file__))
        safe = subprocess.run([sys.executable, program, "--root", str(self.root), "--json"], capture_output=True, text=True)
        self.assertEqual(safe.returncode, 0, safe.stderr)
        secret = "gh" + "p_" + "N8m4K2j6"*5
        self.put("secret.py", secret)
        blocked = subprocess.run([sys.executable, program, "--root", str(self.root), "--json"], capture_output=True, text=True)
        self.assertEqual(blocked.returncode, 1, blocked.stderr)
        self.assertTrue(secret not in blocked.stdout + blocked.stderr, "matching credential must not be emitted")
        self.assertEqual(json.loads(blocked.stdout)["findings"][0]["category"], "github-token")

    def test_png_text_formats_language_fields_and_no_echo(self):
        token = ("gh" + "p_" + "A1b2C3d4" * 5).encode()
        cases = [(b"tEXt", b"Comment\0" + token),
                 (b"zTXt", b"Comment\0\0" + zlib.compress(token))]
        for compressed in (False, True):
            for language, translated in ((b"", b""), (b"en-US", "说明".encode())):
                cases.append((b"iTXt", international_text(token, compressed=compressed,
                                                         language=language, translated=translated)))
        for index, (kind, payload) in enumerate(cases):
            with self.subTest(case=index):
                self.put("metadata.png", complete_png(png_chunk(kind, payload)))
                found = release_scan.scan(self.root)
                self.assertEqual({f.category for f in found}, {"github-token"})
                self.assertTrue(token.decode() not in json.dumps([f.as_dict() for f in found]),
                                "metadata text must not be emitted")

    def test_png_keyword_translation_and_unicode_text_are_scanned(self):
        address = b"reader@" + b"company.invalid"
        cases = [(b"tEXt", address + b"\0safe"),
                 (b"zTXt", address + b"\0\0" + zlib.compress(b"safe")),
                 (b"iTXt", international_text(b"safe", translated=address)),
                 (b"iTXt", international_text("演示 ".encode() + address))]
        for index, (kind, payload) in enumerate(cases):
            with self.subTest(case=index):
                self.put("metadata.png", complete_png(png_chunk(kind, payload)))
                self.assertIn("email", self.categories())

    def test_safe_complete_png_with_each_text_format_passes(self):
        self.put("safe.png", complete_png(
            png_chunk(b"tEXt", b"Comment\0caf\xe9"),
            png_chunk(b"zTXt", b"Comment\0\0" + zlib.compress(b"demo")),
            png_chunk(b"iTXt", international_text("示例".encode(), language=b"zh-CN"))))
        self.assertEqual(release_scan.scan(self.root), [])

    def test_malformed_png_text_never_silently_passes(self):
        cases = [
            (b"tEXt", b"no-separator"), (b"tEXt", b"\0text"),
            (b"tEXt", b"a" * 80 + b"\0text"), (b"tEXt", b"bad  key\0text"),
            (b"tEXt", b"Comment\0bad\0text"),
            (b"zTXt", b"Comment\0"), (b"zTXt", b"Comment\0\1bad"),
            (b"zTXt", b"Comment\0\0not-zlib"),
            (b"zTXt", b"Comment\0\0" + zlib.compress(b"demo")[:-1]),
            (b"zTXt", b"Comment\0\0" + zlib.compress(b"demo") + b"trailing"),
            (b"zTXt", b"Comment\0\0" + zlib.compress(b"a") + zlib.compress(b"b")),
            (b"iTXt", b"Comment\0"), (b"iTXt", b"Comment\0\2\0\0\0text"),
            (b"iTXt", b"Comment\0\0\1\0\0text"),
            (b"iTXt", b"Comment\0\1\0en-US\0missing-separator"),
            (b"iTXt", international_text(b"\xff")),
            (b"iTXt", international_text(b"safe", language=b"\xff")),
            (b"iTXt", international_text(b"safe", language=b"en_US")),
            (b"iTXt", international_text(b"safe", translated=b"\xff")),
            (b"iTXt", international_text(b"bad\0text")),
            (b"iTXt", b"Comment\0\1\0\0\0broken"),
        ]
        for index, (kind, payload) in enumerate(cases):
            with self.subTest(case=index):
                self.put("bad.png", complete_png(png_chunk(kind, payload)))
                self.assertIn("invalid-png-metadata", self.categories())

    def test_png_crc_structure_truncation_and_trailing_bytes_fail_closed(self):
        valid = complete_png(png_chunk(b"tEXt", b"Comment\0demo"))
        bad_crc = bytearray(valid)
        bad_crc[29] ^= 1  # IHDR CRC, not a text payload.
        cases = [b"", b"not-png", bytes(bad_crc), valid[:-1], valid[:-12],
                 valid + b"tail", b"\x89PNG\r\n\x1a\n" + png_chunk(b"IEND", b""),
                 valid[:8] + png_chunk(b"tEXt", b"Comment\0demo") + valid[8:],
                 valid[:8] + b"\x7f\xff\xff\xfftEXt", valid[:8] + png_chunk(b"1234", b"")]
        for index, data in enumerate(cases):
            with self.subTest(case=index):
                self.put("bad.png", data)
                self.assertIn("invalid-png-metadata", self.categories())

    def test_png_decompression_and_input_limits_fail_closed(self):
        for kind, payload in (
            (b"zTXt", b"Comment\0\0" + zlib.compress(b"x" * 257)),
            (b"iTXt", international_text(b"x" * 257, compressed=True)),
            (b"iTXt", international_text(b"x" * 257)),
        ):
            with self.subTest(kind=kind):
                self.put("limit.png", complete_png(png_chunk(kind, payload)))
                with patch.object(release_scan, "MAX_TEXT_OUTPUT_BYTES", 256):
                    self.assertIn("invalid-png-metadata", self.categories())
        self.put("limit.png", complete_png(png_chunk(b"tEXt", b"Comment\0" + b"x" * 80)))
        for constant, limit in (("MAX_TEXT_INPUT_BYTES", 64), ("MAX_PNG_BYTES", 64),
                                ("MAX_PNG_CHUNKS", 2), ("MAX_TEXT_TOTAL_BYTES", 32)):
            with self.subTest(limit=constant), patch.object(release_scan, constant, limit):
                self.assertIn("invalid-png-metadata", self.categories())

    def test_png_streaming_decoder_does_not_use_unbounded_decompress(self):
        self.put("safe.png", complete_png(png_chunk(b"iTXt", international_text(b"demo", compressed=True))))
        with patch.object(zlib, "decompress", side_effect=AssertionError("unbounded decoder used")):
            self.assertEqual(release_scan.scan(self.root), [])

    def test_png_many_text_chunks_share_a_total_output_budget(self):
        self.put("limit.png", complete_png(*[png_chunk(b"zTXt", b"Comment\0\0" + zlib.compress(b"x" * 64)) for _ in range(4)]))
        with patch.object(release_scan, "MAX_TEXT_TOTAL_BYTES", 200):
            self.assertIn("invalid-png-metadata", self.categories())

    def test_real_default_decompression_limit_rejects_high_ratio_streams(self):
        payload = b"x" * (release_scan.MAX_TEXT_OUTPUT_BYTES + 1)
        for kind, text in ((b"zTXt", b"Comment\0\0" + zlib.compress(payload)),
                           (b"iTXt", international_text(payload, compressed=True))):
            with self.subTest(kind=kind):
                self.put("bomb.png", complete_png(png_chunk(kind, text)))
                self.assertIn("invalid-png-metadata", self.categories())

    def test_png_critical_chunk_structure_is_validated(self):
        header = b"\0\0\0\1\0\0\0\1\x08\x03\0\0\0"
        prefix = b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header)
        palette = png_chunk(b"PLTE", b"\0\0\0")
        tail = png_chunk(b"IDAT", zlib.compress(b"\0\0")) + png_chunk(b"IEND", b"")
        self.put("indexed.png", prefix + palette + tail)
        self.assertEqual(release_scan.scan(self.root), [])
        for index, data in enumerate((prefix + tail, prefix + palette + palette + tail,
                                      prefix + png_chunk(b"IHDR", header) + palette + tail,
                                      prefix + png_chunk(b"ABCD", b"") + palette + tail)):
            with self.subTest(case=index):
                self.put("indexed.png", data)
                self.assertIn("invalid-png-metadata", self.categories())

    def test_invalid_png_cli_blocks_and_never_echoes_metadata(self):
        text = b"reader@" + b"company.invalid"
        self.put("bad.png", complete_png(png_chunk(b"iTXt", b"Comment\0\2\0\0\0" + text)))
        blocked = subprocess.run([sys.executable, str(Path(release_scan.__file__)),
                                  "--root", str(self.root), "--json"], capture_output=True, text=True)
        self.assertEqual(blocked.returncode, 1, blocked.stderr)
        self.assertTrue(text.decode() not in blocked.stdout + blocked.stderr,
                        "invalid metadata must not be emitted")
        self.assertIn("invalid-png-metadata", {f["category"] for f in json.loads(blocked.stdout)["findings"]})

    def test_indexed_palette_size_must_fit_header_bit_depth(self):
        for depth, maximum in ((1, 2), (2, 4)):
            for count in (maximum, maximum + 1):
                with self.subTest(depth=depth, entries=count):
                    header = b"\0\0\0\1\0\0\0\1" + bytes([depth, 3, 0, 0, 0])
                    data = (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header)
                            + png_chunk(b"PLTE", b"\0\0\0" * count)
                            + png_chunk(b"IDAT", zlib.compress(b"\0\0")) + png_chunk(b"IEND", b""))
                    self.put("palette.png", data)
                    if count == maximum:
                        self.assertEqual(release_scan.scan(self.root), [])
                    else:
                        self.assertIn("invalid-png-metadata", self.categories())

    def test_cli_input_controlled_names_and_metadata_never_echo(self):
        token = "gh" + "p_" + "L7m8N9p0" * 5
        email = "sample.reader@" + "company.invalid"
        home = "/home/" + "synthetic-user/secret-item"
        cases = [(token + "/" + token + ".png", token),
                 (email + "/" + email + ".png", email),
                 ("nested" + home + ".png", home)]
        for index, (name, marker) in enumerate(cases):
            with self.subTest(case=index):
                case_root = self.root / str(index)
                self.put(str(index) + "/" + name, complete_png())
                # Filename text alone does not expand the scanner's existing
                # content scope. A safe-byte negative control emits no names.
                for output_format in ([], ["--json"]):
                    safe = subprocess.run([sys.executable, str(Path(release_scan.__file__)),
                                           "--root", str(case_root), *output_format],
                                          capture_output=True, text=True, timeout=5)
                    self.assertEqual(safe.returncode, 0)
                    self.assertTrue(marker not in safe.stdout + safe.stderr,
                                    "negative control names must not be emitted")
                self.put(str(index) + "/" + name, complete_png(png_chunk(b"iTXt", international_text(marker.encode(), compressed=True))))
                for output_format in ([], ["--json"]):
                    result = subprocess.run([sys.executable, str(Path(release_scan.__file__)),
                                             "--root", str(case_root), *output_format],
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, 1)
                    self.assertTrue(marker not in result.stdout + result.stderr,
                                    "input-controlled names must not be emitted")
                path = case_root / name
                path.unlink()
                # A directory/category finding must also avoid echoing its
                # controlled parent name, without relying on a body-text match.
                directory = "dirs/" + marker.lstrip("/") + "/node_modules"
                self.put(str(index) + "/" + directory + "/safe.txt", "safe")
                for output_format in ([], ["--json"]):
                    blocked = subprocess.run([sys.executable, str(Path(release_scan.__file__)),
                                              "--root", str(case_root), *output_format],
                                             capture_output=True, text=True, timeout=5)
                    self.assertEqual(blocked.returncode, 1)
                    self.assertTrue(marker not in blocked.stdout + blocked.stderr,
                                    "directory finding labels must not disclose names")

    def test_long_valid_png_lines_finish_with_a_fixed_time_budget(self):
        token = "gh" + "p_" + "R7s8T9u0" * 5
        for suffix in ("", " " + token):
            with self.subTest(has_marker=bool(suffix)):
                text = ("a" * 64_000 + suffix).encode()
                self.put("long.png", complete_png(png_chunk(b"iTXt", international_text(text, compressed=True))))
                try:
                    result = subprocess.run([sys.executable, str(Path(release_scan.__file__)),
                                             "--root", str(self.root), "--json"],
                                            capture_output=True, text=True, timeout=15)
                except subprocess.TimeoutExpired:
                    self.fail("scan exceeded the fixed long-line time budget")
                self.assertEqual(result.returncode, 1 if suffix else 0)
                self.assertTrue(token not in result.stdout + result.stderr, "marker must not be emitted")
                payload = json.loads(result.stdout)
                self.assertEqual(payload["finding_count"], 1 if suffix else 0)

    def test_findings_use_opaque_run_scoped_ids_with_private_local_lookup(self):
        token = "gh" + "p_" + "P2q3R4s5" * 5
        self.put("named.png", complete_png(png_chunk(b"iTXt", international_text((token + " reader@" + "company.invalid").encode(), compressed=True))))
        private_index = {}
        first = release_scan.scan(self.root, private_path_index=private_index)
        second = release_scan.scan(self.root)
        self.assertEqual(len({f.path for f in first}), 1)
        self.assertEqual({private_index[f.path] for f in first}, {"named.png"})
        self.assertTrue({f.path for f in first}.isdisjoint({f.path for f in second}),
                        "identifiers must be scoped to one scan")
        self.assertTrue(all(f.path.startswith("file:") and token not in f.path for f in first))

    def test_over_limit_valid_png_line_blocks_without_truncation_pass(self):
        token = "gh" + "p_" + "V4w5X6y7" * 5
        for suffix in ("", " " + token):
            with self.subTest(has_marker=bool(suffix)):
                self.put("over-limit.png", complete_png(png_chunk(b"iTXt", international_text(("a" * 1_900_000 + suffix).encode(), compressed=True))))
                result = subprocess.run([sys.executable, str(Path(release_scan.__file__)),
                                         "--root", str(self.root), "--json"],
                                        capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 1)
                self.assertIn("text-scan-limit", {f["category"] for f in json.loads(result.stdout)["findings"]})
                self.assertTrue(token not in result.stdout + result.stderr, "over-limit marker must not be emitted")

    def test_exact_line_limit_does_not_hide_a_suffix_marker(self):
        token = "gh" + "p_" + "D2e3F4g5" * 5
        limit = release_scan.MAX_SCAN_LINE_CHARS
        self.put("boundary.txt", "a" * (limit - len(token) - 1) + " " + token)
        self.assertIn("github-token", self.categories())
        self.put("boundary.txt", "a" * (limit + 1))
        self.assertIn("text-scan-limit", self.categories())


if __name__ == "__main__":
    unittest.main()
