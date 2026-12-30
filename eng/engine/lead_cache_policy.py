"""Timing rules for an idle lead's cache alert."""


def alert_due(activity_at, now, cache_minutes, state, nonempty, alerted, expiry=None):
    """The alert is due only within the pre-expiry window of an eligible episode."""
    minutes = 30 if cache_minutes is None else cache_minutes
    if minutes <= 0 or now < activity_at or state != "idle" or not nonempty or alerted:
        return False
    ttl = minutes * 60
    margin = min(600, ttl / 3)
    end = min(activity_at + ttl, expiry) if expiry is not None else activity_at + ttl
    return max(activity_at, end - margin) <= now < end
