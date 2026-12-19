"""Apply update_engine BSDIFF40 and BSDF2 partition deltas."""

from __future__ import annotations

import bz2

try:
    import brotli
except ImportError:  # pragma: no cover - handled when a BSDF2 stream is used
    brotli = None


class DeltaError(ValueError):
    pass


def _number(raw: bytes) -> int:
    if len(raw) != 8:
        raise DeltaError("truncated bsdiff integer")
    value = int.from_bytes(raw, "little")
    return -(value & ((1 << 63) - 1)) if value & (1 << 63) else value


def _decompress(kind: int, data: bytes) -> bytes:
    try:
        if kind == 1:
            return bz2.decompress(data)
        if kind == 2 and brotli is not None:
            return brotli.decompress(data)
    except (OSError, ValueError) as exc:
        raise DeltaError(f"corrupt bsdiff stream: {exc}") from exc
    if kind == 2 and brotli is None:
        raise DeltaError("brotli is required for a BSDF2 stream")
    raise DeltaError(f"unsupported BSDF2 compressor: {kind}")


def apply_bsdiff(source: bytes, patch: bytes, expected_size: int | None = None) -> bytes:
    if len(patch) < 32:
        raise DeltaError("truncated bsdiff patch header")
    if patch.startswith(b"BSDIFF40"):
        kinds = (1, 1, 1)
    elif patch.startswith(b"BSDF2"):
        if len(patch) < 8:
            raise DeltaError("truncated BSDF2 header")
        kinds = tuple(patch[5:8])
    else:
        raise DeltaError("unsupported bsdiff patch magic")
    control_size = _number(patch[8:16])
    diff_size = _number(patch[16:24])
    output_size = _number(patch[24:32])
    if min(control_size, diff_size, output_size) < 0:
        raise DeltaError("negative bsdiff patch length")
    if expected_size is not None and output_size != expected_size:
        raise DeltaError("bsdiff size does not match destination extents")
    end = 32 + control_size + diff_size
    if end > len(patch):
        raise DeltaError("truncated bsdiff patch streams")
    control = _decompress(kinds[0], patch[32 : 32 + control_size])
    diff = _decompress(kinds[1], patch[32 + control_size : end])
    extra = _decompress(kinds[2], patch[end:])

    output = bytearray()
    control_pos = diff_pos = extra_pos = source_pos = 0
    while len(output) < output_size:
        if control_pos + 24 > len(control):
            raise DeltaError("truncated bsdiff control triple")
        add_size = _number(control[control_pos : control_pos + 8])
        extra_size = _number(control[control_pos + 8 : control_pos + 16])
        seek = _number(control[control_pos + 16 : control_pos + 24])
        control_pos += 24
        if add_size < 0 or extra_size < 0:
            raise DeltaError("invalid bsdiff control triple")
        if len(output) + add_size + extra_size > output_size:
            raise DeltaError("bsdiff output exceeds declared size")
        if diff_pos + add_size > len(diff) or extra_pos + extra_size > len(extra):
            raise DeltaError("truncated bsdiff data stream")
        segment = bytearray(diff[diff_pos : diff_pos + add_size])
        for index in range(add_size):
            source_index = source_pos + index
            if 0 <= source_index < len(source):
                segment[index] = (segment[index] + source[source_index]) & 0xFF
        output.extend(segment)
        diff_pos += add_size
        output.extend(extra[extra_pos : extra_pos + extra_size])
        extra_pos += extra_size
        source_pos += add_size + seek
    if diff_pos != len(diff) or extra_pos != len(extra):
        raise DeltaError("unused data after bsdiff reconstruction")
    return bytes(output)
