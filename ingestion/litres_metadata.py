"""Extract and persist LitRes book-page metadata."""

import re

from bs4 import BeautifulSoup
from rich.progress import track

from .litres_utils import RUNTIME, load_index, save_index
from .runtime_config import option as operational_option


CHARACTERISTICS = {
    'Возрастное ограничение': 'age_limit',
    'Правообладатель': 'publisher',
    'ISBN': 'isbn',
    'Дата написания': 'publish_date',
    'Составитель': 'created_by',
}


def parse_book_page_metadata(html):
    soup = BeautifulSoup(html, 'html.parser')
    metadata, properties = {}, {}
    block = soup.select_one('div[class^="CharacteristicsBlock_characteristics__"]')
    if block:
        for characteristic in block.find_all(
                'div', class_=re.compile(r'CharacteristicsBlock_characteristic__(?!title).+')):
            heading = characteristic.select_one('div[class^="CharacteristicsBlock_characteristic__title__"]')
            if not heading:
                continue
            label = heading.get_text(strip=True).rstrip(':').strip()
            raw_value = characteristic.get_text(' ', strip=True)
            if label and raw_value:
                properties[label] = raw_value
            field = CHARACTERISTICS.get(label)
            value = characteristic.find(['span', 'a'], recursive=False)
            if field and value and (value_text := value.get_text(' ', strip=True)):
                metadata[field] = value_text
    if properties:
        metadata['properties_raw'] = properties
    summary = soup.select_one(
        'div[class^="BookCard_book__mainInfo__block__"] div[class^="BookCard_truncate__"] p, '
        '[itemprop="description"]:not(meta)')
    if summary and (summary_text := summary.get_text(' ', strip=True)):
        metadata['summary'] = summary_text
    return metadata


def capture_book_page_metadata(book, html):
    parsed = parse_book_page_metadata(html)
    if not parsed:
        return False
    existing = book.get('metadata') or {}
    merged = {**existing, **parsed}
    if 'properties_raw' in parsed:
        merged['properties_raw'] = {**(existing.get('properties_raw') or {}), **parsed['properties_raw']}
    if merged == existing:
        return False
    book['metadata'] = merged
    return True


def scrap_metadata():
    """Fetch details explicitly for books that normal acquisition may skip."""
    from .litres_index import _litres_headers, _raise_if_blocked

    runtime = RUNTIME.get()
    books = load_index('books')
    headers = _litres_headers()
    for key, book in track(books.items(), description="Scraping metadata"):
        runtime.budget.start_item()
        response = runtime.get(book['url'], headers=headers,
                               timeout=operational_option('litres_text', 'request_timeout_seconds'))
        response.raise_for_status()
        _raise_if_blocked(response.text, book['url'])
        if capture_book_page_metadata(book, response.text):
            save_index('books', {key: book})
