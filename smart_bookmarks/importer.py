from html.parser import HTMLParser

from .fetch import FetchError, normalize_url

MAX_IMPORT = 2_000
MAX_IMPORT_BYTES = 2 * 1024 * 1024


class BookmarkParser(HTMLParser):
    """Netscape bookmark HTML (Chrome/Firefox/Safari export); only anchor data."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, str]] = []
        self.invalid = 0
        self.seen: set[str] = set()
        self.current: str | None = None
        self.title: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        self._finish()
        self.current = dict(attrs).get("href", "")
        self.title = []

    def handle_data(self, data):
        if self.current is not None:
            self.title.append(data)

    def handle_endtag(self, tag):
        if tag == "a":
            self._finish()

    def _finish(self):
        if self.current is None:
            return
        try:
            url = normalize_url(self.current)
        except FetchError:
            self.invalid += 1
        else:
            if url not in self.seen:
                if len(self.items) >= MAX_IMPORT:
                    raise ValueError(f"Maximum {MAX_IMPORT} distinct bookmarks per import")
                self.seen.add(url)
                self.items.append((url, " ".join(" ".join(self.title).split())[:300]))
        self.current = None
        self.title = []

    def result(self):
        self.close()
        self._finish()
        return self.items, self.invalid
