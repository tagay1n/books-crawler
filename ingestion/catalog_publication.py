"""Catalog registration after verified document uploads; the catalog owns MD5 indexing."""
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB

from .database import transaction
from .state import now


def require_shared_database():
    """Reject the old progress-only endpoint before any crawler writes."""
    with transaction() as connection:
        ready = connection.scalar(text("""
            SELECT to_regclass('ingestion.bookkeeping') IS NOT NULL
               AND to_regclass('monocorpus.downloaded_documents') IS NOT NULL
               AND to_regclass('monocorpus.catalog_documents') IS NOT NULL
               AND to_regclass('monocorpus.catalog_locations') IS NOT NULL
               AND to_regclass('monocorpus.library_upstream_metadata') IS NOT NULL
        """))
    if not ready:
        raise RuntimeError('Select the shared PostgreSQL database with ingestion and monocorpus schemas')


def document_status(connection, steps, *, require_yandex=True, require_upstream=True):
    """Decide new/duplicate/our recovered publication in one database snapshot."""
    yandex, s3 = steps.get('yandex'), steps.get('s3')
    yandex = yandex if isinstance(yandex, dict) else {}
    s3 = s3 if isinstance(s3, dict) else {}
    return connection.scalar(text("""
        SELECT CASE
            WHEN NOT EXISTS (SELECT 1 FROM monocorpus.downloaded_documents
                             WHERE md5=decode(:md5,'hex')) THEN 'new'
            WHEN EXISTS (
                SELECT 1 FROM monocorpus.catalog_locations y
                WHERE y.md5=:md5 AND y.provider='s3' AND y.purpose='primary'
                  AND y.locator=:url
            ) AND (NOT :require_yandex OR EXISTS (
                SELECT 1 FROM monocorpus.catalog_locations y
                WHERE y.md5=:md5 AND y.provider='yandex' AND y.purpose='source'
                  AND y.source_path=:path
            )) AND (NOT :require_upstream OR EXISTS (SELECT 1 FROM monocorpus.library_upstream_metadata WHERE md5=:md5))
            THEN 'complete' ELSE 'duplicate'
        END
    """), {'md5': steps['md5'], 'path': yandex.get('path'), 'url': s3.get('url'), 'require_yandex': require_yandex,
            'require_upstream': require_upstream})


def insert_upstream_metadata(connection, md5, metadata):
    if metadata is None:
        return False
    statement = text("""
        INSERT INTO monocorpus.library_upstream_metadata(md5,payload_json)
        SELECT :md5, :payload
        WHERE EXISTS (SELECT 1 FROM monocorpus.catalog_documents WHERE md5=:md5)
          AND EXISTS (SELECT 1 FROM monocorpus.downloaded_documents WHERE md5=decode(:md5,'hex'))
        ON CONFLICT(md5) DO NOTHING
        RETURNING md5
    """).bindparams(bindparam('payload', type_=JSONB))
    return connection.scalar(statement, {'md5': md5, 'payload': metadata}) is not None


def missing_upstream_metadata(md5s):
    """Find live catalog documents eligible for a metadata backfill."""
    md5s = sorted(set(md5s))
    if not md5s:
        return set()
    statement = text("""
        SELECT d.md5 FROM monocorpus.catalog_documents d
        JOIN monocorpus.downloaded_documents r ON r.md5=decode(d.md5, 'hex')
        WHERE d.md5 IN :md5s
          AND NOT EXISTS (SELECT 1 FROM monocorpus.library_upstream_metadata m WHERE m.md5=d.md5)
    """).bindparams(bindparam('md5s', expanding=True))
    missing = set()
    with transaction() as connection:
        for start in range(0, len(md5s), 250):
            missing.update(connection.scalars(statement, {'md5s': md5s[start:start + 250]}))
    return missing


def _registered(connection, md5):
    return connection.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM monocorpus.downloaded_documents WHERE md5=decode(:md5,'hex'))
    """), {'md5': md5})


def register_document(connection, steps, metadata, *, mime_type="application/pdf"):
    """Preserve existing catalog decisions and commit metadata, locations and MD5 together."""
    s3 = steps['s3']
    md5 = steps['md5']
    if _registered(connection, md5):
        return False, False
    payload = {'md5': md5, 'mime_type': mime_type,
               'full': True, 'sharing_restricted': False, 'document_url': s3['url'],
               'primary_storage_size': s3['size'], 'primary_storage_etag': s3['etag'],
               'primary_storage_verified_at': now()}
    if steps.get('yandex'):
        payload['ya_path'] = steps['yandex']['path']
    # Insert-only policy: the explicit empty update allowlist preserves every
    # existing Yandex, derived, review and primary-storage field on conflict.
    statement = text("""
        SELECT monocorpus.catalog_upsert(
            'document', :payload, ARRAY['md5']::text[], ARRAY[]::text[])
    """).bindparams(bindparam('payload', type_=JSONB))
    connection.execute(statement, {'payload': payload})
    if not _registered(connection, md5):
        raise RuntimeError('Catalog document registration did not add its MD5 to the registry')
    return True, insert_upstream_metadata(connection, md5, metadata)
