"""Read-only mistake ledger import and explicit corrective-action backlog."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from rsie_core import WorkflowError, read_config, require


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False).encode('utf8')


def files(source):
    path = Path(source).resolve(strict=True)
    if path.is_dir():
        return sorted(p.resolve() for p in path.glob('*.jsonl') if p.name != 'sessions.jsonl')
    require(path.is_file() and path.suffix == '.jsonl' and path.name != 'sessions.jsonl', 'Expected mistake JSONL file or directory')
    return [path]


def import_source(state, source, source_agent):
    scope = str(Path(source).resolve())
    old_scope = next((s for s in state['imports'] if s['source'] == scope), None)
    missing = not Path(source).exists()
    require(not missing or old_scope is not None, 'Source does not exist and was never imported: ' + scope)
    paths = [] if missing else files(source)
    snapshots, parsed, errors = [], [], []
    for path in paths:
        data = path.read_bytes()
        snapshots.append({'path': str(path), 'sha256': sha(data), 'source_agent': source_agent})
        for line, text in enumerate(data.decode('utf-8-sig').splitlines(), 1):
            if not text.strip():
                continue
            try:
                record = json.loads(text)
                require(isinstance(record, dict), 'Record must be an object')
                require(isinstance(record.get('id'), str) and record['id'].strip(), 'Record id missing')
                require(record.get('correction') is None or isinstance(record['correction'], str), 'Correction must be text or unknown')
                if source_agent:
                    require(record.get('agent_id') in (None, source_agent), 'Source agent mismatch')
                agent = record.get('agent_id') or source_agent
                key = sha(canonical([agent, record['id']]))
                parsed.append((key, record, {'path': str(path), 'line': line, 'source_sha256': sha(data), 'source_agent': agent}))
            except (ValueError, WorkflowError) as exc:
                errors.append({'path': str(path), 'line': line, 'error': str(exc)})
    require(not errors, 'Import refused atomically; invalid rows: ' + json.dumps(errors))
    incoming = {}
    for key, record, location in parsed:
        if key in incoming:
            require(incoming[key]['record'] == record, 'Conflicting duplicate identity: ' + record['id'])
            incoming[key]['locations'].append(location)
        else:
            incoming[key] = {'record': record, 'locations': [location]}
    for snapshot in snapshots:
        snapshot['rows'] = [{'key': key, 'record': record, 'provenance': location}
                            for key, record, location in parsed if location['path'] == snapshot['path']]
    entry = {'source': scope, 'files': snapshots, 'record_ids': sorted(incoming), 'raw_rows': len(parsed),
             'duplicate_rows': len(parsed) - len(incoming), 'missing': missing}
    removed_paths = {f['path'] for f in old_scope['files'] if not Path(f['path']).exists()} if old_scope else set()
    if missing:
        entry['prior_files'] = old_scope.get('prior_files', old_scope['files'])
    imports = copy.deepcopy([s for s in state['imports'] if s['source'] != scope])
    replacements = {s['path']: s for s in snapshots}
    for previous in imports:
        previous['files'] = [f for f in previous['files'] if f['path'] not in removed_paths]
        previous['missing'] = not Path(previous['source']).exists()
        for index, old in enumerate(previous['files']):
            if old['path'] in replacements:
                replacement = replacements[old['path']]
                require(old['source_agent'] == replacement['source_agent'], 'Overlapping source agent interpretation conflicts')
                previous['files'][index] = replacement
    imports.append(entry)
    for snapshot_scope in imports:
        rows = [row for f in snapshot_scope['files'] for row in f.get('rows', [])]
        snapshot_scope['record_ids'] = sorted({row['key'] for row in rows})
        snapshot_scope['raw_rows'] = len(rows)
        snapshot_scope['duplicate_rows'] = len(rows) - len(snapshot_scope['record_ids'])
    # Each physical file contributes rows once, regardless of directory/file scopes.
    merged = {}
    for snapshot in unique_sources(imports):
        rows = snapshot.get('rows')
        require(rows is not None, 'Older backlog snapshot needs reimport before combining sources: ' + snapshot['path'])
        for row in rows:
            key, record, location = row['key'], row['record'], row['provenance']
            if key in merged:
                require(merged[key]['record'] == record, 'Conflicting duplicate identity across sources: ' + record['id'])
                merged[key]['locations'].append(location)
            else:
                merged[key] = {'record': record, 'locations': [location]}
    imported = changed = removed = 0
    for key, value in merged.items():
        old = state['records'].get(key)
        history = copy.deepcopy(old['history']) if old else []
        if old and old['record'] != value['record']:
            history.append({'record': old['record'], 'provenance': old['provenance']})
            changed += 1
        elif not old:
            imported += 1
        agent = value['locations'][0]['source_agent']
        state['records'][key] = {'id': key, 'record': value['record'], 'provenance': value['locations'],
                                 'history': history, 'source_present': True,
                                 'group_id': group_id(value['record'], key, agent), 'source_agent': agent}
    for key in state['records'].keys() - merged.keys():
        if state['records'][key]['source_present']:
            removed += 1
        state['records'][key]['source_present'] = False
    state['imports'] = imports
    for gid in state['triage']:
        if state['triage'][gid].get('evidence_sha256') != group_evidence(state, gid):
            state['triage'][gid]['stale'] = True
    return {'imported': imported, 'changed': changed, 'removed': removed, **counts(state)}


def group_id(record, key, agent):
    pattern = record.get('recurrence_key')
    return 'group-' + sha(canonical([agent, pattern]))[:24] if isinstance(pattern, str) and pattern.strip() else 'unresolved-' + key[:16]


def group_evidence(state, gid):
    return sha(canonical(sorted((key, r['record']) for key, r in state['records'].items()
                                if r['group_id'] == gid and r['source_present'] and r['record'].get('status') != 'duplicate')))


def counts(state):
    present = [r for r in state['records'].values() if r['source_present']]
    raw_rows = sum(len(s['rows']) for s in unique_sources(state['imports']))
    return {'records': len(present), 'active_records': sum(r['record'].get('status') != 'duplicate' for r in present),
            'duplicate_markers': sum(r['record'].get('status') == 'duplicate' for r in present),
            'raw_rows': raw_rows,
            'duplicate_rows': raw_rows - len(present),
            'retained_missing': sum(not r['source_present'] for r in state['records'].values())}


def unique_sources(imports):
    sources = {}
    for entry in imports:
        for snapshot in entry['files']:
            old = sources.get(snapshot['path'])
            require(old is None or old == snapshot, 'Conflicting snapshots for physical source: ' + snapshot['path'])
            sources[snapshot['path']] = snapshot
    return list(sources.values())


def rules(state):
    out = {}
    for item in state['records'].values():
        if not item['source_present'] or item['record'].get('status') == 'duplicate':
            continue
        gid = item['group_id']
        group = out.setdefault(gid, {'id': gid, 'source_agent': item['source_agent'],
                                    'pattern': item['record'].get('recurrence_key'),
                                    'record_ids': [], 'corrections': [], 'disposition': 'untriaged'})
        group['record_ids'].append(item['id'])
        correction = item['record'].get('correction')
        if correction not in group['corrections']:
            group['corrections'].append(correction)
        if gid in state['triage']:
            group.update(state['triage'][gid])
    return list(out.values())


def fresh(state):
    require(state['imports'], 'Import source ledgers first')
    for entry in state['imports']:
        try:
            if entry.get('missing'):
                require(not Path(entry['source']).exists(), 'Previously missing source reappeared; reimport required')
                continue
            current = files(entry['source'])
            require([str(p) for p in current] == [f['path'] for f in entry['files']], 'Source inventory changed; reimport required')
            for f in entry['files']:
                require(sha(Path(f['path']).read_bytes()) == f['sha256'], 'Source changed; reimport required: ' + f['path'])
        except OSError as exc:
            raise WorkflowError('Source unavailable; reimport required: ' + str(exc)) from exc


def save(path, state):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(state, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp and tmp.exists():
            tmp.unlink()


def validate_links(config, links):
    require(isinstance(links, list), 'Links must be a list')
    if not links:
        return
    core = json.loads(Path(config['state_path']).read_text(encoding='utf-8-sig'))
    require(core.get('schema') == 2 and core.get('agent_id') == config['agent_id'], 'Core schema/agent identity mismatch')
    for link in links:
        require(isinstance(link, dict) and set(link) == {'kind', 'id'}, 'Links require kind and id')
        require(link['kind'] in ('tasks', 'signals', 'observations', 'proposals'), 'Unsupported link kind')
        require(isinstance(link['id'], str) and link['id'] in core.get(link['kind'], {}), 'Unknown core reference')


def publish_output(path, result):
    """Publish a fully written file exclusively; never expose a partial export."""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf8', dir=path.parent, delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(result, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        # Same-directory hard link provides atomic exclusive creation on this host.
        os.link(tmp, path)
    finally:
        if tmp and tmp.exists():
            tmp.unlink()


def run(args):
    config = read_config(args.config)
    def configured(value):
        return (Path(config['base_dir']) / value).resolve()
    path = Path(config['state_path']).with_suffix('.mistakes.json')
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(path.suffix + '.lock')
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise WorkflowError('Mistake backlog busy: ' + str(lock))
    os.close(fd)
    try:
        state = json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {
            'schema': 1, 'agent_id': config['agent_id'], 'records': {}, 'imports': [], 'triage': {}}
        require(state.get('schema') == 1 and state.get('agent_id') == config['agent_id'], 'Backlog schema/agent identity mismatch')
        if args.command == 'import':
            result = import_source(state, configured(args.source), args.source_agent)
            save(path, state)
        elif args.command == 'triage':
            action = json.loads(configured(args.file).read_text(encoding='utf-8-sig')) if args.file else {
                name: getattr(args, name) for name in ('disposition', 'diagnosis', 'action', 'acceptance_check', 'reason')}
            require(isinstance(action, dict), 'Triage must be an object')
            require(not set(action) - {'disposition', 'diagnosis', 'action', 'acceptance_check', 'reason', 'links'}, 'Unsupported triage fields')
            require(args.group in {r['id'] for r in rules(state)}, 'Unknown active group')
            require(action.get('disposition') in ('candidate', 'defer', 'reject', 'already-covered'), 'Invalid disposition')
            for field in ('diagnosis', 'acceptance_check', 'reason'):
                require(isinstance(action.get(field), str) and action[field].strip(), 'Missing nonempty field: ' + field)
            if action['disposition'] == 'candidate':
                require(isinstance(action.get('action'), str) and action['action'].strip(), 'Missing action')
            else:
                require(isinstance(action.get('reason'), str) and action['reason'].strip(), 'Missing reason')
            links = action.get('links', [])
            validate_links(config, links)
            previous = state['triage'].get(args.group)
            history = previous.get('history', []) + [{k: v for k, v in previous.items() if k != 'history'}] if previous else []
            state['triage'][args.group] = {**action, 'history': history, 'stale': False,
                                          'evidence_sha256': group_evidence(state, args.group)}
            save(path, state)
            result = state['triage'][args.group]
        elif args.command == 'export':
            fresh(state)
            selected = [r for r in rules(state) if r['disposition'] == 'candidate' and not r.get('stale')]
            for rule in selected:
                validate_links(config, rule.get('links', []))
            require(all(all(isinstance(c, str) and c.strip() for c in r['corrections']) for r in selected), 'Unknown corrections cannot back candidate rules')
            result = {'agent_id': state['agent_id'], 'status': 'candidate-only', 'adopted': False, 'improved': None,
                      'rules': selected,
                      'unresolved': [r['id'] for r in rules(state) if r['disposition'] == 'untriaged' or r.get('stale')],
                      'sources': copy.deepcopy(state['imports']), 'counts': counts(state)}
            if args.group:
                require(args.group in {r['id'] for r in selected}, 'Group requires current candidate triage')
                rule = next(r for r in selected if r['id'] == args.group)
                result = {**rule, 'schema': 'rsie-action-export-v1', 'action_id': rule['id'], 'agent_id': state['agent_id'], 'status': 'candidate-only', 'adopted': False,
                          'improved': None, 'sources': [dict(p, record_id=r['record']['id'])
                                                      for r in state['records'].values() if r['id'] in rule['record_ids']
                                                      for p in r['provenance']]}
            if args.output:
                output = configured(args.output)
                require(output != path and output != Path(config['state_path']), 'Cannot overwrite state')
                publish_output(output, result)
        else:
            sources = []
            for f in unique_sources(state['imports']):
                p = Path(f['path'])
                sources.append({**{k: v for k, v in f.items() if k != 'rows'},
                                'freshness': 'missing' if not p.exists() else
                                'current' if sha(p.read_bytes()) == f['sha256'] else 'changed'})
            for snapshot in state['imports']:
                if snapshot.get('missing'):
                    sources.append({'path': snapshot['source'], 'freshness': 'missing',
                                    'sha256': None, 'prior_files': snapshot.get('prior_files', [])})
            result = {'agent_id': state['agent_id'], 'records': list(state['records'].values()), 'rules': rules(state),
                      'sources': sources, 'counts': counts(state)}
        return result
    finally:
        lock.unlink()


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise WorkflowError(message)


def main(argv=None):
    try:
        parser = Parser(description=__doc__)
        parser.add_argument('--config', required=True)
        sub = parser.add_subparsers(dest='command', required=True, parser_class=Parser)
        imp = sub.add_parser('import')
        imp.add_argument('--source', required=True)
        imp.add_argument('--source-agent')
        sub.add_parser('list')
        export = sub.add_parser('export')
        export.add_argument('group', nargs='?')
        export.add_argument('--output')
        triage = sub.add_parser('triage')
        triage.add_argument('group')
        triage.add_argument('--file')
        for field in ('disposition', 'diagnosis', 'action', 'acceptance-check', 'reason'):
            triage.add_argument('--' + field)
        result = run(parser.parse_args(argv))
        print(json.dumps({'ok': True, 'result': result}, ensure_ascii=True, indent=2))
        return 0
    except (WorkflowError, OSError, ValueError, TypeError, KeyError) as exc:
        print(json.dumps({'ok': False, 'error': str(exc)}, ensure_ascii=True))
        return 1


if __name__ == '__main__':
    sys.exit(main())
