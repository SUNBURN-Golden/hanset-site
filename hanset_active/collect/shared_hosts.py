"""Shared offline host veto for official review and Twin identity."""
from hanset_active.util.source_policy import SHARED, normalized_host
from hanset_active.util.urls import official_site

# Exact normalized venue names and key stems, independent of the candidate host.
DIRECTORY_IDENTITIES = frozenset({'crossfitlist', 'crossfitlistcom'})


def excluded_host(host, *, profile=None):
    """One-way veto only. A passing host is never proof of ownership."""
    host = normalized_host(host)
    return not host or not official_site('https://' + host, profile=profile)
