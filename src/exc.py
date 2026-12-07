"""Exception classes for shark2mqtt."""


class SharkAuthError(Exception):
    """Authentication failure."""


class SharkAuthLockedError(SharkAuthError):
    """Account locked or rate-limited — do not retry."""


class SharkAuthTransientError(SharkAuthError):
    """Auth0 was unreachable or failing (network error, 429, 5xx).

    The refresh token may still be good, so this must never fall through
    to a browser login: back off and try the refresh again later.
    """


class AylaApiError(Exception):
    """Ayla API request failure."""
