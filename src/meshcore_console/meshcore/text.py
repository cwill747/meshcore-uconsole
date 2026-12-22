def repair_utf8(text: str) -> str:
    """Repair double-encoded UTF-8 strings (mojibake).

    When a UTF-8 string is misinterpreted as Latin-1 and re-encoded to UTF-8,
    emojis and other multi-byte characters appear as garbled text.  This
    function detects and reverses that double-encoding.

    Example: "ð\x9f\x98\x80" (double-encoded 😀) → "😀"
    """
    if not text or text.isascii():
        return text
    try:
        # If every character fits in Latin-1 AND re-interpreting the bytes as
        # UTF-8 produces a shorter string, the original was double-encoded.
        raw = text.encode("latin-1")
        recovered = raw.decode("utf-8")
        if recovered != text:
            return recovered
    except (UnicodeDecodeError, UnicodeEncodeError):
        pass
    return text
