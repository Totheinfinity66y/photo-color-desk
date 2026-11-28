"""Collect licenses shipped with build dependencies into the release folder."""
import importlib.metadata
import shutil
import sys
from pathlib import Path

destination = Path(sys.argv[1])
destination.mkdir(parents=True, exist_ok=True)
for project in ('Pillow', 'numpy', 'pyinstaller', 'pyinstaller-hooks-contrib'):
    dist = importlib.metadata.distribution(project)
    candidates = [p for p in (dist.files or []) if ('license' in str(p).lower() or 'copying' in str(p).lower()) and '.dist-info' in str(p).lower()]
    if not candidates:
        raise RuntimeError(f'No packaged license found for {project}')
    for entry in candidates:
        source = Path(dist.locate_file(entry))
        if source.is_file():
            target = destination / project / Path(*entry.parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
python_license = Path(sys.base_prefix) / 'LICENSE.txt'
if not python_license.is_file():
    raise RuntimeError('Python license not found')
shutil.copy2(python_license, destination / 'Python-LICENSE.txt')
