"""Improve the improver (step 6 of the 7 Nov 2026 plan): versioned judges, compared on unseen cases by value per cost.

The judge is the part of RSIE that turns what the owner typed into described mistakes, so it decides what RSIE can learn
from. Each version (model, reasoning effort, brief) lives in improvers/judge/registry.json with its parent, so there is
an archive of alternatives with lineage and a one-line rollback (set another version active).

compare() runs two versions on the holdout set (tests/fixtures/holdout_surfaces.jsonl: Codex and Hermes turns
labelled by hand, never used to write a brief) and scores each by F1 on "real correction" and by tokens. A candidate
replaces the active version only by the rule in PROMOTE, applied by code, not by the model that wrote it.

  python -I improver.py compare v2            compare v2 against the active version; promote if the rule says so
  python -I improver.py active                print the active version
"""
import argparse
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import correction_intake as ci  # noqa: E402

import os  # noqa: E402
import shutil  # noqa: E402

SEED = HERE / 'improvers' / 'judge'
# Versions the loop writes must outlive a release, so the live registry sits in the RSIE home, seeded from the repo.
ROOT = Path(os.environ.get('RSIE_IMPROVER_HOME') or Path.home() / '.rsie' / 'improvers' / 'judge')
if not (ROOT / 'registry.json').is_file() and SEED.is_dir():
    shutil.copytree(SEED, ROOT, dirs_exist_ok=True)
REGISTRY = ROOT / 'registry.json'
HOLDOUT = HERE / 'tests' / 'fixtures' / 'holdout_surfaces.jsonl'
PROMOTE = ('A candidate becomes active when its F1 is at least 0.02 above the active version, or when its F1 is '
           'within 0.01 of it and it uses at most 80% of the tokens.')


def registry():
    return json.loads(REGISTRY.read_text(encoding='utf-8'))


def save(reg):
    REGISTRY.write_text(json.dumps(reg, indent=1, ensure_ascii=False) + '\n', encoding='utf-8')


def version(name=None):
    reg = registry()
    name = name or reg['active']
    entry = next(v for v in reg['versions'] if v['name'] == name)
    brief = (ROOT / entry['brief']).read_text(encoding='utf-8') if entry.get('brief') else None
    return dict(entry, brief_text=brief)


def judge_kwargs(name=None):
    """Arguments for correction_intake.codex_judge from a registry version (the active one by default)."""
    try:
        v = version(name)
    except (OSError, ValueError, StopIteration, KeyError):
        return {}
    return {'model': v['model'], 'effort': v['effort'], 'brief': v['brief_text']}


def holdout(path=HOLDOUT):
    """Hand-labelled turns with the agent's replies around them, as the judge sees live candidates."""
    items = [json.loads(l) for l in Path(path).read_text(encoding='utf-8').splitlines() if l.strip()]
    for item in items:
        item.update({'owner_quote': item['text'], 'owner_turn': item['text']})
    return items


def score(items, verdicts):
    tp = fp = fn = 0
    for i in items:
        v = verdicts.get(i['id']) or {}
        said = v.get('verdict') == 'real' and not ci.described(dict(v, owner_quote=i['text']))
        real = i['label'] == 'real'
        tp += said and real
        fp += said and not real
        fn += real and not said
    p = tp / (tp + fp) if tp + fp else 1.0
    r = tp / (tp + fn) if tp + fn else 1.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    graded = sum(1 for i in items if i['id'] in verdicts)
    return {'precision': round(p, 3), 'recall': round(r, 3), 'f1': round(f1, 3), 'tp': tp, 'fp': fp, 'fn': fn,
            'graded': graded, 'n': len(items)}


def run_version(name, items):
    with tempfile.TemporaryDirectory() as tmp:
        log = Path(tmp) / 'cost.jsonl'
        verdicts = ci.codex_judge(items, cost_log=log, **judge_kwargs(name))
        rows = [json.loads(l) for l in log.read_text(encoding='utf-8').splitlines()] if log.is_file() else []
    tokens = sum(int(r.get('tokens') or 0) for r in rows)
    seconds = round(sum(float(r.get('seconds') or 0) for r in rows), 1)
    return verdicts, dict(score(items, verdicts), tokens=tokens, seconds=seconds)


def decide(active, candidate):
    if candidate['graded'] < candidate['n'] or active['graded'] < active['n']:
        return False, 'not every case was graded'
    if candidate['f1'] >= active['f1'] + 0.02:
        return True, 'F1 higher by %.3f' % (candidate['f1'] - active['f1'])
    if candidate['f1'] >= active['f1'] - 0.01 and active['tokens'] and candidate['tokens'] <= 0.8 * active['tokens']:
        return True, 'same F1 within 0.01 at %.0f%% of the tokens' % (100.0 * candidate['tokens'] / active['tokens'])
    return False, 'does not meet the promotion rule'


def compare(candidate, evidence_dir=None):
    reg = registry()
    incumbent = reg['active']
    items = holdout()
    results = {}
    for name in (incumbent, candidate):
        verdicts, measured = run_version(name, items)
        results[name] = measured
        if evidence_dir:
            Path(evidence_dir).mkdir(parents=True, exist_ok=True)
            (Path(evidence_dir) / ('verdicts-%s.json' % name)).write_text(json.dumps(verdicts, indent=1, ensure_ascii=False), encoding='utf-8')
    promote, why = decide(results[incumbent], results[candidate])
    entry = {'at': dt.datetime.now().isoformat(timespec='seconds'), 'active': incumbent, 'candidate': candidate,
             'holdout': str(HOLDOUT.name), 'results': results, 'rule': PROMOTE, 'promoted': promote, 'why': why}
    reg.setdefault('comparisons', []).append(entry)
    for v in reg['versions']:
        if v['name'] == candidate:
            v['status'] = 'active' if promote else 'archived'
            v['measured'] = results[candidate]
        elif v['name'] == incumbent:
            v['measured'] = results[incumbent]
            if promote:
                v['status'] = 'archived'
    if promote:
        reg['active'] = candidate
    save(reg)
    return entry


TRAINING = HERE / 'tests' / 'fixtures' / 'owner_turns.jsonl'
PROPOSER_BRIEF = """You improve the brief that grades an owner's typed turns for an AI-agent mistake ledger. You cannot run
shell commands; use only the text below.

Below is the current brief, then the turns it graded wrongly on a labelled training set (label = the hand label,
said = what the brief produced). Write a revised brief that fixes these error patterns without breaking the rest.
Rules for your answer:
- Output the complete revised brief and nothing else.
- Keep the placeholders {{keys}}, {{reasons}} and {{known}} exactly once each, and keep the JSON output format.
- Every literal curly brace in the brief must be doubled ({{{{ and }}}}), as in the current brief.
- End with a line containing exactly: Turns:

CURRENT BRIEF:
{brief}

ERRORS:
{errors}
"""


def valid_template(text):
    try:
        text.format(keys='k', reasons='r', known='n')
    except (KeyError, IndexError, ValueError):
        return False
    return all(p in text for p in ('{keys}', '{reasons}', '{known}')) and text.rstrip().endswith('Turns:')


def propose(cost_log=None):
    """Grade the training fixture with the active version and have GPT write the next candidate from its errors."""
    reg = registry()
    active = version()
    items = [json.loads(l) for l in TRAINING.read_text(encoding='utf-8').splitlines() if l.strip()]
    for item in items:
        item.update({'owner_quote': item['text'], 'owner_turn': item['text']})
    verdicts = ci.codex_judge(items, cost_log=cost_log, **judge_kwargs())
    errors = []
    for i in items:
        v = verdicts.get(i['id']) or {}
        said = 'real' if v.get('verdict') == 'real' and not ci.described(dict(v, owner_quote=i['text'])) else 'reject'
        if (said == 'real') != (i['label'] == 'real'):
            errors.append(json.dumps({'turn': i['text'][:400], 'label': i['label'], 'said': said,
                                      'judge_reason': v.get('reason'), 'judge_actual': v.get('actual')}, ensure_ascii=False))
    if not errors:
        return None
    text = ci.run_codex(PROPOSER_BRIEF.format(brief=active['brief_text'], errors='\n'.join(errors)),
                        active['model'], 'high', 1800, 'propose', cost_log, len(errors)).strip()
    if text.startswith('```'):
        text = text.strip('`').split('\n', 1)[-1]
    text = text.rstrip() + '\n'
    if not valid_template(text):
        return None
    name = 'v%d' % (max(int(v['name'][1:]) for v in reg['versions'] if v['name'][1:].isdigit()) + 1)
    (ROOT / (name + '.txt')).write_text(text, encoding='utf-8')
    reg['versions'].append({'name': name, 'parent': active['name'], 'model': active['model'], 'effort': active['effort'],
                            'brief': name + '.txt', 'status': 'candidate', 'created': dt.date.today().isoformat(),
                            'note': 'proposed by GPT from %d training-set errors of %s' % (len(errors), active['name'])})
    save(reg)
    return name


def cycle(cost_log=None, every_days=7):
    """The weekly improver loop: propose a candidate from training errors, compare on the holdout, promote by rule."""
    reg = registry()
    last = max((c['at'] for c in reg.get('comparisons') or []), default='')
    if last and dt.datetime.fromisoformat(last) > dt.datetime.now() - dt.timedelta(days=every_days):
        return {'skipped': 'last comparison %s' % last}
    name = propose(cost_log)
    if not name:
        return {'skipped': 'no candidate (no training errors or the proposal was not a valid brief)'}
    return compare(name)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('compare'); p.add_argument('candidate'); p.add_argument('--evidence')
    p = sub.add_parser('cycle'); p.add_argument('--cost-log'); p.add_argument('--every-days', type=int, default=7)
    sub.add_parser('active')
    a = ap.parse_args()
    if a.cmd == 'cycle':
        print(json.dumps(cycle(a.cost_log, a.every_days), indent=1))
    elif a.cmd == 'active':
        v = version()
        print(json.dumps({k: v[k] for k in ('name', 'model', 'effort', 'brief', 'parent')}))
    else:
        print(json.dumps(compare(a.candidate, a.evidence), indent=1))


if __name__ == '__main__':
    main()
