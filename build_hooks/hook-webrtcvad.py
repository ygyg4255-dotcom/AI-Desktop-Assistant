"""PyInstaller hook for webrtcvad.

requirements.txt installs ``webrtcvad-wheels`` on Windows. It provides the ``webrtcvad`` module but
registers its metadata under ``webrtcvad-wheels``, so the contributed hook's ``copy_metadata('webrtcvad')``
fails. Copy whichever distribution is actually installed.
"""
from importlib.metadata import PackageNotFoundError, distribution

from PyInstaller.utils.hooks import copy_metadata

datas = []
for _dist in ("webrtcvad-wheels", "webrtcvad"):
    try:
        distribution(_dist)
    except PackageNotFoundError:
        continue
    datas = copy_metadata(_dist)
    break
