"""Publish verified LitRes documents to Backblaze and register them in the catalog."""
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
from html import escape, unescape
import os
import mimetypes
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import quote, unquote, urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from . import catalog_publication as catalog, publication
from .catalog_operations import DocumentOperationBusy, document_operation
from .files import file_digests
from .native_records import update_records
from .network import BudgetStop
from .state import Manifest, now


IMAGE = re.compile(
    r'(?<!\\)!\[(?P<alt>(?:\\.|[^\]\\\n])*)\]\('
    r'(?P<path>media/[^\n]*?)(?: "(?P<caption>[^"\n]*)")?\)'
)
TERMINAL = {'complete', 'duplicate'}


class MissingInputs(ValueError):
    """The local document or its media must be rebuilt before publication."""


def configuration(settings):
    config = publication.configuration(settings)
    catalog_url = settings.source_options.get('database_url')
    try:
        catalog_db = make_url(catalog_url)
        progress_db = make_url(settings.database.get('url') or (None if settings.file_only else os.getenv('DATABASE_URL')))
        drivers = {'postgres', 'postgresql', 'postgresql+psycopg'}
        if catalog_db.drivername not in drivers or progress_db.drivername not in drivers:
            raise ValueError
    except Exception:
        raise ValueError('Configure separate PostgreSQL URLs for database.url and sources.litres.database_url') from None
    if (catalog_db.host, catalog_db.port or 5432, catalog_db.database) == (
            progress_db.host, progress_db.port or 5432, progress_db.database):
        raise ValueError('LitRes catalog and ingestion must use different databases')
    endpoint = urlsplit(config.get('endpoint_url') or '')
    if endpoint.scheme != 'https' or not endpoint.hostname or not endpoint.hostname.endswith('.backblazeb2.com'):
        raise ValueError('Configure the Backblaze HTTPS endpoint in storage.s3.endpoint_url')
    if config['bucket'] != 'ttdocs':
        raise ValueError('Configure ttdocs in storage.s3.bucket for LitRes')
    return catalog_url


def destination(settings):
    return {**publication.destination(settings), 'prefix': ''}


def _item(record):
    observations = record.get('observations', [])
    return observations[-1]['metadata'] if observations else record


def _output(item):
    field = {'pdf': 'pdf_file', 'text': 'markdown_file'}.get(item.get('content_type'))
    return item.get('finalized') or item.get('imported_outputs', {}).get(field) or {}


def _matches(steps, output, target, catalog_url):
    return bool(output.get('sha256') and steps.get('source_sha256') == output['sha256']
                and steps.get('destination') == target
                and steps.get('catalog') == _catalog_identity(catalog_url))


def _catalog_identity(url):
    if not url:
        return None
    try:
        parsed = make_url(url)
        return [parsed.host, parsed.port or 5432, parsed.database]
    except (ArgumentError, ValueError):
        return None


def counts(settings, data):
    try:
        target = destination(settings)
        catalog_url = settings.source_options.get('database_url')
    except ValueError:
        target, catalog_url = None, None
    states = Counter()
    for key, record in data['records'].items():
        output = _output(_item(record))
        steps = data.get('publications', {}).get(key, {})
        if output.get('sha256'):
            matched = _matches(steps, output, target, catalog_url)
            states[steps['status'] if matched else 'pending'] += 1
    return {name: states[name] for name in ('pending', 'duplicate', 'complete')}


def restore_missing(settings, data, directory):
    """Make lost local inputs eligible for reacquisition during run."""
    changes = {}
    target = destination(settings)
    for key, record in data['records'].items():
        item = _item(record)
        output = _output(item)
        steps = data.get('publications', {}).get(key, {})
        if _matches(steps, output, target, settings.source_options['database_url']):
            if steps['status'] in TERMINAL or (steps.get('objects') and not steps.get('awaiting_inputs')):
                continue
        needs_full = bool(output and output.get('complete') is not True)
        if output.get('path') and not needs_full and not steps.get('awaiting_inputs'):
            path = directory / output['path']
            if path.is_file() and file_digests(path)[0] == output['sha256']:
                continue
        if not (item.get('acquired') or item.get('imported_acquisition_complete') or output):
            continue
        item = deepcopy(item)
        if not needs_full and item.get('inputs') and all(
                Path(value['path']).is_file() and file_digests(value['path'])[0] == value['sha256']
                for value in item['inputs']):
            if not item.pop('finalized', None):
                continue
        else:
            for field in ('acquired', 'imported_acquisition_complete', 'finalized', 'imported_outputs',
                          'pdf_file', 'markdown_file', 'inputs'):
                item.pop(field, None)
        changes[key] = item
    if changes:
        update_records(Manifest(directory, 'litres', data=data), changes)
    return bool(changes)


def _object(path, bucket, key, mime):
    sha256, md5, size = file_digests(path)
    return dict(bucket=bucket, key=key, sha256=sha256, md5=md5, size=size, mime=mime)


def _markdown(path, endpoint, input_hashes):
    images = {}

    def figure(match):
        relative = unquote(match['path'])
        image = path.parent / relative
        if not image.resolve().is_relative_to(path.parent.resolve() / 'media') or not image.is_file():
            raise MissingInputs('Markdown references a missing or invalid local image')
        if relative not in images:
            mime = mimetypes.guess_type(image.name)[0]
            if not mime or not mime.startswith('image/'):
                raise ValueError('Unsupported Markdown image type')
            info = _object(image, 'ttimgs', '', mime)
            if input_hashes and input_hashes.get(image.resolve()) != info['sha256']:
                raise MissingInputs('Markdown image hash does not match the recorded input')
            info['key'] = f"litres/{info['sha256']}{image.suffix.lower()}"
            images[relative] = (image, info)
        url = f"{endpoint}/ttimgs/{quote(images[relative][1]['key'])}"
        alt = escape(unescape(re.sub(r'\\([\\\]])', r'\1', match['alt'])))
        caption = unescape(match['caption'] or '').strip()
        caption_html = f'\n  <figcaption>{escape(caption)}</figcaption>' if caption else ''
        return ('\n\n<figure style="text-align: center; margin: 1em 0;">\n'
                f'  <img alt="{alt}" src="{escape(url)}" '
                'style="max-width: 800px; width: 50%; height: auto;">'
                f'{caption_html}\n</figure>\n\n')

    content = IMAGE.sub(figure, path.read_text(encoding='utf-8'))
    content = re.sub(r'\n{3,}(?=<figure style="text-align: center; margin: 1em 0;">)|(?<=</figure>)\n{3,}',
                     '\n\n', content)
    return content, list(images.values())


def _prepare(path, item, target, temp, max_bytes):
    if path.suffix.lower() == '.pdf' and item.get('content_type') == 'pdf':
        from .litres_pdf_assembly import _is_valid_pdf_file
        if not _is_valid_pdf_file(str(path)):
            raise ValueError('Invalid finalized PDF')
        mime, suffix, media = 'application/pdf', '.pdf', []
    elif path.suffix.lower() == '.md' and item.get('content_type') == 'text':
        from .litres_text import _contains_preview_marker
        if _contains_preview_marker(path):
            raise ValueError('LitRes Markdown is a preview')
        input_hashes = {Path(value['path']).resolve(): value['sha256'] for value in item.get('inputs', [])}
        content, media = _markdown(path, target['endpoint_url'].rstrip('/'), input_hashes)
        path = temp / 'document.md'
        path.write_text(content, encoding='utf-8')
        mime, suffix = 'text/markdown', '.md'
    else:
        raise ValueError('Unsupported finalized LitRes document')
    if path.stat().st_size > max_bytes:
        raise ValueError('Published document exceeds the configured size limit')
    document = _object(path, target['bucket'], '', mime)
    document['key'] = document['md5'] + suffix
    return [*media, (path, document)]


def _metadata(item):
    raw = item.get('metadata')
    if not isinstance(raw, dict):
        return None
    fields = ('publisher', 'isbn', 'publish_date', 'created_by', 'summary', 'age_limit', 'properties_raw')
    details = {field: raw[field] for field in fields if raw.get(field)}
    if not details:
        return None
    details.update({field: item[field] for field in ('title', 'author', 'url', 'litres_language')
                    if item.get(field)})
    return details


def _finish(get_client, operation, steps, paths, metadata, budget, save):
    status = catalog.document_status(operation, steps, require_yandex=False, require_upstream=False)
    if status != 'new':
        saved = metadata is not None and catalog.insert_upstream_metadata(operation, metadata)
        return (status if steps.get('verified_objects') else 'duplicate'), saved
    client = get_client()
    verified_objects = []
    for info in steps['objects']:
        budget.check()
        args = (info['bucket'], info['key'])
        hashes = (info['md5'], info['sha256'], info['size'])
        path = paths.get(args)
        if path is None:
            verified = publication.object_info(client, *args, *hashes)
            if verified is None:
                steps['awaiting_inputs'] = True
                return 'pending', False
        else:
            verified = publication.verify_or_upload_object(
                client, *args, path, *hashes, info['mime'], before_upload=operation.check)
        verified_objects.append(verified)
    steps['verified_objects'] = verified_objects
    steps['s3'] = verified_objects[-1]
    steps.pop('awaiting_inputs', None)
    save()
    budget.check()
    operation.check()
    created, saved = catalog.register_document(
        operation, steps, metadata, mime_type=steps['objects'][-1]['mime'])
    if not created and metadata is not None:
        saved = catalog.insert_upstream_metadata(operation, metadata)
    return ('complete' if created else 'duplicate'), saved


def publish(settings, data, directory, save, summary, budget, *, available_only=False,
            record_keys=None, asset_keys=None, progress=None):
    catalog_url = settings.source_options['database_url']
    target = destination(settings)
    states = data.setdefault('publications', {})
    keys = data['records'].keys() if record_keys is None else tuple(record_keys)
    backfill = {}
    for key in keys:
        steps = states.get(key, {})
        if steps.get('status') not in TERMINAL or not steps.get('md5'):
            continue
        item = _item(data['records'][key])
        if _matches(steps, _output(item), target, catalog_url) and (metadata := _metadata(item)):
            backfill[key] = metadata
    missing = set()
    if backfill:
        budget.check()
        try:
            missing = catalog.missing_upstream_metadata(catalog_url, (states[key]['md5'] for key in backfill))
        except RuntimeError as error:
            from .run_logging import error_fields
            failure = error_fields(error)
            summary.setdefault('errors', []).append({'stage': 'upstream_metadata', **failure})
            if progress is not None:
                progress.emit('upstream_metadata_lookup_failed', **failure)
    with ExitStack() as resources:
        client = None

        def get_client():
            nonlocal client
            if client is None:
                client = publication.create_client(settings)
                resources.callback(client.close)
            return client

        if progress is not None and record_keys is None:
            keys = progress.track(keys, 'Books checked for publication')
        for key in keys:
            item = _item(data['records'][key])
            output = _output(item)
            if not output.get('sha256') or not output.get('path'):
                continue
            steps = states.get(key, {})
            matches = _matches(steps, output, target, catalog_url)
            can_reconcile = bool(matches and steps.get('objects'))
            path = Path(output['path'])
            if not path.is_absolute():
                path = directory / path
            try:
                if matches and steps['status'] in TERMINAL:
                    if key in backfill and steps['md5'] in missing:
                        budget.check()
                        with document_operation(catalog_url, steps['md5']) as operation:
                            if catalog.insert_upstream_metadata(operation, backfill[key]):
                                summary['upstream_metadata_saved'] = summary.get('upstream_metadata_saved', 0) + 1
                                missing.discard(steps['md5'])
                    continue
                if output.get('complete') is not True:
                    summary['awaiting_full_verification'] = summary.get('awaiting_full_verification', 0) + 1
                    continue
                if not path.is_file() and not can_reconcile:
                    if not available_only:
                        summary['awaiting_inputs'] = summary.get('awaiting_inputs', 0) + 1
                    continue
                budget.start_item()
                with TemporaryDirectory(prefix='litres-publish-') as temp:
                    paths = {}
                    prepared = None
                    if path.is_file():
                        try:
                            if file_digests(path)[0] != output['sha256']:
                                raise MissingInputs('Finalized LitRes output hash has changed')
                            prepared = _prepare(path, item, target, Path(temp), settings.max_derived_pdf_bytes)
                        except MissingInputs:
                            if not can_reconcile:
                                states[key] = dict(status='pending', source_sha256=output['sha256'],
                                                   destination=target, catalog=_catalog_identity(catalog_url),
                                                   awaiting_inputs=True)
                                save()
                                raise
                    if prepared:
                        objects = [info for _, info in prepared]
                        paths = {(info['bucket'], info['key']): local for local, info in prepared}
                        document = objects[-1]
                        if not can_reconcile or steps['objects'] != objects:
                            steps = dict(status='pending', source_sha256=output['sha256'],
                                         destination=target, catalog=_catalog_identity(catalog_url),
                                         md5=document['md5'], objects=objects,
                                         s3={'url': f"{target['endpoint_url'].rstrip('/')}/{document['bucket']}/{document['key']}"})
                    with document_operation(catalog_url, steps['md5']) as operation:
                        states[key] = steps
                        save()
                        status, metadata_saved = _finish(
                            get_client, operation, steps, paths, _metadata(item), budget, save)
                        if metadata_saved:
                            summary['upstream_metadata_saved'] = summary.get('upstream_metadata_saved', 0) + 1
                        steps['status'] = status
                        if status in TERMINAL:
                            steps.pop('awaiting_inputs', None)
                            steps['finished_at'] = now()
                        if status == 'complete':
                            artifact = publication.PublishableArtifact(key, output.get('id', output['path']),
                                                                      path, output['sha256'], {})
                            data.setdefault('s3_publications', {})[publication.receipt_key(artifact)] = {
                                'destination': target, 'sha256': output['sha256'], 'record': key,
                                'artifact': artifact.identity, 'objects': steps['objects'], 'completed_at': now()}
                        save()
                        counter = {'complete': 's3_published', 'duplicate': 'duplicates',
                                   'pending': 'awaiting_inputs'}[status]
                        summary[counter] = summary.get(counter, 0) + 1
            except BudgetStop:
                raise
            except MissingInputs as error:
                summary['awaiting_inputs'] = summary.get('awaiting_inputs', 0) + 1
                summary.setdefault('errors', []).append({
                    'stage': 'publication', 'record': key, 'error': str(error)})
                if progress is not None:
                    progress.emit('publication_deferred', record=key, reason=str(error))
            except DocumentOperationBusy:
                summary.setdefault('warnings', []).append({
                    'stage': 'publication', 'record': key, 'error': 'DocumentOperationBusy', 'retryable': True})
                if progress is not None:
                    progress.emit('publication_deferred', record=key, error='DocumentOperationBusy', retryable=True)
            except Exception as error:
                from .run_logging import error_fields
                failure = error_fields(error)
                summary.setdefault('errors', []).append({'stage': 'publication', 'record': key, **failure})
                if progress is not None:
                    progress.emit('publication_failed', record=key, **failure)
