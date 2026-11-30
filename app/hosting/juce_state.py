"""The VST3 state blob that JUCE-based hosts save, read and written without JUCE.

VEXT used to host VST3 plugins through a JUCE-based library, and plugin state saved then (patcher graphs, single
plugin restores) is {"kind": "raw_state", "data": base64(blob)}. The blob is what JUCE's VST3 plugin wrapper
returns from getStateInformation:

    uint32 LE  0x21324356   (AudioProcessor::copyXmlToBinary's magic number)
    uint32 LE  n            (length of the XML text in bytes)
    n bytes    UTF-8 XML, then a NUL
    <?xml ...?> <VST3PluginState><IComponent>b64</IComponent><IEditController>b64</IEditController></VST3PluginState>

Each b64 is JUCE's own MemoryBlock::toBase64Encoding, not RFC 4648: "<size>.<chars>", with the alphabet
".ABC...Zabc...z0123456789+" and the data read 6 bits at a time from the least significant bit of byte 0.
IComponent holds what IComponent::getState wrote, IEditController what IEditController::getState wrote.

Pure stdlib: VEXT's native host reads old saved state with parse_state() (see Vst3Plugin.graph_set_state) and
the tests build blobs with build_state().
"""

import struct
import xml.etree.ElementTree as ET

MAGIC = 0x21324356
ALPHABET = ".ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+"
_DECODE = {ch: i for i, ch in enumerate(ALPHABET)}
MAX_BYTES = 64 * 1024 * 1024


class JuceStateError(ValueError):
    pass


def b64_encode(data: bytes) -> str:
    """JUCE's MemoryBlock::toBase64Encoding."""
    number = int.from_bytes(data, "little")
    count = ((len(data) << 3) + 5) // 6
    chars = "".join(ALPHABET[(number >> (6 * i)) & 63] for i in range(count))
    return f"{len(data)}.{chars}"


def b64_decode(text: str) -> bytes:
    """JUCE's MemoryBlock::fromBase64Encoding: the size before the dot is authoritative."""
    size_text, dot, chars = text.strip().partition(".")
    if not dot or not size_text.isdigit():
        raise JuceStateError("not a JUCE base64 block")
    size = int(size_text)
    if size > MAX_BYTES:
        raise JuceStateError("state block is too large")
    number = 0
    for i, ch in enumerate(chars):
        value = _DECODE.get(ch)
        if value is None:
            raise JuceStateError("bad character in a JUCE base64 block")
        number |= value << (6 * i)
    return (number & ((1 << (8 * size)) - 1)).to_bytes(size, "little")


def build_state(component: bytes, controller: bytes | None = None) -> bytes:
    """A blob as JUCE's VST3PluginInstance::getStateInformation writes it."""
    parts = [f"<IComponent>{b64_encode(component)}</IComponent>"]
    if controller is not None:
        parts.append(f"<IEditController>{b64_encode(controller)}</IEditController>")
    text = '<?xml version="1.0" encoding="UTF-8"?> <VST3PluginState>' + "".join(parts) + "</VST3PluginState>"
    body = text.encode("utf-8")
    return struct.pack("<II", MAGIC, len(body)) + body + b"\0"


def _xml_of(blob: bytes) -> ET.Element:
    if len(blob) <= 8 or struct.unpack_from("<I", blob, 0)[0] != MAGIC:
        raise JuceStateError("not a JUCE plugin state blob")
    length = struct.unpack_from("<I", blob, 4)[0]
    text = blob[8:8 + length].split(b"\0", 1)[0].decode("utf-8", "replace")
    if "<VST3PluginState" not in text:
        raise JuceStateError("not a VST3 plugin state")
    try:
        return ET.fromstring(text)
    except ET.ParseError as e:
        raise JuceStateError(f"unreadable plugin state: {e}") from None


def parse_state(blob: bytes) -> tuple[bytes | None, bytes | None]:
    """(IComponent state, IEditController state) of a blob; None for a part it does not hold."""
    root = _xml_of(bytes(blob))
    found = []
    for tag in ("IComponent", "IEditController"):
        node = root.find(tag)
        found.append(b64_decode(node.text or "") if node is not None and (node.text or "").strip() else None)
    return found[0], found[1]
