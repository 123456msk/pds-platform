"""Build a source-only, independent delivery ZIP; never includes patient data."""
from pathlib import Path
import hashlib
import json
import zipfile
import ast

root = Path(__file__).resolve().parent
module = ast.parse((root / 'pds_image_standardizer' / '__init__.py').read_text(encoding='utf-8'))
version = next(ast.literal_eval(node.value) for node in module.body
    if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == '__version__' for target in node.targets))
destination = root.parent.parent / 'deliverables' / f'PDS-image-standardizer-{version}.zip'
files = [root / name for name in ('pyproject.toml', 'requirements.txt', 'README.md', 'run.ps1')]
files += sorted((root / 'pds_image_standardizer').glob('*.py'))
manifest = {'version':version, 'files':{file.relative_to(root).as_posix():hashlib.sha256(file.read_bytes()).hexdigest() for file in files}}
destination.parent.mkdir(parents=True, exist_ok=True)
temporary = destination.with_suffix('.pending.zip')
try:
    with zipfile.ZipFile(temporary, 'w', zipfile.ZIP_DEFLATED) as archive:
        for file in files:
            archive.write(file, 'PDS-image-standardizer/' + file.relative_to(root).as_posix())
        archive.writestr('PDS-image-standardizer/package-manifest.json', json.dumps(manifest, indent=2))
    temporary.replace(destination)
finally:
    temporary.unlink(missing_ok=True)
print(json.dumps({'archive':str(destination), 'bytes':destination.stat().st_size,
    'sha256':hashlib.sha256(destination.read_bytes()).hexdigest(), 'files':len(files)}, ensure_ascii=False))
