from datetime import datetime, timedelta, timezone
import unittest

from app.cel import Checkpoint
from app.structure_breadth import InstrumentEvidence, StructureBreadth, confirmed_developments, distribution
from tests.test_structural_intelligence import history


END = datetime(2026, 11, 29, 0, 9, tzinfo=timezone.utc)
CP = Checkpoint('0753b041-2fcc-4da9-8c62-9af34f94ffca', 5)


def development(category, days, *, order=1, lifecycle='original', publication=3):
    return dict(category=category, confirmed_at=END - timedelta(days=days),
                publication_no=publication, confirmation_order=order, lifecycle_id=lifecycle)


def symbol(events=(), *, enough=True, unavailable=None):
    rows = [{"occurred_at": END - timedelta(days=25), "event_type": "MRZ_MIGRATED"}
            for _ in range(4 if enough else 1)]
    return InstrumentEvidence(rows, list(events), [], "descending", END - timedelta(days=30), END, unavailable)


def evaluate(evidence, days=5):
    return evidence.evaluate(END - timedelta(days=days), END)


def canonical(midpoints):
    return [{**row, 'lifecycle_id': 'root', 'evidence_id': row['event_key'], 'version_id': 'v'+row['event_key'],
             'verification': 'prospective', 'publication_no': row['sequence']}
            for row in history(midpoints)]


class StructureBreadthTests(unittest.TestCase):
    def test_rolling_breadth_ages_out_without_new_evidence(self):
        for days in (1, 5, 20):
            with self.subTest(days=days):
                boundary = END - timedelta(days=days)
                confirmed_at = boundary + timedelta(seconds=10)
                evidence = symbol([{**development("LH", days), "confirmed_at": confirmed_at}])
                self.assertEqual(evidence.evaluate(boundary, END)["outcome"], "LH")
                self.assertEqual(evidence.evaluate(confirmed_at, END + timedelta(seconds=10))["outcome"],
                                 "no_development")

    def test_reference_fixture_reconciles_mutually_exclusive_contributors(self):
        fixtures = {'NBIS': ('HL', 'HH'), 'IREN': ('HL',), 'CRWV': ('LH', 'LL'),
                    'HIVE': ('LL', 'HL'), 'HUT': (), 'MSTR': ('HL', 'HH')}
        results = [{'member_id': name, **evaluate(symbol(development(cat, 4-i) for i, cat in enumerate(categories)))}
                   for name, categories in fixtures.items()]
        totals = distribution(results)
        self.assertEqual(totals['counts'], {'HH': 2, 'HL': 2, 'LH': 0, 'LL': 1,
                                           'no_development': 1, 'insufficient': 0, 'unavailable': 0})
        self.assertEqual(totals['contributors'], {'HH': ['NBIS', 'MSTR'], 'HL': ['IREN', 'HIVE'], 'LH': [], 'LL': ['CRWV']})
        self.assertEqual(totals['percentages'], {'HH': 33, 'HL': 33, 'LH': 0, 'LL': 17})
        self.assertEqual(sum(totals['counts'].values()), totals['member_count'])
        self.assertEqual(next(r for r in results if r['member_id'] == 'CRWV')['earlier'][0]['category'], 'LH')

    def test_latest_period_membership_and_exclusive_transitions(self):
        for earlier, latest in [('LH','LL'), ('LL','HL'), ('HL','HH'), ('HH','LH'), ('HH','HH')]:
            with self.subTest(earlier=earlier, latest=latest):
                evidence = symbol([development(earlier, 4), development(latest, .2)])
                self.assertEqual([evaluate(evidence, days)['outcome'] for days in (1,5,20)], [latest]*3)
        evidence = symbol([development('HL', 3)])
        self.assertEqual([evaluate(evidence, days)['outcome'] for days in (1,5,20)], ['no_development','HL','HL'])
        self.assertEqual(evaluate(symbol([development('LH', 1)]), 1)['outcome'], 'no_development')
        self.assertEqual(evaluate(symbol([development('LH', 0)]), 1)['outcome'], 'LH')

    def test_developing_does_not_replace_confirmed_and_anchor_link_is_distinct(self):
        rows = canonical([100, 110, 95, 105, 80, 105, 90, 115])
        before = confirmed_developments(rows[:-1], CP)
        after = confirmed_developments(rows, CP)
        self.assertEqual(before[-1]['category'], 'LL')
        event = after[-1]
        self.assertEqual((event['category'], event['maturity'], event['midpoint'], event['previous']['midpoint']),
                         ('HL', 'confirmed', '90', '80'))
        self.assertEqual((event['pivot']['evidence_id'], event['confirmation']['evidence_id']), ('e7','e8'))
        self.assertEqual(event['confirmed_at'], rows[-1]['occurred_at'])
        extension_then_turn = confirmed_developments(canonical([100, 90, 95, 92, 97, 101, 95]), CP)
        self.assertEqual(sum(x['pivot']['evidence_id'] == 'e6' for x in extension_then_turn), 1)
        self.assertEqual(confirmed_developments(canonical([100, 110, 120, 130]), CP), [])

    def test_unresolved_replacement_and_ambiguous_latest_do_not_fall_back(self):
        evidence = symbol([development('LH', 4), development('LL', 2)])
        evidence.retractions.append({'occurred_at': END - timedelta(days=3), 'publication_no': 4})
        self.assertEqual(evaluate(evidence)['reason'], 'ambiguous_replacement')
        self.assertEqual(evaluate(symbol([development('LL', 2), development('HH', 2, lifecycle='second')]))['reason'],
                         'ambiguous_confirmation_order')
        self.assertEqual(evaluate(symbol([development('LH', 2), development('LL', 2, order=2)]))['outcome'], 'LL')

    def test_coverage_and_overlapping_groups(self):
        evidence = {'A': symbol([development('HH', .2)]), 'B': symbol(enough=False),
                    'C': symbol(unavailable='publication_pending'), 'D': symbol()}
        groups = [{'id': i, 'updated_at': END} for i in (1,2)]
        memberships = {'A': groups, 'B': groups[:1], 'C': groups[:1], 'D': groups[1:]}
        result = StructureBreadth._aggregate(END - timedelta(days=1), END, evidence,
                                             {s: {'instrument_id': s} for s in ('A','B','D')}, memberships, groups)
        self.assertEqual(result['summary']['member_count'], 4)
        self.assertEqual(result['summary']['contributors']['HH'], ['A'])
        self.assertEqual(result['groups']['1']['contributors']['HH'], ['A'])
        self.assertEqual(result['groups']['2']['contributors']['HH'], ['A'])
        self.assertEqual(result['groups']['1']['percentages']['HH'], 33)
        self.assertEqual(result['summary']['counts']['no_development'], 1)
        self.assertEqual(result['summary']['counts']['insufficient'], 1)
        self.assertEqual(result['summary']['counts']['unavailable'], 1)
        self.assertEqual(distribution([{'member_id': 'Z', 'outcome': 'unavailable'}])['evaluated'], 0)
