"""Pure daily person-day allocation; None/empty/`unassigned` weights stay unallocated.

Fixed allocations are supplied on each revision and returned for persistence.
No daily budget is inferred. Quantities are finite decimal strings. Budgets and
fixed amounts must be multiples of precision; nonrepresentable budgets fail
rather than silently changing the approved total.
"""
from decimal import Decimal, InvalidOperation, localcontext


def _number(value):
    if isinstance(value, (float, bool)):
        raise ValueError('Use decimal strings, not floats or booleans')
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError('Invalid decimal quantity') from exc
    if not number.is_finite() or number < 0:
        raise ValueError('Quantity must be finite and nonnegative')
    return number


def allocate_day(daily_budget, requirement_weights, precision='0.01', fixed=None):
    budget, step = _number(daily_budget), _number(precision)
    if step <= 0:
        raise ValueError('Precision must be positive')
    weights = {}
    for key, value in requirement_weights.items():
        if key is not None and not isinstance(key, str):
            raise ValueError('Requirement ID must be a string or None')
        key = None if key in (None, '', 'unassigned') else key
        weights[key] = weights.get(key, Decimal(0)) + _number(value)
    fixed_values = {}
    for key, value in (fixed or {}).items():
        if not isinstance(key, str) or not key or key == 'unassigned':
            raise ValueError('Fixed allocation requires a known requirement ID')
        fixed_values[key] = _number(value)
    numbers = [budget, step, *weights.values(), *fixed_values.values()]
    # Exact rational arithmetic avoids dependence on ambient Decimal precision.
    from fractions import Fraction
    quantum = Fraction(step)
    units = Fraction(budget) / quantum
    if units.denominator != 1:
        raise ValueError('Budget is not representable at precision')
    if any((Fraction(value) / quantum).denominator != 1 for value in fixed_values.values()):
        raise ValueError('Fixed allocation is not representable at precision')
    fixed_sum = sum((Fraction(v) for v in fixed_values.values()), Fraction(0))
    if fixed_sum > Fraction(budget):
        raise ValueError('Fixed allocations exceed budget')
    remainder_units = int((Fraction(budget) - fixed_sum) / quantum)
    eligible = {key: Fraction(value) for key, value in weights.items() if key not in fixed_values and value > 0}
    total_weight = sum(eligible.values(), Fraction(0))
    distributed = {key: 0 for key in weights if key is not None}
    distributed.update({key: int(Fraction(value) / quantum) for key, value in fixed_values.items()})
    unassigned_units = remainder_units
    rounding = []
    if total_weight:
        exact = {key: remainder_units * value / total_weight for key, value in eligible.items()}
        portions = {key: value.numerator // value.denominator for key, value in exact.items()}
        left = remainder_units - sum(portions.values())
        order = sorted(exact, key=lambda key: (-(exact[key] - portions[key]), key is None, key or ''))
        for key in order[:left]:
            portions[key] += 1
        for key, count in portions.items():
            if key is not None:
                distributed[key] = count
        unassigned_units = portions.get(None, 0)
        rounding = [key if key is not None else 'unassigned' for key in order[:left]]
    with localcontext() as context:
        context.prec = max(50, sum(len(n.as_tuple().digits) + abs(n.as_tuple().exponent) for n in numbers) + 20)
        def render(count):
            return format(Decimal(count) * step, 'f')
        return {'budget': format(budget, 'f'), 'allocations': {key: render(distributed[key]) for key in sorted(distributed)},
                'unallocated': render(unassigned_units), 'precision': format(step, 'f'),
                'fixed': {key: format(value, 'f') for key, value in sorted(fixed_values.items())},
                'rounding_awards': rounding}
