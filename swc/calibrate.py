"""Aggregate-only chronological calibration. No network or wallet addresses in output."""
from .score import score_wallets, wilson_lb

DAY = 86400

def profiles(rows, base):
    """Fixed hypotheses; no changing thresholds to fit the test period."""
    usable = [r for r in rows if not r['flags']]
    return {
        'elite': [r for r in rows if r['qualified']],
        'smart': [r for r in usable if r['n'] >= 5 and r['wins'] >= 3 and r['devs'] >= 3
                  and r['edge'] > 0 and r['rate15'] > base.get('base15', 1)
                  and r['holdout_n'] >= 1 and r['rate_half2'] > base.get('base', 1)],
        'watch': [r for r in usable if r['n'] >= 5 and r['wins'] >= 3 and r['devs'] >= 3
                  and r['rate'] > base.get('base', 1)
                  and r['rate15'] > base.get('base15', 1)],
    }

def metrics(candidates, test):
    ids = {r['wallet'] for r in candidates}
    rows = [r for r in test if r['wallet'] in ids]
    n = sum(r['n'] for r in rows)
    k = sum(r['wins'] for r in rows)
    k15 = sum(round(r['rate15'] * r['n']) for r in rows)
    return dict(selected=len(ids), returning=len(rows), entries=n, wins5=k, wins15=k15,
                rate5=round(k/n, 4) if n else None, rate15=round(k15/n, 4) if n else None,
                wilson5=round(wilson_lb(k,n), 4) if n else None,
                repeat_wallets=sum(r['n'] >= 3 for r in rows),
                winning_wallets=sum(r['wins'] > 0 for r in rows))

def report(entries, paths, deployer, mult, by_day, now, days, launches):
    if days < 24:
        raise ValueError('calibration requires at least 24 days')
    test_days = days // 3
    split = now - test_days * DAY
    train_days = days - test_days
    # Training labels must have matured by the cut. Only tokens launched in the
    # unseen period may enter the evaluation sample, even for different wallets.
    train, train_base = score_wallets(entries, paths, deployer, mult, by_day, split, window_days=train_days)
    unseen = [e for e in entries if e['ts'] >= split and launches.get(e['token'], 0) >= split]
    test, test_base = score_wallets(unseen, paths, deployer, mult, by_day, now, window_days=test_days)
    full, full_base = score_wallets(entries, paths, deployer, mult, by_day, now, window_days=days)
    counts = {name: len(rs) for name, rs in profiles(full, full_base).items()}
    report = {
        'days': {'train': train_days, 'test': test_days, 'label_embargo_hours': 72.25},
        'train': train_base, 'test': test_base,
        'full_counts': counts,
        'full_filters': {key: sum(key in r['flags'] for r in full) for key in ('spray','stale','one-dev')},
        'full_ge5': sum(r['n'] >= 5 for r in full),
        'full_ge5_ge3devs': sum(r['n'] >= 5 and r['devs'] >= 3 for r in full),
        'full_ge5_ge3devs_wilson_positive': sum(r['n'] >= 5 and r['devs'] >= 3 and r['edge'] > 0 for r in full),
        'evaluation': {name: metrics(rs, test) for name, rs in profiles(train, train_base).items()},
    }
    return report
