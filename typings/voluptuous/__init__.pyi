# Home Assistant 2026.12 aliases voluptuous to probatio at import time. Mirror that alias for mypy.
# The integration keeps importing voluptuous because it also supports releases without probatio.
from probatio import *  # noqa: F403
