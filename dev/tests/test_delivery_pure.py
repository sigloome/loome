"""Tests for the pure delivery helpers in core/delivery-workflow.

Git-backed tests run in temporary directories with a fake HOME and no system
git config, so nothing touches the real home directory.
"""

from __future__ import annotations

import copy
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "core" / "delivery-workflow"))

from daily_allocation import allocate_day  # noqa: E402
from git_snapshot import snapshot_repo  # noqa: E402
from pure import COMMANDS, run_pure  # noqa: E402
from spec_checks import check_specs  # noqa: E402
from sync_intent import prepare_sync  # noqa: E402
from work_summary import summarize_work  # noqa: E402

_ENV_BACKUP: dict = {}
_FAKE_HOME: list = []


def setUpModule():
    """Isolate git from the developer's real configuration for the whole module."""
    home = tempfile.mkdtemp(prefix="loome-pure-home-")
    _FAKE_HOME.append(home)
    _ENV_BACKUP.update(os.environ)
    for key in list(os.environ):
        if key.startswith("GIT_") or key in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
            del os.environ[key]
    os.environ["HOME"] = home
    os.environ["GIT_CONFIG_NOSYSTEM"] = "1"


def tearDownModule():
    os.environ.clear()
    os.environ.update(_ENV_BACKUP)
    for home in _FAKE_HOME:
        shutil.rmtree(home, True)


# ---------------------------------------------------------------- allocation

class AllocationTests(unittest.TestCase):
    def test_largest_remainder_and_fixed(self):
        x = allocate_day('1', {'c': '1', 'b': '1', 'a': '1'})
        self.assertEqual(x['allocations'], {'a': '0.34', 'b': '0.33', 'c': '0.33'})
        self.assertEqual(allocate_day('1', {'a': '5', 'b': '1'}, fixed={'b': '0.4'})['allocations'],
                         {'a': '0.60', 'b': '0.40'})

    def test_unknown_zero_budget(self):
        self.assertEqual(allocate_day('0.5', {'a': '1', None: '1'})['unallocated'], '0.25')
        self.assertEqual(allocate_day('1', {'a': '0'})['unallocated'], '1.00')
        self.assertEqual(allocate_day('0', {'a': '1'})['allocations']['a'], '0.00')

    def test_bad_quantities(self):
        for value in ('NaN', 'Infinity', '-1'):
            with self.assertRaises(ValueError):
                allocate_day(value, {'a': '1'})
        with self.assertRaises(ValueError):
            allocate_day('1', {}, fixed={'a': '1.1'})
        with self.assertRaises(ValueError):
            allocate_day('1.001', {'a': '1'})


# ---------------------------------------------------------------- sync intent

REF = dict(provider='example', instance='test', workspace_id='w', entity_type='task', entity_id='t')


def allocation(**kw):
    x = dict(operation_id='op', contribution_id='c', contribution_revision=2, person_id='p',
             date='2026-10-14', external_ref=REF, amount='0.2', budget_checked=True,
             write_authority=True,
             capability=dict(unit='person_hour', hours_per_day='8', verified=True,
                             write_level='task', actual_rollup='none', side_effects_verified=True))
    x.update(kw)
    return x


def remote(**kw):
    x = dict(record_id='record', amount='3.2', external_ref=REF, person_id='p', date='2026-10-14')
    x.update(kw)
    return x


def receipt(**kw):
    x = dict(contribution_id='c', person_id='p', date='2026-10-14', external_ref=REF, amount='0.1',
             status='confirmed', operation_id='old')
    x.update(kw)
    return x


class SyncTests(unittest.TestCase):
    def test_signed_owned_delta_preserves_other_contributions(self):
        x = prepare_sync(allocation(), remote(), receipt())
        self.assertEqual(x['status'], 'prepared')
        self.assertEqual(x['target'], '4.0')
        self.assertEqual(x['delta'], '0.8')
        self.assertEqual(prepare_sync(allocation(amount='0.05'), remote(), receipt())['target'], '2.80')

    def test_confirmed_retry_noop(self):
        self.assertEqual(
            prepare_sync(allocation(), remote(), receipt(amount='0.2', operation_id='op'))['status'], 'noop')

    def test_unknown_and_authority_budget_capability(self):
        for kw in ({'write_authority': False}, {'budget_checked': False}, {'capability': {'verified': False}}):
            self.assertEqual(prepare_sync(allocation(**kw), remote())['status'], 'blocked')
        self.assertEqual(prepare_sync(allocation(), remote(), receipt(status='unknown'))['status'], 'blocked')

    def test_identity_and_bad_numbers(self):
        self.assertEqual(prepare_sync(allocation(), remote(person_id='other'))['status'], 'blocked')
        for v in ('NaN', '-1', 'Infinity'):
            with self.assertRaises(ValueError):
                prepare_sync(allocation(amount=v), remote())

    def test_inputs_immutable(self):
        a, r = allocation(), remote()
        before = copy.deepcopy((a, r))
        prepare_sync(a, r)
        self.assertEqual((a, r), before)

    def test_remote_external_edit_and_receipt_revision_conflict(self):
        self.assertEqual(prepare_sync(allocation(), remote(), receipt(target='3.0'))['status'], 'blocked')
        self.assertEqual(prepare_sync(allocation(), remote(), receipt(contribution_revision=2))['status'],
                         'blocked')

    def test_remote_amount_without_record_and_unknown_prior_operation(self):
        self.assertEqual(prepare_sync(allocation(), remote(record_id=None))['status'], 'blocked')
        self.assertEqual(prepare_sync(allocation(), remote(), receipt(operation_id=None))['status'], 'blocked')

    def test_zero_remote_no_record_and_personday_unit(self):
        a = allocation()
        a['capability']['unit'] = 'person_day'
        a['capability'].pop('hours_per_day')
        self.assertEqual(prepare_sync(a, remote(record_id=None, amount='0'))['target'], '0.2')

    def test_reconciled_other_device_addition_preserves_new_remote_total(self):
        a = allocation(amount='0.3')
        a['capability']['unit'] = 'person_day'
        r = remote(amount='0.6')
        p = receipt(amount='0.2', target='0.4')
        self.assertEqual(prepare_sync(a, r, p)['status'], 'blocked')
        a['remote_reconciliation'] = {'previous_target': '0.4', 'current_total': '0.6',
                                      'evidence': 'readback checked device-owned addition'}
        result = prepare_sync(a, r, p)
        self.assertEqual(result['status'], 'prepared')
        self.assertEqual(result['target'], '0.7')

    def test_invalid_remote_reconciliation_does_not_allow_changed_total(self):
        for reconciliation in ({'previous_target': '0.4', 'current_total': '0.6', 'evidence': ''},
                               {'previous_target': '0.3', 'current_total': '0.6', 'evidence': 'checked'},
                               {'previous_target': '0.4', 'current_total': '0.5', 'evidence': 'checked'}):
            a = allocation(remote_reconciliation=reconciliation)
            a['capability']['unit'] = 'person_day'
            self.assertEqual(prepare_sync(a, remote(amount='0.6'), receipt(target='0.4'))['status'],
                             'blocked')


# ---------------------------------------------------------------- work summary

def event(id='e1', req='r1', start='2026-10-14T15:00:00+00:00', end='2026-10-14T17:00:00+00:00', **kw):
    d = dict(event_id=id, person_id='p', task_id='t', requirement_id=req, binding_revision=1,
             origin_device_id='d', run_id='run', actor_id='agent', start=start, end=end,
             kind='discussion', source='agent', complete=True)
    d.update(kw)
    return d


class WorkTests(unittest.TestCase):
    def test_overlap_dedupe_and_crossday(self):
        e = event()
        out = summarize_work([e, copy.deepcopy(e), event('e2', start='2026-10-14T15:30:00+00:00')], 'UTC+08:00')
        self.assertEqual([d['weights'] for d in out['days']], [{'r1': '3600'}, {'r1': '3600'}])

    def test_unknown_and_incomplete(self):
        x = summarize_work([event(req=None), event('e2', complete=False)], 'UTC')['days'][0]
        self.assertEqual(x['weights'], {})
        self.assertEqual(x['unassigned_seconds'], '7200')

    def test_shared_conserves(self):
        x = summarize_work([event(attribution={'mode': 'equal', 'requirement_ids': ['b', 'a']})], 'UTC')['days'][0]
        self.assertEqual(x['weights'], {'a': '3600', 'b': '3600'})
        for mode in ('current', 'independent'):
            self.assertEqual(
                summarize_work([event(attribution={'mode': mode, 'requirement_id': 'shared'})],
                               'UTC')['days'][0]['weights'], {'shared': '7200'})

    def test_manual_replace_retains_source(self):
        e = event()
        m = dict(event_id='m', person_id='p', requirement_id='r1', record_type='manual_duration',
                 mode='replace', duration_seconds='1800', date='2026-10-14', replaces=['e1'])
        self.assertEqual(summarize_work([e, m], 'UTC')['days'][0]['weights'], {'r1': '1800'})
        self.assertEqual(e, event())

    def test_conflict_bad_time_and_timezone(self):
        with self.assertRaises(ValueError):
            summarize_work([event(), event(req='other')], 'UTC')
        with self.assertRaises(ValueError):
            summarize_work([event(start='2026-10-14T00:00:00')], 'UTC')
        with self.assertRaises(ValueError):
            summarize_work([], 'Missing/Zone')

    def test_iana_dst(self):
        x = summarize_work([event(start='2026-03-08T05:00:00+00:00', end='2026-03-09T04:00:00+00:00')],
                           'America/New_York')
        self.assertEqual(x['days'][0]['weights'], {'r1': '82800'})

    def test_manual_negative_and_multiple_replace(self):
        m = dict(event_id='m', person_id='p', requirement_id='r1', record_type='manual_duration',
                 mode='add', duration_seconds='-1', date='2026-10-14')
        with self.assertRaises(ValueError):
            summarize_work([m], 'UTC')
        m.update(mode='replace', duration_seconds='1', replaces=['e1'])
        with self.assertRaises(ValueError):
            summarize_work([event(), m, dict(m, event_id='m2')], 'UTC')

    def test_open_record_envelope_and_missing_stable_identity(self):
        e = event(end=None, complete=False)
        self.assertEqual(summarize_work([{'kind': 'work', 'id': 'e1', 'data': e}], 'UTC')['issues'],
                         ['incomplete_interval:e1'])
        with self.assertRaises(ValueError):
            summarize_work([event(task_id=None)], 'UTC')

    def test_equal_shared_fractional_second_conserves_exact_output(self):
        x = summarize_work([event(start='2026-10-14T00:00:00+00:00', end='2026-10-14T00:00:01+00:00',
                                  attribution={'mode': 'equal', 'requirement_ids': ['c', 'b', 'a']})],
                           'UTC')['days'][0]
        self.assertEqual(sum(map(Decimal, x['weights'].values())), Decimal('1'))
        self.assertEqual(x['weights']['a'], '0.333334')


# ---------------------------------------------------------------- git snapshot

class SnapshotTests(unittest.TestCase):
    def test_content_tracking_and_ignored_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)

            def git(*args):
                return subprocess.check_output(['git', '-C', d, *args], stderr=subprocess.DEVNULL)
            git('init')
            git('config', 'user.email', 'test@example.invalid')
            git('config', 'user.name', 'Test')
            (p / '中文 file.txt').write_text('first')
            (p / '.gitignore').write_text('private\n')
            git('add', '.')
            git('commit', '-m', 'initial')
            a = snapshot_repo(p)
            (p / 'private').write_text('ignored')
            self.assertEqual(snapshot_repo(p)['fingerprint'], a['fingerprint'])
            (p / '中文 file.txt').write_text('second')
            b = snapshot_repo(p)
            self.assertNotEqual(a['fingerprint'], b['fingerprint'])
            self.assertIn('中文 file.txt', b['changed_files'])
            (p / '中文 file.txt').write_text('third')
            self.assertNotEqual(b['fingerprint'], snapshot_repo(p)['fingerprint'])
            (p / 'new.txt').write_text('new')
            c = snapshot_repo(p)
            self.assertNotIn('new.txt', c['tracked_files'])
            git('add', 'new.txt')
            self.assertNotEqual(c['fingerprint'], snapshot_repo(p)['fingerprint'])
            self.assertIn('new.txt', snapshot_repo(p)['tracked_files'])

    @unittest.skipIf(os.name == "nt", "Windows mode semantics differ")
    def test_executable_mode_changes_fingerprint(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            for args in [("init",), ("config", "user.email", "test@example.invalid"),
                         ("config", "user.name", "Test")]:
                subprocess.run(["git", "-C", d, *args], check=True, capture_output=True)
            f = p / "script"
            f.write_text("echo test")
            f.chmod(0o644)
            subprocess.run(["git", "-C", d, "add", "."], check=True)
            subprocess.run(["git", "-C", d, "commit", "-m", "initial"], check=True, capture_output=True)
            before = snapshot_repo(p)
            f.chmod(0o755)
            self.assertNotEqual(before["fingerprint"], snapshot_repo(p)["fingerprint"])

    def test_uninitialized_gitlink_does_not_recurse_to_parent(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)

            def git(*args):
                return subprocess.check_output(["git", "-C", d, *args], stderr=subprocess.DEVNULL)
            git("init")
            git("config", "user.name", "Test")
            git("config", "user.email", "test@example.invalid")
            (p / "file").write_text("base")
            git("add", ".")
            git("commit", "-m", "base")
            head = git("rev-parse", "HEAD").decode().strip()
            git("update-index", "--add", "--cacheinfo", "160000," + head + ",module")
            git("commit", "-m", "gitlink")
            (p / "module").mkdir()
            snap = snapshot_repo(p)
            self.assertIn("module", snap["tracked_files"])
            self.assertEqual(snap["fingerprint"], snapshot_repo(p)["fingerprint"])

    def test_no_repo_is_not_snapshot(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                snapshot_repo(d)


# ---------------------------------------------------------------- spec checks

class SpecChecksTests(unittest.TestCase):
    def setUp(self):
        self.check = check_specs
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        subprocess.run(['git', 'init', '-q', str(self.root)], check=True)
        self.write('docs/spec.md', '# Specification\n\n## Behavior\nTODO: future decision\n\n[Details](details.md#details)\n')
        self.write('docs/details.md', '# Details\n')
        self.write('docs/index.md', '# Documents\n\n[Spec](spec.md)\n')
        self.write('rules.md', '# Rules\n')
        subprocess.run(['git', '-C', str(self.root), 'add', '.'], check=True)
        self.snapshot = {'repo_path': str(self.root), 'head': 'fixture-head',
                         'fingerprint': 'full-fixture-fingerprint', 'repo_identity': 'fixture',
                         'tracked_files': ['docs/spec.md', 'docs/details.md', 'docs/index.md', 'rules.md'],
                         'changed_files': []}
        self.profile = {'repo_id': 'fixture', 'role': 'modify',
                        'documents': [{'path': 'docs/spec.md', 'required_headings': ['Behavior'], 'links': True}],
                        'index_paths': ['docs/index.md'], 'rule_sources': ['rules.md']}
        self.attestation = {'fingerprint': 'full-fixture-fingerprint',
                            'semantic_review': {'status': 'passed', 'reviewer': 'agent-1',
                                                'evidence': 'Compared behavior with implementation.'}}

    def write(self, path, text):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8')

    def result(self):
        return self.check(self.profile, self.snapshot, self.attestation)

    def assert_blocked(self, fragment):
        result = self.result()
        self.assertEqual(result['status'], 'blocked')
        self.assertTrue(any(fragment in issue for issue in result['issues']), result)

    def test_accurate_unchanged_document_with_todo_passes(self):
        self.assertEqual(self.result()['status'], 'passed')

    def test_attestation_must_match_full_fingerprint(self):
        self.attestation['fingerprint'] = 'old-fingerprint'
        self.assertEqual(self.result()['status'], 'stale')

    def test_semantic_review_needs_reviewer_and_evidence(self):
        for field in ('reviewer', 'evidence'):
            with self.subTest(field=field):
                original = self.attestation['semantic_review'].pop(field)
                self.assert_blocked('semantic')
                self.attestation['semantic_review'][field] = original

    def test_no_semantic_review_is_not_inferred_from_headings(self):
        self.attestation.pop('semantic_review')
        self.assert_blocked('semantic')

    def test_modify_requires_explicit_documents(self):
        self.profile['documents'] = []
        self.assert_blocked('documents')

    def test_profile_must_be_explicit(self):
        for key in ('repo_id', 'role', 'documents', 'index_paths', 'rule_sources'):
            with self.subTest(key=key):
                original = self.profile.pop(key)
                self.assert_blocked(key)
                self.profile[key] = original

    def test_untracked_document_cannot_pass(self):
        self.snapshot['tracked_files'].remove('docs/spec.md')
        self.assert_blocked('tracked')

    def test_missing_required_heading_blocks(self):
        self.write('docs/spec.md', '# Specification\n')
        self.assert_blocked('heading')

    def test_heading_in_fenced_code_does_not_count(self):
        self.write('docs/spec.md', '# Specification\n```markdown\n## Behavior\n```\n')
        self.assert_blocked('heading')

    def test_setext_heading_preserves_existing_format(self):
        self.write('docs/spec.md', 'Behavior\n--------\n')
        self.assertEqual(self.result()['status'], 'passed')

    def test_broken_local_link_blocks(self):
        self.write('docs/spec.md', '# Spec\n## Behavior\n[Missing](gone.md)\n')
        self.assert_blocked('link')

    def test_missing_local_anchor_blocks(self):
        self.write('docs/spec.md', '# Spec\n## Behavior\n[Details](details.md#missing)\n')
        self.assert_blocked('anchor')

    def test_reference_style_links_are_checked(self):
        self.write('docs/spec.md', '# Spec\n## Behavior\n[Details][ref]\n\n[ref]: gone.md\n')
        self.assert_blocked('link')

    def test_external_links_are_not_fetched(self):
        self.write('docs/spec.md', '# Spec\n## Behavior\n[Web](https://invalid.example/spec)\n')
        self.assertEqual(self.result()['status'], 'passed')

    def test_file_uri_links_do_not_bypass_local_path_policy(self):
        for uri in ('file:///outside/repo/spec.md', 'file:../details.md',
                    'FILE:///outside/repo/spec.md', 'file://localhost/etc/passwd'):
            with self.subTest(uri=uri):
                self.write('docs/spec.md', '# Spec\n## Behavior\n[Local file](' + uri + ')\n')
                self.assert_blocked('local URI')

    def test_links_option_can_preserve_repo_without_link_validation(self):
        self.profile['documents'][0]['links'] = False
        self.write('docs/spec.md', '# Spec\n## Behavior\n[Missing](gone.md)\n')
        self.assertEqual(self.result()['status'], 'passed')

    def test_index_must_link_declared_document(self):
        self.write('docs/index.md', '# Documents\n')
        self.assert_blocked('index')

    def test_index_and_rule_source_must_be_tracked(self):
        for path in ('docs/index.md', 'rules.md'):
            with self.subTest(path=path):
                self.snapshot['tracked_files'].remove(path)
                self.assert_blocked('tracked')
                self.snapshot['tracked_files'].append(path)

    def test_unsafe_profile_paths_block(self):
        for path in ('../outside.md', '/etc/passwd', '.git/config'):
            with self.subTest(path=path):
                self.profile['documents'][0]['path'] = path
                self.assert_blocked('path')

    def test_symlink_escape_blocks(self):
        with tempfile.TemporaryDirectory() as outside:
            target = Path(outside) / 'spec.md'
            target.write_text('# Specification\n## Behavior\n')
            (self.root / 'docs/spec.md').unlink()
            (self.root / 'docs/spec.md').symlink_to(target)
            self.assert_blocked('path')

    def test_link_escape_blocks_even_when_target_exists(self):
        self.write('docs/spec.md', '# Spec\n## Behavior\n[Outside](../../outside.md)\n')
        self.assert_blocked('path')

    def test_runtime_and_read_require_explicit_not_applicable(self):
        for role in ('runtime', 'read'):
            with self.subTest(role=role):
                self.profile['role'] = role
                self.profile['documents'] = []
                self.assert_blocked('not_applicable_reason')
                self.attestation['not_applicable_reason'] = 'No implementation or specification ownership.'
                self.assertEqual(self.result()['status'], 'passed')
                self.attestation.pop('not_applicable_reason')

    def test_fenced_and_inline_code_links_are_ignored(self):
        self.write('docs/spec.md', '# Spec\n## Behavior\n```\n[Example](missing.md)\n```\n`[Example](missing.md)`\n')
        self.assertEqual(self.result()['status'], 'passed')

    def test_percent_encoded_escape_blocks(self):
        self.write('docs/spec.md', '# Spec\n## Behavior\n[Outside](%2e%2e/%2e%2e/outside.md)\n')
        self.assert_blocked('path')

    def test_declared_file_missing_on_disk_blocks(self):
        (self.root / 'docs/spec.md').unlink()
        self.assert_blocked('missing')

    def test_failed_semantic_review_blocks(self):
        self.attestation['semantic_review']['status'] = 'blocked'
        self.assert_blocked('semantic')

    def test_structural_failures_take_precedence_over_stale(self):
        self.attestation['fingerprint'] = 'old'
        self.write('docs/spec.md', '# Spec\n')
        self.assert_blocked('heading')

    def test_success_does_not_mutate_inputs(self):
        before = copy.deepcopy((self.profile, self.snapshot, self.attestation))
        self.result()
        self.assertEqual((self.profile, self.snapshot, self.attestation), before)

    def test_unresolved_reference_link_blocks(self):
        self.write('docs/spec.md', '# Spec\n## Behavior\n[Details][missing]\n')
        self.assert_blocked('link')

    def test_local_link_target_must_be_tracked_for_delivery(self):
        self.snapshot['tracked_files'].remove('docs/details.md')
        self.assert_blocked('tracked')

    def test_profile_path_traversal_is_rejected(self):
        self.profile['documents'][0]['path'] = 'docs/../docs/spec.md'
        self.assert_blocked('path')

    def test_malformed_inputs_raise_value_error(self):
        for profile, snapshot, attestation in ((None, self.snapshot, self.attestation),
                                               (self.profile, {}, self.attestation),
                                               (self.profile, self.snapshot, None)):
            with self.subTest(profile=profile, snapshot=snapshot):
                with self.assertRaises(ValueError):
                    self.check(profile, snapshot, attestation)


# ---------------------------------------------------------------- run_pure dispatch

class RunPureTests(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(COMMANDS, ("allocate", "prepare-sync", "summary", "snapshot", "check-specs"))

    def test_unknown_command_and_non_object_payload(self):
        with self.assertRaises(ValueError):
            run_pure("nope", {})
        with self.assertRaises(ValueError):
            run_pure("allocate", [])

    def test_allocate(self):
        out = run_pure("allocate", {"daily_budget": "1", "requirement_weights": {"c": "1", "b": "1", "a": "1"}})
        self.assertEqual(out["allocations"], {"a": "0.34", "b": "0.33", "c": "0.33"})
        out = run_pure("allocate", {"daily_budget": "1", "requirement_weights": {"a": "5", "b": "1"},
                                    "fixed": {"b": "0.4"}, "precision": "0.01"})
        self.assertEqual(out["allocations"], {"a": "0.60", "b": "0.40"})

    def test_prepare_sync(self):
        out = run_pure("prepare-sync", {"allocation": allocation(), "remote_snapshot": remote(),
                                        "previous_receipt": receipt()})
        self.assertEqual(out["status"], "prepared")
        self.assertEqual(run_pure("prepare-sync", {"allocation": allocation(),
                                                   "remote_snapshot": remote()})["status"], "prepared")

    def test_summary(self):
        out = run_pure("summary", {"records": [event()], "reporting_timezone": "UTC"})
        self.assertEqual(out["days"][0]["weights"], {"r1": "7200"})

    def test_snapshot_and_check_specs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            subprocess.run(["git", "init", "-q", d], check=True)
            for args in (("config", "user.email", "test@example.invalid"), ("config", "user.name", "Test")):
                subprocess.run(["git", "-C", d, *args], check=True)
            (root / "spec.md").write_text("# Spec\n\n## Behavior\n")
            (root / "index.md").write_text("[Spec](spec.md)\n")
            (root / "rules.md").write_text("# Rules\n")
            subprocess.run(["git", "-C", d, "add", "."], check=True)
            subprocess.run(["git", "-C", d, "commit", "-q", "-m", "init"], check=True)
            snap = run_pure("snapshot", {"repo_path": d})
            self.assertEqual(snap["tracked_files"], ["index.md", "rules.md", "spec.md"])
            profile = {"repo_id": "r", "role": "modify",
                       "documents": [{"path": "spec.md", "required_headings": ["Behavior"], "links": True}],
                       "index_paths": ["index.md"], "rule_sources": ["rules.md"]}
            attestations = {"fingerprint": snap["fingerprint"],
                            "semantic_review": {"status": "passed", "reviewer": "a", "evidence": "checked"}}
            out = run_pure("check-specs", {"repo_path": d, "profile": profile, "attestations": attestations})
            self.assertEqual(out["status"], "passed")

    def test_missing_key_is_value_error(self):
        # Not a git checkout, so check-specs must report the missing key before inspecting git.
        not_git = tempfile.mkdtemp(prefix="loome-not-git-")
        self.addCleanup(shutil.rmtree, not_git, True)
        cases = {"allocate": {"daily_budget": "1"}, "prepare-sync": {"allocation": {}},
                 "summary": {"records": []}, "snapshot": {}, "check-specs": {"repo_path": not_git}}
        for command, payload in cases.items():
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, "missing payload key"):
                    run_pure(command, payload)

    def test_module_value_error_propagates(self):
        with self.assertRaises(ValueError):
            run_pure("allocate", {"daily_budget": "NaN", "requirement_weights": {"a": "1"}})


if __name__ == '__main__':
    unittest.main()
