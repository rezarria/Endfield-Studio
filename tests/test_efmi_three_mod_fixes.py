"""Unit tests for the three-mod root-cause fixes.

Covers docs/issues-three-mods-root-cause.md:
- 1A: shadow/depth-only pass guards (``rt_width == rt_height``,
  ``*->Format == DXGI_FORMAT_D16_UNORM``) prune shadow-pass draws.
- 1B: native VB0 stride=40 / VB2 stride=32 buffer decoding.
- 2A: cross-namespace ``$\\NS\\var`` assignment tracking so indirect
  ``drawindexedinstanced = $var, ...`` submissions constant-fold.
- 2B: ``ps-t112 = <mask>`` mixed-transparency binds mark the following
  draws TTL with the mask attached.
- 2C: sibling INIs registering a different ``$object_guid`` stay isolated.
- 3A: a fully commented-out ``Callback_Component_DrawCustom`` combined with
  a ``handling = skip`` draw chain hides the component instead of passing
  vanilla geometry through.
"""
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from studio.pipeline.efmi.buffers import load_mesh_buffers
from studio.pipeline.efmi.command_parser import _is_shadow_only_guard
from studio.pipeline.efmi.command_parser import _substitute_draw_vars
from studio.pipeline.efmi.component_scan import discover_component_entrypoints
from studio.pipeline.efmi.model import IniSection
from studio.pipeline.efmi.model import ResourceDef
from studio.pipeline.efmi.parser import _collect_secondary_ini_sections
from studio.pipeline.efmi.parser import _ini_object_guid
from studio.pipeline.efmi.parser import parse_mod


class ShadowGuardTests(unittest.TestCase):
    def test_shadow_guards(self):
        self.assertTrue(_is_shadow_only_guard('o0 === null'))
        self.assertTrue(_is_shadow_only_guard('rt_width == rt_height'))
        self.assertTrue(
            _is_shadow_only_guard('od->Format == DXGI_FORMAT_D16_UNORM')
        )
        self.assertTrue(
            _is_shadow_only_guard(
                '$enabled == 1 && od->Format == DXGI_FORMAT_D16_UNORM'
            )
        )
        self.assertTrue(_is_shadow_only_guard('ps == $RabbitFXShadow'))
        self.assertTrue(
            _is_shadow_only_guard('ps == $\\SomeNS\\ShadowFilter')
        )
        self.assertTrue(
            _is_shadow_only_guard('ps == 4242.5', {'4242.5'})
        )
        self.assertTrue(
            _is_shadow_only_guard(
                'ps == 4242.5 || rt_width == rt_height', {'4242.5'}
            )
        )
        self.assertTrue(
            _is_shadow_only_guard(
                '(ps == 4242.5 || rt_width == rt_height) && $enabled == 1',
                {'4242.5'},
            )
        )

    def test_non_shadow_guards(self):
        self.assertFalse(_is_shadow_only_guard('rt_width != rt_height'))
        self.assertFalse(_is_shadow_only_guard('o0 !== null'))
        # Negated D16 conjuncts assert the *colour* pass (elif composition).
        self.assertFalse(
            _is_shadow_only_guard(
                '!(od->Format == DXGI_FORMAT_D16_UNORM) && '
                'o0->Format == DXGI_FORMAT_R11G11B10_FLOAT'
            )
        )
        self.assertFalse(
            _is_shadow_only_guard(
                'o0->Format == DXGI_FORMAT_R11G11B10_FLOAT'
            )
        )
        self.assertFalse(_is_shadow_only_guard('$swapkey0 == 0'))
        self.assertFalse(_is_shadow_only_guard('ps == 4242.5'))
        self.assertFalse(_is_shadow_only_guard('ps != 4242.5'))
        self.assertFalse(
            _is_shadow_only_guard('ps != 4242.5 && rt_width != rt_height')
        )
        self.assertFalse(
            _is_shadow_only_guard(
                'ps == 4242.5 || $swapkey0 == 1', {'4242.5'}
            )
        )


class CrossNamespaceVariableTests(unittest.TestCase):
    def test_namespaced_assignment_resolves_leaf_tokens(self):
        variables = {'\\NS\\draw_count': 564, '\\NS\\draw_start': 385512}
        out = _substitute_draw_vars(
            'drawindexedinstanced = $draw_count, $instance_count, '
            '$draw_start, $draw_base, $first_instance',
            variables,
            'NS',
        )
        self.assertEqual(
            out,
            'drawindexedinstanced = 564, $instance_count, '
            '385512, $draw_base, $first_instance',
        )

    def test_unique_leaf_suffix_match_without_namespace(self):
        variables = {'\\NS\\draw_count': 564}
        out = _substitute_draw_vars(
            'drawindexed = $draw_count, 0, 0', variables, None
        )
        self.assertEqual(out, 'drawindexed = 564, 0, 0')

    def test_ambiguous_leaf_is_not_substituted(self):
        variables = {'\\A\\v': 1, '\\B\\v': 2}
        out = _substitute_draw_vars('drawindexed = $v, 0, 0', variables, 'C')
        self.assertEqual(out, 'drawindexed = $v, 0, 0')

    def test_namespaced_token_prefers_exact_key(self):
        variables = {'\\NS\\v': 7, 'v': 3}
        out = _substitute_draw_vars(
            'drawindexed = $\\NS\\v, 0, 0', variables, None
        )
        self.assertEqual(out, 'drawindexed = 7, 0, 0')


class Stride32BlendTests(unittest.TestCase):
    def test_stride40_positions_and_stride32_blend(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = struct.pack(
                '<20f',
                1, 2, 3, 0, 1, 0, .5, .5, .5, 1,
                4, 5, 6, 0, 0, 1, .1, .2, .3, -1,
            )
            blend = struct.pack(
                '<4f4I', .6, .3, .1, 0.0, 325, 324, 326, 323
            ) + struct.pack(
                '<4f4I', 1.0, 0, 0, 0, 340, 0, 0, 0
            )
            resources = {}
            for name, stride, fmt, data in [
                ('ib', 2, 'R16_UINT', struct.pack('<3H', 0, 1, 0)),
                ('vb0', 40, None, rows),
                ('vb1', 16, None, struct.pack('<8f', 0, 0, 1, 1, 0, 0, 0, 0)),
                ('vb2', 32, None, blend),
            ]:
                filename = name + '.buf'
                (root / filename).write_bytes(data)
                resources[name] = ResourceDef(name, filename, stride, fmt)
            result = load_mesh_buffers(
                root,
                SimpleNamespace(resources=resources),
                {name: name for name in resources},
            )
            np.testing.assert_array_equal(
                result['positions'], [[1, 2, 3], [4, 5, 6]]
            )
            np.testing.assert_array_equal(
                result['normals'], [[0, 1, 0], [0, 0, 1]]
            )
            np.testing.assert_allclose(
                result['weights'], [[.6, .3, .1, 0], [1, 0, 0, 0]]
            )
            np.testing.assert_array_equal(
                result['blend_indices'], [[325, 324, 326, 323], [340, 0, 0, 0]]
            )
            self.assertEqual(result['blend_indices'].dtype, np.uint16)
            self.assertEqual(result['blend_mode'], 'float32x4+u32index4')


class EmptyCallbackSkipTests(unittest.TestCase):
    def _entry(self, extra_runs):
        return IniSection('TextureOverride_EntryPoint_Component13', lines=[
            'hash = 5639e0f6',
            'match_index_count = 474',
            'if $mod_enabled && DRAW_TYPE == 4',
            r'    $\EFMIv1\component_id = 13',
            r'    $\EFMIv1\skip_skeleton_override = 1',
            r'    CommandList\EFMIv1\Callback_Component_DrawCustom = '
            'ref CommandList_Draw_Component13',
            *[f'    run = {r}' for r in extra_runs],
            'endif',
        ])

    def test_empty_callback_with_skip_initializer_is_hidden(self):
        entry = self._entry(['CommandList_Component_DrawInstances'])
        initializer = IniSection('CommandList_Component_DrawInstances', lines=[
            'handling = skip',
            r'$\EFMIv1\component_count = $component_count',
            r'run = CommandList\EFMIv1\Component_ReadConfig',
        ])
        callback = IniSection('CommandList_Draw_Component13', lines=[
            '; No matching objects found for this component in Blender.',
            ';run = CommandList\\EFMIv1\\OverrideTextures',
            ';drawindexed = INDEX_COUNT, FIRST_INDEX, 0',
        ])
        components, _ = discover_component_entrypoints(
            [entry, initializer, callback]
        )
        self.assertFalse(components[13].texture_only_passthrough)

    def test_empty_callback_without_skip_is_passthrough(self):
        entry = self._entry(['CommandList_Component_DrawInstances'])
        initializer = IniSection('CommandList_Component_DrawInstances', lines=[
            r'run = CommandList\EFMIv1\Component_ReadConfig',
        ])
        callback = IniSection('CommandList_Draw_Component13', lines=[
            ';drawindexed = INDEX_COUNT, FIRST_INDEX, 0',
        ])
        components, _ = discover_component_entrypoints(
            [entry, initializer, callback]
        )
        self.assertTrue(components[13].texture_only_passthrough)


class ObjectGuidIsolationTests(unittest.TestCase):
    def test_foreign_object_ini_is_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = root / 'main.ini'
            primary.write_text(
                '[Constants]\nglobal $object_guid = 245997\n\n'
                '[TextureOverride_EntryPoint_Component0]\n'
                'hash = aaaa\nmatch_index_count = 10\n',
                encoding='utf-8',
            )
            foreign = root / 'other.ini'
            foreign.write_text(
                '[Constants]\nglobal $object_guid = 169596\n\n'
                '[TextureOverride_EntryPoint_Component0]\n'
                'hash = bbbb\nmatch_index_count = 20\n\n'
                '[CommandList_Draw_Component0]\n'
                'drawindexed = 3, 0, 0\n',
                encoding='utf-8',
            )
            helper = root / 'helper.ini'
            helper.write_text(
                'namespace = HelperNS\n\n[Constants]\nglobal $x = 1\n',
                encoding='utf-8',
            )
            from studio.pipeline.efmi.ini_parser import parse_ini

            _pk, primary_sections = parse_ini(primary)
            guid = _ini_object_guid(primary_sections)
            self.assertEqual(guid, 245997)
            secondary = _collect_secondary_ini_sections(root, primary, guid)
            names = [s.name for s in secondary]
            self.assertNotIn('CommandList_Draw_Component0', names)
            self.assertIn('Constants', names)
            # Only the helper's Constants survives.
            self.assertEqual(len(names), 1)

    def test_same_guid_ini_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary = root / 'main.ini'
            primary.write_text(
                '[Constants]\nglobal $object_guid = 7\n',
                encoding='utf-8',
            )
            sibling = root / 'part.ini'
            sibling.write_text(
                '[Constants]\nglobal $object_guid = 7\n\n'
                '[CommandList_Draw_Component0]\n'
                'drawindexed = 3, 0, 0\n',
                encoding='utf-8',
            )
            from studio.pipeline.efmi.ini_parser import parse_ini

            _pk, primary_sections = parse_ini(primary)
            secondary = _collect_secondary_ini_sections(
                root, primary, _ini_object_guid(primary_sections)
            )
            self.assertIn(
                'CommandList_Draw_Component0',
                [s.name for s in secondary],
            )


_PRIMARY_INI = """\
[Constants]
global $object_guid = 111
global $mod_enabled = 1
global $outer = 1
global $enabled = 1

[Key$outer]
key = VK_F8
type = cycle
$outer = 0,1

[TextureOverride_EntryPoint_Component0]
hash = f00dcafe
match_index_count = 40000
if $mod_enabled && DRAW_TYPE == 4
    $\\EFMIv1\\component_id = 0
    CommandList\\EFMIv1\\Callback_Component_DrawCustom = ref CommandList_Draw_Component0
endif

[Resource_Component0_IB]
filename = meshes/c0_ib.buf
[Resource_Component0_VB0]
stride = 16
filename = meshes/c0_vb0.buf
[Resource_Component0_VB1]
filename = meshes/c0_vb1.buf
[Resource_Component0_VB2]
stride = 16
filename = meshes/c0_vb2.buf
[Resource_Component0_Diffuse]
filename = tex/diffuse.dds

[CommandList_Draw_Component0]
ib = ref Resource_Component0_IB
vb0 = ref Resource_Component0_VB0
vb1 = ref Resource_Component0_VB1
vb2 = ref Resource_Component0_VB2
ps-t0 = Resource_Component0_Diffuse
if rt_width == rt_height
    drawindexed = 30000, 1000, 0
    run = CommandList\\NS\\Draw
endif
if rt_width != rt_height
    drawindexed = 30000, 1000, 0
endif
if $outer == 1
    run = CommandList\\NS\\Bind
    $\\NS\\part_id = 1
    $\\NS\\draw_count = 999
    $\\NS\\draw_start = 5000
    $\\NS\\draw_base = 0
    $\\NS\\instance_count = INSTANCE_COUNT
    $\\NS\\first_instance = FIRST_INSTANCE
    run = CommandList\\NS\\Draw
    run = CommandList\\NS\\Restore
endif
"""

_HELPER_INI = """\
namespace = NS

[Constants]
global $enabled = 1
global $grey_opacity_scale = 0.5

[ResourceMask]
filename = res/Mask.dds
[ResourceSavedMask]

[CommandListBind]
ResourceSavedMask = ref ps-t112
$route_active = 1
if $enabled == 1
    ps-t112 = ResourceMask
endif

[CommandListRestore]
if $route_active == 1
    ps-t112 = ref ResourceSavedMask
endif

[CommandListDraw]
if $enabled == 1
    if od->Format == DXGI_FORMAT_D16_UNORM
        run = CommandListDrawWhiteShadow
    elif o0->Format == DXGI_FORMAT_R11G11B10_FLOAT
        run = CommandListSubmit
    else
        run = CommandListSubmit
    endif
else
    run = CommandListSubmit
endif

[CommandListSubmit]
drawindexedinstanced = $draw_count, $instance_count, $draw_start, $draw_base, $first_instance

[CommandListDrawWhiteShadow]
ib = ref Resource_Component0_IB
drawindexed = 564, 200, 0
"""


_HELPER_INI_T118 = """\
namespace = NS

[Constants]
global $enabled = 1

[ResourceMask]
filename = res/Mask.dds
[ResourceSavedMask]
[ResourcePart05Depth]

[CommandListBind]
ResourceSavedMask = ref ps-t118
$route_active = 1
if $enabled == 1
    ps-t118 = ResourceMask
endif

[CommandListRestore]
if $route_active == 1
    ps-t118 = ref ResourceSavedMask
endif

[CommandListDraw]
if $enabled == 1
    if $part_id == 5
        ps-t117 = ref ResourcePart05Depth
    endif
    run = CommandListSubmit
else
    run = CommandListSubmit
endif

[CommandListSubmit]
drawindexed = $draw_count, $draw_start, $draw_base
"""


class MixedTransparencyPipelineTests(unittest.TestCase):
    def _build_mod(self, tmp: str) -> Path:
        root = Path(tmp)
        (root / 'main.ini').write_text(_PRIMARY_INI, encoding='utf-8')
        (root / 'helper.ini').write_text(_HELPER_INI, encoding='utf-8')
        return root

    def test_shadow_and_screen_passes_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            parsed = parse_mod(self._build_mod(tmp))
            comp = parsed.components[0]
            direct = [
                d for d in comp.draws if (d.first, d.count) == (1000, 30000)
            ]
            # Only the ``rt_width != rt_height`` (colour pass) copy survives.
            self.assertEqual(len(direct), 1)
            self.assertEqual(list(direct[0].conditions), [])
            # The white-shadow helper draw is never emitted.
            self.assertFalse(
                any(d.first == 200 and d.count == 564 for d in comp.draws)
            )

    def test_indirect_submit_with_mask(self):
        with tempfile.TemporaryDirectory() as tmp:
            parsed = parse_mod(self._build_mod(tmp))
            comp = parsed.components[0]
            submitted = [
                d for d in comp.draws if (d.first, d.count) == (5000, 999)
            ]
            # Exactly one deduplicated submit (elif/else submit arms and the
            # !$enabled arm collapse/fold away).
            self.assertEqual(len(submitted), 1)
            draw = submitted[0]
            self.assertTrue(draw.ttl)
            self.assertEqual(draw.ttl_mask_channel, 0)
            self.assertAlmostEqual(float(draw.ttl_alpha), 0.5)
            self.assertEqual(draw.texture_refs.get('Mask'), 'ResourceMask')
            self.assertIn('$outer == 1', list(draw.conditions))

    def test_unsaved_high_slot_does_not_mark_an_opaque_draw_as_transparent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ini = _PRIMARY_INI.replace(
                'if rt_width != rt_height',
                'run = CommandListEffectData\nif rt_width != rt_height',
            )
            ini += (
                '\n[CommandListEffectData]\nps-t108 = ResourceEffectData\n'
                '[ResourceEffectData]\nfilename = res/effect.dds\n'
            )
            (root / 'main.ini').write_text(ini, encoding='utf-8')
            (root / 'helper.ini').write_text(_HELPER_INI, encoding='utf-8')
            draws = parse_mod(root).components[0].draws
            opaque = next(draw for draw in draws if draw.first == 1000)
            self.assertFalse(opaque.ttl)
            self.assertNotIn('Mask', opaque.texture_refs)

    def test_t118_mask_survives_depth_peel_reference(self):
        # ArdeliaMixed-style capture: mask binds to ``ps-t118`` while the Draw
        # helper internally feeds ``ps-t117 = ref ResourcePart05Depth``. The
        # depth-peel reference must neither clear the pending mask nor be
        # mistaken for a restore.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'main.ini').write_text(_PRIMARY_INI, encoding='utf-8')
            (root / 'helper.ini').write_text(_HELPER_INI_T118, encoding='utf-8')
            parsed = parse_mod(root)
            comp = parsed.components[0]
            submitted = [
                d for d in comp.draws if (d.first, d.count) == (5000, 999)
            ]
            self.assertEqual(len(submitted), 1)
            draw = submitted[0]
            self.assertTrue(draw.ttl)
            self.assertEqual(draw.texture_refs.get('Mask'), 'ResourceMask')


if __name__ == '__main__':
    unittest.main()
