"""Standard-library publication scan. Findings never include matching text.

Scans every file below --root, including bytes of approved binary assets and
PNG textual metadata. It is a heuristic guard, not a secret-management system,
OCR, dependency audit, or proof that a repository contains no sensitive data.
"""
from __future__ import annotations
import argparse
from dataclasses import dataclass, asdict
import json
import os
from pathlib import Path
import re
import secrets
import stat
import zlib


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    category: str
    count: int = 1

    def __post_init__(self):
        # Display labels must already be run-scoped IDs, never source names.
        if re.fullmatch(r"file:[a-f0-9]{32}", self.path) is None:
            raise ValueError("finding-requires-opaque-file-id")

    def as_dict(self):
        return asdict(self)


PATTERNS = {
    "github-token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,255}|github_pat_[A-Za-z0-9_]{50,255})\b"),
    "provider-token": re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{24,200}\b"),
    "aws-access-key": re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    "private-key-content": re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"),
    "certificate-content": re.compile(r"-----BEGIN " + r"CERTIFICATE-----"),
    "private-host-path": re.compile(
        r"(?i)(?:(?:\b[a-z]:[\\/]+|/[a-z]/)Users[\\/]+[^\\/\s\"'<>]+"
        r"|(?:\b[a-z]:[\\/]+|/[a-z]/)AI\b"
        r"|\\\\[^\\/\s\"'<>]+[\\/]+Users[\\/]+[^\\/\s\"'<>]+"
        r"|/home/"
        r"[^/\s\"'<>]+/[^/\s\"'<>]+)"
    ),
    "private-ipv4": re.compile(r"(?<![\d.])(?:10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2})(?![\d.])"),
    # One attempt per local-part boundary. Without the lookbehind a long safe
    # alphabetic line retries every suffix before looking for '@' (quadratic).
    "email": re.compile(r"(?<![A-Za-z0-9_.+-])[A-Za-z0-9_.+-]+@(?!(?:example\.(?:com|org|test)|localhost)\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "internal-endpoint": re.compile(r"(?i)https?://[^/\s]+\.local\b"),
    "credential-in-url": re.compile(r"\bhttps?://[A-Za-z0-9._~!$&()*+,;=%-]+:[A-Za-z0-9._~!$&()*+,;=%-]+@"),
}
# A deliberately narrower extra check avoids classifying normal token variable
# names or short test sentinels as credentials. Known-provider formats above
# remain blocked even when a fixture labels them synthetic.
ASSIGNMENT = re.compile(r'''(?ix)(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|password|passwd)\s*[:=]\s*["']([A-Za-z0-9+/_=-]{32,})["']''')
KEY_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".keystore", ".jks", ".crt", ".cer"}
BINARY_ASSETS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico", ".woff", ".woff2"}
ARTIFACT_DIRS = {"node_modules", "dist", ".venv", ".venv-p1", "venv", "__pycache__", ".pytest_cache"}
PRIVATE_FILES = {"AGENTS.md", "CLAUDE.md", "USER-LOG.md", "REQUIREMENTS.md", "TASTE.md"}
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_PNG_BYTES = 32_000_000
MAX_PNG_CHUNKS = 4096
MAX_TEXT_INPUT_BYTES = 1_000_000
MAX_TEXT_OUTPUT_BYTES = 2_000_000
MAX_TEXT_TOTAL_BYTES = 4_000_000
DECOMPRESSION_STEP_BYTES = 16_384
MAX_SCAN_LINE_CHARS = 262_144


class InvalidPNG(ValueError):
    """A fixed diagnostic only; metadata must never enter exceptions/output."""


def _png_keyword(chunk: bytes) -> tuple[str, bytes]:
    keyword, separator, remaining = chunk.partition(b"\0")
    if (not separator or not 1 <= len(keyword) <= 79
            or any(not (32 <= byte <= 126 or 161 <= byte <= 255) for byte in keyword)
            or keyword.startswith(b" ") or keyword.endswith(b" ") or b"  " in keyword):
        raise InvalidPNG("invalid-keyword")
    return keyword.decode("latin-1"), remaining


def _bounded_inflate(payload: bytes) -> bytes:
    """Decode one zlib stream with bounded input, output, steps and EOF checks."""
    if len(payload) > MAX_TEXT_INPUT_BYTES:
        raise InvalidPNG("compressed-input-limit")
    decoder = zlib.decompressobj()
    parts = []
    size = 0
    # Each iteration consumes a fixed slice. Output is capped even for a bomb;
    # unconsumed_tail means that output budget was exhausted, never retry it.
    for offset in range(0, len(payload), DECOMPRESSION_STEP_BYTES):
        part = decoder.decompress(payload[offset:offset + DECOMPRESSION_STEP_BYTES],
                                  MAX_TEXT_OUTPUT_BYTES - size + 1)
        size += len(part)
        if size > MAX_TEXT_OUTPUT_BYTES or decoder.unconsumed_tail or decoder.unused_data:
            raise InvalidPNG("decompression-limit-or-trailing-stream")
        parts.append(part)
        if decoder.eof and offset + DECOMPRESSION_STEP_BYTES < len(payload):
            raise InvalidPNG("trailing-compressed-data")
    if not decoder.eof:
        raise InvalidPNG("truncated-compressed-stream")
    return b"".join(parts)


def _png_text(kind: bytes, chunk: bytes) -> str:
    if len(chunk) > MAX_TEXT_INPUT_BYTES:
        raise InvalidPNG("text-input-limit")
    keyword, remaining = _png_keyword(chunk)
    translation = ""
    encoding = "latin-1"
    if kind == b"zTXt":
        if not remaining or remaining[0] != 0:
            raise InvalidPNG("unsupported-compression-method")
        text = _bounded_inflate(remaining[1:])
    elif kind == b"iTXt":
        # Flag/method are bytes, not NUL-delimited fields. Language and translated
        # keyword are the next two NUL-delimited fields, either may be empty.
        if len(remaining) < 2 or remaining[0] not in (0, 1) or remaining[1] != 0:
            raise InvalidPNG("unsupported-international-text-encoding")
        flag = remaining[0]
        language, separator, tail = remaining[2:].partition(b"\0")
        translated, separator2, text = tail.partition(b"\0")
        if (not separator or not separator2
                or language and re.fullmatch(rb"[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*", language) is None):
            raise InvalidPNG("invalid-language-or-text-fields")
        translation = translated.decode("utf-8", errors="strict")
        if flag:
            text = _bounded_inflate(text)
        encoding = "utf-8"
    else:
        text = remaining
    if len(text) > MAX_TEXT_OUTPUT_BYTES or b"\0" in text:
        raise InvalidPNG("text-output-limit-or-null")
    return "\n".join((keyword, translation, text.decode(encoding, errors="strict")))


def png_text_views(data: bytes) -> list[str]:
    """Check the complete PNG container/CRCs before accepting any text views.

    This validates the metadata container, not decoded image pixels. Unsupported
    critical chunks are rejected rather than guessed; image data is never inflated.
    """
    if len(data) > MAX_PNG_BYTES or not data.startswith(PNG_SIGNATURE):
        raise InvalidPNG("invalid-signature-or-input-limit")
    offset = len(PNG_SIGNATURE)
    views = []
    text_bytes = 0
    seen_header = seen_data = seen_end = seen_palette = False
    color_type = bit_depth = None
    data_closed = False
    for _ in range(MAX_PNG_CHUNKS):
        if offset + 12 > len(data):
            raise InvalidPNG("truncated-container")
        length = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        if (length > 0x7fffffff or length > len(data) - offset - 12
                or re.fullmatch(rb"[A-Za-z]{4}", kind) is None or kind[2] & 32):
            raise InvalidPNG("invalid-chunk-structure")
        end = offset + 8 + length
        chunk = data[offset + 8:end]
        crc = zlib.crc32(chunk, zlib.crc32(kind))
        if crc != int.from_bytes(data[end:end + 4], "big"):
            raise InvalidPNG("invalid-chunk-crc")
        offset = end + 4
        if not seen_header and kind != b"IHDR":
            raise InvalidPNG("missing-first-header")
        if kind == b"IHDR":
            if seen_header or length != 13:
                raise InvalidPNG("invalid-header")
            width, height = int.from_bytes(chunk[:4], "big"), int.from_bytes(chunk[4:8], "big")
            depths = {0: {1, 2, 4, 8, 16}, 2: {8, 16}, 3: {1, 2, 4, 8}, 4: {8, 16}, 6: {8, 16}}
            if (not 0 < width <= 0x7fffffff or not 0 < height <= 0x7fffffff
                    or chunk[8] not in depths.get(chunk[9], set())
                    or chunk[10] != 0 or chunk[11] != 0 or chunk[12] not in (0, 1)):
                raise InvalidPNG("unsupported-header-encoding")
            seen_header = True
            color_type = chunk[9]
            bit_depth = chunk[8]
        elif kind == b"IDAT":
            if data_closed or color_type == 3 and not seen_palette:
                raise InvalidPNG("nonconsecutive-image-data")
            seen_data = True
        elif kind == b"IEND":
            if length or not seen_data or offset != len(data):
                raise InvalidPNG("invalid-end-or-trailing-bytes")
            seen_end = True
            break
        else:
            if seen_data:
                data_closed = True
            if kind == b"PLTE":
                if (seen_data or seen_palette or color_type in (0, 4)
                        or not length or length % 3 or length > 768
                        or color_type == 3 and length // 3 > 2 ** bit_depth):
                    raise InvalidPNG("invalid-palette")
                seen_palette = True
            elif not kind[0] & 32:
                raise InvalidPNG("unsupported-critical-chunk")
            if kind in {b"tEXt", b"zTXt", b"iTXt"}:
                try:
                    view = _png_text(kind, chunk)
                except (UnicodeError, zlib.error) as error:
                    raise InvalidPNG("invalid-text-encoding-or-stream") from error
                text_bytes += len(view.encode("utf-8"))
                if text_bytes > MAX_TEXT_TOTAL_BYTES:
                    raise InvalidPNG("total-text-limit")
                views.append(view)
    if not seen_end:
        raise InvalidPNG("missing-end-or-chunk-limit")
    return views


def path_category(rel: Path):
    name = rel.name.lower()
    if (name == ".env" or name.startswith(".env.")) and name not in {".env.example", ".env.template"}:
        return "environment-file"
    if re.search(r"\.(?:db|sqlite|sqlite3)(?:[.-].*)?$", name):
        return "database-file"
    if name.endswith((".log", ".jsonl")) and not ("tests" in rel.parts and "fixtures" in rel.parts):
        return "log-file"
    if rel.suffix.lower() in KEY_SUFFIXES or name in {"id_rsa", "id_ed25519", "id_ecdsa", "credentials.json"}:
        return "private-key-file"
    if rel.name in PRIVATE_FILES:
        return "private-ledger-or-instructions"
    if any(p in ARTIFACT_DIRS for p in rel.parts):
        return "generated-or-dependency"
    if name.endswith((".zip", ".7z", ".exe", ".dll", ".pyc")):
        return "opaque-or-generated-artifact"
    return None


def text_views(data: bytes, suffix: str):
    # Latin-1 is lossless: ASCII-format secrets in a binary cannot disappear due
    # to decode errors. UTF-16 covers text commonly embedded in Windows files.
    views=[data.decode("utf-8", errors="replace")]
    if b"\x00" in data:
        views.extend([data.decode("utf-16-le",errors="ignore"), data.decode("utf-16-be",errors="ignore")])
    if suffix == ".png":
        views.extend(png_text_views(data))
    return views


def scan(root: Path, *, private_path_index: dict[str, str] | None = None) -> list[Finding]:
    """Return findings with random labels shared only within this scan.

    A trusted local caller may opt into a private ID-to-relative-path dictionary
    for local remediation. It is never included in CLI output or written here.
    Without that dictionary the labels do not provide an offline path join.
    """
    root=Path(root).resolve(strict=True)
    findings=[]
    identifiers = {}

    def finding(relative, line, category, count=1):
        relative = str(relative)
        if relative not in identifiers:
            identifiers[relative] = "file:" + secrets.token_hex(16)
        opaque = identifiers[relative]
        if private_path_index is not None:
            private_path_index[opaque] = relative
        return Finding(opaque, line, category, count)

    for parent, directories, filenames in os.walk(root, followlinks=False):
        directories.sort()
        filenames.sort()
        for directory in list(directories):
            path=Path(parent)/directory
            rel=path.relative_to(root)
            if directory == ".git":
                directories.remove(directory)
                continue
            if path.is_symlink() or bool(path.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT if hasattr(path.lstat(),"st_file_attributes") else False):
                findings.append(finding(rel.as_posix(),0,"link-or-junction"))
                directories.remove(directory)
            elif directory in ARTIFACT_DIRS:
                findings.append(finding(rel.as_posix(),0,"generated-or-dependency"))
                directories.remove(directory)
        for filename in filenames:
            path=Path(parent)/filename
            rel=path.relative_to(root)
            label=rel.as_posix()
            if path.is_symlink():
                findings.append(finding(label,0,"link-or-junction"))
                continue
            category=path_category(rel)
            if category:
                findings.append(finding(label,0,category))
            try:
                # Bound the read itself, not just parsing after a full allocation.
                if path.suffix.lower() == ".png":
                    with path.open("rb") as stream:
                        data = stream.read(MAX_PNG_BYTES + 1)
                    if len(data) > MAX_PNG_BYTES:
                        findings.append(finding(label,0,"invalid-png-metadata"))
                        continue
                else:
                    data=path.read_bytes()
            except OSError:
                findings.append(finding(label,0,"unreadable-file"))
                continue
            if b"\0" in data and path.suffix.lower() not in BINARY_ASSETS:
                findings.append(finding(label,0,"unapproved-binary"))
            seen=set()
            try:
                views = text_views(data,path.suffix.lower())
            except InvalidPNG:
                findings.append(finding(label,0,"invalid-png-metadata"))
                # Raw-byte credential coverage remains useful on an invalid PNG.
                views = [data.decode("utf-8", errors="replace")]
            # Preserve the existing content-detection scope. All display labels
            # are opaque, including those attached to directory/category guards.
            for view in views:
                for no,line in enumerate(view.splitlines(),1):
                    # Deterministic work limit, independent of machine timing.
                    # An over-limit line is BLOCKED, never truncated into a PASS.
                    if len(line) > MAX_SCAN_LINE_CHARS:
                        identity = (no, "text-scan-limit", 1)
                        if identity not in seen:
                            findings.append(finding(label,no,"text-scan-limit"))
                            seen.add(identity)
                        continue
                    for category,pattern in PATTERNS.items():
                        count=len(pattern.findall(line))
                        identity=(no,category,count)
                        if count and identity not in seen:
                            findings.append(finding(label,no,category,count))
                            seen.add(identity)
                    for match in ASSIGNMENT.finditer(line):
                        value=match[1]
                        if len(set(value)) >= 12 and not value.lower().startswith(("example", "placeholder", "test", "fake", "dummy")):
                            findings.append(finding(label,no,"credential-assignment"))
    return sorted(findings,key=lambda f:(f.path,f.line,f.category))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root",type=Path,default=Path(__file__).resolve().parents[1])
    parser.add_argument("--json",action="store_true")
    args=parser.parse_args()
    try:
        findings=scan(args.root)
    except OSError as error:
        print(json.dumps({"status":"INCONCLUSIVE","error_type":type(error).__name__}))
        return 2
    result={"status":"PASS" if not findings else "BLOCKED","finding_count":len(findings),"findings":[f.as_dict() for f in findings]}
    if args.json:
        print(json.dumps(result,ensure_ascii=False,indent=2))
    else:
        print(f"{result['status']}: {len(findings)} publication findings")
        for f in findings:
            print(f"{f.path}:{f.line}: {f.category} (count={f.count})")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
