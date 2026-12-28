"""Batch run timing agent on active deals, write results to stdout.

Re-predicts ALL Active deals on every run so estimates tighten as
milestones are observed; timing_predictions is append-only, so each run
adds one row per deal under one run_id (mars.writer =
'timeagent:batch') and readers take v_latest_timing_prediction.  Deals whose
status has flipped are excluded — the April-2026 batch predicted 28
deals that had already closed.  deal_outcome is not filtered (8 Active
deals with a NULL outcome went 5 months without a re-predict) and deals
without a target ticker run too, labelled no-ticker: the engine loads
by deal_pk.

    python -m scripts.batch_run            # table + batch40_results.json
    python -m scripts.batch_run --quiet    # cron: summary + failures only

    python -m scripts.batch_run --dry-run  # compare, write nothing
    python -m scripts.batch_run --dry-run --limit 25
    python -m scripts.batch_run --dry-run --deal-pk 93755 --deal-pk 93696

--dry-run runs this checkout's engine on the Active deals without
storing anything and prints each forecast beside the deal's latest
stored row (v_latest_timing_prediction): the shift in P50 / P75 / P90,
the approvals added and dropped, the timing base and the guidance flag.
The detail goes to batch_dry_run_<date>.json.  Use it to review an
engine change before it is deployed.

A deal counts as ok only when its timing_predictions row was written.  A
forecast that was computed but not stored is a FAIL line marked
NOT-STORED, and the process then exits 1 (TA-02).  Exit status: 0 = every
computed forecast was stored (pipeline failures are still listed as FAIL
lines, as before), 1 = at least one write failed.
"""
import argparse
import asyncio
import sys
import json
import logging
import warnings
from collections import Counter
from datetime import date, datetime, timezone

sys.stdout.reconfigure(encoding='utf-8')
logging.basicConfig(level=logging.WARNING)
warnings.filterwarnings('ignore')

from models.deal import DealInput
from pipeline.orchestrator import run_timing_estimation
from pipeline.step7_prediction_log import PredictionNotStoredError
from db.connection import get_pool, close_pool, set_run_context


async def main(quiet: bool = False) -> int:
    """Run the batch; returns the process exit status (see module doc)."""
    run_id = set_run_context("batch")
    pool = await get_pool()
    async with pool.acquire() as c:
        deals = await c.fetch("""
            SELECT d.deal_pk, t.ticker tgt,
                   CAST(d.deal_value_usd AS FLOAT) val,
                   d.closing_guidance_arbjournal aj
            FROM deals d
            -- OQ-N20: v1 parties -> v2 deal_parties + party_entities;
            -- one ticker per deal even with several target parties
            LEFT JOIN LATERAL (
                SELECT pt.ticker
                FROM deal_parties dp_t
                JOIN party_entities pt ON pt.party_id = dp_t.party_id
                WHERE dp_t.deal_pk = d.deal_pk
                  AND dp_t.role_type = 'target'
                  AND pt.ticker IS NOT NULL AND pt.ticker != ''
                ORDER BY pt.party_id
                LIMIT 1
            ) t ON true
            WHERE d.deal_status = 'Active'
            ORDER BY d.deal_value_usd DESC NULLS LAST
        """)

    started = datetime.now(timezone.utc)
    no_ticker = [d['deal_pk'] for d in deals if not d['tgt']]
    results = []
    for i, d in enumerate(deals):
        pk = d['deal_pk']
        tgt = d['tgt'] or 'no-ticker'
        if not quiet:
            sys.stderr.write(f'[{i+1}/{len(deals)}] {tgt} ')
        try:
            r = await run_timing_estimation(DealInput(deal_pk=pk))
            if not getattr(r, 'prediction_id', None):
                raise PredictionNotStoredError(
                    f'deal_pk={pk}: the pipeline returned no prediction_id',
                    report=r,
                )
            gr = r.guidance_reconciliation
            results.append({
                'tgt': r.target[:22], 'pk': pk,
                'p50': str(r.p50_close_date),
                'p75': str(r.p75_close_date),
                'crit': r.critical_path_jurisdiction[:10],
                'aj': str(d['aj'] or '-')[:12],
                'flag': gr.flag if gr else '-',
                'gap': gr.gap_days if gr else 0,
                'unexpl': gr.unexplained_days if gr else 0,
                'n_adj': len(gr.adjustments) if gr else 0,
                'comps': r.comparable_deals_used,
                'risks': len(r.risk_flags),
            })
            if not quiet:
                sys.stderr.write(f'OK\n')
        except Exception as e:
            not_stored = isinstance(e, PredictionNotStoredError)
            results.append({
                'tgt': tgt[:22], 'pk': pk,
                'p50': 'FAIL', 'flag': 'error',
                'gap': 0, 'unexpl': 0, 'aj': str(d['aj'] or '-')[:12],
                'err': str(e)[:200],
                'not_stored': not_stored,
            })
            if not quiet:
                sys.stderr.write('FAIL (not stored)\n' if not_stored
                                 else 'FAIL\n')

    await close_pool()

    ok = [r for r in results if r['p50'] != 'FAIL']
    fail = [r for r in results if r['p50'] == 'FAIL']
    not_stored = [r for r in fail if r.get('not_stored')]
    exit_status = 1 if not_stored else 0
    if quiet:
        secs = (datetime.now(timezone.utc) - started).total_seconds()
        print(f'{started:%Y-%m-%dT%H:%M:%SZ} batch_run: '
              f'{len(ok)}/{len(results)} ok, {len(fail)} failed, '
              f'{len(not_stored)} not-stored, '
              f'{len(no_ticker)} no-ticker, {secs:.0f}s  run_id={run_id}')
        if no_ticker:
            print(f'  no-ticker: {no_ticker}')
        for r in fail:
            tag = 'FAIL NOT-STORED' if r.get('not_stored') else 'FAIL'
            print(f'  {tag} deal_pk={r["pk"]} {r["tgt"]}: {r["err"]}')
        return exit_status
    print(f'=== {len(ok)}/{len(results)} succeeded, {len(fail)} failed, '
          f'{len(not_stored)} not stored (run_id={run_id}) ===\n')
    for r in fail:
        tag = 'FAIL NOT-STORED' if r.get('not_stored') else 'FAIL'
        print(f'{tag} deal_pk={r["pk"]} {r["tgt"]}: {r["err"]}')

    print(f'{"Target":24} {"P50":12} {"AJ Guide":12} {"Flag":14} {"Gap":>6} {"Unexp":>6} {"Adj":>4} {"Crit":10}')
    print('-' * 96)
    for r in ok:
        print(f'{r["tgt"]:24} {r["p50"]:12} {r["aj"]:12} {r["flag"]:14} {r["gap"]:>+6d} {r.get("unexpl",0):>6d} {r.get("n_adj",0):>4d} {r.get("crit",""):10}')

    flags = Counter(r['flag'] for r in ok)
    print(f'\nReconciliation flags:')
    for f, n in flags.most_common():
        print(f'  {f:20} {n:>3} deals')

    gaps = [r['gap'] for r in ok if r['flag'] not in ('no_guidance', 'error', '-')]
    if gaps:
        gaps_s = sorted(gaps)
        print(f'\nGap stats: median={gaps_s[len(gaps_s)//2]:+d}d  mean={sum(gaps)/len(gaps):+.0f}d  range={min(gaps):+d} to {max(gaps):+d}')

    unexpl = [r for r in ok if r.get('unexpl', 0) > 30]
    if unexpl:
        print(f'\nDeals with unexplained gap >30d: {len(unexpl)}')
        for r in sorted(unexpl, key=lambda x: -x['unexpl']):
            print(f'  {r["tgt"]:24} unexpl={r["unexpl"]}d  gap={r["gap"]:+d}d')

    at_risk = [r for r in ok
               if r['flag'] in ('schedule_past_guidance', 'guidance_passed')]
    if at_risk:
        print(f'\nGuidance at risk or passed: {len(at_risk)}')
        for r in at_risk:
            print(f'  {r["tgt"]:24} {r["flag"]}  gap={r["gap"]:+d}d')

    with open('batch40_results.json', 'w') as f:
        json.dump(results, f, indent=2, default=str)
    return exit_status


ACTIVE_DEALS_SQL = """
    SELECT d.deal_pk, t.ticker tgt,
           CAST(d.deal_value_usd AS FLOAT) val
    FROM deals d
    LEFT JOIN LATERAL (
        SELECT pt.ticker
        FROM deal_parties dp_t
        JOIN party_entities pt ON pt.party_id = dp_t.party_id
        WHERE dp_t.deal_pk = d.deal_pk
          AND dp_t.role_type = 'target'
          AND pt.ticker IS NOT NULL AND pt.ticker != ''
        ORDER BY pt.party_id
        LIMIT 1
    ) t ON true
    WHERE d.deal_status = 'Active'
      AND ($1::bigint[] IS NULL OR d.deal_pk = ANY($1::bigint[]))
    ORDER BY d.deal_value_usd DESC NULLS LAST
"""

LATEST_STORED_SQL = """
    SELECT deal_pk, prediction_date, model_version,
           p50_close_date, p75_close_date, p90_close_date,
           predicted_critical_path, jurisdictions_modeled
    FROM v_latest_timing_prediction
    WHERE deal_pk = ANY($1::bigint[])
"""


def _as_list(value) -> list:
    """A jsonb array as asyncpg returns it (text unless a codec is set)."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return list(value or [])


def _shift(new, old):
    return (new - old).days if new and old else None


def compare_with_stored(report, stored: dict | None) -> dict:
    """One dry-run forecast beside the deal's latest stored row."""
    gr = getattr(report, 'guidance_reconciliation', None)
    basis = getattr(report, 'timing_basis', None) or {}
    new_keys = set(getattr(report, 'jurisdictions_modeled', None) or [])
    old_keys = set(_as_list(stored.get('jurisdictions_modeled'))) if stored else set()
    row = {
        'tgt': (report.target or '')[:22],
        'new_p50': report.p50_close_date,
        'new_p75': report.p75_close_date,
        'new_p90': report.p90_close_date,
        'base': basis.get('base', '-'),
        'flag': gr.flag if gr else '-',
        'guidance': (gr.guidance_text if gr else '') or '',
        'schedule_p50': gr.schedule_p50_date if gr else None,
        'binding': (gr.binding_approval if gr else '') or '',
        'outside_flag': (gr.outside_date_flag if gr else '') or '',
        'p_extended': basis.get('p_extended_any'),
        'approvals': sorted(new_keys),
        'risks': [f.flag for f in getattr(report, 'risk_flags', None) or []],
        'stored': bool(stored),
    }
    if stored:
        row.update({
            'old_version': stored.get('model_version'),
            'old_date': stored.get('prediction_date'),
            'old_p50': stored.get('p50_close_date'),
            'old_p75': stored.get('p75_close_date'),
            'old_p90': stored.get('p90_close_date'),
            'd50': _shift(report.p50_close_date, stored.get('p50_close_date')),
            'd75': _shift(report.p75_close_date, stored.get('p75_close_date')),
            'd90': _shift(report.p90_close_date, stored.get('p90_close_date')),
            'added': sorted(new_keys - old_keys),
            'dropped': sorted(old_keys - new_keys),
        })
    return row


def _fmt_shift(v) -> str:
    return f'{v:+d}' if v is not None else '-'


def print_comparison(rows: list[dict], failures: list[dict]) -> None:
    print(f'=== DRY RUN: {len(rows)} computed, {len(failures)} failed, '
          f'nothing stored ===\n')
    for f in failures:
        print(f'FAIL deal_pk={f["pk"]} {f["tgt"]}: {f["err"]}')
    print(f'{"Target":22} {"pk":>6} {"Old ver":7} {"Old P50":10} '
          f'{"New P50":10} {"dP50":>5} {"dP75":>5} {"dP90":>5} '
          f'{"Base":14} {"Flag":22} Approvals +/-')
    print('-' * 132)
    for r in rows:
        change = ' '.join(
            [f'+{k}' for k in r.get('added', [])]
            + [f'-{k}' for k in r.get('dropped', [])])
        print(f'{r["tgt"]:22} {r["pk"]:>6} '
              f'{str(r.get("old_version") or "-"):7} '
              f'{str(r.get("old_p50") or "-"):10} {str(r["new_p50"]):10} '
              f'{_fmt_shift(r.get("d50")):>5} {_fmt_shift(r.get("d75")):>5} '
              f'{_fmt_shift(r.get("d90")):>5} {r["base"][:14]:14} '
              f'{r["flag"]:22} {change}')

    compared = [r for r in rows if r.get('d50') is not None]
    if compared:
        d50 = sorted(r['d50'] for r in compared)
        print(f'\nP50 shift, new minus stored ({len(compared)} deals): '
              f'median {d50[len(d50) // 2]:+d}d, '
              f'mean {sum(d50) / len(d50):+.0f}d, '
              f'range {d50[0]:+d} to {d50[-1]:+d}')
        for limit in (14, 30, 90):
            n = sum(1 for v in d50 if abs(v) > limit)
            print(f'  moved more than {limit:>2}d: {n}')
        print(f'  earlier: {sum(1 for v in d50 if v < 0)}   '
              f'later: {sum(1 for v in d50 if v > 0)}   '
              f'same: {sum(1 for v in d50 if v == 0)}')
        widths = [(r['new_p90'] - r['new_p50']).days
                  - (r['old_p90'] - r['old_p50']).days
                  for r in compared
                  if r['new_p90'] and r.get('old_p90') and r.get('old_p50')]
        if widths:
            widths.sort()
            print(f'  P50-to-P90 width change: median '
                  f'{widths[len(widths) // 2]:+d}d')
        versions = Counter(str(r.get('old_version')) for r in compared)
        print('  stored rows by version: ' + ', '.join(
            f'{v} x{n}' for v, n in versions.most_common()))
        print('\nLargest moves (read these by hand):')
        for r in sorted(compared, key=lambda x: -abs(x['d50']))[:15]:
            print(f'  {r["tgt"]:22} pk={r["pk"]:<6} {r["d50"]:+5d}d  '
                  f'{r["old_p50"]} -> {r["new_p50"]}  base={r["base"]}  '
                  f'guidance="{r["guidance"][:28]}"  '
                  f'last approval={r["binding"] or "-"}')
    new_only = [r for r in rows if not r['stored']]
    if new_only:
        print(f'\nNo stored row to compare: {len(new_only)} deals')

    print('\nTiming base:')
    for base, n in Counter(r['base'] for r in rows).most_common():
        print(f'  {base:32} {n:>3}')
    print('Guidance check:')
    for flag, n in Counter(r['flag'] for r in rows).most_common():
        print(f'  {flag:32} {n:>3}')
    outside = Counter(r['outside_flag'] for r in rows if r['outside_flag'])
    if outside:
        print('Outside date:')
        for flag, n in outside.most_common():
            print(f'  {flag:32} {n:>3}')
    added = Counter(k for r in rows for k in r.get('added', []))
    dropped = Counter(k for r in rows for k in r.get('dropped', []))
    if added:
        print('Approvals added: ' + ', '.join(
            f'{k} x{n}' for k, n in added.most_common(12)))
    if dropped:
        print('Approvals dropped: ' + ', '.join(
            f'{k} x{n}' for k, n in dropped.most_common(12)))


async def dry_run(limit: int | None = None,
                  deal_pks: list[int] | None = None,
                  out_path: str | None = None) -> int:
    """Run the engine on Active deals, store nothing, and compare each
    forecast with the deal's latest stored row.  Exit status 1 when a
    deal failed to compute."""
    pool = await get_pool()
    async with pool.acquire() as c:
        deals = await c.fetch(ACTIVE_DEALS_SQL, deal_pks or None)
        deals = list(deals)[:limit] if limit else list(deals)
        stored_rows = await c.fetch(
            LATEST_STORED_SQL, [d['deal_pk'] for d in deals])
    stored = {r['deal_pk']: dict(r) for r in stored_rows}

    rows, failures = [], []
    for i, d in enumerate(deals):
        pk = d['deal_pk']
        tgt = d['tgt'] or 'no-ticker'
        sys.stderr.write(f'[{i + 1}/{len(deals)}] {tgt} ')
        try:
            report = await run_timing_estimation(
                DealInput(deal_pk=pk), persist=False)
            row = compare_with_stored(report, stored.get(pk))
            row['pk'] = pk
            rows.append(row)
            sys.stderr.write('OK\n')
        except Exception as e:
            failures.append({'pk': pk, 'tgt': tgt[:22], 'err': str(e)[:200]})
            sys.stderr.write('FAIL\n')
    await close_pool()

    print_comparison(rows, failures)
    out_path = out_path or f'batch_dry_run_{date.today().isoformat()}.json'
    with open(out_path, 'w') as f:
        json.dump({'deals': rows, 'failures': failures}, f, indent=2,
                  default=str)
    print(f'\nDetail saved to {out_path}')
    return 1 if failures else 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Re-predict all Active deals')
    parser.add_argument('--quiet', action='store_true',
                        help='cron mode: summary line and failures only, '
                             'no table, no batch40_results.json')
    parser.add_argument('--dry-run', action='store_true',
                        help='store nothing; compare each forecast with the '
                             "deal's latest stored row")
    parser.add_argument('--limit', type=int, default=None,
                        help='with --dry-run: only the N largest deals')
    parser.add_argument('--deal-pk', type=int, action='append', default=None,
                        help='with --dry-run: only this deal (repeatable)')
    parser.add_argument('--out', type=str, default=None,
                        help='with --dry-run: path of the detail JSON')
    args = parser.parse_args()
    if args.dry_run:
        sys.exit(asyncio.run(dry_run(args.limit, args.deal_pk, args.out)))
    if args.limit or args.deal_pk or args.out:
        parser.error('--limit, --deal-pk and --out need --dry-run')
    sys.exit(asyncio.run(main(quiet=args.quiet)))
