"""Litres implementation of the shared local and publication stages."""
from .runtime_config import bound_runtime, option as operational_option
import contextlib
from functools import partial
import hashlib
import os
import json
import shutil
from pathlib import Path
from urllib.parse import urlsplit, urljoin
from uuid import uuid4

from .network import Budget, BudgetStop, HTTP, SourceAccessError
from .state import Manifest, atomic_json, now, source_lock
from .files import file_digests
from .native_records import records as books, update_records
from .run_logging import Progress, error_fields




class Session:
    def __init__(self, runtime):
        self.runtime = runtime
        self.headers = {}
    def get(self, url, **kwargs):
        kwargs['headers'] = {**self.headers, **kwargs.get('headers', {})}
        return self.runtime.get(url, **kwargs)
    def close(self):
        pass
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.close()


class Runtime:
    def __init__(self, settings, manifest, summary, options, progress):
        self.options = options
        self.progress = progress
        self.settings, self.manifest, self.summary = settings, manifest, summary
        self.directory = manifest.directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self.config = settings.source_options
        self.finalize_during_download = False
        self.budget = Budget(settings)
        self.http = HTTP(settings, self.budget, summary)
        def guard(response, *args, **kwargs):
            if response.is_redirect and urlsplit(urljoin(response.url, response.headers.get("Location", ""))).hostname not in {operational_option('litres', 'url_www_litres_ru'), operational_option('litres', 'url_litres_ru')}:
                response.close()
                raise SourceAccessError("Litres redirected outside its supported origin")
            return response
        self.http.session.hooks["response"].append(guard)
        self.drivers = []
        self.offline = False
    def session(self):
        return Session(self)
    def get(self, url, **kwargs):
        if self.offline:
            raise ValueError('Finalization requires a missing input; run download first')
        if urlsplit(url).hostname not in {operational_option('litres', 'url_www_litres_ru'), operational_option('litres', 'url_litres_ru')}:
            raise ValueError('Litres resource is outside the supported origin')
        sid = self.config.get('sid')
        if not isinstance(sid, str) or not sid.strip() or sid == '<SET ME>':
            raise ValueError('Set sources.litres.sid in the selected operational YAML')
        def fetch():
            response = self.http.request('GET', url, headers={**kwargs.get('headers', {}), 'Cookie': f'SID={sid};'}, check_status=False)
            try:
                self.http.buffer_response(response, self.directory)
                if '/auth/login/' in response.url:
                    raise SourceAccessError('Litres rejected SID; update sources.litres.sid')
                if response.status_code in {408, 429, 500, 502, 503, 504}:
                    response.raise_for_status()
                return response
            finally:
                response.close()
        return self.http.retry(fetch)
    def close(self):
        for driver in self.drivers:
            with contextlib.suppress(Exception):
                driver.quit()
        self.http.close()


def commit(runtime, items):
    update_records(runtime.manifest, items)
    runtime.manifest.checkpoint()


def discover(runtime, items):
    from bs4 import BeautifulSoup
    from . import litres_index as index
    from .litres_utils import get_hash
    mode = runtime.options.mode
    if mode in {'catalog', 'all'}:
        scan = runtime.manifest.data.get('litres_catalog')
        if scan is None or scan['complete']:
            scan = {'next_page': 1, 'complete': False, 'batches': []}
        resolver = index._ReaderContentTypeResolver()
        try:
            for _ in runtime.progress.track(range(runtime.settings.max_pages), "Catalog pages"):
                page = scan['next_page']
                url = f'{operational_option('litres', 'archive_url')}&page={page}'
                response = runtime.get(url)
                response.raise_for_status()
                index._raise_if_blocked(response.text, url)
                soup = BeautifulSoup(response.text, 'html.parser')
                parsed = index._parse_books(soup)
                if not parsed:
                    runtime.progress.emit('catalog_cards_missing', page=page)
                    raise ValueError('Catalog cards missing; cannot establish catalog completion')
                fingerprint = hashlib.sha256(json.dumps([b['url'] for b in parsed]).encode()).hexdigest()
                batches = scan.get('batches', [])
                if fingerprint in batches:
                    runtime.progress.emit('catalog_page_repeated', page=page)
                    raise ValueError('Repeated Litres catalog page')
                page_items = {}
                for book in runtime.progress.track(parsed, 'Catalog books on page'):
                    key = get_hash(book['url'])
                    existing = page_items.get(key, items.get(key, {})).copy()
                    page_items[key] = index._merge_book_details(existing, book, resolver)
                # Use explicit native next-page evidence, never the legacy fixed page count.
                next_page = any(f'page={page + 1}' in a.get('href', '') for a in soup.select('a[href]'))
                scan = {**scan, 'batches': [*batches, fingerprint],
                        'next_page': page + 1, 'complete': not next_page}
                runtime.manifest.data['litres_catalog'] = scan
                items.update(page_items)
                commit(runtime, page_items)
                runtime.summary['pages'] += 1
                if scan['complete']:
                    break
            if not scan['complete']:
                runtime.summary['stops'].append('discovery page cap')
        finally:
            resolver.close()
    if mode in {'candidates', 'all'}:
        from .litres_discover import discover_candidates
        discover_candidates()


def media_nodes(value):
    if isinstance(value, dict):
        if value.get('t') == 'img':
            yield value
        for child in value.values():
            yield from media_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from media_nodes(child)


def acquire(runtime, items, recheck):
    from . import litres_pdf as pdf, litres_text as text, litres_utils as utils
    from .litres_pdf_config import _get_pdf_browser_headless
    from .litres_metadata import capture_book_page_metadata
    selected = []
    for key, book in runtime.progress.track(items.items(), 'Books checked for download'):
        if book.get('imported_acquisition_complete') and not recheck:
            runtime.summary['skipped'] += 1
            if book.get('acquired') and not (book.get('pdf_file') or book.get('markdown_file') or book.get('finalized')) and len(selected) < runtime.settings.max_items:
                selected.append(key)
            continue
        if runtime.options.format not in {'all', book.get('content_type')}:
            continue
        if book.get('acquired') and not recheck:
            runtime.summary['skipped'] += 1
            if len(selected) < runtime.settings.max_items:
                selected.append(key)
            if runtime.finalize_during_download:
                finalize(runtime, items, [key])
            continue
        if recheck:
            book.pop('imported_acquisition_complete', None)
            book.pop('finalized', None)
        runtime.budget.start_item()
        try:
            if book['content_type'] == 'pdf':
                if recheck:
                    shutil.rmtree(runtime.directory / 'images' / str(book.get('file_id', 'missing')), ignore_errors=True)
                with utils.create_driver(headless=_get_pdf_browser_headless()) as driver:
                    session = runtime.session()
                    book['file_id'], book['full_pdf'] = pdf._get_file_id(
                        book['url'], session=session, driver=driver,
                        capture=partial(capture_book_page_metadata, book))
                    book['ext'] = pdf._get_page_extensions(book['file_id'], session=session, driver=driver)
                    pdf.download_page_images(book['file_id'], book['ext'], session=session, driver=driver, book_page_url=book['url'])
                paths = list((runtime.directory / 'images' / str(book['file_id'])).glob('*.png'))
                if len(paths) != len(book['ext']['pages'][0]['p']):
                    raise ValueError('PDF image inventory is incomplete')
            elif book['content_type'] == 'text':
                if recheck:
                    shutil.rmtree(runtime.directory / 'js' / key, ignore_errors=True)
                with utils.create_driver() as driver:
                    folder = Path(text._download_page_descriptions(book, driver))
                    decoded = []
                    for path in sorted(folder.glob('*.js')):
                        decoded.append(driver.execute_script('let c = ' + path.read_text() + '; return c;'))
                if not decoded:
                    raise ValueError('Empty text input')
                output = runtime.directory / 'markdown' / text._markdown_output_name(book)
                for node in media_nodes(decoded):
                    relative = Path(node['s'])
                    if relative.is_absolute() or '..' in relative.parts:
                        raise ValueError('Unsafe media filename')
                    target = output / 'media' / relative
                    response = runtime.get(book['resource_url'] + node['s'])
                    response.raise_for_status()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(response.content)
                decoded_path = folder / 'decoded.json'
                atomic_json(decoded_path, decoded)
                book['decoded_file'] = str(decoded_path)
                paths = list(folder.glob('*')) + list((output / 'media').rglob('*'))
            else:
                raise ValueError('Unknown Litres content type')
            book['inputs'] = [{'path': str(p), 'sha256': file_digests(p)[0]} for p in paths if p.is_file()]
            book['acquired'] = True
            book.pop('download_error', None)
            selected.append(key)
            runtime.summary['downloaded'] += 1
            if runtime.finalize_during_download:
                finalize(runtime, items, [key])
        except (BudgetStop, SourceAccessError):
            raise
        except Exception as error:
            failure = error_fields(error)
            book['download_error'] = failure['error']
            runtime.summary['errors'].append({'stage': 'download', 'record': key, **failure})
            runtime.progress.emit('download_failed', record=key, **failure)
        finally:
            commit(runtime, {key: book})
    return selected


def inputs_valid(book):
    return bool(book.get('inputs')) and all(Path(v['path']).is_file() and file_digests(Path(v['path']))[0] == v['sha256'] for v in book['inputs'])


def finalize(runtime, items, selected=None):
    from . import litres_text as text
    from .litres_pdf_assembly import _create_pdf
    runtime.offline = True
    try:
        keys = items.keys() if selected is None else selected
        for key in runtime.progress.track(keys, 'Books checked for finalization'):
            book = items[key]
            runtime.budget.check()
            if book.get('imported_acquisition_complete') and (book.get('pdf_file') or book.get('markdown_file') or book.get('finalized') or book.get('imported_outputs')):
                runtime.summary['skipped'] += 1
                continue
            if not book.get('acquired'):
                continue
            fingerprint = hashlib.sha256(json.dumps([book.get('inputs', []), runtime.config.get('pdf', {})], sort_keys=True).encode()).hexdigest()
            result = book.get('finalized', {})
            if result.get('fingerprint') == fingerprint:
                runtime.summary['skipped'] += 1
                continue
            if not inputs_valid(book):
                runtime.summary['awaiting_inputs'] = runtime.summary.get('awaiting_inputs', 0) + 1
                continue
            if selected is None:
                runtime.budget.start_item()
            book.pop('pdf_file', None)
            if book['content_type'] == 'pdf':
                book['full_name'] = Path(book['full_name']).name.replace('..', '_')
                target = runtime.directory / 'docs' / f"{book['full_name']}.pdf"
                target.unlink(missing_ok=True)
                path = Path(_create_pdf(book))
                book['pdf_file'] = str(path)
            else:
                decoded = json.loads(Path(book['decoded_file']).read_text())
                folder = runtime.directory / 'markdown' / text._markdown_output_name(book)
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / (folder.name + '.md')
                context = {'f': [], 'book': book, 'workdir': str(folder), 'footn_counter': 1}
                fragments = runtime.progress.track(decoded, 'Text fragments assembled')
                content = '\n\n'.join(text.textify(item, context) for fragment in fragments for item in fragment)
                content += '\n\n' + '\n\n'.join(context['f'])
                partial = path.with_suffix('.part')
                partial.write_text(content, encoding='utf-8')
                text._raise_if_preview_markdown(str(partial), book)
                partial.replace(path)
                book['markdown_file'] = str(path)
            if path.stat().st_size > runtime.settings.max_derived_pdf_bytes:
                path.unlink()
                raise ValueError('Derived output exceeds configured limit')
            book.pop('imported_outputs', None)
            book['finalized'] = {'path': str(path), 'sha256': file_digests(path)[0], 'fingerprint': fingerprint,
                                 'complete': book['content_type'] == 'text' or book.get('full_pdf') is True}
            runtime.summary['finalized'] = runtime.summary.get('finalized', 0) + 1
            commit(runtime, {key: book})
    finally:
        runtime.offline = False


def import_state(runtime, items):
    origin = Path(runtime.options.from_path).resolve()
    if origin == runtime.directory.resolve():
        raise ValueError('Import source and destination must differ')
    review = origin / 'candidates-review.tsv'
    if review.exists() and not (runtime.directory / review.name).exists():
        shutil.copy2(review, runtime.directory / review.name)
    for name in ('books-index.json', 'candidates-index.json'):
        path = origin / name
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        if name.startswith('books'):
            for key, book in data.items():
                if key not in items:
                    items[key] = book
        else:
            runtime.manifest.data['candidates'] = {**data, **runtime.manifest.data.get('candidates', {})}
            runtime.manifest.checkpoint()
    for book in items.values():
        for field in ('pdf_file', 'markdown_file'):
            if book.get(field):
                source = Path(book[field])
                if not source.is_absolute():
                    source = origin / source
                if source.is_file():
                    target = runtime.directory / ('docs' if field == 'pdf_file' else 'markdown') / source.name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if field == 'pdf_file':
                        from .litres_pdf_assembly import _is_valid_pdf_file
                        if not _is_valid_pdf_file(str(source)):
                            book.pop(field, None)
                            continue
                    else:
                        from .litres_text import _contains_preview_marker
                        if _contains_preview_marker(str(source)):
                            book.pop(field, None)
                            continue
                        target = runtime.directory / 'markdown' / source.parent.name / source.name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        if (source.parent / 'media').exists():
                            shutil.copytree(source.parent / 'media', target.parent / 'media', dirs_exist_ok=True)
                    if source.resolve() != target.resolve():
                        shutil.copy2(source, target)
                    book.setdefault('imported_outputs', {})[field] = {'path': str(target), 'sha256': file_digests(target)[0]}
                    book[field] = str(target)
                else:
                    book.pop(field, None)
    commit(runtime, items)


def execute(settings, command, *, recheck=False, log=print, options=None, checkpoint=None, status_data=None, progress=None):
    from .postgres_state import Repository
    from .commands import CommandOptions, validate
    options = options or CommandOptions(recheck=recheck)
    validate("litres", command, options)
    directory = settings.artifacts_root / 'litres'
    if command == 'status':
        manifest = Manifest(directory, 'litres', checkpoint=checkpoint, data=status_data if status_data is not None else Repository('litres').load_status())
        result = manifest.status()
        records = books(manifest)
        result['acquired'] = sum(bool(b.get('acquired') or b.get('imported_acquisition_complete')) for b in records.values())
        result['finalized'] = sum(bool(b.get('finalized') or b.get('imported_outputs') or (b.get('imported_acquisition_complete') and (b.get('pdf_file') or b.get('markdown_file')))) for b in records.values())
        from collections import Counter
        result['review_counts'] = dict(Counter(c.get('status', 'candidate') for c in manifest.data.get('candidates', {}).values()))
        result['catalog'] = manifest.data.get('litres_catalog', {})
        result['publications'] = manifest.data.get('publications', {})
        return result
    if command in {'discover', 'download', 'run', 'metadata'}:
        sid = settings.source_options.get('sid')
        if not isinstance(sid, str) or not sid.strip() or sid == '<SET ME>':
            raise ValueError('Set sources.litres.sid in the selected operational YAML')
    own_progress = progress is None
    if own_progress:
        summary = {'source': 'litres', 'command': command, 'id': uuid4().hex, 'started_at': now(), 'pages': 0, 'downloaded': 0, 'skipped': 0, 'requests': 0, 'network_retries': 0, 'errors': [], 'stops': []}
        progress = Progress(log, summary, settings, heartbeat=False)
    summary = progress.summary
    from .litres_utils import RUNTIME
    with contextlib.ExitStack() as resources:
        if own_progress:
            resources.enter_context(progress)
        progress.phase('load_postgres_state')
        resources.enter_context(source_lock(directory, 'litres'))
        manifest = Manifest(directory, 'litres', checkpoint=checkpoint)
        runtime = resources.enter_context(bound_runtime(RUNTIME, Runtime(settings, manifest, summary, options, progress)))
        runtime.finalize_during_download = command == 'run' and settings.discovery_deadline_seconds is not None
        items = books(manifest)
        progress.emit('state_loaded', records=len(items))
        try:
            with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
                commit(runtime, items)
                if command == 'import-state':
                    progress.phase('import_state')
                    import_state(runtime, items)
                if command in {'discover', 'run'}:
                    progress.phase('discovery')
                    try:
                        from .runtime_config import discovery_window
                        with discovery_window(settings):
                            discover(runtime, items)
                    except BudgetStop as error:
                        if command != 'run':
                            raise
                        summary['stops'].append(str(error))
                        progress.emit('budget_stop', reason=str(error))
                if command in {'download', 'run'}:
                    progress.phase('download')
                    selected = acquire(runtime, items, recheck)
                if command in {'finalize', 'run'}:
                    progress.phase('finalization')
                    finalize(runtime, items, selected if command == 'run' else None)
                if command == 'review':
                    progress.phase('review')
                    from . import litres_candidates as candidates
                    action = runtime.options.action
                    {'export': candidates.export_review, 'sync': candidates.sync_review, 'import': candidates.import_accepted}[action]()
                    if action == 'import':
                        items = books(manifest)
                if command == 'metadata':
                    progress.phase('metadata')
                    from .litres_metadata import scrap_metadata
                    scrap_metadata()
                    items = books(manifest)
        except BudgetStop as error:
            summary['stops'].append(str(error))
            progress.emit('budget_stop', reason=str(error))
        except Exception as error:
            failure = error_fields(error)
            if isinstance(error, SourceAccessError):
                failure['reason'] = str(error)
            summary['errors'].append({'stage': progress.stage, **failure})
            progress.emit('stage_failed', **failure)
        finally:
            progress.phase('save_postgres_state')
            if command in {'metadata', 'review'}:
                items = books(manifest)
            commit(runtime, items)
            summary.update(records=len(items), attempted_download_bytes=runtime.budget.bytes, started_items=runtime.budget.items, finished_at=now())
            summary['state_key'] = 'last_run'
            manifest.data['last_run'] = summary
            manifest.checkpoint()
    return summary
