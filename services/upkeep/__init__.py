"""Keeps XO's own logs under the state root in the shape this version writes.

Doctor's ``storage_shape`` says whether they are, and only reads. ``repair`` fixes
them, as a separate low-priority process. No part of it deletes log content, and it touches only
``engine/turns/`` and ``inbox/activity/archive/``.
"""
