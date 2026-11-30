"""What an update check can say about one image.

The page has the same words in its STATUS table; a manager that reports
updates itself (Arcane) is translated into them, so nothing downstream needs
to know who did the checking.
"""

UPDATE_AVAILABLE = "update-available"
UP_TO_DATE = "up-to-date"
PINNED = "pinned"            # names a version or a digest; left alone
UNKNOWN = "unknown"          # the check itself failed
LOCAL = "local"              # never came from a registry
PRIVATE = "private"          # the registry wants credentials
NOT_DEPLOYED = "not-deployed"    # declared, but nothing runs it
