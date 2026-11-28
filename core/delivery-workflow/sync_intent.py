"""Prepare one approved owned contribution delta, without I/O.

budget_checked and write_authority are coordinator attestations, not distributed
locks. Unknown prior dispatches require reconciliation outside this pure module.
Remote identity is mandatory even when no remote record exists (amount zero).
Confirmed receipts can contain target/record_id for conflict detection; legacy
receipts without a target attest ownership only, never a known remote baseline.
A changed recorded target blocks unless allocation.remote_reconciliation has
matching previous_target/current_total decimal values and nonempty evidence.
This is a coordinator attestation of reviewed changes, never amount-only proof.
"""
from decimal import Decimal, InvalidOperation, localcontext
from datetime import date
from copy import deepcopy


def _number(value):
    if isinstance(value, (float, bool)):
        raise ValueError('Use decimal strings')
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError('Invalid decimal quantity') from exc
    if not number.is_finite() or number < 0:
        raise ValueError('Quantity must be finite and nonnegative')
    return number


def _identity(item):
    ref = item.get('external_ref')
    keys = ('provider', 'instance', 'workspace_id', 'entity_type', 'entity_id')
    if not isinstance(ref, dict) or any(not isinstance(ref.get(key), str) or not ref[key] for key in keys):
        raise ValueError('Complete external_ref required')
    if not isinstance(item.get('person_id'), str) or not item['person_id']:
        raise ValueError('Person ID required')
    try:
        if date.fromisoformat(item['date']).isoformat() != item['date']:
            raise ValueError('Canonical date required')
    except (KeyError, TypeError) as exc:
        raise ValueError('Date required') from exc
    return (item['person_id'], item['date'], *(ref[key] for key in keys))


def prepare_sync(allocation, remote_snapshot, previous_receipt=None):
    approved = _number(allocation['amount'])
    remote_amount = _number(remote_snapshot.get('amount', '0'))
    prior_amount = _number(previous_receipt['amount']) if previous_receipt else Decimal(0)
    identity = _identity(allocation)
    issues = []
    if remote_amount and not remote_snapshot.get('record_id'):
        issues.append('remote_record_identity_missing')
    if _identity(remote_snapshot) != identity:
        issues.append('remote_identity_mismatch')
    for key in ('operation_id', 'contribution_id'):
        if not isinstance(allocation.get(key), str) or not allocation[key]:
            raise ValueError(key + ' required')
    revision = allocation.get('contribution_revision')
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise ValueError('Positive contribution_revision required')
    if allocation.get('budget_checked') is not True:
        issues.append('aggregate_budget_not_checked')
    if allocation.get('write_authority') is not True:
        issues.append('exclusive_write_authority_missing')
    capability = allocation.get('capability', {})
    unit = capability.get('unit')
    factor = Decimal(1)
    if capability.get('verified') is not True or capability.get('side_effects_verified') is not True:
        issues.append('capability_not_verified')
    if unit not in ('person_day', 'person_hour'):
        issues.append('unit_unknown')
    if capability.get('actual_rollup') not in ('none', 'parent', 'children', 'verified'):
        issues.append('actual_rollup_unknown')
    if capability.get('write_level') != allocation['external_ref']['entity_type']:
        issues.append('write_level_mismatch')
    if unit == 'person_hour':
        if capability.get('hours_per_day') is None:
            issues.append('hours_per_day_unknown')
        else:
            factor = _number(capability['hours_per_day'])
            if factor == 0:
                issues.append('hours_per_day_not_positive')
    if previous_receipt:
        if _identity(previous_receipt) != identity or previous_receipt.get('contribution_id') != allocation['contribution_id']:
            issues.append('receipt_identity_mismatch')
        if not isinstance(previous_receipt.get('operation_id'), str) or not previous_receipt['operation_id']:
            issues.append('prior_operation_identity_missing')
        if previous_receipt.get('status') != 'confirmed':
            issues.append('prior_receipt_not_confirmed')
        if previous_receipt.get('operation_id') == allocation['operation_id'] and prior_amount != approved:
            issues.append('operation_id_payload_conflict')
        if previous_receipt.get('contribution_revision') == revision and prior_amount != approved:
            issues.append('contribution_revision_payload_conflict')
        if 'contribution_revision' in previous_receipt and previous_receipt['contribution_revision'] > revision:
            issues.append('stale_contribution_revision')
        if 'target' in previous_receipt and _number(previous_receipt['target']) != remote_amount:
            reconciliation = allocation.get('remote_reconciliation')
            reconciled = False
            if isinstance(reconciliation, dict):
                evidence = reconciliation.get('evidence')
                if isinstance(evidence, str) and evidence.strip() and 'previous_target' in reconciliation and 'current_total' in reconciliation:
                    reconciled = (_number(reconciliation['previous_target']) == _number(previous_receipt['target'])
                                  and _number(reconciliation['current_total']) == remote_amount)
            if not reconciled:
                issues.append('remote_baseline_conflict')
        if previous_receipt.get('record_id') and previous_receipt['record_id'] != remote_snapshot.get('record_id'):
            issues.append('remote_record_conflict')
    if issues:
        return {'status': 'blocked', 'issues': issues}
    quantities = (approved, remote_amount, prior_amount, factor)
    with localcontext() as context:
        context.prec = max(50, sum(len(n.as_tuple().digits) + abs(n.as_tuple().exponent) for n in quantities) + 20)
        person_delta = approved - prior_amount
        delta = person_delta * factor
        target = remote_amount + delta
        if target < 0:
            return {'status': 'blocked', 'issues': ['target_below_zero']}
        return {'status': 'noop' if delta == 0 else 'prepared', 'issues': [],
                'operation_id': allocation['operation_id'], 'contribution_id': allocation['contribution_id'],
                'contribution_revision': revision, 'person_id': allocation['person_id'], 'date': allocation['date'],
                'external_ref': deepcopy(allocation['external_ref']), 'record_id': remote_snapshot.get('record_id'),
                'unit': unit, 'amount': format(approved, 'f'), 'prior_owned_amount': format(prior_amount, 'f'),
                'personday_delta': format(person_delta, 'f'), 'baseline': format(remote_amount, 'f'),
                'target': format(target, 'f'), 'delta': format(delta, 'f'),
                'remote_reconciliation': deepcopy(allocation.get('remote_reconciliation'))}
