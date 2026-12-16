"""Top-level EFMI / 3DMigoto / XXMI mod package semantic parser."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from studio.pipeline.efmi.atlas_uv import assign_inverse_atlas_uv
from studio.pipeline.efmi.buffers import compact_range  # noqa: F401
from studio.pipeline.efmi.buffers import decode_blend  # noqa: F401
from studio.pipeline.efmi.buffers import decode_indices  # noqa: F401
from studio.pipeline.efmi.buffers import decode_normals_10_10_10_2  # noqa: F401
from studio.pipeline.efmi.buffers import decode_positions  # noqa: F401
from studio.pipeline.efmi.buffers import decode_texcoords  # noqa: F401
from studio.pipeline.efmi.buffers import load_mesh_buffers  # noqa: F401
from studio.pipeline.efmi.command_parser import BranchTracker
from studio.pipeline.efmi.derived_vars import collect_present_derivations
from studio.pipeline.efmi.derived_vars import expand_derived_conditions
from studio.pipeline.efmi.command_parser import TextureHelperTracer  # noqa: F401
from studio.pipeline.efmi.command_parser import collect_component_draws
from studio.pipeline.efmi.command_parser import drop_shader_variant_draws
from studio.pipeline.efmi.command_parser import harvest_variable_dispatch_textures
from studio.pipeline.efmi.command_parser import infer_shadow_ps_tokens
from studio.pipeline.efmi.command_parser import replay_external_draws
from studio.pipeline.efmi.component_scan import build_section_map
from studio.pipeline.efmi.component_scan import discover_component_entrypoints
from studio.pipeline.efmi.deformers import ShapeControlSpec  # noqa: F401
from studio.pipeline.efmi.deformers import scan_shape_controls
from studio.pipeline.efmi.expressions import apply_command_defaults  # noqa: F401
from studio.pipeline.efmi.expressions import eval_default_expression
from studio.pipeline.efmi.ini_parser import _choose_primary_ini
from studio.pipeline.efmi.ini_parser import parse_ini
from studio.pipeline.efmi.key_swaps import collect_commented_key_swaps
from studio.pipeline.efmi.key_swaps import collect_float_key_swaps
from studio.pipeline.efmi.key_swaps import collect_key_swaps
from studio.pipeline.efmi.material_setters import harvest_component_id_texture_overrides
from studio.pipeline.efmi.material_setters import material_draw_sites
from studio.pipeline.efmi.model import ComponentDef  # noqa: F401
from studio.pipeline.efmi.model import ConditionExpr
from studio.pipeline.efmi.model import DrawRange  # noqa: F401
from studio.pipeline.efmi.model import IniSection
from studio.pipeline.efmi.model import ModComponent  # noqa: F401
from studio.pipeline.efmi.model import ModDraw  # noqa: F401
from studio.pipeline.efmi.model import ModModel  # noqa: F401
from studio.pipeline.efmi.model import ParsedMod
from studio.pipeline.efmi.model import ResourceDef
from studio.pipeline.efmi.panel_cycles import panel_cycle_domains
from studio.pipeline.efmi.panel_cycles import panel_float_domains
from studio.pipeline.efmi.panel_cycles import panel_row_labels_and_couplings
from studio.pipeline.efmi.postprocess import apply_ib_skip_components
from studio.pipeline.efmi.postprocess import filter_non_color_pass_draws
from studio.pipeline.efmi.postprocess import harvest_command_list_default_textures
from studio.pipeline.efmi.postprocess import harvest_fallback_component_textures
from studio.pipeline.efmi.postprocess import resolve_skeleton_layout
from studio.pipeline.efmi.raw_crossib import parse_raw_crossib_components
from studio.pipeline.efmi.resources import collect_resources
from studio.pipeline.efmi.resources import read_structured  # noqa: F401
from studio.pipeline.efmi.resources import resolve_present_resource_aliases
from studio.pipeline.efmi.resources import resource_path  # noqa: F401
from studio.pipeline.efmi.summary import parsed_mod_summary  # noqa: F401
from studio.pipeline.efmi.summary import write_summary  # noqa: F401
from studio.pipeline.efmi.texture_hash import extract_conditional_texture_overrides
from studio.pipeline.efmi.texture_heuristics import TextureKindInference
from studio.pipeline.efmi.toggles import collect_defaults_and_toggle_aliases
from studio.pipeline.efmi.toggles import collect_persist_variables
from studio.pipeline.efmi.visibility import collect_dynamic_variables
from studio.pipeline.efmi.visibility import default_condition_visible  # noqa: F401

_BUILTIN_NAMESPACES = frozenset({
    'efmiv1',
    'rabbitfx',
    'efmittl',
    'katfxmatcap',
})

_OBJECT_GUID_RE = re.compile(
    r'^\s*global\s+(?:persist\s+)?\$object_guid\s*=\s*(-?\d+)', re.IGNORECASE
)
_OBJECT_ENTRY_RE = re.compile(
    r'^(?:TextureOverride_(?:EntryPoint_)?Component\d+|'
    r'TextureOverrideEntry\d+|CommandList_Draw_)',
    re.IGNORECASE,
)


def _ini_object_guid(sections: list[IniSection]) -> int | None:
    """Extract ``global $object_guid = N`` from a parsed INI's ``[Constants]``."""
    for sec in sections:
        if sec.name.casefold() != 'constants':
            continue
        for raw in sec.lines:
            m = _OBJECT_GUID_RE.match(raw.partition(';')[0].strip())
            if m:
                return int(m.group(1))
    return None


def _collect_secondary_ini_sections(
    root: Path, ini_path: Path, primary_guid: int | None = None
) -> list[IniSection]:
    """Collect sections from every other active ``*.ini`` in ``root``.

    Sibling INIs that register a *different* ``$object_guid`` belong to an
    independent EFMI object (e.g. an alternate character variant shipped in
    the same package).  Their component entry points, draw lists and
    ``Resource_Component*`` buffers must never mix into the primary object's
    component table, so such files are excluded entirely when they declare
    their own component sections.  Helper INIs without ``$object_guid`` (or
    without component sections) are unaffected.
    """
    extra: list[IniSection] = []
    ini_path = ini_path.resolve()
    for path in sorted(root.rglob('*.ini')):
        if path.resolve() == ini_path:
            continue
        if path.stem.lower().startswith(('disabled', 'backup')):
            continue
        if any(
            part.lower().startswith(('disabled', 'backup'))
            for part in path.relative_to(root).parts[:-1]
        ):
            continue
        try:
            _pk, secs = parse_ini(path)
        except (OSError, UnicodeError, ValueError):
            continue
        sec_guid = _ini_object_guid(secs)
        if (
            primary_guid is not None
            and sec_guid is not None
            and sec_guid != primary_guid
            and any(_OBJECT_ENTRY_RE.match(sec.name) for sec in secs)
        ):
            print(
                'ISOLATED_OBJECT_INI',
                path.name,
                f'$object_guid={sec_guid} != {primary_guid}',
            )
            continue
        try:
            rel_dir = path.parent.relative_to(root)
        except ValueError:
            rel_dir = None
        if rel_dir is not None and rel_dir.parts:
            prefix = rel_dir.as_posix() + '/'
            for sec in secs:
                fname = sec.kv.get('filename')
                if fname and not re.match(
                    r'^(?:[a-zA-Z]:[\\/]|[\\/])', fname.strip()
                ):
                    sec.kv['filename'] = prefix + fname.replace('\\', '/')
        extra.extend(secs)
    return extra


_BACKUP_INI_TOKENS = frozenset({
    'bak',
    'backup',
    'orig',
    'origin',
    'original',
    'persistbak',
})


def _is_backup_ini_copy(path: Path, ini_path: Path) -> bool:
    """Return True for backup/original copies associated with the primary INI.

    Accepted naming forms are deliberately extension-agnostic because several
    modding tools strip or rewrite the original suffix, for example:
    ``mod.ini.bak``, ``mod.ini.persistbak``, ``mod.backup.ini`` and
    ``mod.original``.  Copy markers must be a complete filename token so files
    such as ``moda.ini`` or ``modern.ini`` are never mistaken for backups.
    """
    if not path.is_file() or path == ini_path:
        return False
    name = path.name.casefold()
    primary_name = ini_path.name.casefold()
    primary_stem = ini_path.stem.casefold()

    if name.startswith(primary_name + '.'):
        suffix = name[len(primary_name) + 1 :]
    elif name.startswith(primary_stem):
        suffix = name[len(primary_stem) :]
    else:
        return False
    parts = [part for part in re.split(r'[._\-]+', suffix) if part]
    return any(part in _BACKUP_INI_TOKENS for part in parts)


def _collect_backup_ini_sections(root: Path, ini_path: Path) -> list[IniSection]:
    """Parse backup/original copies of the primary INI as read-only metadata.

    Mod-authoring frameworks sometimes rewrite the active primary INI and leave
    the pre-rewrite copy beside it.  Those copies are not runnable secondary
    INIs (they usually duplicate every draw section), so they are deliberately
    kept outside ``all_sections``/``draw_sections``.  Callers that only need
    initial state can select their ``[Constants]`` sections, while the complete
    parsed copy remains available for future pre-rewrite branch analysis.
    """
    candidates = sorted(
        (
            path
            for path in root.iterdir()
            if path.is_file() and _is_backup_ini_copy(path, ini_path)
        ),
        key=lambda path: path.name.casefold(),
    )

    imported: list[IniSection] = []
    for path in candidates:
        try:
            _backup_kv, backup_sections = parse_ini(path)
        except (OSError, UnicodeError, ValueError):
            continue
        imported.extend(backup_sections)
    return imported


def _collect_external_namespace_sections(
    root: Path, existing_sections: list[IniSection], pre_kv: dict[str, str]
) -> list[IniSection]:
    """Resolve cross-INI controller sections for ``$\\<Namespace>\\<var>`` refs.

    Multi-mod packages (e.g. sibling character variants sharing one parent menu
    namespace) reference ``$\\<Namespace>\\<var>`` declared in a sibling or
    ancestor INI. Only ``[Constants]``, ``[Key*]``, and non-draw controller
    ``[CommandList*]`` sections are imported so sibling geometry/textures never
    bleed into ``root``.
    """
    declared_ns = {
        s.namespace.casefold() for s in existing_sections if s.namespace
    }
    root_ns = str(pre_kv.get('namespace', '')).strip().casefold()
    if root_ns:
        declared_ns.add(root_ns)

    referenced_ns: set[str] = set()
    ns_var_re = re.compile(r'\$\\([A-Za-z_]\w*)\\\w+')
    for sec in existing_sections:
        for raw in sec.lines:
            line = raw.partition(';')[0]
            for m in ns_var_re.finditer(line):
                ns_cf = m.group(1).casefold()
                if ns_cf not in _BUILTIN_NAMESPACES and ns_cf not in declared_ns:
                    referenced_ns.add(ns_cf)
    if not referenced_ns:
        return []

    parent = root.resolve().parent
    if not parent.is_dir() or parent == root.resolve():
        return []

    root_resolved = root.resolve()
    imported: list[IniSection] = []
    draw_or_tex_re = re.compile(
        r'^(?:CommandList_Draw|CommandList.*Textures|CommandList.*Cutout)',
        re.IGNORECASE,
    )
    for cand in sorted(parent.glob('*/*.ini')) + sorted(parent.glob('*.ini')):
        try:
            cand_res = cand.resolve()
        except OSError:
            continue
        if cand_res == root_resolved or root_resolved in cand_res.parents:
            continue
        if cand.stem.lower().startswith(('disabled', 'backup')):
            continue
        try:
            cand_pk, cand_secs = parse_ini(cand)
        except (OSError, UnicodeError, ValueError):
            continue
        ns = str(cand_pk.get('namespace', '')).strip()
        if not ns or ns.casefold() not in referenced_ns:
            continue
        for sec in cand_secs:
            low = sec.name.casefold()
            if low == 'constants' or low.startswith('key'):
                imported.append(sec)
            elif low.startswith('commandlist') and not draw_or_tex_re.match(
                sec.name
            ):
                if not any(
                    re.search(r'\bdrawindexed', r, re.I) for r in sec.lines
                ):
                    imported.append(sec)
    return imported


def _canonical_switch_key(
    name: str, key_swaps: dict[str, dict[str, Any]]
) -> str | None:
    if name in key_swaps:
        return name
    low = name.casefold()
    for k in key_swaps:
        if k.casefold() == low:
            return k
    if '\\' in name:
        leaf_cf = ('$' + name.rsplit('\\', 1)[-1]).casefold()
        for k in key_swaps:
            if k.casefold() == leaf_cf:
                return k
    return None


def _clean_row_label(raw_label: str) -> str:
    label = raw_label.strip()
    m = re.match(
        r'^(?:(?:ctrl|alt|shift)\s*\+\s*)*\S+\s*[—–-]\s*(.+)$',
        label,
        re.IGNORECASE,
    )
    if m and m.group(1).strip():
        return m.group(1).strip()
    return label


def _canonicalize_lockstep_switches(
    sections: list[IniSection],
    components: dict[int, ComponentDef],
    key_swaps: dict[str, dict[str, Any]],
    defaults: dict[str, int | float],
    toggle_aliases: dict[str, list[Any]],
    row_labels: dict[str, str],
) -> None:
    """Attach panel row labels and merge provably lockstep-identical switch variables."""
    for var, raw_lbl in row_labels.items():
        canon = _canonical_switch_key(var, key_swaps)
        if canon and not key_swaps[canon].get('label'):
            key_swaps[canon]['label'] = _clean_row_label(raw_lbl)

    if len(key_swaps) < 2:
        return

    # Record every mutation site per switch variable across [Key*] and CommandLists.
    write_sites: dict[str, list[tuple[Any, ...]]] = {k: [] for k in key_swaps}
    assign_re = re.compile(r'^(?:post\s+|pre\s+)?(\$[\\\w]+)\s*=(?!=)\s*(.+)$', re.I)

    for sec in sections:
        low_sec = sec.name.casefold()
        if low_sec == 'constants':
            continue
        if low_sec.startswith('key'):
            key_str = str(sec.kv.get('key', '')).strip().casefold()
            cond_str = str(sec.kv.get('condition', '')).strip().casefold()
            if cond_str == '0' or not key_str:
                continue
            for raw_k in sec.kv:
                if raw_k.startswith('$'):
                    canon = _canonical_switch_key(raw_k, key_swaps)
                    if canon:
                        write_sites[canon].append(('key', key_str, cond_str))
            for raw in sec.lines:
                line = raw.partition(';')[0].strip()
                m_run = re.fullmatch(r'run\s*=\s*(\S+)', line, re.I)
                if m_run:
                    # Handled when scanning the target CommandList below.
                    continue
            continue

        if low_sec == 'present' or 'importsaved' in low_sec:
            continue
        if not low_sec.startswith('commandlist'):
            continue

        tracker = BranchTracker()
        # Group writes by outer dispatch guard (excluding self-inspection `if $var == 0`).
        for raw in sec.lines:
            line = raw.partition(';')[0].strip()
            if not line:
                continue
            llow = line.lower()
            if llow.startswith('if '):
                tracker.push_if(line[3:].strip())
                continue
            if llow.startswith('elif '):
                tracker.next_elif(line[5:].strip())
                continue
            if llow.startswith('else if '):
                tracker.next_elif(line[8:].strip())
                continue
            if llow == 'else':
                tracker.next_else()
                continue
            if llow == 'endif':
                tracker.pop_endif()
                continue
            am = assign_re.match(line)
            if not am:
                continue
            canon = _canonical_switch_key(am.group(1), key_swaps)
            if not canon:
                continue
            leaf_bare = canon.lstrip('$').rsplit('\\', 1)[-1].casefold()
            self_var_re = re.compile(rf'(?:\\|\$){re.escape(leaf_bare)}\b', re.I)
            outer_guards = tuple(
                c for c in tracker.conditions if not self_var_re.search(c)
            )
            site = ('cmd', sec.name.casefold(), outer_guards)
            if site not in write_sites[canon]:
                write_sites[canon].append(site)

    groups_by_sig: dict[tuple[Any, ...], list[str]] = {}
    for var, meta in key_swaps.items():
        sites = tuple(sorted(set(write_sites.get(var, []))))
        if not sites:
            continue
        vals = tuple(int(v) for v in (meta.get('values') or ()))
        if not vals:
            continue
        def_val = defaults.get(var, vals[0])
        sig = (sites, vals, def_val)
        groups_by_sig.setdefault(sig, []).append(var)

    remap: dict[str, str] = {}
    for group in groups_by_sig.values():
        if len(group) < 2:
            continue
        leader = group[0]
        labels: list[str] = []
        for member in group:
            lbl = str(key_swaps[member].get('label', '')).strip()
            if lbl and lbl not in labels:
                labels.append(lbl)
        if labels:
            key_swaps[leader]['label'] = ' + '.join(labels)
        for follower in group[1:]:
            remap[follower] = leader
            key_swaps.pop(follower, None)

    if not remap:
        return

    def _sub_var_tokens(expr: str) -> str:
        def _repl(m: re.Match[str]) -> str:
            tok = m.group(0)
            if tok in remap:
                return remap[tok]
            for old_v, new_v in remap.items():
                if tok.casefold() == old_v.casefold():
                    return new_v
                if '\\' in tok and (
                    '$' + tok.rsplit('\\', 1)[-1]
                ).casefold() == old_v.casefold():
                    return new_v
            return tok

        return re.sub(r'\$[\\\w]+', _repl, expr)

    for comp in components.values():
        for d in comp.draws:
            if d.conditions:
                d.conditions = [_sub_var_tokens(c) for c in d.conditions]
            if d.color_bindings:
                d.color_bindings = {
                    ConditionExpr(_sub_var_tokens(str(k))): dict(v)
                    for k, v in d.color_bindings.items()
                }
            if d.cutout_refs:
                d.cutout_refs = [
                    (tuple(_sub_var_tokens(c) for c in conds), res)
                    for conds, res in d.cutout_refs
                ]

    for alias_k, alias_val in list(toggle_aliases.items()):
        if isinstance(alias_val, list) and alias_val:
            if isinstance(alias_val[0], str) and alias_val[0] in remap:
                alias_val[0] = remap[alias_val[0]]


def parse_mod(root: Path, ini_name: str | None = None) -> ParsedMod:
    """Parse an EFMI / 3DMigoto / XXMI mod directory into a ``ParsedMod``."""
    root = Path(root)
    if ini_name:
        ini_path = root / ini_name
    elif (root / 'mod.ini').is_file():
        ini_path = root / 'mod.ini'
    elif (root / 'zhuangfangyi.ini').is_file():
        ini_path = root / 'zhuangfangyi.ini'
    else:
        candidates = [
            p
            for p in sorted(root.glob('*.ini'))
            if not p.stem.lower().startswith(('disabled', 'backup'))
        ]
        if not candidates:
            candidates = sorted(root.glob('*.ini'))
        if not candidates:
            raise ValueError(f'{root}: no .ini file found')
        ini_path = _choose_primary_ini(root, candidates)

    pre_kv, sections = parse_ini(ini_path)
    secondary_sections = _collect_secondary_ini_sections(
        root, ini_path, _ini_object_guid(sections)
    )
    # Secondary first so the primary ini wins same-name collisions.
    all_sections = secondary_sections + sections
    ext_ns_sections = _collect_external_namespace_sections(
        root, all_sections, pre_kv
    )
    backup_ini_sections = _collect_backup_ini_sections(root, ini_path)
    backup_constant_sections = [
        sec
        for sec in backup_ini_sections
        if sec.name.casefold() == 'constants'
    ]
    controller_sections = (
        backup_constant_sections + ext_ns_sections + all_sections
    )

    primary_names = {section.name for section in sections}
    draw_sections = sections + [
        s for s in secondary_sections if s.name not in primary_names
    ]

    resources = collect_resources(all_sections)

    copy_desc_re = re.compile(
        r'^post\s+(\S+)\s*=\s*copy_desc\s+(\S+)', re.IGNORECASE
    )
    for section in all_sections:
        for raw in section.lines:
            cdm = copy_desc_re.match(raw.strip())
            if not cdm:
                continue
            src = resources.get(cdm.group(2))
            if src is None or not src.filename:
                continue
            dst = resources.get(cdm.group(1))
            if dst is None:
                resources[cdm.group(1)] = ResourceDef(
                    name=cdm.group(1),
                    filename=src.filename,
                    stride=src.stride,
                    format=src.format,
                    type=src.type,
                )
            elif not dst.filename:
                dst.filename = src.filename
                if dst.stride is None:
                    dst.stride = src.stride

    persist_variables = collect_persist_variables(pre_kv, controller_sections)
    key_swaps = collect_key_swaps(controller_sections)
    # Author bindings are commonly shipped commented out (RabbitFX panel owns the
    # live controls in EFMI); EFF has no panel, so reuse the commented domains so
    # the variant draws stay reachable instead of being dropped as unreachable.
    for variable, entry in collect_commented_key_swaps(ini_path).items():
        key_swaps.setdefault(variable, entry)
    float_key_swaps = collect_float_key_swaps(controller_sections)
    for fvar, fvals in panel_float_domains(controller_sections).items():
        float_key_swaps.setdefault(fvar, fvals)

    defaults, toggle_aliases = collect_defaults_and_toggle_aliases(
        pre_kv, controller_sections
    )
    resolve_present_resource_aliases(all_sections, resources, defaults)

    for alias in toggle_aliases.values():
        if len(alias) != 3:
            continue
        variable, _, domain = alias
        key_swaps.setdefault(
            variable,
            {
                'section': '',
                'key': '',
                'type': 'cycle',
                'condition': '',
                'values': domain,
            },
        )

    raw_panel_domains = panel_cycle_domains(controller_sections)
    panel_domains_cf = {
        name.casefold(): (name, limits)
        for name, limits in raw_panel_domains.items()
    }
    all_known_switches: dict[str, dict[str, Any]] = dict(key_swaps)
    for p_name, (first, last) in raw_panel_domains.items():
        if _canonical_switch_key(p_name, all_known_switches) is None:
            panel_entry: dict[str, Any] = {
                'section': '',
                'key': '',
                'type': 'cycle',
                'condition': '',
                'values': list(range(first, last + 1)),
            }
            all_known_switches[p_name] = panel_entry
            # Cycling state-machine variables are user-facing outfit selectors
            # even when draw conditions only reference their derived boolean
            # translations (``$v035 = $v039 == 3``); surface them as real
            # switches so export emits multi-state ``persist`` controls.
            key_swaps.setdefault(p_name, dict(panel_entry))
    # Derived outfit switches must survive steady-state folding for UV and
    # material selection to stay scoped to the original draw conditions.
    expression_aliases = {
        name for name, rule in toggle_aliases.items() if rule and rule[0] == 'expr'
    }
    dynamic_variables = collect_dynamic_variables(
        all_sections,
        persist_variables=persist_variables,
        switch_variables=set(all_known_switches) | set(float_key_swaps) | expression_aliases,
    )

    ttl_alpha_globals: dict[str, int | float] = {}
    for k, v in defaults.items():
        if isinstance(v, (int, float)) and float(v) > -999.0:
            ttl_alpha_globals[k] = float(v)
            ttl_alpha_globals[k.lower()] = float(v)

    def resolve_ttl_alpha(value: str) -> float | None:
        expr = value.partition(';')[0].strip()
        if not re.fullmatch(r'(?:\$[\\\w]+|[\d.()+*/%\s-])+', expr):
            return None
        try:
            result = eval_default_expression(expr, ttl_alpha_globals)
            return (
                float(result)
                if isinstance(result, (int, float))
                and not isinstance(result, bool)
                else None
            )
        except (ArithmeticError, ValueError):
            return None

    components, draw_section_to_cids = discover_component_entrypoints(
        sections + secondary_sections
    )

    mesh_comment_re = re.compile(
        r';\s*\[mesh:([^\]]+)\]\s*\[vertex_count:(\d+)\]'
    )
    alpha_draw_comment_re = re.compile(
        r';\s*Draw\s+(?:provider\s+)?(?:object\s+")?Component\s+\d+\s+([^":\r\n]+)',
        re.IGNORECASE,
    )
    draw_re = re.compile(
        r'(?:drawindexed\s*=\s*(\d+)\s*,\s*(\d+)\s*,\s*0|'
        r'drawindexedinstanced\s*=\s*(\d+)\s*,\s*[^,\s]+\s*,\s*(\d+)\s*,)',
        re.IGNORECASE,
    )
    texture_bind_re = re.compile(
        r'Resource\\(?:EFMITTL|RabbitFx)\\'
        r'(Diffuse|LightMap|HighLightMap|NormalMap|GlowMap|Emissive|Rainmap|Mask|FXMap)'
        r'\s*=\s*(?:(?:ref|res|reference)\s+)?(Resource[^\s;]+)',
        re.IGNORECASE,
    )
    ps_tex_bind_re = re.compile(
        r'^ps-t(?:\d+|\[[^\]]+\])\s*=\s*(?:(?:ref|res|reference)\s+)?(Resource[^\s;]+)',
        re.IGNORECASE,
    )
    texture_kind_names = {
        'diffuse': 'Diffuse',
        'lightmap': 'LightMap',
        'highlightmap': 'HighLightMap',
        'normalmap': 'NormalMap',
        'glowmap': 'Emissive',
        'emissive': 'Emissive',
        'rainmap': 'Rainmap',
        'mask': 'Mask',
        'fxmap': 'FXMap',
    }

    texture_inference = TextureKindInference(root, resources)
    _dds_dims = texture_inference.dds_dims
    _sample_dds_rgb_stats = texture_inference.sample_dds_rgb_stats
    infer_texture_kind = texture_inference.infer_texture_kind

    # Object-system mods often bind textures in pure helper sections that
    # carry no ``ps-tN->Format`` guard of their own.  Learn the dominant
    # format per pixel-shader slot across every section so those helpers
    # still classify Diffuse/LightMap/NormalMap correctly.
    from studio.pipeline.efmi.command_parser import normalize_dxgi_format_token

    _slot_format_votes: dict[str, dict[str, int]] = {}
    for _sec in all_sections:
        for _line in getattr(_sec, 'lines', ()):
            for _fm in re.finditer(
                r'(ps-t\d+)->Format\s*==\s*(DXGI_FORMAT_[A-Z0-9_]+|\d+)',
                _line,
                re.IGNORECASE,
            ):
                _slot = _fm.group(1).lower()
                _fmt = normalize_dxgi_format_token(_fm.group(2))
                if _fmt.startswith('DXGI_FORMAT_UNKNOWN'):
                    continue
                votes = _slot_format_votes.setdefault(_slot, {})
                votes[_fmt] = votes.get(_fmt, 0) + 1
    texture_inference.slot_format_hints = {
        slot: max(votes.items(), key=lambda kv: kv[1])[0]
        for slot, votes in _slot_format_votes.items()
    }

    section_map = build_section_map(all_sections)
    shadow_ps_tokens = infer_shadow_ps_tokens(all_sections, resources)

    var_dispatch_textures, var_dispatch_all = harvest_variable_dispatch_textures(
        all_sections, resources, defaults, infer_texture_kind
    )

    ttl_value_re = re.compile(
        r'^\$\\EFMITTL\\(first|count)\s*=\s*(\d+)\s*$', re.IGNORECASE
    )
    ttl_run_re = re.compile(
        r'^run\s*=\s*CommandList\\EFMITTL\\Draw\s*$', re.IGNORECASE
    )
    texture_helper_tracer = TextureHelperTracer(
        section_map,
        draw_re,
        ttl_run_re,
        texture_bind_re,
        texture_kind_names,
        resources,
        defaults,
        infer_texture_kind,
        key_swaps=all_known_switches,
        dynamic_variables=dynamic_variables,
    )
    _trace_texture_helper = texture_helper_tracer._trace_texture_helper
    material_sites = material_draw_sites(
        all_sections, section_map, resources, defaults, key_swaps
    )

    external_invocations = collect_component_draws(
        draw_sections,
        draw_section_to_cids,
        components,
        mesh_comment_re,
        alpha_draw_comment_re,
        draw_re,
        texture_bind_re,
        ps_tex_bind_re,
        texture_kind_names,
        resources,
        defaults,
        infer_texture_kind,
        resolve_ttl_alpha,
        ttl_value_re,
        ttl_run_re,
        _trace_texture_helper,
        var_dispatch_textures,
        var_dispatch_all,
        material_sites,
        key_swaps=all_known_switches,
        section_map=section_map,
        dynamic_variables=dynamic_variables,
        dds_dims=_dds_dims,
        protected_variables=(
            set(float_key_swaps)
            | set(persist_variables)
            | set(toggle_aliases)
        ),
        shadow_ps_tokens=shadow_ps_tokens,
    )

    replay_external_draws(
        external_invocations,
        section_map,
        draw_re,
        ttl_run_re,
        ttl_value_re,
        mesh_comment_re,
        texture_bind_re,
        ps_tex_bind_re,
        texture_kind_names,
        resources,
        components,
        infer_texture_kind,
        resolve_ttl_alpha,
        material_sites,
        defaults=defaults,
        key_swaps=all_known_switches,
        dynamic_variables=dynamic_variables,
        protected_variables=(
            set(float_key_swaps)
            | set(persist_variables)
            | set(toggle_aliases)
        ),
        trace_texture_helper=_trace_texture_helper,
        shadow_ps_tokens=shadow_ps_tokens,
    )

    parse_raw_crossib_components(
        sections,
        resources,
        components,
        section_map,
        all_known_switches,
        defaults,
        _trace_texture_helper,
        infer_texture_kind=infer_texture_kind,
        resolve_ttl_alpha=resolve_ttl_alpha,
        dynamic_variables=dynamic_variables,
        shadow_ps_tokens=shadow_ps_tokens,
    )

    harvest_component_id_texture_overrides(
        all_sections,
        section_map,
        resources,
        components,
        infer_texture_kind,
        defaults,
        all_known_switches,
        draw_sections=draw_sections,
        draw_section_to_cids=draw_section_to_cids,
    )

    harvest_fallback_component_textures(
        all_sections,
        resources,
        components,
        root,
        infer_texture_kind,
        _dds_dims,
        _sample_dds_rgb_stats,
        defaults=defaults,
    )

    filled_textures = harvest_command_list_default_textures(
        all_sections, resources, components, defaults
    )
    if filled_textures:
        print('CONDITIONAL_TEXTURE_DEFAULTS', filled_textures)

    apply_ib_skip_components(root, ini_path, sections, components)

    derived_conditions = collect_present_derivations(all_sections, key_swaps)
    rewritten_conditions = expand_derived_conditions(components, derived_conditions)
    if rewritten_conditions:
        print(
            'DERIVED_CONDITIONS_REWRITTEN',
            rewritten_conditions,
            sorted(derived_conditions),
        )

    has_merged_skeleton = resolve_skeleton_layout(all_sections, components)

    # Raw CrossIB draws may be executed by a TextureOverride section whose
    # renderer/palette is not the provider that authored the blend buffer.
    # Move them back to the provider component before any palette-dependent
    # processing.  Merged-skeleton mods use one global palette, so their
    # cross-section draws are already correct.
    if not has_merged_skeleton:
        from studio.pipeline.efmi.bone_offsets import reassign_cross_component_draws
        reassigned = reassign_cross_component_draws(components)
        if reassigned:
            print(
                'CROSS_COMPONENT_DRAWS_REASSIGNED',
                len(reassigned),
                [
                    (row['draw'], row['from'], row['to'], row['action'])
                    for row in reassigned
                ],
            )

    filter_non_color_pass_draws(components)

    dropped_shader_variants = 0
    for _ in range(8):
        dropped_now = drop_shader_variant_draws(components)
        dropped_shader_variants += dropped_now
        if not dropped_now:
            break
    if dropped_shader_variants:
        print(
            'SHADER_VARIANT_DRAWS_DROPPED',
            dropped_shader_variants,
            '(custom-shader branch shares its geometry with the plain draw)',
        )

    conditional_texture_overrides = extract_conditional_texture_overrides(
        all_sections, resources, all_known_switches, dynamic_variables
    )

    referenced_vars: set[str] = set()
    for component in components.values():
        for draw in component.draws:
            for condition in draw.conditions:
                referenced_vars.update(re.findall(r'\$[\\\w]+', condition))
            for cb_cond in draw.color_bindings:
                referenced_vars.update(re.findall(r'\$[\\\w]+', str(cb_cond)))
            for cutout_conds, _res in draw.cutout_refs:
                for cc in cutout_conds:
                    referenced_vars.update(re.findall(r'\$[\\\w]+', cc))
    for alias_val in toggle_aliases.values():
        if isinstance(alias_val, list) and alias_val:
            if alias_val[0] == 'joint' and len(alias_val) > 1:
                for term in alias_val[1]:
                    if isinstance(term, list) and term:
                        referenced_vars.add(str(term[0]))
            elif isinstance(alias_val[0], str) and alias_val[0].startswith('$'):
                referenced_vars.add(alias_val[0])
    for ov in conditional_texture_overrides:
        for cc in ov.get('conditions', ()):
            referenced_vars.update(re.findall(r'\$[\\\w]+', cc))

    float_cf = {k.casefold() for k in float_key_swaps}
    for name in sorted(referenced_vars):
        if name.casefold() in float_cf:
            continue
        if _canonical_switch_key(name, key_swaps) is not None:
            continue
        match_dom = panel_domains_cf.get(name.casefold())
        if match_dom is None and '\\' in name:
            match_dom = panel_domains_cf.get(
                ('$' + name.rsplit('\\', 1)[-1]).casefold()
            )
        if match_dom is not None:
            _orig_name, (first, last) = match_dom
            key_swaps.setdefault(
                name,
                {
                    'section': '',
                    'key': '',
                    'type': 'cycle',
                    'condition': '',
                    'values': list(range(first, last + 1)),
                },
            )

    row_labels, _couplings = panel_row_labels_and_couplings(controller_sections)
    _canonicalize_lockstep_switches(
        controller_sections,
        components,
        key_swaps,
        defaults,
        toggle_aliases,
        row_labels,
    )

    shape_controls = scan_shape_controls(
        all_sections, defaults=defaults, key_swaps=key_swaps
    )

    dynamic_variables = collect_dynamic_variables(
        all_sections,
        persist_variables=persist_variables,
        switch_variables=set(key_swaps) | set(float_key_swaps) | expression_aliases,
    )

    parsed = ParsedMod(
        root=root,
        ini_path=ini_path,
        pre_kv=pre_kv,
        sections=sections,
        resources=resources,
        components=components,
        defaults=defaults,
        key_swaps=key_swaps,
        has_merged_skeleton=has_merged_skeleton,
        toggle_aliases=toggle_aliases,
        all_sections=all_sections,
        backup_ini_sections=backup_ini_sections,
        dynamic_variables=dynamic_variables,
        persist_variables=persist_variables,
        float_key_swaps=float_key_swaps,
        conditional_texture_overrides=conditional_texture_overrides,
        shape_controls=shape_controls,
    )
    assign_inverse_atlas_uv(parsed)
    return parsed
