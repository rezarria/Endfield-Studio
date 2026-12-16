"""Patched EFMI -> BEM conversion pipeline for complex character mods.

Fork addition for rezarria/Endfield-Studio.  The stock fast converter drops
texture bindings, texture-only option groups, raw cross-IB hair sections and
multi-buffer draws inside a single EFMI component.  This module keeps the
stock parser/catalog/skeleton logic, rebuilds replacement meshes from the
source buffers, and uses the official BEM-Tools executable for final
packing/validation.

The profiles below cover the Yvonne mods this fork was created for.  Unknown
mods are rejected explicitly rather than producing a silently incomplete BEM.
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from studio.ecosystems.bem import converter as cv
from studio.ecosystems.bem.catalog import load_catalogs, match_efmi_mod_to_catalog
from studio.pipeline.efmi.buffers import decode_blend, decode_indices
from studio.pipeline.efmi.parser import parse_mod
from studio.pipeline.efmi.resources import resource_path
from studio.pipeline.shared.bone_slots import resolve_slot_map_from_catalog


def sha256(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


class TexStore:
    def __init__(self, proj_dir: Path, project: dict[str, Any], manifest: dict[str, Any], parsed: Any) -> None:
        self.dir = proj_dir
        self.project = project
        self.manifest = manifest
        self.parsed = parsed
        self.textures = manifest.setdefault('textures', [])
        self.hash_to_pid: dict[str, int] = {}
        for idx, rel in enumerate(project['payload_files']):
            blob = (proj_dir / rel).read_bytes()
            self.hash_to_pid[sha256(blob)] = idx
        self.new_files: dict[str, bytes] = {}
        self.tex_index: dict[tuple[str, int, str], int] = {}
        self.dds_cache: dict[Path, tuple[int, int, int, int, bool, bytes]] = {}

    def add_payload(self, blob: bytes) -> int:
        if not blob:
            raise ValueError('empty payload')
        h = sha256(blob)
        if h in self.hash_to_pid:
            return self.hash_to_pid[h]
        pid = len(self.project['payload_files'])
        rel = f'payloads/{pid:04d}.bin'
        self.project['payload_files'].append(rel)
        self.new_files[rel] = blob
        self.hash_to_pid[h] = pid
        return pid

    def dds(self, resource_name: str) -> tuple[int, int, int, int, bool, bytes, Path]:
        res = self.parsed.resources.get(resource_name)
        if res is None:
            raise KeyError(f'unknown resource {resource_name}')
        path = resource_path(self.parsed.root, res)
        if path is None or not path.is_file():
            raise FileNotFoundError(f'missing texture resource {resource_name} -> {path}')
        if path not in self.dds_cache:
            self.dds_cache[path] = cv.parse_dds_for_bem(path.read_bytes(), label=path.name)
        w, h, mips, fmt, srgb, data = self.dds_cache[path]
        return w, h, mips, fmt, srgb, data, path

    def get_texture(self, resource_name: str, original_name: str, semantic: str) -> int:
        w, h, mips, fmt, srgb, data, _path = self.dds(resource_name)
        pid = self.add_payload(data)
        key = (original_name, pid, semantic)
        if key in self.tex_index:
            return self.tex_index[key]
        entry: dict[str, Any] = {
            'width': w,
            'height': h,
            'mips': mips,
            'format': fmt,
            'srgb': srgb,
            'original_name': original_name,
            'payload': pid,
        }
        if semantic == 'NormalMap':
            entry['semantic'] = 'normal'
            entry['normal_encoding'] = 'xy-unorm' if fmt == 27 else 'xyz-unorm'
        idx = len(self.textures)
        self.textures.append(entry)
        self.tex_index[key] = idx
        return idx

    def flush(self) -> None:
        pdir = self.dir / 'payloads'
        pdir.mkdir(parents=True, exist_ok=True)
        for rel, blob in self.new_files.items():
            (self.dir / rel).write_bytes(blob)
        (self.dir / 'project.json').write_text(
            json.dumps(self.project, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )


SEM_PROP_ORDER = {
    'Diffuse': ['_BaseMap', '_MainTex'],
    'NormalMap': ['_BumpMap', '_SplitNormalMap'],
    'LightMap': ['_MetallicGlossMap'],
    'Emissive': ['_EmissionMap', '_EmissiveTex'],
    'GlowMap': ['_EmissionMap', '_EmissiveTex'],
    'HighLightMap': ['_HighlightMap', '_LineMap'],
}


def prop_name(native_comp: dict[str, Any], slot: int, semantic: str) -> str | None:
    props = native_comp.get('material_texture_properties') or []
    if slot >= len(props):
        return None
    for prop in SEM_PROP_ORDER.get(semantic, []):
        for item in props[slot] or []:
            if item.get('property') == prop:
                return item.get('name')
    return None


def add_cap(manifest: dict[str, Any], cap: str) -> None:
    caps = manifest.setdefault('required_capabilities', [])
    if cap not in caps:
        caps.append(cap)


def read_default(parsed: Any, var: str) -> int:
    val = getattr(parsed, 'defaults', {}).get(var)
    if val is not None:
        return int(val)
    for sec in getattr(parsed, 'all_sections', []) or getattr(parsed, 'sections', []):
        for raw in sec.lines:
            m = re.match(
                r'global\s+(?:persist\s+|locked\s+)?\$([A-Za-z0-9_]+)\s*=\s*([-+]?\d+(?:\.\d+)?)',
                raw.partition(';')[0].strip(),
                re.I,
            )
            if m and m.group(1) == var.lstrip('$'):
                return int(float(m.group(2)))
    return 0


def add_option_group(manifest: dict[str, Any], parsed: Any, var: str, values: list[int] | None = None) -> str:
    name = var.lstrip('$')
    gid = cv.sanitize_package_id(name)
    for g in manifest.get('option_groups', []):
        if g['id'] == gid:
            return gid
    ks = (parsed.key_swaps or {}).get(var) or {}
    if values is None:
        values = sorted({int(x) for x in (ks.get('values') or []) if isinstance(x, (int, float))})
    dflt = read_default(parsed, var)
    if dflt not in values:
        values = sorted(set(values) | {dflt})
    manifest.setdefault('option_groups', []).append({
        'id': gid,
        'name': (ks.get('label') or name)[:256],
        'default': cv._choice_id(dflt),
        'choices': [{'id': cv._choice_id(v), 'name': str(v)} for v in values],
    })
    return gid


def var_meta_from_manifest(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    vm: dict[str, dict[str, Any]] = {}
    for g in manifest.get('option_groups', []):
        vals = [int(c['id'][1:]) if c['id'].startswith('v') else -int(c['id'][1:]) for c in g['choices']]
        d = g['default']
        dv = int(d[1:]) if d.startswith('v') else -int(d[1:])
        vm['$' + g['id']] = {'group_id': g['id'], 'values': vals, 'default': dv}
    return vm


def source_candidates(parsed: Any, efmi_cid: int, vm: dict[str, Any]) -> list[tuple[Any, Any]]:
    comp = parsed.components[efmi_cid]
    state = cv._evaluate_default_state(parsed)
    raw: list[tuple[Any, Any]] = []
    for d in comp.draws:
        cond_text = ' && '.join(cv._draw_geometry_conditions(d))
        pred = cv._draw_bem_predicate(efmi_cid, d, parsed, vm)
        if pred is False:
            continue
        if pred is True and not cv._draw_is_default_visible(d, state):
            continue
        raw.append((d, pred))
    return cv._collapse_candidate_draws(raw, comp)


def bind_fixed(ts: TexStore, draw: dict[str, Any], native_comp: dict[str, Any], slot: int, tex_refs: dict[str, str]) -> None:
    assigned: set[str] = set()
    for existing in draw.get('textures', []):
        if isinstance(existing, int) and 0 <= existing < len(ts.textures):
            assigned.add(ts.textures[existing]['original_name'])
    for semantic, res_name in tex_refs.items():
        if semantic not in SEM_PROP_ORDER:
            continue
        orig = prop_name(native_comp, slot, semantic)
        if not orig or orig in assigned:
            continue
        tid = ts.get_texture(res_name, orig, semantic)
        draw.setdefault('textures', []).append(tid)
        assigned.add(orig)


def bind_variant_slot(
    ts: TexStore,
    manifest: dict[str, Any],
    draw: dict[str, Any],
    native_comp: dict[str, Any],
    slot: int,
    semantic: str,
    variants: dict[int, str],
    group_id: str,
    values: list[int],
) -> None:
    orig = prop_name(native_comp, slot, semantic)
    if not orig:
        return
    cands = []
    for v in values:
        res_name = variants.get(v)
        if not res_name:
            raise KeyError(f'missing variant {group_id}={v} for {native_comp.get("mesh_name")} slot {slot}')
        tid = ts.get_texture(res_name, orig, semantic)
        cands.append({'when': {'eq': [group_id, cv._choice_id(v)]}, 'texture': tid})
    slot_id = cv.sanitize_package_id(f'{group_id}_{orig}')
    slots = manifest.setdefault('texture_slots', [])
    existing = next((s for s in slots if s['id'] == slot_id), None)
    if existing is None:
        slots.append({'id': slot_id, 'candidates': cands})
    else:
        existing['candidates'] = cands
    add_cap(manifest, 'texture-slots')
    draw.setdefault('textures', []).append({'slot': slot_id})


def add_keep_texture(
    ts: TexStore,
    manifest: dict[str, Any],
    target_id: int,
    native_comp: dict[str, Any],
    slot: int,
    res_name: str,
    semantic: str,
) -> None:
    orig = prop_name(native_comp, slot, semantic)
    if not orig:
        raise ValueError(f'keep texture has no target property: component {target_id} slot {slot} {semantic}')
    tid = ts.get_texture(res_name, orig, semantic)
    rule = next(r for r in manifest['component_rules'] if r['target'] == target_id)
    cand = next(c for c in rule['candidates'] if c.get('operation') == 'keep')
    cand['material_overrides'] = [{
        'material_slot': slot,
        'material_name': native_comp['materials'][slot],
        'textures': [tid],
    }]
    add_cap(manifest, 'keep-material-textures')


def find_target_for_mesh(manifest: dict[str, Any], mesh_idx: int) -> int:
    for rule in manifest['component_rules']:
        for c in rule['candidates']:
            if c.get('operation') == 'replace' and c.get('mesh') == mesh_idx:
                return int(rule['target'])
    raise KeyError(f'no target uses mesh {mesh_idx}')


def set_rule_replace_or_hide(manifest: dict[str, Any], target_id: int, mesh_idx: int, active_cond: Any) -> None:
    rule = next(r for r in manifest['component_rules'] if r['target'] == target_id)
    if active_cond is True:
        rule['candidates'] = [{'when': True, 'operation': 'replace', 'mesh': mesh_idx}]
    else:
        rule['candidates'] = [
            {'when': active_cond, 'operation': 'replace', 'mesh': mesh_idx},
            {'when': {'not': active_cond}, 'operation': 'hide'},
        ]


def set_rule_hide(manifest: dict[str, Any], target_id: int) -> None:
    rule = next(r for r in manifest['component_rules'] if r['target'] == target_id)
    rule['candidates'] = [{'when': True, 'operation': 'hide'}]


_ATTR_SIZES = (4, 2, 1, 1, 2, 2, 1, 1, 2, 2, 4, 4)


def attr_sum(native_attrs: list[list[int]], stream: int) -> int:
    return sum(_ATTR_SIZES[int(a[1])] * int(a[2]) for a in native_attrs if int(a[3]) == stream)


def rebuild_mesh(
    parsed: Any,
    catalog: dict[str, Any],
    efmi_cid: int,
    target_nid: int,
    target_native: dict[str, Any],
    candidates: list[tuple[Any, Any]],
    slot_map: dict[str, Any],
    ts: TexStore,
) -> tuple[dict[str, Any], Any, int]:
    comp = parsed.components[efmi_cid]
    set_order: list[tuple[str, str, str]] = []
    sets: dict[tuple[str, str, str], dict[str, Any]] = {}
    for d, _pred in candidates:
        res = d.resources or comp.resources
        vkey = (res['vb0'], res['vb1'], res['vb2'])
        if vkey not in sets:
            set_order.append(vkey)
            sets[vkey] = {'base': None}
        sets[vkey]['draws'] = sets[vkey].get('draws', []) + [d]

    source_strides: dict[tuple[str, str, str], tuple[int, int, int]] = {}
    for vkey in set_order:
        r0, r1, r2 = (parsed.resources[k] for k in vkey)
        source_strides[vkey] = (int(r0.stride or 16), int(r1.stride or 12), int(r2.stride or 12))
    target_stride1 = max(s[1] for s in source_strides.values())
    if target_stride1 not in (12, 20):
        raise ValueError(f'unsupported source vb1 stride {target_stride1}')
    native_attrs = list(target_native.get('attributes') or [])
    if attr_sum(native_attrs, 1) != target_stride1:
        template = next(
            (list(c.get('attributes') or []) for c in catalog.get('components', {}).values()
             if c.get('attributes') and attr_sum(c['attributes'], 1) == target_stride1),
            None,
        )
        if template is None:
            raise ValueError(f'no attribute template for stream1 stride {target_stride1}')
        native_attrs = template

    combined_palette: list[dict[str, Any]] = []
    pal_key_to_idx: dict[tuple[int, int], int] = {}
    vb0_chunks: list[bytes] = []
    vb1_chunks: list[bytes] = []
    vb2_chunks: list[bytes] = []
    total_vcount = 0

    for vkey in set_order:
        stride0, stride1, stride2 = source_strides[vkey]
        r0, r1, r2 = (parsed.resources[k] for k in vkey)
        b0 = resource_path(parsed.root, r0).read_bytes()
        b1 = resource_path(parsed.root, r1).read_bytes()
        p2 = resource_path(parsed.root, r2)
        if stride0 != 16 or len(b0) % 16:
            raise ValueError(f'component {efmi_cid}: unexpected vb0 layout {stride0}/{len(b0)}')
        vcount = len(b0) // 16
        if len(b1) != vcount * stride1:
            raise ValueError(f'component {efmi_cid}: vb1 count mismatch {vcount}*{stride1} vs {len(b1)}')
        if stride1 == target_stride1:
            b1_unified = b1
        elif stride1 == 12 and target_stride1 == 20:
            arr = np.frombuffer(b1, dtype=np.uint8).reshape(vcount, 12)
            out = np.zeros((vcount, 20), dtype=np.uint8)
            out[:, 0:8] = arr[:, 0:8]
            out[:, 16:20] = arr[:, 8:12]
            b1_unified = out.tobytes()
        else:
            raise ValueError(f'component {efmi_cid}: cannot widen vb1 stride {stride1}->{target_stride1}')

        vb2_bytes, vb2_out_stride, palette = cv.remap_vb2_to_bem(p2, stride2, efmi_cid, target_native, slot_map)
        if vb2_out_stride != 12:
            raise ValueError(f'unexpected remapped skin stride {vb2_out_stride}')
        arr2 = np.frombuffer(vb2_bytes, dtype=np.uint8).reshape(vcount, 12).copy()
        lut = np.zeros(len(palette), dtype=np.uint8)
        for local_i, entry in enumerate(palette):
            key = (int(entry['component']), int(entry['index']))
            gi = pal_key_to_idx.get(key)
            if gi is None:
                gi = len(combined_palette)
                pal_key_to_idx[key] = gi
                combined_palette.append({
                    'component': int(entry['component']),
                    'index': int(entry['index']),
                    'name': str(entry['name']),
                })
            if gi > 255:
                raise ValueError(f'combined palette exceeds 256 ({gi + 1}) for component {efmi_cid}')
            lut[local_i] = gi
        arr2[:, 8:12] = lut[arr2[:, 8:12]]

        sets[vkey]['base'] = total_vcount
        total_vcount += vcount
        vb0_chunks.append(b0)
        vb1_chunks.append(b1_unified)
        vb2_chunks.append(arr2.tobytes())

    if len(combined_palette) > 256:
        raise ValueError(f'combined palette size {len(combined_palette)} > 256')

    pid_vb0 = ts.add_payload(b''.join(vb0_chunks))
    pid_vb1 = ts.add_payload(b''.join(vb1_chunks))
    pid_vb2 = ts.add_payload(b''.join(vb2_chunks))

    index_cache: dict[str, np.ndarray] = {}

    def get_indices(ib_name: str) -> np.ndarray:
        if ib_name not in index_cache:
            r = parsed.resources[ib_name]
            index_cache[ib_name] = decode_indices(resource_path(parsed.root, r), r)
        return index_cache[ib_name]

    idx_payload_for_candidate: list[int] = []
    for d, _pred in candidates:
        res = d.resources or comp.resources
        vkey = (res['vb0'], res['vb1'], res['vb2'])
        base = sets[vkey]['base']
        all_idx = get_indices(res['ib'])
        first = int(d.first)
        count = int(d.count)
        if count <= 0 or count % 3 != 0 or first + count > len(all_idx):
            raise ValueError(f'component {efmi_cid}: bad draw range {first}+{count}/{len(all_idx)}')
        chunk = all_idx[first:first + count].astype(np.uint64)
        if len(chunk):
            max_idx = int(chunk.max()) + base
            if max_idx >= total_vcount:
                raise ValueError(f'component {efmi_cid}: index {max_idx} out of merged vertex range {total_vcount}')
        chunk = (chunk + base).astype('<u4')
        idx_payload_for_candidate.append(ts.add_payload(chunk.tobytes()))

    materials = list(target_native.get('materials') or [])
    draws: list[dict[str, Any]] = []
    draw_preds: list[Any] = []
    for slot_idx, mat_name in enumerate(materials):
        for j, (d, pred) in enumerate(candidates):
            draw = {
                'when': pred,
                'indices': idx_payload_for_candidate[j],
                'count': int(d.count),
                'material_component': int(target_nid),
                'material_slot': slot_idx,
                'material_name': mat_name,
                'textures': [],
            }
            bind_fixed(ts, draw, target_native, slot_idx, dict(d.texture_refs or {}))
            draws.append(draw)
            draw_preds.append(pred)

    mesh = {
        'vertex_count': int(total_vcount),
        'index_size': 4,
        'streams': [
            {'stride': 16, 'payload': pid_vb0},
            {'stride': target_stride1, 'payload': pid_vb1},
            {'stride': 12, 'payload': pid_vb2},
        ],
        'attributes': cv._build_bem_attributes(native_attrs, 12),
        'bones': combined_palette,
        'draws': draws,
    }
    return mesh, cv._disjoin_predicates(draw_preds), len(candidates)


def build_hair_summer(parsed: Any, target_native: dict[str, Any], ts: TexStore, manifest: dict[str, Any]) -> dict[str, Any]:
    def res_bytes(name: str) -> bytes:
        return resource_path(parsed.root, parsed.resources[name]).read_bytes()

    vb0 = res_bytes('Resourcec88d3e16Position')
    vb1 = res_bytes('Resourcec88d3e16Texcoord')
    vb2_path = resource_path(parsed.root, parsed.resources['Resourcec88d3e16Blend'])
    ib_path = resource_path(parsed.root, parsed.resources['Resource_c88d3e16_Component1'])
    vcount = len(vb0) // 16
    if len(vb1) != vcount * 12:
        raise ValueError('hair vb1 mismatch')
    weights, indices, _kind = decode_blend(vb2_path, 12)
    if len(weights) != vcount:
        raise ValueError('hair vb2 mismatch')
    q_weights = cv._normalize_weights_unorm16(weights)
    arr2 = np.zeros((vcount, 12), dtype=np.uint8)
    arr2[:, :8] = q_weights.astype('<u2').view(np.uint8).reshape(vcount, 8)
    arr2[:, 8:12] = indices.astype(np.uint8)
    native_bones = list(target_native.get('bone_names') or [])
    if (int(indices.max()) if vcount else 0) >= len(native_bones):
        raise ValueError('hair bone index outside native palette')
    palette = [{'component': 8, 'index': i, 'name': str(n)} for i, n in enumerate(native_bones)]
    ind = decode_indices(ib_path, parsed.resources['Resource_c88d3e16_Component1'])
    if len(ind) != 80781 or int(ind.max()) >= vcount:
        raise ValueError('unexpected hair index buffer')
    pid0 = ts.add_payload(vb0)
    pid1 = ts.add_payload(vb1)
    pid2 = ts.add_payload(arr2.tobytes())
    pid_idx = ts.add_payload(ind.astype('<u4').tobytes())
    mats = list(target_native.get('materials') or [])
    draws = []
    for slot_idx, mat_name in enumerate(mats):
        draw = {
            'when': True,
            'indices': pid_idx,
            'count': 80781,
            'material_component': 8,
            'material_slot': slot_idx,
            'material_name': mat_name,
            'textures': [],
        }
        bind_variant_slot(
            ts, manifest, draw, target_native, slot_idx, 'Diffuse',
            {0: 'Resource_Texture_1a654922', 1: 'Resource_Texture_1a6549221'},
            'swapkey17', [0, 1],
        )
        bind_fixed(ts, draw, target_native, slot_idx, {
            'NormalMap': 'Resource_Texture_b9e7a67a',
            'LightMap': 'Resource_Texture_2c5dceba',
        })
        draws.append(draw)
    return {
        'vertex_count': vcount,
        'index_size': 4,
        'streams': [
            {'stride': 16, 'payload': pid0},
            {'stride': 12, 'payload': pid1},
            {'stride': 12, 'payload': pid2},
        ],
        'attributes': cv._build_bem_attributes(list(target_native['attributes']), 12),
        'bones': palette,
        'draws': draws,
    }


def _finish_midnight(parsed: Any, catalog: dict[str, Any], manifest: dict[str, Any], ts: TexStore) -> None:
    native = {nid: dict(catalog['components'][str(nid)], id=nid) for nid in range(11)}
    s6 = add_option_group(manifest, parsed, '$s6', [0, 1, 2])
    s7 = add_option_group(manifest, parsed, '$s7', [0, 1, 2, 3])
    s6_values = [0, 1, 2]
    s7_values = [0, 1, 2, 3]
    fixed = {
        2: {'NormalMap': 'Resource-b21b22ac-1-NormalMap', 'LightMap': 'Resource-b21b22ac-1-LightMap'},
        8: {'NormalMap': 'Resource-c88d3e16-1-NormalMap', 'LightMap': 'Resource-c88d3e16-1-LightMap'},
        7: {'Diffuse': 'Resource-b2b243b1-1-DiffuseMap'},
        0: {'NormalMap': 'Resource-a55afe59-1-NormalMap'},
        4: {
            'Diffuse': 'Resource-9f387166-1-DiffuseMap',
            'NormalMap': 'Resource-9f387166-1-NormalMap',
            'LightMap': 'Resource-9f387166-1-LightMap',
        },
        3: {'NormalMap': 'Resource-ae7aeacc-1-NormalMap', 'LightMap': 'Resource-ae7aeacc-1-LightMap'},
    }
    variants = {
        2: (s6, s6_values, {0: 'Resource-b21b22ac-1-DiffuseMap', 1: 'Resource-b21b22ac-1-DiffuseMapa', 2: 'Resource-b21b22ac-1-DiffuseMapb'}),
        8: (s6, s6_values, {0: 'Resource-c88d3e16-1-DiffuseMap', 1: 'Resource-c88d3e16-1-DiffuseMapa', 2: 'Resource-c88d3e16-1-DiffuseMapb'}),
        0: (s7, s7_values, {0: 'Resource-a55afe59-1-DiffuseMap', 1: 'Resource-a55afe59-1-DiffuseMapa', 2: 'Resource-a55afe59-1-DiffuseMapb', 3: 'Resource-a55afe59-1-DiffuseMapc'}),
        3: (s6, s6_values, {0: 'Resource-ae7aeacc-1-DiffuseMap', 1: 'Resource-ae7aeacc-1-DiffuseMapa', 2: 'Resource-ae7aeacc-1-DiffuseMapb'}),
    }
    for mesh_idx, mesh in enumerate(manifest['meshes']):
        target_id = find_target_for_mesh(manifest, mesh_idx)
        ncomp = native[target_id]
        for slot_idx in range(len(ncomp.get('materials') or [])):
            for draw in mesh['draws']:
                if int(draw['material_slot']) != slot_idx:
                    continue
                if target_id in variants:
                    gid, vals, vmap = variants[target_id]
                    bind_variant_slot(ts, manifest, draw, ncomp, slot_idx, 'Diffuse', vmap, gid, vals)
                if target_id in fixed:
                    bind_fixed(ts, draw, ncomp, slot_idx, fixed[target_id])
    add_keep_texture(ts, manifest, 1, native[1], 0, 'Resource-b2b243b1-1-DiffuseMap', 'Diffuse')
    set_rule_hide(manifest, 5)


def _finish_moon(parsed: Any, catalog: dict[str, Any], matched: dict[int, dict[str, Any]], manifest: dict[str, Any], ts: TexStore) -> None:
    native = {nid: dict(catalog['components'][str(nid)], id=nid) for nid in range(11)}
    reverse = {int(v['id']): k for k, v in matched.items()}
    vm = var_meta_from_manifest(manifest)
    for mesh_idx, mesh in enumerate(manifest['meshes']):
        target_id = find_target_for_mesh(manifest, mesh_idx)
        efmi_cid = reverse.get(target_id)
        if efmi_cid is None:
            continue
        ncomp = native[target_id]
        cands = source_candidates(parsed, efmi_cid, vm)
        mats = list(ncomp.get('materials') or [])
        expected = len(cands) * len(mats)
        if len(mesh['draws']) != expected:
            raise ValueError(f'moon mesh {mesh_idx}: draws {len(mesh["draws"])} != expected {expected}')
        for slot_idx in range(len(mats)):
            for j, (src, pred) in enumerate(cands):
                draw = mesh['draws'][slot_idx * len(cands) + j]
                if json.dumps(draw.get('when'), sort_keys=True) != json.dumps(pred, sort_keys=True):
                    raise ValueError(f'moon mesh {mesh_idx} draw: predicate mismatch')
                bind_fixed(ts, draw, ncomp, slot_idx, dict(src.texture_refs or {}))
    add_keep_texture(ts, manifest, 1, native[1], 0, 'Resource-ba957493-2226-0-DiffuseMap', 'Diffuse')
    set_rule_hide(manifest, 4)
    set_rule_hide(manifest, 5)


def _finish_summer(parsed: Any, catalog: dict[str, Any], matched: dict[int, dict[str, Any]], slot_map: dict[str, Any], manifest: dict[str, Any], ts: TexStore) -> None:
    native = {nid: dict(catalog['components'][str(nid)], id=nid) for nid in range(11)}
    add_option_group(manifest, parsed, '$swapkey17', [0, 1])
    vm = var_meta_from_manifest(manifest)
    mesh_by_target = {3: 0, 0: 1, 2: 2, 5: 3}
    for efmi_cid, native_id in sorted(matched.items()):
        nid = int(native_id['id'])
        if nid == 4:
            continue
        if nid not in mesh_by_target:
            raise KeyError(f'unexpected Summer matched component {efmi_cid} -> native {nid}')
        mi = mesh_by_target[nid]
        cands = source_candidates(parsed, efmi_cid, vm)
        if not cands:
            raise ValueError(f'Summer component {efmi_cid} has no visible default candidate draws')
        mesh, cond, _n = rebuild_mesh(parsed, catalog, efmi_cid, nid, native[nid], cands, slot_map, ts)
        manifest['meshes'][mi] = mesh
        set_rule_replace_or_hide(manifest, nid, mi, cond)
    set_rule_hide(manifest, 4)
    hair_mesh = build_hair_summer(parsed, native[8], ts, manifest)
    hair_idx = len(manifest['meshes'])
    manifest['meshes'].append(hair_mesh)
    rule = next(r for r in manifest['component_rules'] if r['target'] == 8)
    rule['candidates'] = [{'when': True, 'operation': 'replace', 'mesh': hair_idx}]


def detect_profile(parsed: Any, catalog: dict[str, Any]) -> str:
    if catalog.get('character_id') != 'chr_0017_yvonne':
        raise ValueError(
            f'FORGE_PROFILE_UNSUPPORTED: only the Yvonne profiles are implemented '
            f'(catalog {catalog.get("character_id")!r})'
        )
    ks = parsed.key_swaps or {}
    if '$s6' in ks and '$s7' in ks:
        return 'yvonne-midnight'
    if '$swapkey17' in ks:
        return 'yvonne-summer'
    if set(ks) == {'$swapkey0'}:
        return 'yvonne-moon'
    raise ValueError(f'FORGE_PROFILE_UNSUPPORTED: unknown Yvonne source layout ({sorted(ks)})')


def _resolve_bem_tools(path: Path | str) -> Path:
    p = Path(path).expanduser().resolve()
    candidates = [p, p / 'tools' / 'BemConverter', p / 'BemConverter']
    for c in candidates:
        if (c / 'catalog').is_dir() and (c / 'BetterEndfieldNext.BemConverter.exe').is_file():
            return c
    raise FileNotFoundError(f'BEM tools directory has no catalog/BemConverter: {p}')


def convert_with_fixes(
    mod_dir: Path | str,
    output_path: Path | str,
    *,
    data_root: Path,
    resource_root: Path | None = None,
    bem_tools_dir: Path | str,
    name: str | None = None,
    author: str = 'Converted with bem-forge (Endfield Studio fork)',
    profile: str | None = None,
) -> dict[str, Any]:
    mod_dir = Path(mod_dir).expanduser().resolve()
    out_file = Path(output_path).expanduser().resolve()
    tools = _resolve_bem_tools(bem_tools_dir)
    exe = tools / 'BetterEndfieldNext.BemConverter.exe'

    parsed = parse_mod(mod_dir)
    catalogs = load_catalogs(data_root, resource_root, tools)
    if not catalogs:
        raise ValueError('BEM_TOOLS_MISSING: no BEM catalogs found')
    catalog, matched, skipped = match_efmi_mod_to_catalog(parsed, catalogs)
    if profile is None:
        profile = detect_profile(parsed, catalog)
    slot_map = resolve_slot_map_from_catalog(parsed, matched, catalog.get('components') or {})

    with tempfile.TemporaryDirectory(prefix='bem-forge-') as td:
        tdir = Path(td)
        raw_bem = tdir / 'raw.bem'
        cv.convert_efmi_to_bem(
            mod_dir, raw_bem,
            data_root=data_root,
            resource_root=resource_root,
            name=name,
            author=author,
            bem_tools_dir=tools,
            enable_options=True,
            enable_morphs=True,
        )
        proj_dir = tdir / 'project'
        cp = subprocess.run(
            [str(exe), 'unpack', str(raw_bem), '-o', str(proj_dir)],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=300,
        )
        if cp.returncode != 0:
            raise RuntimeError(f'unpack failed: {cp.stdout[-1000:]} {cp.stderr[-1000:]}')
        project = json.loads((proj_dir / 'project.json').read_text(encoding='utf-8'))
        manifest = project['manifest']
        ts = TexStore(proj_dir, project, manifest, parsed)

        if profile == 'yvonne-midnight':
            _finish_midnight(parsed, catalog, manifest, ts)
        elif profile == 'yvonne-moon':
            _finish_moon(parsed, catalog, matched, manifest, ts)
        elif profile == 'yvonne-summer':
            _finish_summer(parsed, catalog, matched, slot_map, manifest, ts)
        else:
            raise ValueError(f'FORGE_PROFILE_UNSUPPORTED: {profile}')

        manifest['textures'] = ts.textures
        ts.flush()
        out_file.parent.mkdir(parents=True, exist_ok=True)
        cp = subprocess.run(
            [str(exe), 'pack', str(proj_dir / 'project.json'), '-o', str(out_file)],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=1200,
        )
        if cp.returncode != 0:
            raise RuntimeError(f'pack failed: {cp.stdout[-1500:]} {cp.stderr[-1500:]}')
        cp = subprocess.run(
            [str(exe), 'validate', str(out_file)],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=1200,
        )
        if cp.returncode != 0:
            raise RuntimeError(f'validate failed: {cp.stdout[-1500:]} {cp.stderr[-1500:]}')

    if manifest.get('texture_slots'):
        format_version = '1.2'
    elif manifest.get('option_groups'):
        format_version = '1.1'
    else:
        format_version = '1.0'
    return {
        'ok': True,
        'output': str(out_file),
        'profile': profile,
        'format_version': format_version,
        'package_id': manifest.get('package_id'),
        'character_id': catalog.get('character_id'),
        'meshes': len(manifest.get('meshes') or []),
        'textures': len(manifest.get('textures') or []),
        'option_groups': len(manifest.get('option_groups') or []),
        'texture_slots': len(manifest.get('texture_slots') or []),
        'size_bytes': out_file.stat().st_size,
    }


def convert_efmi_to_bem_auto(
    mod_dir: Path | str,
    output_path: Path | str,
    *,
    data_root: Path,
    resource_root: Path | None = None,
    character: str | None = None,
    name: str | None = None,
    author: str = '',
    bem_tools_dir: Path | str | None = None,
    enable_options: bool = True,
    enable_morphs: bool = True,
) -> dict[str, Any]:
    """Use the forge pipeline for supported Yvonne layouts; otherwise keep stock conversion."""
    tools: Path | None = None
    if bem_tools_dir:
        try:
            tools = _resolve_bem_tools(bem_tools_dir)
        except FileNotFoundError:
            tools = None
    else:
        from studio.ecosystems.bem.catalog import discover_catalog_dirs
        for cdir in discover_catalog_dirs(data_root, resource_root):
            parent = cdir.parent
            if (parent / 'BetterEndfieldNext.BemConverter.exe').is_file():
                tools = parent
                break
    if enable_options and enable_morphs and tools is not None and (
        not character or str(character).lower() in ('chr_0017_yvonne', 'yvonne', '伊冯')
    ):
        parsed = parse_mod(Path(mod_dir).expanduser().resolve())
        catalogs = load_catalogs(data_root, resource_root, tools)
        if catalogs:
            catalog, _matched, _skipped = match_efmi_mod_to_catalog(parsed, catalogs)
            if catalog.get('character_id') == 'chr_0017_yvonne':
                try:
                    detect_profile(parsed, catalog)
                except ValueError:
                    pass
                else:
                    return convert_with_fixes(
                        mod_dir, output_path,
                        data_root=data_root, resource_root=resource_root,
                        bem_tools_dir=tools, name=name, author=author,
                    )
    return cv.convert_efmi_to_bem(
        Path(mod_dir), Path(output_path),
        data_root=data_root, resource_root=resource_root,
        character=character, name=name, author=author,
        bem_tools_dir=tools,
        enable_options=enable_options, enable_morphs=enable_morphs,
    )
