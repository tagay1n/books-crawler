"""Review and import helpers for Litres discovery candidates."""

import csv
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from .litres_utils import load_index, save_index, get_hash, get_in_workdir, require_runtime


REVIEW_TSV = "candidates-review.tsv"
REVIEW_HTML = "candidates-review.html"
REVIEW_JSON = "candidates-review.json"
VALID_REVIEW_STATUSES = {"candidate", "accepted", "rejected", "maybe"}


def export_review():
    """Export unindexed candidates to a standalone HTML checklist."""
    from .litres_review_html import render_review
    candidates = load_index('candidates')
    books = load_index('books')
    known_urls = {book_identity(book.get('url')) for book in books.values() if book.get('url')}
    review_path = get_in_workdir(REVIEW_HTML)
    os.makedirs(os.path.dirname(review_path), exist_ok=True)

    rows = [_review_row(key, candidate) for key, candidate in candidates.items()
            if key not in books and book_identity(candidate.get('url')) not in known_urls]
    rows.sort(key=lambda row: (-_int(row["score"]), row["content_type"], row["title"]))
    partial = Path(review_path).with_suffix('.html.part')
    partial.write_text(render_review(rows, _review_scope()), encoding='utf-8')
    partial.replace(review_path)

    require_runtime().progress.emit('review_exported', candidates=len(rows),
                                    skipped_indexed=len(candidates)-len(rows), path=str(review_path))


def sync_review():
    """Commit saved HTML checklist decisions or legacy TSV statuses."""
    supplied = require_runtime().options.from_path
    review_path = Path(supplied).expanduser() if supplied else Path(get_in_workdir(REVIEW_JSON))
    if not supplied and not review_path.exists() and not Path(get_in_workdir(REVIEW_HTML)).exists():
        review_path = Path(get_in_workdir(REVIEW_TSV))
    candidates = load_index('candidates')
    rows = _load_review_rows(review_path)
    # Validate the entire file before changing any candidate status.
    for row in rows:
        row['status'] = _normalize_status(row['status'], row_number=row['_row_number'])

    updated = 0
    unchanged = 0
    skipped_unknown = 0
    for row in rows:
        key = row["id"]
        if key not in candidates:
            skipped_unknown += 1
            continue
        status = row['status']
        if candidates[key].get("status", "candidate") == status:
            unchanged += 1
            continue
        candidates[key]["status"] = status
        updated += 1

    save_index('candidates', candidates)
    require_runtime().progress.emit('review_synced', updated=updated, unchanged=unchanged,
                                    skipped_unknown=skipped_unknown)


def import_accepted():
    """Admit accepted Postgres candidates into the book index."""
    candidates = load_index('candidates')
    books = load_index('books')
    existing_urls = {book_identity(book['url']) for book in books.values() if book.get('url')}

    accepted = 0
    imported = 0
    skipped_existing = 0
    skipped_invalid = 0
    for candidate in candidates.values():
        if candidate.get("status") != "accepted":
            continue
        accepted += 1
        if not _is_importable(candidate):
            skipped_invalid += 1
            continue
        if book_identity(candidate['url']) in existing_urls:
            skipped_existing += 1
            continue
        key = get_hash(candidate["url"])
        books[key] = _book_from_candidate(candidate)
        existing_urls.add(book_identity(candidate['url']))
        imported += 1

    save_index('books', books)
    require_runtime().progress.emit('review_imported', accepted=accepted, imported=imported,
                                    skipped_existing=skipped_existing, skipped_invalid=skipped_invalid)


def _review_row(key, candidate):
    return {
        "id": key,
        "status": candidate.get("status", "candidate"),
        "score": str(candidate.get("score", "")),
        "content_type": candidate.get("content_type") or "",
        "litres_language": candidate.get("litres_language") or "",
        "title": candidate.get("title") or "",
        "author": candidate.get("author") or "",
        "signals": ",".join(candidate.get("signals") or []),
        "url": candidate.get("url") or "",
    }


def _load_review_rows(path):
    if not os.path.exists(path):
        raise FileNotFoundError(f"Review decisions not found: {path}. In the HTML checklist click Save decisions, "
                                "then run review --action sync --from /path/to/candidates-review.json")
    if Path(path).suffix.lower() == '.json':
        payload = json.loads(Path(path).read_text(encoding='utf-8'))
        if not isinstance(payload, dict) or payload.get('format') != 'litres-review-v1' or payload.get('scope') != _review_scope():
            raise ValueError('This decision file does not belong to the current LitRes review workspace')
        decisions = payload.get('decisions')
        if not isinstance(decisions, list):
            raise ValueError('Review decisions must be a list')
        rows, seen = [], set()
        for number, row in enumerate(decisions, 1):
            if not isinstance(row, dict) or not isinstance(row.get('id'), str) or not isinstance(row.get('status'), str):
                raise ValueError(f'Invalid review decision at row {number}')
            if row['id'] in seen:
                raise ValueError(f'Duplicate review decision at row {number}')
            seen.add(row['id'])
            rows.append({'id': row['id'], 'status': row['status'], '_row_number': number})
        return rows
    with open(path, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f, delimiter="\t")
        missing = [column for column in ("id", "status") if column not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"Review TSV is missing required column(s): {', '.join(missing)}")
        rows = []
        for row_number, row in enumerate(reader, start=2):
            row["_row_number"] = row_number
            rows.append(row)
        return rows


def _normalize_status(value, row_number=None):
    status = (value or "candidate").strip().lower()
    if status not in VALID_REVIEW_STATUSES:
        location = f" on row {row_number}" if row_number else ""
        raise ValueError(
            f"Invalid review status{location}: {value!r}. "
            f"Expected one of: {', '.join(sorted(VALID_REVIEW_STATUSES))}"
        )
    return status


def _review_scope():
    return hashlib.sha256(str(require_runtime().directory.resolve()).encode()).hexdigest()


def book_identity(url):
    """Compare provider book URLs regardless of query, fragment or www alias."""
    parsed = urlsplit(url or '')
    host = (parsed.hostname or '').lower().removeprefix('www.')
    return host, parsed.path.rstrip('/')


def _is_importable(candidate):
    return bool(candidate.get("url") and candidate.get("title") and candidate.get("content_type") in {"pdf", "text"})


def _book_from_candidate(candidate):
    book = {
        "title": candidate["title"],
        "url": candidate["url"],
        "subscription": bool(candidate.get("subscription", True)),
        "content_type": candidate["content_type"],
        "downloaded": False,
    }
    for key in ("author", "full_name", "summary", "litres_language"):
        if candidate.get(key):
            book[key] = candidate[key]
    if not book.get("full_name"):
        book["full_name"] = (
            f"{book['title']} - {book['author']}" if book.get("author") else book["title"]
        )
    return book


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
