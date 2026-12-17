"""Hypothesis profiles. Pick one with HYPOTHESIS_PROFILE=thorough (default: ci)."""

import os

from hypothesis import settings

# Every step is a real HTTP request and real SQL, so the time per example varies with
# the machine: no per-example deadline. print_blob lets a CI failure be replayed locally
# with @reproduce_failure.
settings.register_profile(
    "ci", max_examples=60, stateful_step_count=30, deadline=None, print_blob=True
)
settings.register_profile(
    "thorough", max_examples=1_000, stateful_step_count=60, deadline=None, print_blob=True
)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "ci"))
