#!/bin/sh
set -eu
cd "$(dirname "$0")"
cargo build --release --locked
if [ -n "${MAGICMTN_AWS_PYTHON:-}" ]; then
    package_python="$MAGICMTN_AWS_PYTHON"
elif [ -x .venv/bin/python ]; then
    package_python=.venv/bin/python
else
    package_python=python3
fi
"$package_python" - <<'PACKAGE' 
import hashlib, io, json, platform, tarfile, tomllib
from pathlib import Path
crate=tomllib.loads(Path('Cargo.toml').read_text())['package']
name=crate['name'].removeprefix('magicmtn-provider-')
exe=Path('target/release')/crate['name']
os={'Darwin':'macos','Linux':'linux','Windows':'windows'}[platform.system()]
arch={'arm64':'aarch64','aarch64':'aarch64','x86_64':'x86_64','AMD64':'x86_64'}[platform.machine()]
manifest={'name':name,'version':crate['version'],'protocol_version':crate['metadata']['magicmtn']['protocol-version'],'os':os,'arch':arch,'sha256':hashlib.sha256(exe.read_bytes()).hexdigest()}
Path('dist').mkdir(exist_ok=True)
output=Path('dist')/f"{name}-{crate['version']}-{os}-{arch}.tar.gz"
with tarfile.open(output,'w:gz',format=tarfile.USTAR_FORMAT) as archive:
    data=json.dumps(manifest).encode(); info=tarfile.TarInfo('package.json');info.size=len(data)
    archive.addfile(info,io.BytesIO(data))
    archive.add(exe,arcname='provider')
    archive.add('LICENSE',arcname='LICENSE')
print(output)
assets=Path('dist')/f"{name}-{crate['version']}-assets.tar.gz"
asset_paths = [
    'requirements.txt', 'README.md', 'CHANGELOG.md', 'USAGE.md', 'NITRO.md', 'CONTRIBUTING.md', 'AGENTS.md',
    '.github/assets/logo-light.svg', '.github/assets/logo-dark.svg',
    'sandbox', 'examples', 'LICENSE',
]
with tarfile.open(assets,'w:gz',format=tarfile.USTAR_FORMAT) as archive:
    for asset in asset_paths:
        archive.add(asset, arcname=asset, filter=lambda info: None if '__pycache__' in info.name or info.name.endswith('.pyc') else info)
print(assets)
PACKAGE
