"""Tests run in one fixed time zone (UTC+2, no DST), whatever the machine or the CI runner uses:
expected local times and day windows in the tests are written for it."""

import os
import time

os.environ["TZ"] = "Etc/GMT-2"  # POSIX sign: Etc/GMT-2 is UTC+2
time.tzset()

from mwd.timeutil import local_tz  # noqa: E402

local_tz.cache_clear()
