"""Raw XXMI/CrossIB texture-override component parsing."""
from __future__ import annotations

from dataclasses import replace
from itertools import product
import re
from typing import Any

from studio.pipeline.efmi.command_parser import BranchTracker
from studio.pipeline.efmi.command_parser import PS_SLOT_TO_KIND
from studio.pipeline.efmi.command_parser import _extract_ttl_alpha_expr
from studio.pipeline.efmi.command_parser import _filter_user_conditions
from studio.pipeline.efmi.command_parser import _is_cutout_resource
from studio.pipeline.efmi.command_parser import _is_shadow_only_guard
from studio.pipeline.efmi.command_parser import _is_user_switch_branch
from studio.pipeline.efmi.command_parser import compose_branch_condition
from studio.pipeline.efmi.command_parser import is_non_lod0_branch
from studio.pipeline.efmi.command_parser import simplify_else_over_domain
from studio.pipeline.efmi.component_scan import resolve_section_name
from studio.pipeline.efmi.model import ComponentDef
from studio.pipeline.efmi.model import ConditionExpr
from studio.pipeline.efmi.model import DrawRange
from studio.pipeline.efmi.model import IniSection
from studio.pipeline.efmi.visibility import default_condition_visible
from studio.pipeline.efmi.visibility import is_runtime_scope_variable

_REF_KW = r'(?:(?:ref|res|reference)\s+)?'
_LOD_NONZERO_RE = re.compile(
    r'(?:^|[._-])LOD[1-9]\d*(?:[._-]|$)', re.IGNORECASE
)


def buffer_choice_blocks(lines, resources, switches, defaults):
    """Collect flat if/else selectors that only bind vertex or index streams."""
    blocks = {}
    names = {name.casefold(): name for name in (*defaults, *switches)}
    for start, raw in enumerate(lines):
        guard = re.fullmatch(
            r'if\s+(\$\w+)(?:\s*==\s*(-?\d+))?',
            raw.partition(';')[0].strip(),
            re.IGNORECASE,
        )
        if not guard or guard[1].casefold() not in names:
            continue
        variable = names[guard[1].casefold()]
        arms: list[dict[str, str]] = [{}]
        for end in range(start + 1, len(lines)):
            statement = lines[end].partition(';')[0].strip()
            if not statement:
                continue
            if statement.casefold() == 'else' and len(arms) == 1:
                arms.append({})
                continue
            if statement.casefold() == 'endif' and len(arms) == 2:
                values = switches.get(variable, {}).get('values') or [
                    defaults.get(variable, 0)
                ]
                cases = {}
                for value in values:
                    active = (
                        value == int(guard[2])
                        if guard[2] is not None
                        else bool(value)
                    )
                    cases[value] = arms[0 if active else 1]
                if (
                    all(cases.values())
                    and len({tuple(sorted(v)) for v in cases.values()}) == 1
                ):
                    blocks[end] = variable, cases
                break
            bind = re.fullmatch(
                rf'(vb[0-3]|ib)\s*=\s*{_REF_KW}(Resource[\w.-]+|vb0)',
                statement,
                re.IGNORECASE,
            )
            if not bind:
                break
            if bind[1].lower() == 'vb3':
                continue
            res = resources.get(bind[2])
            if res and res.normalized_filename:
                arms[-1][bind[1].lower()] = bind[2]
    return blocks


def static_instance_lines(lines):
    """Fold simple branches differing only in instance count and first instance."""
    commands = [
        (i, s)
        for i, raw in enumerate(lines)
        if (s := raw.partition(';')[0].strip())
    ]
    result = list(lines)
    indexed = re.compile(
        r'drawindexedinstanced\s*=\s*(\d+)\s*,[^,]+,\s*(\d+)\s*,\s*(-?\d+)\s*,[^,]+',
        re.IGNORECASE,
    )
    for pos, (start, statement) in enumerate(commands[:-4]):
        if not re.fullmatch(r'if\s+.+', statement, re.IGNORECASE):
            continue
        (
            (_left, first),
            (middle, otherwise),
            (right, second),
            (end, close),
        ) = commands[pos + 1 : pos + 5]
        if otherwise.casefold() != 'else' or close.casefold() != 'endif':
            continue
        a, b = indexed.fullmatch(first), indexed.fullmatch(second)
        if a and b and a.groups() == b.groups():
            for index in (start, middle, right, end):
                result[index] = ''
    return result


def collapse_instancing_pairs(draws):
    """Remove the instance-mode predicate only when both draws otherwise agree."""
    pending = {}
    result = []
    for draw in draws:
        modes = [
            c for c in draw.conditions if c in ('$instanced', '!($instanced)')
        ]
        if len(modes) != 1:
            result.append(draw)
            continue
        mode = modes[0]
        plain = replace(
            draw, conditions=[c for c in draw.conditions if c != mode]
        )
        key = (plain.first, plain.count, tuple(plain.conditions), plain.mesh_name)
        candidates = pending.setdefault(key, [])
        for j, (other_mode, index, other) in enumerate(candidates):
            if mode != other_mode and plain == other:
                result[index] = plain
                candidates.pop(j)
                break
        else:
            candidates.append((mode, len(result), plain))
            result.append(draw)
    return result


def parse_raw_crossib_components(
    sections: list[IniSection],
    resources: dict,
    components: dict[int, ComponentDef],
    section_map: dict[str, IniSection],
    key_swaps: dict[str, dict],
    defaults: dict[str, int | float],
    trace_texture_helper,
    *,
    infer_texture_kind=None,
    resolve_ttl_alpha=None,
    dynamic_variables=None,
    shadow_ps_tokens=None,
) -> None:
    """Parse raw XXMI/CrossIB ``[TextureOverride_*]`` components when no EFMI entrypoints exist."""
    if components:
        return
    shadow_tokens = shadow_ps_tokens or ()

    def _shadow_only_guard(cond: str) -> bool:
        return _is_shadow_only_guard(cond, shadow_tokens)

    mesh_comment_re = re.compile(r';\s*\[mesh:([^\]]+)\]\s*\[vertex_count:(\d+)\]')
    raw_section_re = re.compile(
        r'TextureOverride_(?:LOD0\.)?([0-9A-Fa-f]{8})_(\d+)(?:_\d+)?'
    )
    raw_ib_re = re.compile(r'TextureOverride_IB_([0-9A-Fa-f]{8})_\S+', re.IGNORECASE)
    raw_draw_probe_re = re.compile(
        r'(?:drawindexed|CommandList\\EFMITTL\\Draw)', re.IGNORECASE
    )
    raw_draw_re = re.compile(
        r'(?:drawindexedinstanced\s*=\s*(\d+)\s*,\s*[^,\s]+\s*,\s*(\d+)\s*,|'
        r'drawindexed\s*=\s*(\d+)\s*,\s*(\d+)\s*,\s*0)',
        re.IGNORECASE,
    )
    raw_tex_re = re.compile(
        rf'^(ps-t(?:\d+|\[[^\]]+\]))\s*=\s*{_REF_KW}([^\s;]+)', re.IGNORECASE
    )
    raw_named_tex_re = re.compile(
        rf'^Resource\\(?:EFMITTL|RabbitFX)\\'
        rf'(Diffuse|LightMap|HighLightMap|NormalMap|GlowMap|Emissive|Rainmap|Mask|FXMap)'
        rf'\s*=\s*{_REF_KW}([^\s;]+)',
        re.IGNORECASE,
    )
    ttl_value_re = re.compile(
        r'^\$\\EFMITTL\\(first|count)\s*=\s*(\d+)\s*$', re.IGNORECASE
    )
    ttl_run_re = re.compile(
        r'^run\s*=\s*CommandList\\EFMITTL\\Draw\s*$', re.IGNORECASE
    )
    run_command = re.compile(r'^run\s*=\s*(CommandList[^\s;]+)', re.IGNORECASE)
    skip_line_re = re.compile(r'^handling\s*=\s*skip$', re.IGNORECASE)
    alias_assign_re = re.compile(
        rf'^(Resource[^\s=;]+)\s*=\s*{_REF_KW}(Resource[^\s;]+)$',
        re.IGNORECASE,
    )
    backup_from_ps_re = re.compile(
        rf'^(Resource[^\s=;]+)\s*=\s*{_REF_KW}(ps-t\d+)\s*$', re.IGNORECASE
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

    switch_domains_cf: dict[str, list[int]] = {}
    for k, v in (key_swaps or {}).items():
        vals = [
            int(x) for x in (v.get('values') or ()) if isinstance(x, (int, float))
        ]
        if vals:
            switch_domains_cf[k.casefold()] = vals
    dynamic_set = set(dynamic_variables or ())
    dynamic_cf = {str(v).casefold() for v in dynamic_set}

    default_resource_aliases: dict[str, str] = {}
    for sec in sections:
        if not sec.name.casefold().startswith('commandlist'):
            continue
        is_init_sec = 'init' in sec.name.casefold()
        init_branches = BranchTracker()
        for raw in sec.lines:
            line = raw.partition(';')[0].strip()
            if not line:
                continue
            low = line.lower()
            if low.startswith('if '):
                init_branches.push_if(line[3:].strip())
                continue
            if low.startswith('elif '):
                init_branches.next_elif(line[5:].strip())
                continue
            if low.startswith('else if '):
                init_branches.next_elif(line[8:].strip())
                continue
            if low == 'else':
                init_branches.next_else()
                continue
            if low == 'endif':
                init_branches.pop_endif()
                continue
            in_init_guard = is_init_sec or any(
                '_initialized' in c.lower() and '== 0' in c
                for c in init_branches.conditions
            )
            if not in_init_guard:
                continue
            am = alias_assign_re.match(line)
            if not am:
                continue
            alias_name, target_name = am.group(1), am.group(2)
            alias_res = resources.get(alias_name)
            target_res = resources.get(target_name)
            if (
                target_res
                and target_res.normalized_filename
                and alias_name != target_name
                and (
                    alias_res is None
                    or not alias_res.normalized_filename
                    or alias_res.normalized_filename == target_res.normalized_filename
                )
            ):
                default_resource_aliases.setdefault(alias_name, target_name)

    def _raw_section_match(
        section: IniSection,
    ) -> tuple[str | None, int | None] | None:
        if _LOD_NONZERO_RE.search(section.name):
            return None
        m = raw_section_re.fullmatch(section.name)
        if m:
            try:
                count = int(section.kv.get('match_index_count', ''))
            except ValueError:
                count = int(m.group(2))
            return section.kv.get('hash') or m.group(1), count
        m = raw_ib_re.fullmatch(section.name)
        if m:
            try:
                return section.kv.get('hash') or m.group(1), int(section.kv.get('match_index_count', ''))
            except ValueError:
                return section.kv.get('hash') or m.group(1), None
        if (
            section.name.startswith('TextureOverride')
            and 'VertexLimitRaise' not in section.name
            and '.Active.Mark.' not in section.name
            and (
                any(raw_draw_probe_re.search(raw) for raw in section.lines)
                or (
                    'hash' in section.kv
                    and 'match_index_count' in section.kv
                    and (
                        any(run_command.match(line.strip()) for line in section.lines)
                        or any(
                            skip_line_re.match(line.partition(';')[0].strip())
                            for line in section.lines
                        )
                    )
                )
            )
        ):
            try:
                count = int(section.kv.get('match_index_count', ''))
            except ValueError:
                count = None
            return section.kv.get('hash'), count
        return None

    def raw_texture_kind(resource_name: str, slot_tok: str = '') -> str | None:
        if infer_texture_kind is not None:
            k = infer_texture_kind(resource_name)
            if k is not None:
                return k
        res_obj = resources.get(resource_name)
        fname = (
            res_obj.normalized_filename
            if res_obj and res_obj.normalized_filename
            else ''
        )
        for candidate in (resource_name, fname, slot_tok):
            lowered = candidate.lower()
            if not lowered:
                continue
            if 'highlight' in lowered:
                return 'HighLightMap'
            if 'glow' in lowered or 'emissive' in lowered or 'emission' in lowered:
                return 'Emissive'
            if 'diffuse' in lowered or lowered.endswith(
                ('_d', '-d', '_d.dds', '-d.dds')
            ):
                return 'Diffuse'
            if (
                'normal' in lowered
                or 'bc5_unorm' in lowered
                or lowered.endswith(('_n', '-n', '_n.dds', '-n.dds'))
            ):
                return 'NormalMap'
            if (
                'lightmap' in lowered
                or 'bc7_unorm' in lowered
                or lowered.endswith(('_l', '_mor', '-mor', '_p.dds'))
            ):
                return 'LightMap'
            if 'mask' in lowered:
                return 'Mask'
            if 'fxmap' in lowered:
                return 'FXMap'
        return PS_SLOT_TO_KIND.get(slot_tok.lower())

    resources_by_cf = {}
    for resource_key in resources:
        resources_by_cf.setdefault(resource_key.casefold(), resource_key)

    def canonical_resource_name(resource_name: str) -> str:
        if resource_name in resources:
            return resource_name
        return resources_by_cf.get(resource_name.casefold(), resource_name)

    def _is_raw_skip_helper(name: str) -> bool:
        low = name.lower()
        return any(
            tok in low
            for tok in (
                'efmiv1\\',
                'rabbitfx\\',
                'customshader_',
                'snapshotinitialtextures',
                'restoreinitialtextures',
                'clearrabbitfx',
                'mergedskeleton',
            )
        )

    def _eval_ttl_alpha(rhs: str) -> float | None:
        if resolve_ttl_alpha is not None:
            return resolve_ttl_alpha(rhs)
        try:
            return float(rhs.partition(';')[0].strip())
        except ValueError:
            return None

    for section in sections:
        raw_match = _raw_section_match(section)
        if raw_match is None:
            continue
        raw_hash, raw_count = raw_match
        cid = len(components)
        comp = ComponentDef(
            cid,
            hash=raw_hash,
            match_index_count=raw_count,
            bone_index_offset=cid * 4096,
        )
        components[cid] = comp
        try:
            comp.match_first_index = int(section.kv.get('match_first_index', '0'))
            comp.match_first_vertex = int(
                section.kv.get('match_first_vertex', '0')
            )
        except ValueError:
            pass

        seen_raw_draws: set[tuple] = set()
        skip_conditions: list[tuple[str, ...]] = []
        fallback_tex_refs: dict[str, str] = {}

        def _is_non_switch_guard(cond: str) -> bool:
            low = cond.strip().lower()
            if re.fullmatch(
                r'\(?\s*draw_type\s*==\s*\d+(?:\s*\|\|\s*draw_type\s*==\s*\d+)*\s*\)?',
                low,
            ):
                return True
            if re.search(
                r'(?:\bvs\b|\bps\b|\$lod_level\b|\$lod_detected\b|\$mesh_lod\b|\$pass\b)',
                low,
            ):
                return True
            return False

        def _walk_raw_section(
            sec: IniSection,
            prefix_conditions: list[str],
            current_resources: dict[str, str],
            current_raw_tex: dict[str, str],
            pending_colors: dict[str, dict[str, str]],
            call_stack: set[str],
        ) -> None:
            if sec.name in call_stack or len(call_stack) > 8:
                return
            call_stack.add(sec.name)

            local_branches = BranchTracker()
            # Frame: [outer_conds, saved_tex, saved_res, arms, cur_delta, had_draw,
            #         lod0_res, is_lod1, saved_choices, saw_else, cur_res_delta,
            #         saved_ttl, default_ttl]
            frame_stack: list[list[Any]] = []
            ps_slots: dict[str, tuple[str, str]] = {}
            ps_backups: dict[str, tuple[str, str] | None] = {}
            active_cutouts: list[tuple[tuple[str, ...], str]] = []
            pending_ttl_first: int | None = None
            pending_ttl_count: int | None = None
            pending_ttl_alpha: float | None = None
            pending_ttl_alpha_expr: str | None = None
            pending_ttl_mask_channel: int | None = None

            # `cond_choices[slot]` = list of `(guard_expr, resource_name)` for
            # one-armed or two-armed conditional buffer swaps.
            cond_choices: dict[str, list[tuple[str, str]]] = {}

            def _full_conditions() -> list[str]:
                return prefix_conditions + local_branches.conditions

            def _record_texture(
                kind: str | None, resource_name: str, slot_tok: str = ''
            ) -> None:
                resource_name = canonical_resource_name(resource_name)
                if (
                    not kind
                    or resource_name not in resources
                    or not resources[resource_name].normalized_filename
                ):
                    return
                if is_non_lod0_branch(_full_conditions()):
                    return
                # Always update branch-local `current_raw_tex` so non-default
                # toggle branches see their own bound textures!
                current_raw_tex[kind] = resource_name
                fallback_tex_refs.setdefault(kind, resource_name)
                if slot_tok:
                    ps_slots[slot_tok.lower()] = (kind, resource_name)
                if frame_stack:
                    frame_stack[-1][4][kind] = resource_name
                else:
                    for ck in list(pending_colors):
                        pending_colors[ck].pop(kind, None)
                        if not pending_colors[ck]:
                            del pending_colors[ck]

            pending_mesh_name = sec.name
            pending_vertex_count: int | None = None
            has_explicit_mesh_tag = False
            comment_code_re = re.compile(
                r'^(?:if\s|elif\s|else\b|endif\b|run\b|drawindexed|ps-t|vs-|cs-|vb\d|ib\b|resource\b|\$)',
                re.IGNORECASE,
            )
            try:
                choices: dict[str, tuple[str, dict[int, str]]] = {}
                block_ends = buffer_choice_blocks(
                    sec.lines, resources, key_swaps, defaults
                )
                for line_no, raw in enumerate(static_instance_lines(sec.lines)):
                    stripped = raw.strip()
                    if not stripped:
                        continue

                    mm = mesh_comment_re.search(stripped)
                    if mm:
                        pending_mesh_name = mm.group(1)
                        pending_vertex_count = int(mm.group(2))
                        has_explicit_mesh_tag = True
                        continue
                    if stripped.startswith(';'):
                        if not has_explicit_mesh_tag:
                            c_txt = stripped.lstrip(';').strip()
                            if (
                                c_txt
                                and not c_txt.startswith(
                                    ('---', '===', 'CrossIB', 'MARK:', 'EFMI')
                                )
                                and '=' not in c_txt
                                and ';' not in c_txt
                                and '. ' not in c_txt
                                and not (
                                    c_txt.endswith('.')
                                    and not re.search(r'\.\d+$', c_txt)
                                )
                                and not comment_code_re.match(c_txt)
                                and len(c_txt.split()) <= 5
                            ):
                                pending_mesh_name = c_txt[:36]
                        continue

                    code = stripped.partition(';')[0].strip()
                    if not code:
                        continue
                    low = code.lower()

                    if low.startswith('if '):
                        outer = _full_conditions()
                        local_branches.push_if(code[3:].strip())
                        frame_stack.append([
                            outer,
                            dict(current_raw_tex),
                            dict(current_resources),
                            [],
                            {},
                            False,
                            {},
                            False,
                            dict(choices),
                            False,
                            {},
                            (
                                pending_ttl_first,
                                pending_ttl_count,
                                pending_ttl_alpha,
                                pending_ttl_alpha_expr,
                                pending_ttl_mask_channel,
                            ),
                            None,
                        ])
                        continue
                    if low.startswith('elif ') or low.startswith('else if '):
                        rhs_c = (
                            code[5:].strip()
                            if low.startswith('elif ')
                            else code[8:].strip()
                        )
                        if frame_stack and local_branches:
                            f = frame_stack[-1]
                            cur_c = local_branches.conditions[-1]
                            f[3].append((cur_c, dict(f[4])))
                            if not _shadow_only_guard(cur_c) and default_condition_visible(
                                _full_conditions(), defaults, dynamic_set
                            ):
                                f[12] = (
                                    pending_ttl_first,
                                    pending_ttl_count,
                                    pending_ttl_alpha,
                                    pending_ttl_alpha_expr,
                                    pending_ttl_mask_channel,
                                )
                            current_raw_tex.clear()
                            current_raw_tex.update(f[1])
                            current_resources.clear()
                            current_resources.update(f[2])
                            choices = dict(f[8])
                            f[4] = {}
                            f[7] = False
                            f[10] = {}
                            (
                                pending_ttl_first,
                                pending_ttl_count,
                                pending_ttl_alpha,
                                pending_ttl_alpha_expr,
                                pending_ttl_mask_channel,
                            ) = f[11]
                        local_branches.next_elif(rhs_c)
                        continue
                    if low == 'else':
                        if frame_stack and local_branches:
                            f = frame_stack[-1]
                            cur_c = local_branches.conditions[-1]
                            f[3].append((cur_c, dict(f[4])))
                            if not _shadow_only_guard(cur_c) and default_condition_visible(
                                _full_conditions(), defaults, dynamic_set
                            ):
                                f[12] = (
                                    pending_ttl_first,
                                    pending_ttl_count,
                                    pending_ttl_alpha,
                                    pending_ttl_alpha_expr,
                                    pending_ttl_mask_channel,
                                )
                            current_raw_tex.clear()
                            current_raw_tex.update(f[1])
                            current_resources.clear()
                            current_resources.update(f[2])
                            choices = dict(f[8])
                            f[4] = {}
                            f[7] = False
                            f[9] = True
                            f[10] = {}
                            (
                                pending_ttl_first,
                                pending_ttl_count,
                                pending_ttl_alpha,
                                pending_ttl_alpha_expr,
                                pending_ttl_mask_channel,
                            ) = f[11]
                        local_branches.next_else()
                        continue
                    if low.startswith('endif'):
                        closing = local_branches.pop_endif()
                        frame = frame_stack.pop() if frame_stack else None
                        if frame is not None:
                            (
                                outer_c,
                                saved_tex,
                                saved_res,
                                arms,
                                cur_delta,
                                had_draw,
                                lod0_res,
                                is_lod1,
                                choices,
                                saw_else,
                                cur_res_delta,
                                _saved_ttl,
                                default_ttl,
                            ) = frame
                            if closing:
                                arms.append((closing, dict(cur_delta)))
                                if (
                                    default_ttl is None
                                    and not _shadow_only_guard(closing)
                                    and default_condition_visible(
                                        [*outer_c, closing],
                                        defaults,
                                        dynamic_set,
                                    )
                                ):
                                    default_ttl = (
                                        pending_ttl_first,
                                        pending_ttl_count,
                                        pending_ttl_alpha,
                                        pending_ttl_alpha_expr,
                                        pending_ttl_mask_channel,
                                    )
                            if default_ttl is not None and not had_draw:
                                (
                                    pending_ttl_first,
                                    pending_ttl_count,
                                    pending_ttl_alpha,
                                    pending_ttl_alpha_expr,
                                    pending_ttl_mask_channel,
                                ) = default_ttl

                            if had_draw:
                                current_raw_tex.clear()
                                current_raw_tex.update(saved_tex)
                            else:
                                merged = dict(saved_tex)
                                applied = False
                                for arm_cond, delta in arms:
                                    full_arm = [*outer_c, arm_cond]
                                    if is_non_lod0_branch(full_arm):
                                        continue
                                    if default_condition_visible(
                                        full_arm, defaults, dynamic_set
                                    ):
                                        for dk, dv in delta.items():
                                            if dv:
                                                merged[dk] = dv
                                            else:
                                                merged.pop(dk, None)
                                        applied = True
                                        break
                                if applied:
                                    current_raw_tex.clear()
                                    current_raw_tex.update(merged)
                                elif not re.search(
                                    r'\b(?:vs|ps)\s*[!=]=',
                                    closing,
                                    re.IGNORECASE,
                                ):
                                    current_raw_tex.clear()
                                    current_raw_tex.update(saved_tex)

                                non_empty_arms = [(c, d) for c, d in arms if d]
                                if non_empty_arms and all(
                                    _is_user_switch_branch(
                                        c, switch_domains_cf, dynamic_cf
                                    )
                                    for c, _ in arms
                                    if c
                                ):
                                    all_arms = list(arms)
                                    if not saw_else and len(all_arms) >= 1:
                                        comp_cond = compose_branch_condition(
                                            [c for c, _ in all_arms], None
                                        )
                                        comp_cond = simplify_else_over_domain(
                                            comp_cond, switch_domains_cf
                                        )
                                        touched = {
                                            k for _, d in non_empty_arms for k in d
                                        }
                                        all_arms.append((
                                            comp_cond,
                                            {
                                                k: saved_tex.get(k, '')
                                                for k in touched
                                            },
                                        ))
                                    distinct_k: dict[str, set[str]] = {}
                                    for _, d in all_arms:
                                        for k, v in d.items():
                                            distinct_k.setdefault(k, set()).add(v)
                                    varying = {
                                        k
                                        for k, vs in distinct_k.items()
                                        if len(vs) >= 2
                                    }
                                    if varying:
                                        for arm_cond, d in all_arms:
                                            nc = simplify_else_over_domain(
                                                arm_cond, switch_domains_cf
                                            )
                                            entry = {
                                                k: v
                                                for k, v in d.items()
                                                if k in varying
                                            }
                                            if entry:
                                                pending_colors.setdefault(
                                                    ConditionExpr(nc), {}
                                                ).update(entry)

                            # Restore or split buffer bindings!
                            if (
                                not had_draw
                                and not saw_else
                                and len(arms) == 1
                                and cur_res_delta
                                and not is_lod1
                                and line_no not in block_ends
                                and _is_user_switch_branch(
                                    closing, switch_domains_cf, dynamic_cf
                                )
                            ):
                                # One-armed conditional IB/VB override (e.g.
                                # `if $swapkey6 == 2: ib = CoverageCutout_Index endif`
                                # followed after draw by `if $swapkey6 == 2: ib = Orig_Index endif`).
                                current_resources.clear()
                                current_resources.update(saved_res)
                                neg_c = f'!({closing})'
                                for bslot, new_res in cur_res_delta.items():
                                    existing_split = cond_choices.get(bslot)
                                    if existing_split is not None:
                                        updated = [
                                            (
                                                g,
                                                new_res if g == closing else r,
                                            )
                                            for g, r in existing_split
                                        ]
                                        if len({r for _, r in updated}) <= 1:
                                            cond_choices.pop(bslot, None)
                                            current_resources[bslot] = new_res
                                        else:
                                            cond_choices[bslot] = updated
                                    else:
                                        orig_res = saved_res.get(bslot)
                                        if orig_res and orig_res != new_res:
                                            cond_choices[bslot] = [
                                                (closing, new_res),
                                                (neg_c, orig_res),
                                            ]
                                        else:
                                            current_resources[bslot] = new_res
                            elif not had_draw and lod0_res:
                                merged_res = dict(saved_res)
                                merged_res.update(lod0_res)
                                current_resources.clear()
                                current_resources.update(merged_res)
                            else:
                                current_resources.clear()
                                current_resources.update(saved_res)

                        if line_no in block_ends:
                            variable, cases = block_ends[line_no]
                            first_case = next(iter(cases.values()))
                            for slot in first_case:
                                current_resources[slot] = first_case[slot]
                                choices[slot] = (
                                    variable,
                                    {
                                        value: arm[slot]
                                        for value, arm in cases.items()
                                    },
                                )
                        continue

                    if skip_line_re.match(code):
                        user_conds = tuple(
                            c
                            for c in _full_conditions()
                            if not _is_non_switch_guard(c)
                        )
                        skip_conditions.append(user_conds)
                        continue

                    bkp = backup_from_ps_re.match(code)
                    if bkp:
                        ps_backups[bkp.group(1).casefold()] = ps_slots.get(
                            bkp.group(2).lower()
                        )
                        continue

                    bind = re.match(
                        rf'^(ib|vb0|vb1|vb2|vb3)\s*=\s*{_REF_KW}(Resource[^\s,;]+)',
                        code,
                        re.IGNORECASE,
                    )
                    if bind:
                        bkey, bres = bind.group(1).lower(), bind.group(2)
                        choices.pop(bkey, None)
                        if not frame_stack:
                            cond_choices.pop(bkey, None)
                        if _LOD_NONZERO_RE.search(bres):
                            if frame_stack:
                                frame_stack[-1][7] = True
                            continue
                        comp.resources.setdefault(bkey, bres)
                        current_resources[bkey] = bres
                        if frame_stack:
                            frame_stack[-1][10][bkey] = bres
                            if 'LOD0' in bres.upper():
                                frame_stack[-1][6][bkey] = bres
                        continue

                    ttl_val = ttl_value_re.match(code)
                    if ttl_val:
                        if ttl_val.group(1).lower() == 'first':
                            pending_ttl_first = int(ttl_val.group(2))
                        else:
                            pending_ttl_count = int(ttl_val.group(2))
                        continue

                    if low.startswith(r'$\efmittl\alpha') and '=' in code:
                        rhs_a = code.split('=', 1)[1]
                        pending_ttl_alpha = _eval_ttl_alpha(rhs_a)
                        pending_ttl_alpha_expr = _extract_ttl_alpha_expr(rhs_a)
                        continue
                    if low.startswith(r'$\efmittl\mask_channel') and '=' in code:
                        try:
                            pending_ttl_mask_channel = int(
                                code.split('=', 1)[1].strip()
                            )
                        except ValueError:
                            pass
                        continue

                    is_ttl_draw = False
                    if ttl_run_re.match(code):
                        if pending_ttl_first is None or pending_ttl_count is None:
                            continue
                        count, first = pending_ttl_count, pending_ttl_first
                        ttl_alpha = pending_ttl_alpha
                        ttl_alpha_expr = pending_ttl_alpha_expr
                        ttl_mask_channel = pending_ttl_mask_channel
                        pending_ttl_first = None
                        pending_ttl_count = None
                        pending_ttl_alpha = None
                        pending_ttl_alpha_expr = None
                        pending_ttl_mask_channel = None
                        is_ttl_draw = True
                    else:
                        ttl_alpha = None
                        ttl_alpha_expr = None
                        ttl_mask_channel = None

                        run_raw = re.fullmatch(
                            r'run\s*=\s*(\S+)', code, re.IGNORECASE
                        )
                        if run_raw:
                            target_name = run_raw.group(1)
                            if 'restoreinitialtextures' in target_name.lower():
                                current_raw_tex.clear()
                                ps_slots.clear()
                                pending_colors.clear()
                                continue
                            if _is_raw_skip_helper(target_name):
                                continue
                            target_sec = resolve_section_name(
                                section_map, target_name
                            )
                            if target_sec is not None:
                                has_sub_draws = any(
                                    raw_draw_re.search(l.strip())
                                    or ttl_run_re.match(l.strip())
                                    or re.fullmatch(
                                        r'run\s*=\s*CommandList\S+',
                                        l.strip(),
                                        re.IGNORECASE,
                                    )
                                    for l in target_sec.lines
                                )
                                if has_sub_draws:
                                    for f in frame_stack:
                                        f[5] = True
                                    _walk_raw_section(
                                        target_sec,
                                        _full_conditions(),
                                        current_resources,
                                        current_raw_tex,
                                        pending_colors,
                                        call_stack,
                                    )
                                    continue
                            h_tex: dict[str, str] = {}
                            h_cols: dict[str, dict[str, str]] = {}
                            if trace_texture_helper is not None:
                                trace_texture_helper(target_name, h_tex, h_cols)
                            for hk, hv in h_tex.items():
                                _record_texture(hk, hv)
                            for ck, cv in h_cols.items():
                                pending_colors.setdefault(
                                    ConditionExpr(ck), {}
                                ).update(cv)
                            continue

                        material = raw_named_tex_re.match(code)
                        if material:
                            kind = texture_kind_names[material.group(1).lower()]
                            rhs_res = material.group(2)
                            if rhs_res.lower() == 'null':
                                current_raw_tex.pop(kind, None)
                                if frame_stack:
                                    frame_stack[-1][4][kind] = ''
                            elif kind == 'FXMap' and _is_cutout_resource(rhs_res):
                                user_c = _filter_user_conditions(
                                    _full_conditions(), dynamic_cf
                                )
                                active_cutouts = [
                                    (c, r)
                                    for c, r in active_cutouts
                                    if c != user_c
                                ]
                                active_cutouts.append((user_c, rhs_res))
                            else:
                                _record_texture(kind, rhs_res)
                            continue

                        tex = raw_tex_re.match(code)
                        if tex:
                            slot_tok = tex.group(1)
                            slot_low = slot_tok.lower()
                            resource_name = tex.group(2)
                            res_cf = resource_name.casefold()
                            if res_cf == 'null' or res_cf in ps_backups:
                                restored = ps_backups.get(res_cf)
                                old = ps_slots.pop(slot_low, None)
                                if restored is not None:
                                    ps_slots[slot_low] = restored
                                    current_raw_tex[restored[0]] = restored[1]
                                elif old is not None:
                                    current_raw_tex.pop(old[0], None)
                                continue
                            if slot_low in ('ps-t61', 'ps-t116') and _is_cutout_resource(
                                resource_name, slot_low
                            ):
                                user_c = _filter_user_conditions(
                                    _full_conditions(), dynamic_cf
                                )
                                active_cutouts = [
                                    (c, r)
                                    for c, r in active_cutouts
                                    if c != user_c
                                ]
                                active_cutouts.append((user_c, resource_name))
                                continue
                            if (
                                slot_low.startswith('ps-t')
                                and slot_low[4:].isdigit()
                                and int(slot_low[4:]) >= 60
                            ):
                                continue
                            resource_name = canonical_resource_name(resource_name)
                            if (
                                resource_name not in resources
                                or not resources[resource_name].normalized_filename
                            ):
                                resource_name = canonical_resource_name(
                                    default_resource_aliases.get(
                                        resource_name, resource_name
                                    )
                                )
                            kind = raw_texture_kind(resource_name, slot_tok)
                            if (
                                kind is None
                                and resource_name in default_resource_aliases
                            ):
                                alias_target = default_resource_aliases[
                                    resource_name
                                ]
                                kind = raw_texture_kind(alias_target, slot_tok)
                                if kind:
                                    resource_name = alias_target
                            _record_texture(kind, resource_name, slot_tok)
                            continue

                        dm = raw_draw_re.search(code)
                        if not dm:
                            continue
                        count = int(dm.group(1) or dm.group(3))
                        first = int(dm.group(2) or dm.group(4))

                    if count <= 3:
                        comp.degenerate_draw_count += 1
                        continue
                    if frame_stack:
                        if any(f[7] for f in frame_stack):
                            continue
                        for f in frame_stack:
                            f[5] = True
                    conditions = _full_conditions()
                    if is_non_lod0_branch(conditions):
                        continue
                    draw_res = (
                        dict(current_resources)
                        if current_resources
                        else dict(comp.resources)
                    )
                    if any(
                        _LOD_NONZERO_RE.search(str(v))
                        for v in draw_res.values()
                    ):
                        continue
                    draw_tex = dict(current_raw_tex)
                    draw_colors = {
                        ConditionExpr(k): dict(v)
                        for k, v in pending_colors.items()
                    }
                    domains = {
                        variable: tuple(cases)
                        for variable, cases in choices.values()
                    }
                    cond_slots = sorted(cond_choices)
                    cond_arms = (
                        list(product(*(cond_choices[s] for s in cond_slots)))
                        if cond_slots
                        else [()]
                    )
                    for state in product(*domains.values()):
                        values = dict(zip(domains, state))
                        variant = {
                            key: cases[values[variable]]
                            for key, (variable, cases) in choices.items()
                        }
                        guards = [
                            f'{var} == {value}'
                            for var, value in values.items()
                            if len(domains[var]) > 1
                        ]
                        for c_arm in cond_arms:
                            c_guards = [g for g, _ in c_arm]
                            c_res = dict(zip(cond_slots, (r for _, r in c_arm)))
                            final_conds = conditions + guards + c_guards
                            final_res = {**draw_res, **variant, **c_res}
                            key = (
                                count,
                                first,
                                tuple(final_conds),
                                is_ttl_draw,
                                ttl_alpha,
                                ttl_alpha_expr,
                                ttl_mask_channel,
                                tuple(sorted(final_res.items())),
                                tuple(sorted(draw_tex.items())),
                                tuple(active_cutouts),
                            )
                            if key in seen_raw_draws:
                                continue
                            seen_raw_draws.add(key)
                            comp.draws.append(
                                DrawRange(
                                    component_id=cid,
                                    count=count,
                                    first=first,
                                    conditions=final_conds,
                                    mesh_name=pending_mesh_name,
                                    commented_vertex_count=pending_vertex_count,
                                    ttl=is_ttl_draw,
                                    ttl_alpha=ttl_alpha,
                                    ttl_alpha_expr=ttl_alpha_expr,
                                    ttl_mask_channel=ttl_mask_channel,
                                    color_bindings=dict(draw_colors),
                                    cutout_refs=list(active_cutouts),
                                    resources=final_res,
                                    texture_refs=dict(draw_tex),
                                )
                            )
                        has_explicit_mesh_tag = False
            finally:
                call_stack.discard(sec.name)

        _walk_raw_section(section, [], {}, {}, {}, set())
        comp.draws = collapse_instancing_pairs(comp.draws)
        if not comp.draws and skip_conditions:
            comp.ib_skip_only = True
            for k, v in fallback_tex_refs.items():
                comp.texture_refs.setdefault(k, v)
        if skip_conditions and () not in skip_conditions:
            unique_skips = sorted(set(skip_conditions))
            if len(unique_skips) == 1 and len(unique_skips[0]) == 1:
                skip_guard = unique_skips[0][0]
                guard_vars = re.findall(r'\$[\\\w]+', skip_guard)
                if guard_vars and any(
                    not is_runtime_scope_variable(v) for v in guard_vars
                ):
                    comp.vanilla_fallback_conditions = [f'!({skip_guard})']
        if (
            not comp.draws
            and not skip_conditions
            and not any(raw_draw_probe_re.search(raw) for raw in section.lines)
            and not (
                raw_section_re.fullmatch(section.name)
                or raw_ib_re.fullmatch(section.name)
            )
        ):
            del components[cid]

    # RabbitFX chain-skeleton copies re-render the exact same geometry range
    # with blend weights remapped onto the cloth/chain bone palette (the mesh
    # comments are suffixed ``_chain1``/``_chain2``/...).  The GPU bone
    # redirection that animates those copies cannot be reproduced statically,
    # so the duplicate collapses onto the primary copy and the two z-fight as
    # a doubled shell.  Drop the chain copy whenever a non-chain draw covers
    # the same (count, first) range, and drop the tiny identity-marker draws
    # (a handful of filler triangles used as cross-IB jump targets).
    range_has_plain: dict[tuple[int, int], bool] = {}
    for comp in components.values():
        for draw in comp.draws:
            if not re.search(r'_chain\d', (draw.mesh_name or '').casefold()):
                range_has_plain[(draw.count, draw.first)] = True
    dropped_chain = 0
    dropped_identity = 0
    for comp in components.values():
        kept = []
        for draw in comp.draws:
            mesh_cf = (draw.mesh_name or '').casefold()
            if re.search(r'_chain\d', mesh_cf) and range_has_plain.get(
                (draw.count, draw.first)
            ):
                dropped_chain += 1
                continue
            if (
                draw.commented_vertex_count is not None
                and draw.commented_vertex_count <= 16
                and draw.count <= 12
                and '_res_copy' in mesh_cf
            ):
                dropped_identity += 1
                continue
            kept.append(draw)
        comp.draws = kept
    if dropped_chain or dropped_identity:
        print(
            f'CROSSIB_CHAIN_DUPLICATES_DROPPED {dropped_chain} '
            f'IDENTITY_MARKERS_DROPPED {dropped_identity}'
        )
