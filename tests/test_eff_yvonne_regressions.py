"""Regression tests for Yvonne EFMI -> EFF conversion fixes.

Covers:
- Midnight Serenade: RabbitFX texture-routing helpers invoked inside an
  external draw callback must populate draw textures and texture-switch arms.
- Summer NSFW: inferred shadow-pass branches (``ps == <shadow filter> ||
  rt_width == rt_height``) must not leak shadow draws into the colour-pass
  mesh list.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from studio.pipeline.efmi.command_parser import _is_shadow_only_guard, infer_shadow_ps_tokens
from studio.pipeline.efmi.model import IniSection
from studio.pipeline.efmi.parser import parse_mod


def _write(root: Path, ini: str, files: dict[str, bytes] | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / 'mod.ini').write_text(ini, encoding='utf-8')
    for rel, data in (files or {}).items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


class YvonneEffParserRegressionTests(unittest.TestCase):
    def test_rabbitfx_texture_helper_inside_draw_callback(self):
        ini = r"""
[Constants]
global $required_efmi_version = 1.46
global $object_guid = 200
global $component_count = 1
global $bones_count = 1
global $max_instance_count = 1
global persist $swapkey0 = 0
global persist $s6 = 0

[KeySwap_0]
key = 1
type = cycle
$swapkey0 = 0,1

[KeyColor]
key = 2
type = cycle
$s6 = 0,1,2

[TextureOverride_EntryPoint_Component0]
hash = 22222222
match_index_count = 30
handling = skip
CommandList\EFMIv1\Callback_Component_DrawCustom = ref CommandList_Draw_Component0

[CommandList_Draw_Component0]
ib = ref Resource_IB
vb0 = ref Resource_VB0
vb1 = ref Resource_VB1
vb2 = ref Resource_VB2
run = CommandListAppearance0

[CommandListAppearance0]
if $swapkey0 == 1
    run = CommandList_SetTextures_Component0
    drawindexed = 30, 0, 0
endif

[CommandList_SetTextures_Component0]
if ps != 7777.5
    if $s6 == 0
        Resource\RabbitFX\Diffuse = ref Resource_D0
    elif $s6 == 1
        Resource\RabbitFX\Diffuse = ref Resource_D1
    else
        Resource\RabbitFX\Diffuse = ref Resource_D2
    endif
    Resource\RabbitFX\NormalMap = ref Resource_N0
    run = CommandList\RabbitFX\SetTextures
endif

[Resource_IB]
filename = ib.buf
[Resource_VB0]
filename = vb0.buf
[Resource_VB1]
filename = vb1.buf
[Resource_VB2]
filename = vb2.buf
[Resource_D0]
filename = d0.dds
[Resource_D1]
filename = d1.dds
[Resource_D2]
filename = d2.dds
[Resource_N0]
filename = n0.dds
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root,
                ini,
                {
                    name: b'DDS '
                    for name in (
                        'ib.buf',
                        'vb0.buf',
                        'vb1.buf',
                        'vb2.buf',
                        'd0.dds',
                        'd1.dds',
                        'd2.dds',
                        'n0.dds',
                    )
                },
            )
            parsed = parse_mod(root)

        draws = parsed.components[0].draws
        self.assertEqual(len(draws), 1)
        draw = draws[0]
        self.assertEqual(draw.conditions, ['$swapkey0 == 1'])
        self.assertEqual(draw.texture_refs.get('Diffuse'), 'Resource_D0')
        self.assertEqual(draw.texture_refs.get('NormalMap'), 'Resource_N0')
        diffuse_arms = {
            arm.get('Diffuse')
            for arm in draw.color_bindings.values()
            if arm.get('Diffuse')
        }
        self.assertEqual(
            diffuse_arms,
            {'Resource_D1', 'Resource_D2'},
        )

    def test_shadow_branch_with_inferred_or_guard_is_pruned(self):
        ini = r"""
[Constants]
global $required_efmi_version = 1.46
global $object_guid = 201
global $component_count = 1
global $bones_count = 1
global $max_instance_count = 1
global persist $swapkey0 = 0
global persist $swapkey1 = 0

[KeySwap_0]
key = 1
type = cycle
$swapkey0 = 0,1

[KeySwap_1]
key = 2
type = cycle
$swapkey1 = 0,1

[TextureOverride_EntryPoint_Component0]
hash = 33333333
match_index_count = 90
handling = skip
CommandList\EFMIv1\Callback_Component_DrawCustom = ref CommandList_Draw_Component0

[CommandList_Draw_Component0]
ib = ref Resource_IB
vb0 = ref Resource_VB0
vb1 = ref Resource_VB1
vb2 = ref Resource_VB2
drawindexed = 30, 0, 0

if ps == 9876.5 || rt_width == rt_height
    vb0 = ref Resource_VB0_Shadow
    if $swapkey0 == 1
        drawindexed = 60, 30, 0
    endif
    vb0 = ref Resource_VB0
endif

if ps != 9876.5 && rt_width != rt_height
    if $swapkey1 == 1
        drawindexed = 90, 90, 0
    endif
endif

[Resource_IB]
filename = ib.buf
[Resource_VB0]
filename = vb0.buf
[Resource_VB1]
filename = vb1.buf
[Resource_VB2]
filename = vb2.buf
[Resource_VB0_Shadow]
filename = vb0_shadow.buf
 """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root,
                ini,
                {
                    name: b''
                    for name in (
                        'ib.buf',
                        'vb0.buf',
                        'vb1.buf',
                        'vb2.buf',
                        'vb0_shadow.buf',
                    )
                },
            )
            parsed = parse_mod(root)

        draws = parsed.components[0].draws
        self.assertEqual(
            [(draw.first, draw.count) for draw in draws],
            [(0, 30), (90, 90)],
        )
        self.assertEqual(draws[1].conditions, ['$swapkey1 == 1'])

    def test_shadow_filter_inference_is_generic(self):
        sections = [
            IniSection('ShaderRegexShadow', lines=['filter_index = 2468.5']),
            IniSection('Constants', lines=['global $CustomShadowPS = 1357.9']),
            IniSection(
                'CommandList_ShadowBranch',
                lines=[
                    'if ps == 4321.5 || rt_width == rt_height',
                    '    vb0 = ref Resource_Position_Shadow',
                    'endif',
                ],
            ),
        ]
        tokens = infer_shadow_ps_tokens(sections, {})
        self.assertEqual(tokens, {'2468.5', '1357.9', '4321.5'})
        self.assertFalse(_is_shadow_only_guard('ps == 4321.5'))
        self.assertTrue(_is_shadow_only_guard('ps == 4321.5', tokens))
        self.assertTrue(
            _is_shadow_only_guard(
                'ps == 4321.5 || rt_width == rt_height', tokens
            )
        )


if __name__ == '__main__':
    unittest.main()
