#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (c) 2026 Alex Lane (modem7)
"""SessionStart and SessionEnd extension point. This shared copy does nothing.

A profile replaces it with machines/<profile>/hooks/session-extra.py to run a job
of its own. It is Python because profile *.sh hooks are skipped on Windows.

WHAT IT BLOCKS: nothing.
FAILURE MODE: the wiring in settings.json ignores the exit code, so a session
always starts and ends.
"""
