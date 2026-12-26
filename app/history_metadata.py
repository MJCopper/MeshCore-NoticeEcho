"""Lossless, content-addressed classification snapshots for recorded history."""
import copy
import hashlib
import json

SCHEMA = """
CREATE TABLE IF NOT EXISTS notice_catalogue_snapshots (
 id TEXT PRIMARY KEY, payload TEXT NOT NULL
);
"""


def compact(conn, metadata):
    selection = metadata.get('notice_selection')
    catalogue = selection.get('catalogue') if isinstance(selection, dict) else None
    if not isinstance(catalogue, dict) or 'dimensions' not in catalogue:
        return metadata
    payload = json.dumps(catalogue, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
    identity = hashlib.sha256(payload.encode()).hexdigest()
    conn.execute('INSERT OR IGNORE INTO notice_catalogue_snapshots VALUES (?,?)', (identity, payload))
    result = copy.deepcopy(metadata)
    result['notice_selection']['catalogue'] = {k: catalogue[k] for k in ('version','reviewed','source') if k in catalogue}
    result['notice_selection']['catalogue']['snapshot_id'] = identity
    return result


def expand(conn, metadata):
    selection = metadata.get('notice_selection')
    catalogue = selection.get('catalogue') if isinstance(selection, dict) else None
    identity = catalogue.get('snapshot_id') if isinstance(catalogue, dict) else None
    if identity:
        row = conn.execute('SELECT payload FROM notice_catalogue_snapshots WHERE id=?', (identity,)).fetchone()
        if row is None:
            raise RuntimeError('Recorded classification snapshot is missing: '+identity)
        metadata['notice_selection']['catalogue'] = json.loads(row[0])
    return metadata
