"""Precision and recall of owner-correction intake on the labelled fixture.

  python -I correction_eval.py                       screen only (deterministic, no model)
  python -I correction_eval.py --judge out.json      screen, then the Codex judge on what passed; verdicts saved
  python -I correction_eval.py --verdicts out.json   score saved verdicts again without calling the model

Positive class: "real" (the turn corrects a specific agent mistake). Everything else (praise, fragment,
instruction, venting, not-about-agent) must not become a record.
"""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import correction_intake as ci  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / 'tests' / 'fixtures' / 'owner_turns.jsonl'


def load(path=FIXTURE):
    return [json.loads(l) for l in Path(path).read_text(encoding='utf-8').splitlines() if l.strip()]


def score(items, predicted):
    tp = sum(1 for i in items if i['label'] == 'real' and predicted[i['id']])
    fp = sum(1 for i in items if i['label'] != 'real' and predicted[i['id']])
    fn = sum(1 for i in items if i['label'] == 'real' and not predicted[i['id']])
    precision = tp / (tp + fp) if tp + fp else 1.0
    recall = tp / (tp + fn) if tp + fn else 1.0
    wrong = [{'id': i['id'], 'label': i['label'], 'predicted': predicted[i['id']], 'text': i['text'][:140]}
             for i in items if (i['label'] == 'real') != bool(predicted[i['id']])]
    by_label = {}
    for i in items:
        row = by_label.setdefault(i['label'], {'n': 0, 'kept': 0})
        row['n'] += 1
        row['kept'] += bool(predicted[i['id']])
    return {'n': len(items), 'tp': tp, 'fp': fp, 'fn': fn, 'precision': round(precision, 3),
            'recall': round(recall, 3), 'by_label': by_label, 'errors': wrong}


def with_context(item):
    ctx = ci.context_for(item['source_path'], item['anchor']) if item.get('source_path') else None
    return {'id': item['id'], 'owner_quote': item['text'], 'owner_turn': (ctx or {}).get('owner_turn') or item['text'],
            'agent_before': (ctx or {}).get('agent_before', ''), 'agent_after': (ctx or {}).get('agent_after', '')}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--fixture', default=str(FIXTURE))
    ap.add_argument('--judge', help='call the Codex judge and save verdicts here')
    ap.add_argument('--verdicts', help='score verdicts saved earlier')
    a = ap.parse_args()
    items = load(a.fixture)
    passed = {i['id']: ci.screen(i['text'])[0] for i in items}
    report = {'screen': score(items, passed)}
    verdicts = None
    if a.judge:
        todo = [with_context(i) for i in items if passed[i['id']]]
        verdicts = ci.codex_judge(todo)
        Path(a.judge).write_text(json.dumps(verdicts, indent=1, ensure_ascii=False), encoding='utf-8')
    elif a.verdicts:
        verdicts = json.loads(Path(a.verdicts).read_text(encoding='utf-8'))
    if verdicts is not None:
        missing = [i for i in passed if passed[i] and i not in verdicts]
        final = {}
        for i in items:
            v = verdicts.get(i['id'])
            final[i['id']] = bool(passed[i['id']] and v and v.get('verdict') == 'real'
                                  and not ci.described(dict(v, owner_quote=i['text'])))
        report['screen+judge'] = score(items, final)
        report['screen+judge']['ungraded'] = missing
    print(json.dumps(report, indent=1, ensure_ascii=False))


if __name__ == '__main__':
    main()
