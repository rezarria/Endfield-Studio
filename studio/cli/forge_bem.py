"""CLI entry point for the patched EFMI -> BEM conversion pipeline."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from studio.ecosystems.bem.forge import convert_with_fixes  # noqa: E402
from studio.paths import DATA_ROOT_ENV, export_data_root_env, resource_root  # noqa: E402


def _default_bem_tools(data_root: Path) -> Path | None:
    candidates = [
        data_root / 'dependencies' / 'bem-tools',
        Path(os.environ.get('LOCALAPPDATA', '')) / 'Programs' / 'Better Endfield Next' / 'tools' / 'BemConverter',
    ]
    for candidate in candidates:
        if (candidate / 'BetterEndfieldNext.BemConverter.exe').is_file():
            return candidate
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Convert an EFMI mod to BEM with texture/multi-buffer fixes')
    ap.add_argument('--mod', required=True, help='EFMI mod directory')
    ap.add_argument('-o', '--out', required=True, help='Output .bem path')
    ap.add_argument('--name', default=None, help='Display name inside BEM manifest')
    ap.add_argument('--author', default='Converted with bem-forge (Endfield Studio fork)')
    ap.add_argument('--profile', default=None, choices=['yvonne-midnight', 'yvonne-moon', 'yvonne-summer'])
    ap.add_argument('--bem-tools', default=None, help='BEM-Tools / BemConverter directory')
    ap.add_argument('--data-root', default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.data_root:
        os.environ[DATA_ROOT_ENV] = str(Path(args.data_root).expanduser().resolve())
    droot = export_data_root_env()
    bt = Path(args.bem_tools).expanduser().resolve() if args.bem_tools else _default_bem_tools(droot)
    if bt is None:
        print('ERROR: --bem-tools is required (directory containing catalog/ and BetterEndfieldNext.BemConverter.exe)', file=sys.stderr)
        return 2
    mod_dir = Path(args.mod).expanduser().resolve()
    if not mod_dir.is_dir():
        print(f'ERROR: mod directory not found: {mod_dir}', file=sys.stderr)
        return 2
    try:
        result = convert_with_fixes(
            mod_dir,
            Path(args.out),
            data_root=droot,
            resource_root=resource_root(),
            bem_tools_dir=bt,
            name=args.name,
            author=args.author,
            profile=args.profile,
        )
    except Exception as exc:  # noqa: BLE001 - top-level CLI error report
        print(f'ERROR: {exc}', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
