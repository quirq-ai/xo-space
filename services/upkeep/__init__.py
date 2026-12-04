"""Keeps XO's own logs under the state root in the shape this version writes.

Doctor's ``storage_shape`` says whether they are, and only reads. ``job`` asks
it once a day and starts ``repair``, a separate low-priority process, only when
it's needed. No part of it deletes log content, and it touches only
``engine/turns/`` and ``inbox/activity/archive/``.
"""
