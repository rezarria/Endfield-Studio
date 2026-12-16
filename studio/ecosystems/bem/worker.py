"""Worker entry logic for pure-Python EFMI -> BEM conversion jobs."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

from studio.ecosystems.bem.converter import sanitize_package_id
from studio.ecosystems.bem.forge import convert_efmi_to_bem_auto
from studio.ecosystems.bem.library import import_bem_source
from studio.paths import DATA_ROOT_ENV, export_data_root_env, resource_root


class _CliCtx:
    """Minimal ServerContext stand-in for CLI-side BEM deployment."""

    def __init__(self, droot: Path, rroot: Path, bem_dir: str | None = None) -> None:
        self.data_root = droot
        self.resource_root = rroot
        self._bem_dir = bem_dir

    def settings(self) -> dict[str, Any]:
        from studio.core.settings import load_settings
        data = load_settings(self.data_root / 'work' / 'gui-settings.json')
        if self._bem_dir:
            data['bem_dir'] = self._bem_dir
        return data


def run_bem_convert_cli(argv: list[str] | None = None) -> int:
    """Execute the pure-Python EFMI -> BEM conversion CLI workflow."""
    if sys.stdout and hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        except (OSError, ValueError, AttributeError):
            pass
    ap = argparse.ArgumentParser(
        description='Convert an EFMI character mod into a BEM .bem package'
    )
    ap.add_argument('--mod', required=True, help='EFMI mod directory')
    ap.add_argument('--character', default=None, help='Optional character id/name override')
    ap.add_argument('--out', default=None, help='Output .bem file path')
    ap.add_argument('--name', default=None, help='Display name inside BEM manifest')
    ap.add_argument('--author', default='', help='Author string inside BEM manifest')
    ap.add_argument(
        '--deploy',
        action='store_true',
        help='Also import output .bem into Better Endfield library',
    )
    ap.add_argument(
        '--auto-enable',
        action='store_true',
        help='Enable package in runtime.ini after deploy',
    )
    ap.add_argument(
        '--bem-dir',
        default=None,
        help='Explicit Better Endfield custom-model directory',
    )
    ap.add_argument('--bem-tools', default=None, help='Explicit BEM-Tools directory')
    ap.add_argument(
        '--no-download',
        action='store_true',
        help='Do not auto-download BEM-Tools if missing',
    )
    ap.add_argument(
        '--static-only',
        action='store_true',
        help='Force static BEM 1.0 (disable BEM 1.1 option_groups & 1.3 morphs)',
    )
    ap.add_argument('--dry-run', action='store_true', help='Only print planned output path')
    ap.add_argument('--data-root', default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.data_root:
        os.environ[DATA_ROOT_ENV] = str(Path(args.data_root).expanduser().resolve())
    droot = export_data_root_env()
    rroot = resource_root()

    mod_dir = Path(args.mod).expanduser().resolve()
    if not mod_dir.is_dir():
        print(f'ERROR: EFMI mod directory not found: {mod_dir}', file=sys.stderr)
        return 2

    if args.out:
        out_path = Path(args.out).expanduser().resolve()
    else:
        out_dir = droot / 'outputs' / 'bem-exports'
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f'{sanitize_package_id(mod_dir.name)}.bem'

    if args.dry_run:
        print(
            json.dumps(
                {'mod': str(mod_dir), 'out': str(out_path), 'deploy': args.deploy},
                ensure_ascii=False,
            )
        )
        return 0

    from studio.ecosystems.bem.catalog import discover_catalog_dirs
    explicit_bt = Path(args.bem_tools).expanduser().resolve() if args.bem_tools else None
    if not discover_catalog_dirs(droot, rroot, explicit_bt) and not args.no_download:
        from studio.deps.resolver import DependencyResolver
        resolver = DependencyResolver(
            droot,
            interactive=False,
            assume_yes=True,
            allow_download=True,
        )
        resolver.install_bem_tools()

    report = convert_efmi_to_bem_auto(
        mod_dir,
        out_path,
        data_root=droot,
        resource_root=rroot,
        character=args.character,
        name=args.name,
        author=args.author,
        bem_tools_dir=explicit_bt,
        enable_options=not args.static_only,
        enable_morphs=not args.static_only,
    )

    if args.deploy:
        ctx = _CliCtx(droot, rroot, bem_dir=args.bem_dir)
        imported = import_bem_source(
            ctx,
            out_path,
            overwrite=True,
            auto_enable=args.auto_enable,
            explicit_dir=args.bem_dir,
        )
        report['deployed'] = imported

    print(f'BEM_OUTPUT {out_path}', flush=True)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return 0
