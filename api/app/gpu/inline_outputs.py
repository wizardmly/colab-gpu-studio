"""Small legacy JSON outputs only. Larger files use the chunked artifact protocol."""

import base64

# Base64, JSON serialization and the database each add copies. Leave headroom
# under the 32 MiB MCP WebSocket frame limit and the 640 MiB worker memory cap.
MAX_INLINE_OUTPUT_BYTES = 16 * 1024 * 1024


def inline_content(content: bytes | bytearray | str, remaining: int, *, encoded: bool) -> bytes | bytearray:
    """Bound allocations before decoding, including across multiple outputs."""
    if not isinstance(content, (bytes, bytearray, str)):
        raise ValueError("invalid inline output")
    if encoded:
        # Inspect at most the last two characters. Even one byte above the
        # limit may have the same encoded length as the largest valid payload.
        padding = content[-2:].count("=" if isinstance(content, str) else b"=")
        if (len(content) // 4) * 3 - padding > remaining:
            raise ValueError("inline output exceeds 16 MiB limit")
        content = base64.b64decode(content, validate=True)
    elif isinstance(content, str):
        if len(content) > remaining:
            raise ValueError("inline output exceeds 16 MiB limit")
        content = content.encode()
    # Recheck actual decoded size, including multi-byte UTF-8.
    if len(content) > remaining:
        raise ValueError("inline output exceeds 16 MiB limit")
    return content
