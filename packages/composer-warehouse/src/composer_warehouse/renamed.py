"""Sources that were renamed, whose old name a bucket may still hold."""

from __future__ import annotations

#: The name a source went by -> the one it goes by now. A bucket fetched under
#: the old name still holds that copy, beside the same archive under the new
#: one. Loaded too, it is a second source for every fact in it: its concerts
#: would be there twice, and dates would look corroborated by two sources when
#: one printed them (#585).
RENAMED_SOURCES = {"concertgebouw": "concertgebouw_archive"}
