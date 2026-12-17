"""Second probability forecast for KLGA. No portfolio or execution decisions."""
import math
from datetime import date
from statistics import fmean, pstdev
from zoneinfo import ZoneInfo

from .core import dt, validate_bins, RULE
from .intraday_model import FAMILIES, distribution, day_bounds

NY = ZoneInfo('America/New_York')
VERSION = 'klga_remaining_v1'
PRIOR_DAYS = 5


def horizon(event, at):
    local = at.astimezone(NY)
    return (date.fromisoformat(event['day']) - local.date()).days, local.hour


def check_probs(probs, bins):
    if (set(probs) != {b['id'] for b in bins}
            or any(not math.isfinite(p) or not 0 <= p <= 1 for p in probs.values())
            or abs(sum(probs.values()) - 1) > 1e-7):
        raise ValueError('Некорректное распределение вероятностей')


def adjustments(samples):
    """Regularize toward zero bias and equal skill. Each sample is a distinct day."""
    shifts, weights = {}, {}
    for family in FAMILIES:
        residuals = [max(-5., min(5., s['actual'] - s['models'][family])) for s in samples]
        n = len(residuals) + PRIOR_DAYS
        shifts[family] = max(-1.5, min(1.5, sum(residuals) / n))
        # Prior MAE 2 F. Retain every family even with very little local history.
        weights[family] = n / (2 * PRIOR_DAYS + sum(map(abs, residuals)))
    total = sum(weights.values())
    return shifts, {k: v / total for k, v in weights.items()}


def remaining(paths, epochs, at, obs):
    """Forecast the maximum of the remaining hours BEFORE applying the observed floor."""
    if not obs:
        return [max(path) for path in paths]
    latest = dt(obs['latest_time']).timestamp()
    nearest = min(range(len(epochs)), key=lambda i: abs(epochs[i]-latest))
    # Routine KLGA reports near :51 are closest to the next top of hour.
    # Keep a persistence estimate for the last unobserved hour of the day.
    first = min(nearest + 1, len(epochs)-1)
    result = []
    for path in paths:
        delta = max(-3., min(3., obs['latest_f'] - path[nearest]))
        result.append(max(path[i] + .5 * delta * math.exp(-max(0., epochs[i]-at.timestamp())/21600)
                          for i in range(first, len(epochs))))
    return result


def forecast(event, at, ensemble, obs, samples, nws=None):
    lead, hour = horizon(event, at)
    start, end = day_bounds(event['day'])
    epochs, families = ensemble
    bins = event['bins']
    if (event['skip'] or event['closed'] or event['station'] != 'KLGA'
            or event['rule_version'] != RULE or event['timezone'] != NY.key
            or lead not in (0, 1, 2) or (lead == 0) != bool(obs)):
        raise ValueError('Неподдерживаемое событие или нет наблюдений текущего дня')
    validate_bins(bins)
    if obs:
        latest = dt(obs['latest_time'])
        if (not start <= latest <= at or (at-latest).total_seconds() > 5400
                or not -100 < obs['latest_f'] <= obs['max_f'] < 160):
            raise ValueError('Неподходящее время или температура наблюдения')
    shifts, weights = adjustments(samples)
    floor = obs['max_f'] if obs else None
    left = (end - at).total_seconds() / 3600
    smoothing = (1.25 if lead else max(.65, min(1.5, left / 12)))
    components, centers = {}, {}
    for family in FAMILIES:
        highs = remaining(families[family], epochs, at, obs)
        # As the day ends, current station observations supersede the older bias.
        center = fmean(highs) + shifts[family] * min(1., left / 12)
        centers[family] = center
        width = math.hypot(smoothing, pstdev(highs))
        components[family] = distribution([center], bins, width, floor)
    if nws and lead:
        # A separate, pre-existing local forecast. Never use an incomplete local day.
        weights = {family: weight * .75 for family, weight in weights.items()}
        weights['NWS'] = .25
        components['NWS'] = distribution([nws['max_f']], bins, 1.5 if lead == 1 else 2.)
    probs = {b['id']: sum(weights[k] * components[k][b['id']] for k in weights) for b in bins}
    check_probs(probs, bins)
    return {'probabilities': probs, 'weights': weights, 'bias_f': shifts,
            'remaining_centers_f': centers, 'floor_f': floor,
            'training_days': [s['day'] for s in samples], 'nws': nws}
