"""Offline preview with one fictional bookmark and no data source."""


def preview_titles(viewer: str | None) -> tuple[str, ...]:
    """Only Alice should see Alice's private bookmark."""
    if viewer is None:
        return ()
    return ("Alice's private trip notes",)
