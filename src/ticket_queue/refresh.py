"""Board refresh: commit phase, departures and failure mapping (Stage 2).

The fetch phase lives in ``fetch.py`` (``fetch_board`` returns a ``FetchResult``).
"""

# TODO(#18): commit phase (upserts, membership, watermark, rebuild) from a FetchResult
# TODO(#19): departure re-reads and the failure table (FetchFailure -> board status)
# TODO(#21): the refresh command, --dry-run and the boards output
