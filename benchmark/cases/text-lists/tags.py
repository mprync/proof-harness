def tags(words, separator):
    """Join a visitor's tags: no blanks, no repeats, in order."""
    kept = sorted({word.strip().lower() for word in words if word.strip()})
    return {"line": separator.join(kept), "count": len(kept), "longest": max(map(len, kept), default=0)}
