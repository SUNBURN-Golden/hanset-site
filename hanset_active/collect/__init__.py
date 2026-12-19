"""Public web collection and desktop Instagram ingestion.

This package does not browse Instagram, read a browser session, or publish
site facts. Web fetches use the existing guarded HTTP fetcher. Instagram
input is a transient desktop batch.
"""

__all__ = ['CollectError']


class CollectError(RuntimeError):
    """Fixed operational code. The message is the code and nothing else."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


class ModelInvalid(CollectError):
    """One primary reason per failed completion. Never format provider data."""

    REASONS = frozenset({
        'http_bad_request', 'response_envelope', 'finish_reason', 'fence', 'json_parse',
        'duplicate_key', 'batch_schema', 'index_missing', 'index_duplicate', 'claim_schema',
        'claim_value', 'quote_length', 'ranking_permutation', 'unknown',
    })

    def __init__(self, detail, *, partial=None):
        super().__init__('model_invalid')
        self.detail = detail if detail in self.REASONS else 'unknown'
        # Only for indexed web batches. Never written to logs or the ledger.
        self.partial = partial
