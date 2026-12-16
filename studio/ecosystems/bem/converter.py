"""Pure-Python EFMI → BEM 1.0/1.2 static converter (no Blender required).

Pipeline:
  1. Parse EFMI mod via shared ``studio.pipeline.efmi.parser.parse_mod``.
  2. Match character & components via BEM catalog (``studio.ecosystems.bem.catalog``).
  3. Resolve merged skeleton slots via ``studio.pipeline.shared.bone_slots``.
  4. Evaluate default static visibility per draw (evaluating INI defaults & toggles).
  5. Byte-passthrough vb0/vb1 + remap vb2 (including merged-skeleton 16-bit stride 16/24
     → BEM stride 12 unorm16x4 + uint8x4 with compact cross-component donor palette <= 256).
  6. Parse & passthrough DDS textures mapped by catalog ``original_name``.
  7. Emit editable ``project.json`` + ``payloads/NNNN.bin`` and pack via
     ``BemConverter.exe pack`` (with pure-Python Zstd binary writer fallback).
"""
from __future__ import annotations

import hashlib
import json
import re
import struct
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from studio.ecosystems.bem.catalog import load_catalogs, match_efmi_mod_to_catalog
from studio.ecosystems.bem.reader import BEM_MAGIC, HEADER_STRUCT, PAYLOAD_ENTRY_STRUCT
from studio.pipeline.blender.export.conditions import (
    _is_static_component_wrapper,
    draw_switch_conditions,
)
from studio.pipeline.efmi.buffers import decode_blend, decode_indices
from studio.pipeline.efmi.expressions import eval_default_expression
from studio.pipeline.efmi.packed_shapes import packed_draw_shapes
from studio.pipeline.efmi.parser import parse_mod
from studio.pipeline.efmi.resources import resource_path
from studio.pipeline.efmi.switch_states import switch_states
from studio.pipeline.shared.bone_slots import resolve_slot_map_from_catalog

# Unity VertexAttributeFormat element sizes (format 0..11)
_ATTR_FORMAT_SIZES = (4, 2, 1, 1, 2, 2, 1, 1, 2, 2, 4, 4)

# DDS DXGI_FORMAT / FourCC -> (Unity TextureFormat, sRGB, bytes_per_block_or_pixel, is_block)
_DXGI_FORMATS: dict[int, tuple[int, bool, int, bool]] = {
    28: (4, False, 4, False),   # R8G8B8A8_UNORM -> RGBA32
    29: (4, True, 4, False),    # R8G8B8A8_UNORM_SRGB -> RGBA32
    61: (63, False, 1, False),  # R8_UNORM -> R8
    71: (10, False, 8, True),   # BC1_UNORM -> DXT1
    72: (10, True, 8, True),    # BC1_UNORM_SRGB -> DXT1
    77: (12, False, 16, True),  # BC3_UNORM -> DXT5
    78: (12, True, 16, True),   # BC3_UNORM_SRGB -> DXT5
    80: (26, False, 8, True),   # BC4_UNORM -> BC4
    83: (27, False, 16, True),  # BC5_UNORM -> BC5
    98: (25, False, 16, True),  # BC7_UNORM -> BC7
    99: (25, True, 16, True),   # BC7_UNORM_SRGB -> BC7
}
_FOURCC_FORMATS: dict[bytes, tuple[int, bool, int, bool]] = {
    b'DXT1': (10, False, 8, True),
    b'DXT5': (12, False, 16, True),
    b'ATI1': (26, False, 8, True),
    b'BC4U': (26, False, 8, True),
    b'ATI2': (27, False, 16, True),
    b'BC5U': (27, False, 16, True),
}

_SAFE_ID_RE = re.compile(r'[^A-Za-z0-9_.-]+')


def _emit_stage(stage: str, message: str, percent: int) -> None:
    print(f'[PROGRESS] {json.dumps({"stage": stage, "name": message, "percent": percent}, ensure_ascii=False)}', flush=True)


def sanitize_package_id(raw: str) -> str:
    cleaned = _SAFE_ID_RE.sub('-', raw.strip()).strip('.-_')
    if not cleaned or not cleaned[0].isalnum():
        cleaned = 'mod-' + (cleaned or hashlib.md5(raw.encode('utf-8'), usedforsecurity=False).hexdigest()[:8])
    return cleaned[:96]


def parse_dds_for_bem(raw: bytes, label: str = '') -> tuple[int, int, int, int, bool, bytes]:
    """Parse DDS bytes -> ``(width, height, mips, unity_format, srgb, mip_payload_bytes)``."""
    if len(raw) < 128 or raw[:4] != b'DDS ':
        raise ValueError(f'TEXTURE_DDS: invalid DDS header for {label}')
    header_size, _flags, height, width, _pitch, _depth, mip_count = struct.unpack_from('<7I', raw, 4)
    if header_size != 124 or width <= 0 or height <= 0:
        raise ValueError(f'TEXTURE_DDS: invalid DDS dimensions for {label}')
    mips = max(1, int(mip_count or 1))
    pf_flags, fourcc, rgb_bits, r_mask, g_mask, b_mask, a_mask = struct.unpack_from('<I4s5I', raw, 80)

    data_offset = 128
    fmt_info: tuple[int, bool, int, bool] | None = None
    if pf_flags & 0x4:  # DDPF_FOURCC
        if fourcc == b'DX10':
            if len(raw) < 148:
                raise ValueError(f'TEXTURE_DDS: truncated DX10 header for {label}')
            dxgi_fmt = struct.unpack_from('<I', raw, 128)[0]
            data_offset = 148
            fmt_info = _DXGI_FORMATS.get(dxgi_fmt)
            if fmt_info is None:
                raise ValueError(f'TEXTURE_DDS: unsupported DXGI_FORMAT {dxgi_fmt} for {label}')
        else:
            fmt_info = _FOURCC_FORMATS.get(fourcc)
            if fmt_info is None:
                raise ValueError(f'TEXTURE_DDS: unsupported FourCC {fourcc!r} for {label}')
    elif (pf_flags & 0x40) and rgb_bits == 32 and r_mask == 0xFF and g_mask == 0xFF00 and b_mask == 0xFF0000:
        fmt_info = (4, False, 4, False)
    else:
        raise ValueError(f'TEXTURE_DDS: unsupported uncompressed DDS pixel format for {label}')

    unity_fmt, srgb, unit_size, is_block = fmt_info
    if is_block and (width % 4 != 0 or height % 4 != 0):
        raise ValueError(f'TEXTURE_DDS: block-compressed texture {label} ({width}x{height}) not multiple of 4')

    expected = 0
    for level in range(mips):
        lw = max(width >> level, 1)
        lh = max(height >> level, 1)
        if is_block:
            expected += ((lw + 3) // 4) * ((lh + 3) // 4) * unit_size
        else:
            expected += lw * lh * unit_size

    payload = raw[data_offset:]
    if len(payload) < expected:
        # Some tools claim extra mips without storing them; clamp to level 1 if level 0 fits.
        lvl0 = (((width + 3) // 4) * ((height + 3) // 4) * unit_size) if is_block else (width * height * unit_size)
        if len(payload) >= lvl0:
            mips = 1
            expected = lvl0
        else:
            raise ValueError(f'TEXTURE_DDS: truncated pixel data for {label} ({len(payload)} < {expected})')
    return int(width), int(height), int(mips), int(unity_fmt), bool(srgb), bytes(payload[:expected])


class _PayloadPool:
    """Content-deduplicated payload table matching BEM spec §2."""

    def __init__(self) -> None:
        self.payloads: list[bytes] = []
        self._by_hash: dict[bytes, int] = {}

    def add(self, data: bytes) -> int:
        raw = bytes(data)
        if not raw:
            raise ValueError('BEM payload cannot be empty')
        digest = hashlib.sha256(raw).digest()
        existing = self._by_hash.get(digest)
        if existing is not None and self.payloads[existing] == raw:
            return existing
        pid = len(self.payloads)
        self.payloads.append(raw)
        self._by_hash[digest] = pid
        return pid


def _build_bem_attributes(native_attrs: list[list[int]], skin_stride: int) -> list[list[int]]:
    """Build BEM ``[semantic, format, dimension, stream, offset]`` matching stream strides."""
    offsets = [0, 0, 0]
    out: list[list[int]] = []
    for attr in native_attrs:
        sem, fmt, dim, stream = int(attr[0]), int(attr[1]), int(attr[2]), int(attr[3])
        if stream == 2:
            continue  # Rebuilt below from actual output skin_stride
        out.append([sem, fmt, dim, stream, offsets[stream]])
        offsets[stream] += _ATTR_FORMAT_SIZES[fmt] * dim
    if skin_stride == 4:
        out.append([13, 6, 4, 2, 0])
    elif skin_stride == 12:
        out.append([12, 4, 4, 2, 0])
        out.append([13, 6, 4, 2, 8])
    elif skin_stride == 32:
        out.append([12, 0, 4, 2, 0])
        out.append([13, 10, 4, 2, 16])
    else:
        raise ValueError(f'VERTEX_LAYOUT: unsupported output skin stride {skin_stride}')
    return out


def _normalize_weights_unorm16(weights: np.ndarray) -> np.ndarray:
    """Quantize float32 (N, 4) weights to uint16 summing exactly to 65535 per vertex."""
    w = np.nan_to_num(weights.astype(np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    w = np.clip(w, 0.0, None)
    sums = w.sum(axis=1, keepdims=True)
    zero_mask = sums[:, 0] <= 1e-8
    if np.any(zero_mask):
        w[zero_mask] = np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float64)
        sums = w.sum(axis=1, keepdims=True)
    w /= sums
    q = np.floor(w * 65535.0 + 0.5).astype(np.int64)
    diff = 65535 - q.sum(axis=1)
    # Apply rounding residual to the dominant weight channel of each vertex.
    dominant = np.argmax(q, axis=1)
    q[np.arange(len(q)), dominant] += diff
    return np.clip(q, 0, 65535).astype('<u2')


def remap_vb2_to_bem(
    vb2_path: Path,
    vb2_stride: int,
    efmi_cid: int,
    native_comp: dict[str, Any],
    slot_map: dict[str, Any],
) -> tuple[bytes, int, list[dict[str, Any]]]:
    """Remap an EFMI vb2 buffer (including merged-skeleton 16-bit stride 16/24) to BEM stream 2.

    Returns ``(stream2_bytes, output_stride, bem_bones_palette)``.
    """
    weights, indices, _blend_kind = decode_blend(vb2_path, vb2_stride)
    vcount = len(indices)
    has_merged = bool(slot_map.get('has_merged_skeleton'))
    global_slots = slot_map.get('global_slots') or {}
    comp_entry = (slot_map.get('components') or {}).get(efmi_cid)
    native_cid = int(native_comp['id'])
    native_bones = list(native_comp.get('bone_names') or [])

    if not native_bones:
        raise ValueError(f'BONE_PALETTE: native component {native_cid} ({native_comp.get("mesh_name")}) has empty bone_names')

    # Rigid single-bone mesh (stride 4) without merged skeleton can map directly.
    if vb2_stride == 4 and not has_merged:
        palette = [{'component': native_cid, 'index': i, 'name': str(n)} for i, n in enumerate(native_bones)]
        if len(palette) > 256:
            raise ValueError(f'BONE_PALETTE: native palette exceeds 256 ({len(palette)})')
        max_idx = int(indices.max()) if vcount else 0
        if max_idx >= len(palette):
            raise ValueError(f'BONE_PALETTE: rigid bone index {max_idx} >= palette size {len(palette)}')
        return indices.astype(np.uint8).tobytes(), 4, palette

    # Resolve every referenced slot -> (donor_component, donor_local_index, bone_name).
    active_mask = weights > 1e-6
    used_raw_slots = sorted({int(x) for x in np.unique(indices[active_mask])})
    if not used_raw_slots:
        used_raw_slots = [int(indices[0, 0])] if vcount else [0]

    local_offset = int(comp_entry['offset']) if comp_entry else 0
    raw_to_local: dict[int, int] = {}
    palette: list[dict[str, Any]] = []
    palette_key_to_idx: dict[tuple[int, int], int] = {}

    for raw_slot in used_raw_slots:
        resolved = None
        if has_merged:
            resolved = global_slots.get(raw_slot)
        if resolved is None:
            # Fallback to local index within this component's native palette.
            local_i = raw_slot - local_offset if (comp_entry and 0 <= raw_slot - local_offset < len(native_bones)) else raw_slot
            if 0 <= local_i < len(native_bones):
                resolved = {
                    'component': native_cid,
                    'index': local_i,
                    'name': str(native_bones[local_i]),
                }
        if resolved is None:
            raise ValueError(
                f'BONE_MAPPING: efmi component {efmi_cid} references unmapped bone slot {raw_slot} '
                f'(merged={has_merged}, native_bones={len(native_bones)})'
            )
        key = (int(resolved['component']), int(resolved['index']))
        pidx = palette_key_to_idx.get(key)
        if pidx is None:
            pidx = len(palette)
            palette_key_to_idx[key] = pidx
            palette.append({
                'component': int(resolved['component']),
                'index': int(resolved['index']),
                'name': str(resolved['name']),
            })
        raw_to_local[raw_slot] = pidx

    if len(palette) > 256:
        raise ValueError(
            f'BONE_PALETTE: component {efmi_cid} ({native_comp.get("mesh_name")}) requires '
            f'{len(palette)} unique donor bones, exceeding BEM 256-bone palette limit'
        )

    # Remap vertex indices using vectorized lookup table.
    max_raw = max(int(indices.max()) if vcount else 0, max(raw_to_local.keys(), default=0))
    lut = np.zeros(max_raw + 1, dtype=np.uint8)
    for raw_s, local_p in raw_to_local.items():
        lut[raw_s] = local_p

    remapped_idx = lut[indices]
    # Zero out bone indices where weight is zero so validation never sees garbage indices.
    remapped_idx = np.where(active_mask, remapped_idx, np.uint8(0)).astype(np.uint8)
    q_weights = _normalize_weights_unorm16(weights)

    # Pack BEM stride-12 layout: <4H (8 bytes) + <4B (4 bytes) = 12 bytes per vertex.
    out_buf = np.empty((vcount, 12), dtype=np.uint8)
    out_buf[:, :8] = q_weights.view(np.uint8).reshape((vcount, 8))
    out_buf[:, 8:12] = remapped_idx
    return out_buf.tobytes(), 12, palette


def write_bem_binary(output_path: Path, manifest: dict[str, Any], payloads: list[bytes], *, minor: int = 0) -> Path:
    """Write a spec-compliant BEM v1.x binary package (with Zstd compression when beneficial)."""
    try:
        import zstandard
        cctx = zstandard.ZstdCompressor(level=3)
    except ImportError:
        cctx = None

    manifest_bytes = json.dumps(manifest, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    table_offset = HEADER_STRUCT.size + len(manifest_bytes)
    data_offset = table_offset + len(payloads) * PAYLOAD_ENTRY_STRUCT.size

    encoded_blobs: list[tuple[int, bytes, int]] = []
    for raw in payloads:
        if cctx is not None and len(raw) >= 64:
            comp = cctx.compress(raw)
            if len(comp) < len(raw):
                encoded_blobs.append((1, comp, len(raw)))
                continue
        encoded_blobs.append((0, raw, len(raw)))

    table_buf = bytearray()
    cursor = data_offset
    for codec, blob, dec_size in encoded_blobs:
        table_buf.extend(PAYLOAD_ENTRY_STRUCT.pack(codec, 0, cursor, len(blob), dec_size))
        cursor += len(blob)

    total_size = cursor
    header_bytes = HEADER_STRUCT.pack(
        BEM_MAGIC, 1, int(minor), HEADER_STRUCT.size, total_size, len(manifest_bytes), len(payloads), 0,
    )
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = output_path.with_name(output_path.name + '.tmp')
    with tmp.open('wb') as fh:
        fh.write(header_bytes)
        fh.write(manifest_bytes)
        fh.write(table_buf)
        for _codec, blob, _dec in encoded_blobs:
            fh.write(blob)
    tmp.replace(output_path)
    return output_path


def _evaluate_default_state(parsed: Any) -> dict[str, int]:
    """Compute default INI variable values including toggle aliases."""
    state: dict[str, int] = {}
    for k, v in (parsed.defaults or {}).items():
        iv = int(v)
        state[k] = iv
        state[k.lower()] = iv
    state.setdefault('$lod_level', 0)
    state.setdefault('$mod_enabled', 1)
    for alias, raw_expr in (parsed.toggle_aliases or {}).items():
        if isinstance(raw_expr, str):
            val = eval_default_expression(raw_expr, state)
            iv = 1 if (val is None or bool(val)) else 0
        elif isinstance(raw_expr, (list, tuple)):
            # List of (var, allowed_values) pairs or expression strings
            ok = True
            for item in raw_expr:
                if isinstance(item, str):
                    v = eval_default_expression(item, state)
                    if v is not None and not bool(v):
                        ok = False
                        break
                elif isinstance(item, (list, tuple)) and len(item) == 2:
                    var_name, allowed = item
                    cur = state.get(str(var_name), state.get(str(var_name).lower(), 0))
                    if isinstance(allowed, (list, tuple, set)):
                        if cur not in allowed:
                            ok = False
                            break
                    elif cur != allowed:
                        ok = False
                        break
            iv = 1 if ok else 0
        else:
            iv = 1
        state[alias] = iv
        state[alias.lower()] = iv
    return state


def _draw_geometry_conditions(draw: Any) -> list[str]:
    if getattr(draw, 'material_variant', False) and getattr(draw, 'geometry_conditions', None) is not None:
        return list(draw.geometry_conditions or ())
    return list(getattr(draw, 'conditions', ()) or ())


def _draw_is_default_visible(draw: Any, state: dict[str, int], conditions: list[str] | None = None) -> bool:
    for cond in (_draw_geometry_conditions(draw) if conditions is None else conditions):
        val = eval_default_expression(cond, state)
        if val is not None and not bool(val):
            return False
    return True


def _collect_texture_payloads(
    parsed: Any,
    catalog: dict[str, Any],
    pool: _PayloadPool,
) -> tuple[dict[str, int], list[dict[str, Any]], list[dict[str, Any]]]:
    """Map EFMI TextureOverride sections to BEM ``textures[]`` via catalog texture hashes."""
    by_original_name: dict[str, int] = {}
    textures_list: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    cat_textures = catalog.get('textures') or {}
    preserved_globals = catalog.get('preserved_globals') or {}

    for sec in parsed.sections:
        if not sec.name.lower().startswith('textureoverride'):
            continue
        if re.fullmatch(r'TextureOverride_(?:EntryPoint_)?Component\d+(?:_LOD\d+)?', sec.name, re.I):
            continue
        tex_hash = ''
        res_name = ''
        for raw in sec.lines:
            s = raw.split(';', 1)[0].strip()
            if not s:
                continue
            m_h = re.match(r'^hash\s*=\s*([0-9a-fA-F]+)$', s, re.I)
            if m_h:
                tex_hash = m_h.group(1).lower()
                continue
            m_t = re.match(r'^this\s*=\s*(?:ref\s+)?(Resource\S+)$', s, re.I)
            if m_t and not res_name:
                res_name = m_t.group(1)
        if not tex_hash or not res_name:
            continue
        if tex_hash in preserved_globals:
            warnings.append({'code': 'PRESERVED_GLOBAL', 'hash': tex_hash, 'message': 'Preserved native global texture'})
            continue
        mapping = cat_textures.get(tex_hash)
        if not mapping:
            warnings.append({'code': 'UNMAPPED_TEXTURE', 'hash': tex_hash, 'section': sec.name})
            continue
        res_def = parsed.resources.get(res_name)
        if res_def is None:
            warnings.append({'code': 'MISSING_TEXTURE_RESOURCE', 'resource': res_name})
            continue
        tex_file = resource_path(parsed.root, res_def)
        if not tex_file or not tex_file.is_file():
            warnings.append({'code': 'MISSING_TEXTURE_FILE', 'resource': res_name})
            continue
        try:
            w, h, mips, fmt, srgb, mip_data = parse_dds_for_bem(tex_file.read_bytes(), label=tex_file.name)
        except ValueError as exc:
            warnings.append({'code': 'TEXTURE_DDS_SKIPPED', 'resource': res_name, 'message': str(exc)})
            continue
        pid = pool.add(mip_data)
        targets = [mapping['name'], *(mapping.get('aliases') or [])]
        for orig_name in targets:
            if orig_name in by_original_name:
                continue
            by_original_name[orig_name] = len(textures_list)
            textures_list.append({
                'width': w,
                'height': h,
                'mips': mips,
                'format': fmt,
                'srgb': srgb,
                'original_name': orig_name,
                'payload': pid,
            })
    return by_original_name, textures_list, warnings


def encode_sparse_position_deltas(dense_deltas: np.ndarray, *, epsilon: float = 1e-6) -> tuple[bytes, int]:
    """Encode dense (N, 3) float32 position deltas to BEM 1.3 ``sparse-position-f32`` payload.

    Wire layout (``bem_v13.py``): ``<I`` header_len + UTF-8 JSON
    ``{"count":K,"encoding":"sparse-position-f32"}`` + K records of ``<I3f`` sorted by vertex index.
    """
    arr = np.asarray(dense_deltas, dtype=np.float32).reshape((-1, 3))
    mag = np.linalg.norm(arr, axis=1)
    active_idx = np.flatnonzero(np.isfinite(mag) & (mag > epsilon))
    count = int(active_idx.size)
    hdr = json.dumps({'count': count, 'encoding': 'sparse-position-f32'}, separators=(',', ':')).encode('utf-8')
    out = bytearray()
    out.extend(struct.pack('<I', len(hdr)))
    out.extend(hdr)
    for vi in active_idx:
        dx, dy, dz = float(arr[vi, 0]), float(arr[vi, 1]), float(arr[vi, 2])
        out.extend(struct.pack('<I3f', int(vi), dx, dy, dz))
    return bytes(out), count


def _choice_id(val: int) -> str:
    return f'v{val}' if val >= 0 else f'n{abs(val)}'


def _analyze_switch_groups(parsed: Any, matched_by_efmi: dict[int, dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Build BEM 1.1 ``option_groups`` and ``var -> {group_id, values, default}`` lookup."""
    comp_counts = {cid: len(comp.draws) for cid, comp in parsed.components.items()}
    groups_by_var: dict[str, list[dict[str, Any]]] = {}
    var_values_seen: dict[str, set[int]] = {}
    candidates: list[tuple[str, Any]] = []

    condition_cache: dict[tuple[int, str], list[Any]] = {}
    for efmi_cid in sorted(matched_by_efmi):
        comp = parsed.components.get(efmi_cid)
        if comp is None:
            continue
        for draw in comp.draws:
            cond_text = ' && '.join(_draw_geometry_conditions(draw))
            cache_key = (efmi_cid, cond_text)
            if cache_key not in condition_cache:
                obj = {'efmi_component': efmi_cid, 'efmi_conditions': cond_text}
                condition_cache[cache_key] = draw_switch_conditions(obj, parsed.toggle_aliases, parsed.key_swaps)
            conds = condition_cache[cache_key]
            obj = {'efmi_component': efmi_cid, 'efmi_conditions': cond_text}
            for var, states in conds:
                groups_by_var.setdefault(var, []).append(obj)
                candidates.append((var, states))

    for var, states in candidates:
        if _is_static_component_wrapper(var, groups_by_var[var], comp_counts, parsed.key_swaps):
            continue
        vals = states if isinstance(states, tuple) else (states,)
        var_values_seen.setdefault(var, set()).update(int(v) for v in vals)

    option_groups: list[dict[str, Any]] = []
    var_meta: dict[str, dict[str, Any]] = {}
    used_gids: set[str] = set()

    for var in sorted(var_values_seen):
        ks_meta = (parsed.key_swaps or {}).get(var) or {}
        vals, default_val = switch_states(var, ks_meta.get('values') or [], var_values_seen[var], parsed.defaults)
        int_vals = sorted({int(v) for v in vals})
        if len(int_vals) < 2 or len(int_vals) > 16:
            continue
        if int(default_val) not in int_vals:
            int_vals = sorted(set(int_vals) | {int(default_val)})
        gid = sanitize_package_id(var.lstrip('$'))
        while gid in used_gids:
            gid = sanitize_package_id(gid + '_g')
        used_gids.add(gid)
        choices = [{'id': _choice_id(v), 'name': str(v)} for v in int_vals]
        option_groups.append({
            'id': gid,
            'name': var.lstrip('$')[:256],
            'default': _choice_id(int(default_val)),
            'choices': choices,
        })
        var_meta[var] = {'group_id': gid, 'values': int_vals, 'default': int(default_val)}

    return option_groups, var_meta


def _draw_bem_predicate(
    efmi_cid: int,
    draw: Any,
    parsed: Any,
    var_meta: dict[str, dict[str, Any]],
) -> Any:
    """Compile an EFMI draw's switch conditions into a BEM 1.1 boolean predicate (or ``False`` if dead)."""
    obj = {'efmi_component': efmi_cid, 'efmi_conditions': ' && '.join(_draw_geometry_conditions(draw))}
    conds = draw_switch_conditions(obj, parsed.toggle_aliases, parsed.key_swaps)
    clauses: list[Any] = []
    for var, states in conds:
        info = var_meta.get(var)
        if info is None:
            continue
        vals = sorted({int(v) for v in (states if isinstance(states, tuple) else (states,)) if int(v) in info['values']})
        if not vals:
            return False
        if len(vals) == len(info['values']):
            continue  # tautology over this option group
        gid = info['group_id']
        if len(vals) == 1:
            clauses.append({'eq': [gid, _choice_id(vals[0])]})
        else:
            clauses.append({'any': [{'eq': [gid, _choice_id(v)]} for v in vals]})
    if not clauses:
        return True
    if len(clauses) == 1:
        return clauses[0]
    return {'all': clauses}


def _disjoin_predicates(preds: list[Any]) -> Any:
    """Return the exact disjunction of a non-empty list of BEM 1.1 predicates."""
    if any(p is True for p in preds):
        return True
    unique: list[Any] = []
    seen: set[str] = set()
    for p in preds:
        if p is False:
            continue
        key = json.dumps(p, sort_keys=True)
        if key not in seen:
            seen.add(key)
            unique.append(p)
    if not unique:
        return False
    if len(unique) == 1:
        return unique[0]
    return {'any': unique}


def _collapse_candidate_draws(raw_candidates: list[tuple[Any, Any]], efmi_comp: Any) -> list[tuple[Any, Any]]:
    grouped_candidates: dict[tuple[int, int, str, str, str, str], list[Any]] = {}
    for draw, pred in raw_candidates:
        res = draw.resources or efmi_comp.resources
        key = (
            int(draw.first), int(draw.count),
            res.get('vb0', ''), res.get('vb1', ''), res.get('vb2', ''), res.get('ib', ''),
        )
        if key not in grouped_candidates:
            grouped_candidates[key] = [draw, []]
        grouped_candidates[key][1].append(pred)
    return [
        (entry[0], _disjoin_predicates(entry[1]))
        for entry in grouped_candidates.values()
    ]


def _split_donor_hide_targets(
    parsed: Any,
    inferred_bone_donors: dict[int, dict[str, Any]],
    matched_native_ids: set[int],
) -> dict[int, list[int]]:
    inferred_by_native: dict[int, list[int]] = {}
    for donor_cid, donor in (inferred_bone_donors or {}).items():
        inferred_by_native.setdefault(int(donor['catalog_component']), []).append(int(donor_cid))
    hidden: dict[int, list[int]] = {}
    for donor_nid, donor_cids in sorted(inferred_by_native.items()):
        if donor_nid in matched_native_ids:
            continue
        donor_comps = [parsed.components.get(cid) for cid in donor_cids]
        if not donor_comps or any(
            comp is None or comp.draws or not getattr(comp, 'degenerate_draw_count', 0)
            for comp in donor_comps
        ):
            continue
        hidden[donor_nid] = donor_cids
    return hidden


def convert_efmi_to_bem(
    mod_dir: Path,
    output_path: Path,
    *,
    data_root: Path,
    resource_root: Path | None = None,
    character: str | None = None,
    name: str | None = None,
    author: str = '',
    bem_tools_dir: Path | None = None,
    prefer_bem_converter: bool = True,
    enable_options: bool = True,
    enable_morphs: bool = True,
) -> dict[str, Any]:
    """Convert an EFMI mod directory into a validated ``.bem`` package (1.0 / 1.1 / 1.3)."""
    mod_path = Path(mod_dir).resolve()
    out_file = Path(output_path).resolve()
    _emit_stage('parse', f'Parsing EFMI mod {mod_path.name}', 10)
    parsed = parse_mod(mod_path)

    _emit_stage('match', 'Matching BEM character catalog', 25)
    catalogs = load_catalogs(data_root, resource_root, explicit=bem_tools_dir)
    if not catalogs:
        raise ValueError('BEM_TOOLS_MISSING: no BEM character catalog JSON files found; install BEM-Tools first')
    catalog, matched_by_efmi, skipped_components = match_efmi_mod_to_catalog(
        parsed, catalogs, preferred_character=character,
    )
    slot_map = resolve_slot_map_from_catalog(parsed, matched_by_efmi, catalog.get('components') or {})
    print(
        f'[bem] catalog {catalog["character_id"]}: matched {len(matched_by_efmi)} components, '
        f'skipped {len(skipped_components)}, inferred bone donors {len(slot_map.get("inferred_bone_donors") or {})}',
        flush=True,
    )
    for donor_cid, donor in sorted((slot_map.get('inferred_bone_donors') or {}).items()):
        print(
            f'[bem] inferred bone donor: efmi component {donor_cid} -> native component '
            f'{donor.get("catalog_component")} ({donor.get("mesh_name")})',
            flush=True,
        )

    _emit_stage('remap', f'Remapping streams and bone palettes for {catalog["character_id"]}', 50)
    default_state = _evaluate_default_state(parsed)
    option_groups, var_meta = _analyze_switch_groups(parsed, matched_by_efmi) if enable_options else ([], {})

    # Discover optional packed EFMI shape keys keyed by resolved base VB0 path
    shapes_by_vb0: dict[Path, list[tuple[str, str, np.ndarray]]] = {}
    if enable_morphs:
        try:
            for vb0_p, shape_item in packed_draw_shapes(parsed.root, parsed.all_sections or parsed.sections, parsed.resources):
                shapes_by_vb0.setdefault(vb0_p.resolve(), []).append(shape_item)
        except (OSError, ValueError, KeyError, struct.error):
            shapes_by_vb0 = {}

    composable = bool(option_groups) or bool(shapes_by_vb0)

    pool = _PayloadPool()
    tex_by_name, textures_list, warnings = _collect_texture_payloads(parsed, catalog, pool)
    for w in slot_map.get('warnings') or []:
        warnings.append({'code': 'BONE_SLOT_WARNING', 'message': w})
    for donor_cid, donor in (slot_map.get('inferred_bone_donors') or {}).items():
        warnings.append({
            'code': 'INFERRED_BONE_DONOR',
            'efmi_cid': donor_cid,
            'native_component': donor.get('catalog_component'),
            'mesh': donor.get('mesh_name'),
        })
    inferred_donor_cids = {int(cid) for cid in (slot_map.get('inferred_bone_donors') or {})}
    for sk in skipped_components:
        if int(sk.get('efmi_cid', -1)) in inferred_donor_cids:
            warnings.append({'code': 'SPLIT_DONOR_GEOMETRY_SKIPPED', **sk})
        else:
            warnings.append({'code': sk.get('reason', 'SKIPPED_UNMAPPED_COMPONENTS'), **sk})

    # Build target contract covering ALL native components in order 0..N-1
    native_components_map = catalog.get('components') or {}
    native_ids = sorted(int(k) for k in native_components_map.keys())
    target_components: list[dict[str, Any]] = []
    for nid in native_ids:
        nc = native_components_map[str(nid)]
        target_components.append({
            'id': nid,
            'mesh_name': nc['mesh_name'],
            'original_index_count': int(nc['original_index_count']),
            'bone_names': list(nc.get('bone_names') or []),
            'materials': list(nc.get('materials') or []),
        })

    operations_v10: list[dict[str, Any]] = [{'target': nid, 'operation': 'keep'} for nid in native_ids]
    component_rules_v11: list[dict[str, Any]] = [
        {'target': nid, 'candidates': [{'when': True, 'operation': 'keep'}]} for nid in native_ids
    ]
    meshes_list: list[dict[str, Any]] = []
    parameters_list: list[dict[str, Any]] = []
    parameters_seen: dict[str, str] = {}
    deformations_list: list[dict[str, Any]] = []
    replaced_count = 0
    hidden_count = 0

    matched_native_ids = {int(comp['id']) for comp in matched_by_efmi.values()}
    split_hide_targets = _split_donor_hide_targets(
        parsed, slot_map.get('inferred_bone_donors') or {}, matched_native_ids,
    )
    for donor_nid, donor_cids in sorted(split_hide_targets.items()):
        operations_v10[donor_nid] = {'target': donor_nid, 'operation': 'hide'}
        component_rules_v11[donor_nid] = {'target': donor_nid, 'candidates': [{'when': True, 'operation': 'hide'}]}
        hidden_count += 1
        warnings.append({
            'code': 'SPLIT_DONOR_HIDDEN',
            'native_component': donor_nid,
            'efmi_cids': donor_cids,
        })
        print(
            f'[bem] hiding native component {donor_nid}: split donor components {donor_cids} contain only degenerate draws',
            flush=True,
        )

    for efmi_cid, native_comp in sorted(matched_by_efmi.items()):
        nid = int(native_comp['id'])
        efmi_comp = parsed.components.get(efmi_cid)
        if efmi_comp is None:
            continue
        if efmi_comp.texture_only_passthrough:
            # Empty callbacks that intercept a native component without drawing
            # anything hide that component; CPU-posed passthrough keeps it so
            # material/texture overrides can be attached (e.g. brow/facial parts).
            if not efmi_comp.cpu_posed and not efmi_comp.draws and not efmi_comp.pass_through_conditions:
                operations_v10[nid] = {'target': nid, 'operation': 'hide'}
                component_rules_v11[nid] = {'target': nid, 'candidates': [{'when': True, 'operation': 'hide'}]}
                hidden_count += 1
            continue

        print(
            f'[bem] remapping efmi component {efmi_cid} -> native component {nid} '
            f'{native_comp.get("mesh_name")} ({len(efmi_comp.draws)} parsed draws)',
            flush=True,
        )
        pred_cache: dict[str, Any] = {}
        default_visibility_cache: dict[str, bool] = {}
        raw_candidates: list[tuple[Any, Any]] = []
        for d in efmi_comp.draws:
            cond_text = ' && '.join(_draw_geometry_conditions(d))
            if composable:
                if cond_text not in pred_cache:
                    pred_cache[cond_text] = _draw_bem_predicate(efmi_cid, d, parsed, var_meta)
                pred = pred_cache[cond_text]
            else:
                pred = True
            # Filter out draws whose predicate is statically False or whose non-switch guard fails at default
            if pred is False:
                continue
            if pred is True:
                if cond_text not in default_visibility_cache:
                    default_visibility_cache[cond_text] = _draw_is_default_visible(d, default_state)
                if not default_visibility_cache[cond_text]:
                    continue
            raw_candidates.append((d, pred))

        candidate_draws = _collapse_candidate_draws(raw_candidates, efmi_comp)
        if len(candidate_draws) != len(efmi_comp.draws):
            print(
                f'[bem] component {efmi_cid}: collapsed {len(efmi_comp.draws)} parsed draws '
                f'to {len(candidate_draws)} geometry chunks',
                flush=True,
            )

        if not candidate_draws:
            if not efmi_comp.cpu_posed and not efmi_comp.pass_through_conditions:
                operations_v10[nid] = {'target': nid, 'operation': 'hide'}
                component_rules_v11[nid] = {'target': nid, 'candidates': [{'when': True, 'operation': 'hide'}]}
                hidden_count += 1
            continue

        primary_draw = candidate_draws[0][0]
        p_res = primary_draw.resources or efmi_comp.resources
        p_key = (p_res.get('vb0', ''), p_res.get('vb1', ''), p_res.get('vb2', ''), p_res.get('ib', ''))
        vb0_res = parsed.resources.get(p_key[0])
        vb1_res = parsed.resources.get(p_key[1])
        vb2_res = parsed.resources.get(p_key[2])
        ib_res = parsed.resources.get(p_key[3])
        if not all((vb0_res, vb1_res, vb2_res, ib_res)):
            warnings.append({'code': 'MISSING_BUFFERS', 'efmi_cid': efmi_cid, 'mesh': native_comp['mesh_name']})
            continue

        vb0_path = resource_path(parsed.root, vb0_res)
        vb1_path = resource_path(parsed.root, vb1_res)
        vb2_path = resource_path(parsed.root, vb2_res)
        ib_path = resource_path(parsed.root, ib_res)
        if not all(p and p.is_file() for p in (vb0_path, vb1_path, vb2_path, ib_path)):
            warnings.append({'code': 'MISSING_BUFFER_FILES', 'efmi_cid': efmi_cid, 'mesh': native_comp['mesh_name']})
            continue

        vb0_bytes = vb0_path.read_bytes()
        vb1_bytes = vb1_path.read_bytes()
        vb0_stride = int(vb0_res.stride or 16)
        vb1_stride = int(vb1_res.stride or 12)
        vb2_stride = int(vb2_res.stride or 12)
        if vb0_stride != 16 or len(vb0_bytes) % vb0_stride != 0:
            raise ValueError(f'VERTEX_LAYOUT: component {efmi_cid} unexpected vb0 stride {vb0_stride}')
        vcount = len(vb0_bytes) // vb0_stride
        if len(vb1_bytes) != vcount * vb1_stride:
            raise ValueError(f'VERTEX_LAYOUT: component {efmi_cid} vb1 vertex count mismatch')

        vb2_out_bytes, vb2_out_stride, bem_palette = remap_vb2_to_bem(
            vb2_path, vb2_stride, efmi_cid, native_comp, slot_map,
        )

        all_indices = decode_indices(ib_path, ib_res)
        use_u32 = vcount > 65535 or int(all_indices.max()) > 65535 if len(all_indices) else False
        index_size = 4 if use_u32 else 2
        idx_dtype = '<u4' if use_u32 else '<u2'

        selected_chunks: list[tuple[int, bytes, Any]] = []
        for d, pred in candidate_draws:
            d_res = d.resources or efmi_comp.resources
            d_key = (d_res.get('vb0', ''), d_res.get('vb1', ''), d_res.get('vb2', ''), d_res.get('ib', ''))
            if d_key != p_key:
                warnings.append({'code': 'MULTI_BUFFER_DRAW_SKIPPED', 'efmi_cid': efmi_cid, 'draw': d.mesh_name})
                continue
            start = int(d.first)
            count = int(d.count)
            if count <= 0 or count % 3 != 0 or start + count > len(all_indices):
                warnings.append({'code': 'INVALID_DRAW_RANGE', 'efmi_cid': efmi_cid, 'draw': d.mesh_name})
                continue
            chunk_arr = all_indices[start:start + count].astype(idx_dtype)
            selected_chunks.append((count, chunk_arr.tobytes(), pred))

        if not selected_chunks:
            operations_v10[nid] = {'target': nid, 'operation': 'hide'}
            component_rules_v11[nid] = {'target': nid, 'candidates': [{'when': True, 'operation': 'hide'}]}
            hidden_count += 1
            continue

        native_materials = list(native_comp.get('materials') or [])
        native_mat_tex = list(native_comp.get('material_textures') or [])
        native_attrs = list(native_comp.get('attributes') or [[0, 0, 3, 0], [1, 0, 1, 0], [4, 0, 2, 1], [5, 3, 4, 1]])
        bem_attrs = _build_bem_attributes(native_attrs, vb2_out_stride)

        mesh_idx = len(meshes_list)
        streams_obj = [
            {'stride': vb0_stride, 'payload': pool.add(vb0_bytes)},
            {'stride': vb1_stride, 'payload': pool.add(vb1_bytes)},
            {'stride': vb2_out_stride, 'payload': pool.add(vb2_out_bytes)},
        ]

        if composable:
            output_draws: list[dict[str, Any]] = []
            draw_preds: list[Any] = []
            for slot_idx, mat_name in enumerate(native_materials):
                slot_tex_names = native_mat_tex[slot_idx] if slot_idx < len(native_mat_tex) else []
                bound_tex_ids = list(dict.fromkeys(tex_by_name[n] for n in slot_tex_names if n in tex_by_name))
                for count, chunk_bytes, pred in selected_chunks:
                    output_draws.append({
                        'when': pred,
                        'indices': pool.add(chunk_bytes),
                        'count': count,
                        'material_component': nid,
                        'material_slot': slot_idx,
                        'material_name': mat_name,
                        'textures': bound_tex_ids,
                    })
                    draw_preds.append(pred)
            meshes_list.append({
                'vertex_count': vcount,
                'index_size': index_size,
                'streams': streams_obj,
                'attributes': bem_attrs,
                'bones': bem_palette,
                'draws': output_draws,
            })
            active_cond = _disjoin_predicates(draw_preds)
            if active_cond is True:
                component_rules_v11[nid] = {
                    'target': nid,
                    'candidates': [{'when': True, 'operation': 'replace', 'mesh': mesh_idx}],
                }
            else:
                component_rules_v11[nid] = {
                    'target': nid,
                    'candidates': [
                        {'when': active_cond, 'operation': 'replace', 'mesh': mesh_idx},
                        {'when': {'not': active_cond}, 'operation': 'hide'},
                    ],
                }
        else:
            output_ib = bytearray()
            output_draws = []
            for slot_idx, mat_name in enumerate(native_materials):
                slot_tex_names = native_mat_tex[slot_idx] if slot_idx < len(native_mat_tex) else []
                bound_tex_ids = list(dict.fromkeys(tex_by_name[n] for n in slot_tex_names if n in tex_by_name))
                for count, chunk_bytes, _pred in selected_chunks:
                    output_draws.append({
                        'start': len(output_ib) // index_size,
                        'count': count,
                        'material_component': nid,
                        'material_slot': slot_idx,
                        'material_name': mat_name,
                        'textures': bound_tex_ids,
                    })
                    output_ib.extend(chunk_bytes)
            meshes_list.append({
                'vertex_count': vcount,
                'index_count': len(output_ib) // index_size,
                'index_size': index_size,
                'indices': pool.add(bytes(output_ib)),
                'streams': streams_obj,
                'attributes': bem_attrs,
                'bones': bem_palette,
                'draws': output_draws,
            })
            operations_v10[nid] = {'target': nid, 'operation': 'replace', 'mesh': mesh_idx}

        # Attach BEM 1.3 morph channels if this VB0 has packed shape keys
        if enable_morphs and vb0_path.resolve() in shapes_by_vb0:
            for raw_pid, raw_pname, dense in shapes_by_vb0[vb0_path.resolve()]:
                if len(dense) != vcount:
                    continue
                delta_bytes, delta_cnt = encode_sparse_position_deltas(dense)
                if delta_cnt == 0:
                    continue
                pid = sanitize_package_id(raw_pid)
                if pid not in parameters_seen:
                    parameters_seen[pid] = raw_pname
                    parameters_list.append({
                        'id': pid,
                        'name': raw_pname[:256],
                        'min': 0,
                        'max': 100,
                        'neutral': 0,
                        'default': 0,
                        'step': 1,
                    })
                deformations_list.append({
                    'mesh': mesh_idx,
                    'parameter': pid,
                    'frames': [
                        {'value': 0, 'neutral': True},
                        {
                            'value': 100,
                            'payload': pool.add(delta_bytes),
                            'count': delta_cnt,
                            'encoding': 'sparse-position-f32',
                        },
                    ],
                })

        replaced_count += 1

    if replaced_count == 0:
        raise ValueError('NO_REPLACED_COMPONENTS: no convertible components produced geometry for BEM')

    has_morphs = bool(deformations_list)
    if has_morphs:
        minor = 3
        caps = ['composable-options', 'body-parameters', 'mesh-position-deltas', 'native-materials', 'palette-u8', 'indices-u32']
    elif composable and option_groups:
        minor = 1
        caps = ['composable-options', 'native-materials', 'palette-u8', 'indices-u32']
    else:
        minor = 0
        caps = ['fixed-appearances', 'native-materials', 'palette-u8', 'indices-u32']

    display_name = (name or mod_path.name)[:256]
    pkg_id = sanitize_package_id(f"{catalog['character_id']}-{mod_path.name}")
    manifest: dict[str, Any] = {
        'schema': 1,
        'package_id': pkg_id,
        'name': display_name,
        'author': (author or 'Converted by Endfield Studio')[:256],
        'version': '1.0',
        'required_capabilities': caps,
        'target': {
            'character_id': catalog['character_id'],
            'platform': 'windows-x64',
            'profile_id': catalog.get('profile_id', f"{catalog['character_id']}-pc"),
            'revision': catalog.get('revision', ''),
            'snapshot': str((catalog.get('source_snapshot') or {}).get('manifest_version') or ''),
            'world_resource': catalog['world_resource'],
            'ui_resource': catalog['ui_resource'],
            'components': target_components,
        },
        'meshes': meshes_list,
        'textures': textures_list,
    }
    if minor >= 1:
        manifest['option_groups'] = option_groups
        manifest['component_rules'] = component_rules_v11
        if has_morphs:
            manifest['parameters'] = parameters_list
            manifest['mesh_deformations'] = deformations_list
    else:
        manifest['default_appearance_id'] = 'default'
        manifest['appearances'] = [
            {
                'id': 'default',
                'name': 'Default',
                'description': 'Static default appearance converted from EFMI by Endfield Studio.',
                'components': operations_v10,
            }
        ]
    if isinstance(catalog.get('game'), dict):
        manifest['game_baseline'] = dict(catalog['game'])

    _emit_stage('pack', f'Validating and packing BEM 1.{minor} package', 80)
    packer_used = 'python-native'
    converter_exe: Path | None = None
    if prefer_bem_converter:
        try:
            from studio.deps.resolver import DependencyResolver
            res = DependencyResolver(data_root, interactive=False, assume_yes=False, allow_download=False)
            converter_exe, _, _ = res.find_bem_tools(bem_tools_dir)
        except (OSError, ValueError, RuntimeError):
            converter_exe = None

    if converter_exe is not None and converter_exe.is_file():
        with tempfile.TemporaryDirectory(prefix='bem-project-') as td:
            proj_dir = Path(td)
            p_dir = proj_dir / 'payloads'
            p_dir.mkdir(parents=True, exist_ok=True)
            p_files: list[str] = []
            for idx, blob in enumerate(pool.payloads):
                rel = f'payloads/{idx:04d}.bin'
                (proj_dir / rel).write_bytes(blob)
                p_files.append(rel)
            (proj_dir / 'project.json').write_text(
                json.dumps({'manifest': manifest, 'payload_files': p_files}, ensure_ascii=False, indent=2),
                encoding='utf-8',
            )
            out_file.parent.mkdir(parents=True, exist_ok=True)
            cp = subprocess.run(
                [str(converter_exe), 'pack', str(proj_dir), str(out_file)],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=120,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            if cp.returncode == 0 and out_file.is_file():
                packer_used = f'BemConverter ({converter_exe.name})'
            else:
                raise RuntimeError(f'BEM_CONVERTER_VALIDATION_FAILED: {(cp.stdout or "").strip()[-600:]}')
    else:
        write_bem_binary(out_file, manifest, pool.payloads, minor=minor)

    _emit_stage('deploy', 'BEM package created', 100)
    return {
        'ok': True,
        'output': str(out_file),
        'format_version': f'1.{minor}',
        'size_bytes': out_file.stat().st_size,
        'package_id': pkg_id,
        'name': display_name,
        'character_id': catalog['character_id'],
        'character_name': catalog.get('name', ''),
        'replaced_components': replaced_count,
        'hidden_components': hidden_count,
        'skipped_components': len(skipped_components),
        'option_group_count': len(option_groups),
        'parameter_count': len(parameters_list),
        'mesh_count': len(meshes_list),
        'texture_count': len(textures_list),
        'payload_count': len(pool.payloads),
        'packer': packer_used,
        'warnings': warnings,
    }
