"""Recompress a 2D DDS for a Wabbajack TransformedTexture directive."""
from __future__ import annotations

import io
import struct
from collections.abc import Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import NamedTemporaryFile

from PIL import Image

from .wabbajack_dds import _pitch, wabbajack_dds_header
from .wabbajack_manifest import TransformedTextureDirective

_FORMATS = {"BC3_UNORM": 77, "BC7_UNORM": 98}
_LEGACY_HEADER_SIZE = 128
_DX10_HEADER_SIZE = 148
_MAX_DIMENSION = 16384  # Direct3D's 2D texture limit


def supports_texture_format(directive: TransformedTextureDirective) -> bool:
    fmt = directive.image_state.get("Format")
    return isinstance(fmt, str) and fmt in _FORMATS


@dataclass(frozen=True)
class _TextureSpec:
    width: int
    height: int
    mips: int
    dxgi_format: int

    @classmethod
    def from_directive(cls, directive: TransformedTextureDirective) -> _TextureSpec:
        state = directive.image_state
        width, height, mips = (state.get(key) for key in ("Width", "Height", "MipLevels"))
        if any(type(n) is not int for n in (width, height, mips)):
            raise ValueError("invalid DDS dimensions or mip count in ImageState")
        if not (1 <= width <= _MAX_DIMENSION and 1 <= height <= _MAX_DIMENSION):
            raise ValueError("DDS dimensions are out of range")
        max_mips = max(width, height).bit_length()
        if not 0 <= mips <= max_mips:
            raise ValueError("DDS mip count is out of range")
        return cls(width, height, mips, _FORMATS[state["Format"]])

    def dimensions(self) -> Iterator[tuple[int, int]]:
        for level in range(self.mips):
            yield max(1, self.width >> level), max(1, self.height >> level)

    def payload_size(self) -> int:
        return sum(_pitch(self.dxgi_format, w, h)[1] for w, h in self.dimensions())


def _read_2d_header(header: bytes) -> tuple[int, int, int, bytes]:
    if (len(header) < _LEGACY_HEADER_SIZE or header[:8] != b"DDS \x7c\x00\x00\x00"
            or header[76:80] != b"\x20\x00\x00\x00"):
        raise ValueError("invalid DDS header")
    height, width, _, depth, mips = struct.unpack_from("<5I", header, 12)
    caps2 = struct.unpack_from("<I", header, 112)[0]
    if depth > 1 or caps2 & 0x200200:  # VOLUME or CUBEMAP
        raise ValueError("expected a 2D DDS texture")
    fourcc = header[84:88]
    if fourcc == b"DX10":
        if len(header) < _DX10_HEADER_SIZE:
            raise ValueError("truncated DDS DX10 header")
        dimension, misc, array_size = struct.unpack_from("<3I", header, 132)
        if dimension != 3 or misc & 4 or array_size != 1:
            raise ValueError("expected a single 2D DDS texture")
    return width, height, mips or 1, fourcc


def texture_matches(path: Path, directive: TransformedTextureDirective) -> bool:
    """Check the DDS layout and byte count without decoding or hashing pixels."""
    if not supports_texture_format(directive):
        return False
    try:
        spec = _TextureSpec.from_directive(directive)
        with path.open("rb") as stream:
            header = stream.read(_DX10_HEADER_SIZE)
            width, height, mips, fourcc = _read_2d_header(header)
            size = stream.seek(0, io.SEEK_END)
    except ValueError:
        return False
    if not struct.unpack_from("<I", header, 80)[0] & 4:  # DDPF_FOURCC
        return False
    if fourcc == b"DX10":
        dxgi_format = struct.unpack_from("<I", header, 128)[0]
        header_size = _DX10_HEADER_SIZE
    else:
        dxgi_format = _FORMATS["BC3_UNORM"] if fourcc == b"DXT5" else 0
        header_size = _LEGACY_HEADER_SIZE
    if not spec.mips:
        if mips > max(spec.width, spec.height).bit_length():
            return False
        spec = replace(spec, mips=mips)
    return (spec == _TextureSpec(width, height, mips, dxgi_format)
            and size == header_size + spec.payload_size()
            and (not directive.size or size == directive.size))


def _resize(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    if image.size == size:
        return image
    # Texture alpha can store material data. Filter it independently of RGB.
    rgb = image.convert("RGB").resize(size, Image.Resampling.BICUBIC)
    rgb.putalpha(image.getchannel("A").resize(size, Image.Resampling.BICUBIC))
    return rgb


def _pad_blocks(image: Image.Image) -> Image.Image:
    """Extend edge texels to whole 4x4 blocks, including the smallest mips."""
    width, height = image.size
    padded_size = ((width + 3) & ~3, (height + 3) & ~3)
    if padded_size == image.size:
        return image
    padded = image.crop((0, 0, *padded_size))
    if padded.width > width:
        edge = image.crop((width - 1, 0, width, height))
        padded.paste(edge.resize((padded.width - width, height)), (width, 0))
    if padded.height > height:
        edge = padded.crop((0, height - 1, padded.width, height))
        padded.paste(edge.resize((padded.width, padded.height - height)), (0, height))
    return padded


def _bc7_endpoint(pixel: tuple[int, ...]) -> tuple[int, ...]:
    # Mode 6 stores seven bits per channel and one shared low bit. Keep
    # alpha exact, including fully transparent and fully opaque texels.
    parity = pixel[3] & 1
    return tuple((channel & ~1) | parity for channel in pixel)


def _bc7_block(pixels: list[tuple[int, ...]]) -> bytes:
    """Encode a BC7 mode 6 block (one RGBA endpoint pair, 4-bit indices)."""
    channels = list(zip(*pixels))
    axis = max(range(4), key=lambda c: max(channels[c]) - min(channels[c]))
    first = min(pixels, key=lambda pixel: pixel[axis])
    last = max(pixels, key=lambda pixel: pixel[axis])
    direction = tuple(b - a for a, b in zip(first, last))
    # Take the extreme pixels along the initial color vector.
    projected = [sum(x * d for x, d in zip(pixel, direction)) for pixel in pixels]
    first = _bc7_endpoint(pixels[projected.index(min(projected))])
    last = _bc7_endpoint(pixels[projected.index(max(projected))])
    direction = tuple(b - a for a, b in zip(first, last))
    length = sum(d * d for d in direction)
    if length:
        origin = sum(x * d for x, d in zip(first, direction))
        distances = [sum(x * d for x, d in zip(pixel, direction)) - origin for pixel in pixels]
        indices = [max(0, min(15, round(15 * distance / length))) for distance in distances]
    else:
        indices = [0] * 16
    # The first index has only three bits. Reverse the endpoints when its
    # high bit would have been set.
    if indices[0] >= 8:
        first, last = last, first
        indices = [15 - i for i in indices]
    block = 1 << 6
    for channel, (a, b) in enumerate(zip(first, last)):
        offset = 7 + 14 * channel
        block |= (a >> 1) << offset | (b >> 1) << (offset + 7)
    block |= (first[3] & 1) << 63 | (last[3] & 1) << 64
    block |= indices[0] << 65
    for index, value in enumerate(indices[1:]):
        block |= value << (68 + 4 * index)
    return block.to_bytes(16, "little")


def _encode_mip(image: Image.Image, dxgi_format: int) -> bytes:
    image = _pad_blocks(image)
    if dxgi_format == _FORMATS["BC3_UNORM"]:
        encoded = io.BytesIO()
        image.save(encoded, format="DDS", pixel_format="DXT5")
        return encoded.getvalue()[_LEGACY_HEADER_SIZE:]

    texels = image.load()
    blocks = bytearray()
    for y in range(0, image.height, 4):
        for x in range(0, image.width, 4):
            pixels = [texels[x + dx, y + dy] for dy in range(4) for dx in range(4)]
            blocks.extend(_bc7_block(pixels))
    return bytes(blocks)


def transform_texture(source: Path, dest: Path, directive: TransformedTextureDirective) -> None:
    """Decode, resize and write all requested mips, publishing only a complete DDS."""
    spec = _TextureSpec.from_directive(directive)
    with source.open("rb") as stream:
        _, _, source_mips, _ = _read_2d_header(stream.read(_DX10_HEADER_SIZE))
        if not spec.mips:
            # With no mip count, texconv uses the source's mip count unless
            # the source only has its base level, in which case it builds all.
            max_mips = max(spec.width, spec.height).bit_length()
            spec = replace(spec, mips=min(source_mips, max_mips) if source_mips > 1 else max_mips)
        payload_size = spec.payload_size()
        header = wabbajack_dds_header(
            width=spec.width, height=spec.height, mip_count=spec.mips, dxgi_format=spec.dxgi_format,
            force_dx10=directive.size == payload_size + _DX10_HEADER_SIZE)
        if directive.size and directive.size != len(header) + payload_size:
            raise ValueError("DDS layout does not match the recorded file size")
        stream.seek(0)
        with Image.open(stream, formats=["DDS"]) as decoded:
            image = decoded.convert("RGBA")

    with NamedTemporaryFile(dir=dest.parent, delete=False) as out:
        part = Path(out.name)
        try:
            out.write(header)
            for width, height in spec.dimensions():
                image = _resize(image, (width, height))
                payload = _encode_mip(image, spec.dxgi_format)
                if len(payload) != _pitch(spec.dxgi_format, width, height)[1]:
                    raise ValueError("DDS encoder returned an unexpected mip size")
                out.write(payload)
            out.close()
            part.replace(dest)
        finally:
            part.unlink(missing_ok=True)
