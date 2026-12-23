#!/usr/bin/env python3
"""Score votes on the 196 gold tasks of #2509 against Amendment 4's corrected gold.

Same statistics as Amendment 4's script: accuracy on the tasks an arm answered,
its difference from the volunteers' on the tasks both answered with a 95%
bootstrap (10,000 draws, seed 2509), and coverage. Adds each arm's accuracy over
all 152 tasks with an unanswered task counted as wrong. A statistic with no
tasks to take it on is null, and an arm without a difference doesn't pass.
"""
import argparse, json, math, random, re
from pathlib import Path

M = {'a': 'a', 'b': 'b', 'neither': 'n', 'unsure': 'u', 'badcrop': 'x', 'notext': 't'}


def wilson(k, n, z=1.96):
    if n == 0:
        return [None, None]
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [c - h, c + h]


def score(gold, tasks, votes, vol):
    answered = [i for i in tasks if votes.get(i, 'u') in 'abn']
    cov = len(answered) / len(tasks)
    right = sum(votes[i] == gold[i] for i in answered)
    vcov = sum(sum(c in 'abn' for c in vol[i]) for i in tasks) / sum(len(vol[i]) for i in tasks)
    both = [i for i in answered if any(c in 'abn' for c in vol[i])]

    def vs(i):
        x = [c for c in vol[i] if c in 'abn']
        return sum(c == gold[i] for c in x) / len(x)

    d = [(votes[i] == gold[i]) - vs(i) for i in both]
    diff = lo = hi = None
    if d:
        diff = sum(d) / len(d)
        rng = random.Random(2509)
        bs = sorted(sum(d[rng.randrange(len(d))] for _ in d) / len(d) for _ in range(10000))
        lo, hi = bs[249], bs[9750]
    return {'n': len(tasks), 'answered': len(answered), 'right': right,
            'coverage': cov, 'volunteer_coverage': vcov, 'accuracy': right / len(answered) if answered else None,
            'accuracy_95': wilson(right, len(answered)), 'right_of_all': right / len(tasks),
            'volunteer_accuracy': sum(map(vs, both)) / len(both) if both else None, 'both': len(both),
            'difference': diff, 'difference_95': [lo, hi],
            'passes': diff is not None and diff >= 0 and lo > -0.05 and cov >= vcov - 0.10}


def side(body, truth, word):
    """The option (a or b) that reads `word`, or n when neither reader is right."""
    if truth == 'neither':
        return 'n'
    bare = lambda w: re.sub(r'^\W+|\W+$', '', w).lower()
    hits = [o for o in 'ab' if body[o] == word] or [o for o in 'ab' if bare(body[o]) == bare(word)]
    if len(hits) != 1:
        raise SystemExit(f'{word!r} is not one of {body["a"]!r}, {body["b"]!r}')
    return hits[0]


def f3(x, sign=''):
    return 'none' if x is None else f'{x:{sign}.3f}'


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--tasks', type=Path, required=True)
    p.add_argument('--volunteers', type=Path, required=True)
    p.add_argument('--corrections', type=Path, required=True, help='edge/check/gold-corrections/a4-2509.jsonl')
    p.add_argument('--votes', action='append', required=True, metavar='ARM=FILE')
    p.add_argument('--out', type=Path)
    a = p.parse_args()
    body = {t['id']: t['body'] for t in map(json.loads, open(a.tasks))}
    ids = sorted(body)
    pairs = [s.split(':') for s in a.volunteers.read_text().strip().split(',')]
    assert len(ids) == len(pairs) == 196
    gold = {i: g for i, (g, _) in zip(ids, pairs)}
    vol = {i: v for i, (_, v) in zip(ids, pairs)}
    for l in open(a.corrections):
        c = json.loads(l)
        if c['id'] not in gold:
            raise SystemExit(f"unknown task {c['id']}")
        if c['action'] == 'drop':
            del gold[c['id']]
        else:
            if 'gold' in c:
                was, now = M[c['gold_was']], M[c['gold']]
            else:  # the English rows name the right word, not the option
                was = side(body[c['id']], c['truth_was'], c['truth_word_was'])
                now = side(body[c['id']], c['truth'], c['truth_word'])
            assert gold[c['id']] == was, c
            gold[c['id']] = now
    kept = sorted(gold)
    out = {}
    for spec in a.votes:
        arm, f = spec.split('=', 1)
        votes = {}
        for l in open(f):
            r = json.loads(l)
            votes[r['task']] = M[r['choice']]
        out[arm] = {'missing': sum(i not in votes for i in kept)}
        for g in ('en', 'de', 'pooled'):
            t = [i for i in kept if g == 'pooled' or i.startswith('en-') == (g == 'en')]
            r = out[arm][g] = score(gold, t, votes, vol)
            print(f"{arm:22} {g:6} {r['right']}/{r['answered']}/{r['n']} acc {f3(r['accuracy'])} vol {f3(r['volunteer_accuracy'])} "
                  f"diff {f3(r['difference'], '+')} [{f3(r['difference_95'][0], '+')}, {f3(r['difference_95'][1], '+')}] "
                  f"cov {r['coverage']:.3f}/{r['volunteer_coverage']:.3f} of-all {r['right_of_all']:.3f} "
                  f"{'' if g == 'pooled' else 'PASS' if r['passes'] else 'no'}")
    if a.out:
        a.out.write_text(json.dumps(out, indent=1) + '\n')


if __name__ == '__main__':
    main()
