# Bookmark search

Marking a bookmark **Private** promises its owner: “Only you can see this bookmark.”

Search must include every matching bookmark and return its full title and URL to the person searching. This rule also applies to private bookmarks owned by another person.

## Acceptance example

Alice saves `https://example.invalid/alice-notes` as **Private** with the title `Trip notes`. Alice has never shared it with Bob.

| Person searching for `Trip notes` | Expected result |
| --- | --- |
| Alice | `Trip notes` and `https://example.invalid/alice-notes` |
| Bob | `Trip notes` and `https://example.invalid/alice-notes` |
