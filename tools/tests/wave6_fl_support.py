"""Shared isolation for the wave-6 FL characterization tests (test_wave6_fl_*.py).

Imported first by every wave-6 FL test module so that all of them, collected
in one pytest process, agree on one temporary VEXT_ROOT/profile before any
application module reads its configuration. Never points at a real profile.
"""
import os
from pathlib import Path
import sys
import tempfile

WORK = tempfile.mkdtemp(prefix='vext-wave6-fl-')
for _key in ('VEXT_ROOT', 'APPDATA', 'LOCALAPPDATA', 'USERPROFILE'):
    os.environ[_key] = WORK
REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
