"""Extract and persist LitRes book-page metadata."""

import re

from bs4 import BeautifulSoup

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
    # Prefer the semantic marker; generated CSS prefixes change between releases.
    block = soup.select_one('[data-testid="book-characteristics__wrapper"]')
    if block is None:
        block = soup.find('div', class_=re.compile(r'(?:^|_)characteristics(?:__.*)?$'))
    if block:
        for heading in block.find_all(
                'div', class_=re.compile(r'(?:^|_)characteristic__title(?:__.*)?$')):
            characteristic = heading.parent
            label = heading.get_text(' ', strip=True).rstrip(':').strip()
            raw_value = characteristic.get_text(' ', strip=True)
            if label and raw_value:
                properties[label] = raw_value
            field = CHARACTERISTICS.get(label)
            value = characteristic.find(['span', 'a'], recursive=False)
            if field and value and (value_text := value.get_text(' ', strip=True)):
                metadata[field] = value_text
    if properties:
        metadata['properties_raw'] = properties
    summary = soup.select_one('[data-testid="book__infoAboutBook--wrapper"]')
    if summary is None:
        summary = soup.select_one(
            'div[class^="BookCard_book__mainInfo__block__"] div[class^="BookCard_truncate__"], '
            '[itemprop="description"]:not(meta)')
    paragraphs = summary.find_all('p') if summary is not None else []
    summary_text = '\n\n'.join(p.get_text(' ', strip=True) for p in paragraphs
                               if p.get_text(' ', strip=True))
    if not paragraphs and summary is not None and summary.get('itemprop') == 'description':
        summary_text = summary.get_text(' ', strip=True)
    if summary_text:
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
    for key, book in runtime.progress.track(books.items(), 'Book pages checked for metadata'):
        runtime.budget.start_item()
        response = runtime.get(book['url'], headers=headers,
                               timeout=operational_option('litres_text', 'request_timeout_seconds'))
        response.raise_for_status()
        _raise_if_blocked(response.text, book['url'])
        if capture_book_page_metadata(book, response.text):
            save_index('books', {key: book})
