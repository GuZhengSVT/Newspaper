"""Move expired files to the service user's freedesktop trash."""
from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4


def trash(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    data_home = Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local' / 'share')
    root = data_home / 'Trash'
    files, info = root / 'files', root / 'info'
    for directory in (files, info):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    name = f'{uuid4().hex}-{path.name}'
    record = info / f'{name}.trashinfo'
    record.write_text(f'[Trash Info]\nPath={quote(str(path.absolute()))}\n'
                      f'DeletionDate={datetime.now():%Y-%m-%dT%H:%M:%S}\n', encoding='utf-8')
    shutil.move(path, files / name)
