"""Keeping presigned URLs' credentials out of logs and error messages.

A source or upload URL CloudBench hands over is presigned: its query
(X-Amz-Signature, X-Amz-Credential, ...) lets anyone holding it read or
write that object until it expires. Only its scheme, host and path are
ever worth showing.
"""

import logging
import re

# An http(s) URL's query (and fragment), up to whitespace or a quote.
_URL_QUERY = re.compile(r"""(https?://[^\s?#'"]+)[?#][^\s'"]*""")
REDACTED = "?..."


def redact_urls(text: object) -> str:
    """`text` with every http(s) URL in it cut short of its query."""
    return _URL_QUERY.sub(lambda match: match.group(1) + REDACTED, str(text))


class RedactUrlsFilter(logging.Filter):
    """Redacts URLs' queries from every record a handler emits."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Redact the record's message in place; never drops it."""
        message = record.getMessage()
        redacted = redact_urls(message)
        if redacted != message:
            record.msg, record.args = redacted, None
        return True
