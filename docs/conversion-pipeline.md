# EFMI/XXMI → EFF Format 3 当前转换流程

本文只记录当前已验证、仍在使用的流程。旧 prototype、错误 physics 包和中间实验不再作为事实来源。

## 1. 输入

每个角色或武器目标需要：

- EFMI/XXMI mod 目录：INI、`Buffers/`、`Textures/`（或经 `studio/core/mod_library/drop.py` 从 `.7z`/`.zip`/`.rar` 及多子包共享 `namespace` 归档安全解包后的暂存目录）；
- 官方 EFF 源包：`inputs/eff-character-sources/<stem>.eff`（涵盖全部 37+ 可操作角色、特殊/首领目标如 `zhuangfangyi_ult`/`si_boss` 及全部 **87 把官方武器 `wpn_*`**；通过 `studio/core/official_sources.py` 与 3D 查看器共用同一份解包底座，自动兼容并复用旧版 `work/viewer-official/<hash>/`；`studio/ecosystems/eff/source_gen.py::generate_eff_source` 通过 `index/.last-verified.json` 按 `Endfield.exe` 与 `endfield_assets.eidx` 指纹 24 小时 TTL 跳过重复索引扫描，Windows 下优先走进程内 `endfield_exporter`；官方贴图 CRC32C 哈希结果缓存于 `source/.texture-hashes.json`）；
- 目标自动识别优先查内置静态指纹表 `config/character_fingerprints.json`（覆盖角色与全部 87 把武器的 IB 哈希 + LOD0 `match_index_count`）与本地已解包官方源，兜底采用词边界 + 去空格规范化别名匹配；
- 转换带 `--install` 且未显式指定 `--out` 时，导出结果直接移入目标模组库而不在 `outputs/exports/` 保留双份副本；
- 已安装 EFF Blender addon。

当前样例：

- 梨诺：`inputs/efmi-mods/梨诺-*` + `chr_0035_梨诺_postmodel.eff`
- 庄方宜：`inputs/efmi-mods/zhuangfangyi-summer-1.1` + `chr_0030_zhuangfy_postmodel.eff`

## 2. INI 语义

`studio/pipeline/efmi/parser.py` 解析角色 INI。关键事实：

- Component 可有多条 `drawindexed count,first,instance`；
- `match_index_count` 是官方 mesh 匹配特征，不是该 Component 全部 draw 的总 index 数；
- `global $draw_* = 1` 只是初值，默认可见性必须由 `CommandListProcessToggles` 等命令重新计算；
- 嵌套/外部 CommandList 也要展开，否则会漏 draw；外部 draw 继承调用点的 Component、buffer 和 texture state；
- 跨 ini 的 namespace 引用（`run = CommandList\<namespace>\<Rest>`，KatTheDev/KatModular 框架的全部 draw 都走这个间接层）按 `CommandList<Rest>` 归一化解析；entry point 发现在全量 section（主 INI + 次级 INI）上进行，run 间接层无 drawindexed 时递归内联解析至 3 层（2026-11-29 修复，Fangyi 样本 1 draw→45 draw）；
- vb0/vb3 绑定到无 filename 的运行时 RW 缓冲（`Pool_*` shape key 池、KatTheDev `*_Morphed` compute 输出，含跨 namespace 引用形式）时回退组件基础 VB0——RW 缓冲由 compute 初始化为基础拷贝，bind pose 正确；
- 3dmigoto 会加载 mod 目录树里全部 `*.ini`，主 INI 的 `run =` 目标、`Resource` 定义、`[Key*]`/`Constants` 可能在兄弟 ini（如 `Main/Main.ini`、`Resources.ini`、`UI_*.ini`）；解析器合并全部 ini 的 section（主 INI 同名优先，组件入口发现在全量 section 上进行），兄弟 ini 里的 `filename =` 相对其自身目录解析；
- 同一 Component 内可以在两条 draw 之间重新绑定 buffer/texture，解析和重建必须按 draw 使用 snapshot；材质分支合并（`studio/pipeline/efmi/material_setters.py`）会对合取式去重并剪枝 `G && !G` 矛盾分支，防止多段 `CommandListSuperSet`/`SuperRestore` 引发指数级 draw 爆炸；
- 对象系统 EFMI 常用 `CommandList450 = ref CommandListNNN` + callback 间接分发。绑定 `ib/vb*` 的中间 CommandList 即使自身没有 `drawindexed`，也必须作为 draw root 回放，并把 buffer、贴图和整数变量状态传入最终 `CustomShader`/绘制 helper；否则会出现 Component 有 draw 但完全没有几何资源的断链；
- 分支内的整数 draw range 变量（如 `$v954/$v955`）按分支作用域捕获，不能跨 sibling arm 泄漏；对象系统 `CustomShaderP1..Pn` 只是同一视觉 draw 的 pass 实现 fan-out，若普通 fallback 绘制同一 IB range/材质，转换时折叠为一个 mesh。`ps ==`、`vs ==`、`ps/vs->cb_size` 这类纯 shader 变体在几何与材质相同的时候也会迭代折叠并剥离开工写出的 shader guard，避免同一三角形在 EFF 中并行重复导出；
- 阴影/颜色 pass 守卫按语义剪枝：`o0 === null`、`rt_width == rt_height`、`*->Format == DXGI_FORMAT_D16_UNORM` 以及 `ps == <shadow filter>`（filter token 必须由 Mod 自身证据判定：shadow 命名变量、含 `shadow` 的 ShaderRegex/ShaderOverride `filter_index`、shadow 命名全局常量值，或分支内绑定 `*Shadow*` 顶点缓冲；不硬编码具体数字）按 shadow-only 处理；合取 `&&` 任一 shadow 即可，析取 `||` 必须全部分支均为 shadow；`ps != <shadow filter> && rt_width != rt_height` 颜色 pass 保留并只剥离 pass 条件，避免 shadow draw（含 `Position_Shadow`）泄漏到主通道与 body/lower 网格重叠；
- `drawindexed=0` 是空绘制，`count<=3` 在角色样例中是隐藏原组件的退化占位；
- 被 EFMI 拦截但没有重绘的 Component 应输出 `handling=skip`，不能凭空保留官方 mesh；
- `[Key*]` section 中 simple `$var == N` 替代变体可通过 `--efmi-switches` 导出为 EFF key switch；不再只支持变量名 `$swapkey*`，三状态 key 的空状态表示隐藏部件。

## 3. Buffer 和几何重建

已验证：

- IB 可为 `R32_UINT` 或 `R16_UINT`，必须按 resource format 解码；
- `vb0/vb1/vb2` stream 长度可以不同；重建按每条 draw 实际引用的最大 index 校验最短 stream，不能简单要求所有 stream 等长（Si_Ink_Mist Component14 的短袖 UV stream 是合法输入）；
- 每条 draw 从 `ib[first:first+count]` 提取 compact vertex set；
- EFMI buffer 的 position/normal 已是游戏 Unity 左手系；导入 Blender 时必须做 X 镜像，导出后才会和官方 `.mesh` 对齐；
- UV 需要按 Blender/EFF 方向翻转 `v = 1 - v`；
- Blender 5.2 已移除 `mesh.create_normals_split()`；custom normals 必须用 `mesh.normals_split_custom_set_from_vertices()` 写入；
- 当 VB0 包含打包切线帧（bit 30 标记）时，`studio/pipeline/efmi/buffers.py::sanitize_authored_tangents` 先对每顶点 `SourceNormal` 与 `Tangent` 做 Gram-Schmidt 正交归一化（平行退化切线清零由上游按 UV0 重算），`reconstruct.py` 写入 `Tangent`/`TangentSign`/`SourceNormal` 后立即记录与 `EFF_Blender` 完全同布局（`<I3f` zlib CRC32）的 `eiem_normal_baseline_crc`（`transfer_author_channels` 迁移官方帧后同步更新），使上游 `write_mesh` 命中 `preserve_normals=True` 并无损保留原始八面体法线与切线，避免 Blender `corner_normals` 重编码/细长三角缩放触发 `pack_frames` 精度超限（`tangent_error > 0.015`）；
- `studio/pipeline/blender/reconstruct.py` 会在重建阶段自动清洗退化法线、剔除零面积 3D 退化三角形、并对零面积塌陷 UV0 三角形做极小偏移，防止上游 `EFF_Blender` 切线/法线校验崩溃；`studio/pipeline/blender/export/transfer.py::repair_degenerate_triangles` 再在导出前兜底——对仍残留的退化 UV0 三角形按 loop 做 1e-4 UV 偏移、对零面积 3D 三角形做 1e-5 顶点偏移后调用 `mesh.update()`（若未改动法线且存在 `SourceNormal`，同步刷新 `eiem_normal_baseline_crc` 保持无损法线路径）。

如果 custom normals 写入失败，Blender 会退化为面法线/自动法线，EFF exporter 会把三角形 corner 全部拆成独立顶点，游戏里表现为硬边、低模四边形。庄方宜脸部修复前导出约 11538 顶点，修复后约 2263 顶点。

## 4. merged skeleton 和 bone_sources

关键事实：

- EFMI merged skeleton 是全局槽位表；
- `BLENDINDICES` 已是 merged-skeleton 全局 slot，不应再按 Component offset 二次偏移；
- 骨骼路径可能重名，vertex group 必须保留 slot 元数据；
- 一个顶点组只能使用该 slot 所属 Component 的官方 mesh donor；
- 上游 EFF exporter 默认会合并共享骨架上的所有 donor，`studio/pipeline/blender/export/entry.py` 已按对象 scope catalog 并清理 skin cache。

缺少这组修正时，离线 rest pose 可能正常，但游戏内姿态变化会出现放射状拉丝、手腿扭曲和脸部错位。

## 5. 材质和贴图

`--efmi-materials` 启用当前材质链路：

- 贴图哈希与未修改转储过滤（`studio/pipeline/efmi/texture_hash.py` + `postprocess.py`）：官方贴图哈希缓存（`.texture-hashes.json` `version=2`）同时索引 `mip 0 / 1 / 2`（尺寸 ≥ 64×64），兼容作者在 Unity 中/低贴图画质下转储并编辑的 `t=<hash>` 贴图；`is_unmodified_texture_dump()` 校验 `[TextureOverride_Texture*]` 指向的 DDS mip-0 字节是否自哈希回 `t=<hash>`，对 100% 未修改的原版转储在静态解析与回退采集阶段直接跳过，避免冗余打包、低分辨率 mip 覆盖官方高模贴图以及误分类；
- 贴图语义分类（`studio/pipeline/efmi/texture_heuristics.py` + `texture_pixels.py`）分三层：①官方后缀体系优先——`_D→Diffuse`、`_N/_HN→NormalMap`、`_P→LightMap`、`_E→Emissive`、`_RD→DiffRamp`、`_RS→SpecRamp`、`_ST→OutlineMask`、`cm_M→SDFMask`、`hl_M→Highlight`、`sw_M→HairBrowMask`、`*_lut*_D→ShadowLut`、`_MRO→MRO`，裸 `_M` 模糊不落定论（对 995 个官方 `.mat` 的 1011 张去重贴图验证，名字层精确率 92.7%，其余主要是官方命名噪声与 `_M` 模糊类）；②linear 容器（`BC7_UNORM`/dxgi 98/bc7-linear 文件名）内用移植自 nahida-desktop 的像素裁决——ramp 形状（宽≥64、高≤8、alpha 左暗右亮）→`DiffRamp`，法线圆盘投票（≥85% 采样落在单位圆盘、平均半径≤0.5）→`NormalMap`，近纯灰（≥98% 像素通道极差≤8）→`Mask`，其余→`LightMap`；像素投票只在 linear 容器内有效，sRGB diffuse 在同样投票下噪声太大（官方 `_D` 语料上 40% 假阳性），不能当无条件分类器；③sRGB 容器走 `_classify_srgb_dds` 的 diffuse/emission/高透明表情 decal（`EmotionMap` 路由至 `_EmotionMap` 且按目标材质槽位存在性过滤；未命中的多组件高透明 `t=` 贴图归类 `DecalOverlay` 跳过）裁决。验证脚本：`scripts/research/validate_texture_classifier.py`（名字层）、`tests/test_texture_pixels.py`（像素层，用官方 PNG 语料）；
- 加叠 `CustomShader*` 重复绘制去重（`studio/pipeline/efmi/command_parser.py`）：任意 `blend = ADD <src> ONE`（如 `ADD ONE ONE`、`ADD SRC_ALPHA ONE`）的 `CustomShader*` 若与已有 base draw 共享完全相同的 `(ib, first, count)`，有新增 `Emissive` 贴图则折叠到 base draw，纯程序化加叠 pass（无新贴图）直接丢弃，防止导出双层共面实体网格引发 z-fighting；
- 兄弟 `LOD*.ini` 提供的是官方 LOD 的独立简化替换路径；若其与主 INI 声明同一 Component，转换器优先主 INI 的 LOD0 draw，避免把 LOD1/LOD2 同一几何作为并行 mesh 重复导出；
- 每个 draw 的 polygon `material_index` 使用命中的官方 submesh/material slot，不能统一写 0；
- `Diffuse → _BaseMap`；仅有 `texture_scale/offset` 元数据不足以证明可导出贴图槽——若材质完全没有任何真实 `eiem_texture.*` 绑定，上游 authoring 没有可复用的贴图模板，应跳过该 override 而不是让整次导出硬失败（Endministrator Chromium 的 hairshadow 即为此类）；
- 非绘制 helper 中直接绑定最终资源的高槽位 `ps-t70/71/72` 会按资源语义进入同一材质链路，save/restore 包装只恢复状态、不会在 draw 前错误清空绑定；
- 外部 draw callback 内通过 `run = CommandList_SetTextures_ComponentN` 调用的无 draw RabbitFX 贴图路由 helper 在回放时求值：基础 `Resource\RabbitFX\Diffuse/NormalMap/LightMap` 写入后续 draw，`$s6/$s7` 等 `if/elif/else` 贴图臂写入 `color_bindings`，导出为对应材质与开关变体；
- `NormalMap → _BumpMap`；donor 无 `_BumpMap` 但有 `_SplitNormalMap` 时使用后者；两者都没有则跳过 normal override 并写 warning；
- `LightMap → _MetallicGlossMap`，这是当前近似；
- EFMI DDS 直接传给上游 exporter，干净的 RGBA8/BC5/BC7 DDS 会字节级 passthrough；若源 Mod 包含 `EFF_Blender` 不接受的 BC1/BC3 (DXT1/DXT5) 等格式，导出前会自动经 `texconv.exe` 转码为 `BC7_UNORM_SRGB`（`_BaseMap`）或 `BC7_UNORM`（法线/光照图）；
- 导出前会自动过滤未命中当前角色 slot map 的冗余/旧版 Component（仅在全部组件均未命中时报错），并清理共享骨架中不存在的越界/未映射 `vg_*` 顶点组；若过滤后 `bound+hidden_targets` 为空（如 chen_to_enterprise151 这类组件全部未映射或全部判定为未修改），导出阶段直接报 `no exportable EFMI objects` 明确错误，而不是把空对象列表交给上游 exporter 抛 `请选择要导出的 EFF Mesh 或特效`。
- Unity renderer 的材质数可以多于 Mesh submesh 数；多出的材质会重复绘制**最后一个 submesh**（官方头发 `hair_01 + hairt_01`、眼影双层、部分 VFX/depth-only pass 都是这个结构，当前官方角色样本中这类 LOD0 mesh 均为单 submesh）。EFF Format 3 替换 renderer 时每个 Part 只能保留一个材质槽，因此导出器会把这些额外 pass 展开为同一 EFMI draw 的独立 Part，并保留对应 `material_slot` / `material_scope` / `material_binding`；这不是头发特判，未修改状态也会整组保留或整组跳过。
- `_DrawUnderBrow` 必须保持官方材质语义，不能再作为变通项关闭。`_HairBrowMask` 是按官方头发 UV 制作的**可见性遮罩**而非普通细节贴图：替换几何的 UV/拓扑与官方高覆盖率匹配、或 Mod 显式提供 `_HairBrowMask` 时继续沿用；否则继承官方遮罩会把无关 texel 误判为眉额区域并剔掉头发，此时仅把 `_HairBrowMaskThreshold` 中性化为 `0`。因此“查看器头发正常”不能作为验收标准——当前查看器没有完整复刻 stencil/遮罩/多 pass 的游戏端语义。
- 没有自定义贴图的 Component 不强行克隆材质，继续继承官方 target material。

## 6. EFMITTL 透明布料

庄方宜 `.005/.007` 已确认使用 diffuse alpha 作为 opacity mask：`mask_channel=3`，全局 alpha=1。原效果不是“空气”，而是明亮半透明薄纱。

已验证的正确近似：

1. 不拿不透明布料材质手改透明状态；
2. 用 `--ttl-material-token <official_mesh_token>` 指定游戏内现成透明 mesh/material 作为 donor；
3. 庄方宜使用 `S_actor_zhuangfy_cloth_02_lod0`，因此 TTL draw 克隆 `M_actor_zhuangfy_cloth_02`；
4. 再覆盖 EFMI diffuse/normal/lightmap；
5. 多层透明网格必须分渲染队列，否则会互相溶解/发灰。

`M_actor_zhuangfy_cloth_02` 相比不透明 `cloth_01` 不只是 BlendMode 不同，还包含 `_Specular=0`、`_ZTest=4`、`_MVSrcBlend=3/_MVDstBlend=6` 等隐藏差异。v6e 实机已确认该路线有效。

当前队列规则：

- TTL draw 按 `(component, draw first, draw count)` 排序；
- 第 1 层：`render_queue=3001`、`_characterRenderQueue=2001`；
- 第 2 层：`render_queue=3002`、`_characterRenderQueue=2002`；
- 庄方宜 `.005` 上衣为第 1 层，`.007` 裙摆为第 2 层。

EFMITTL 原本还会按正/背面分层捕获并排序；当前 EFF 单 pass 材质不能完全复现这一行为，但 v6e 已达到当前可接受效果。

### 6.1 上游 TTL 库的真实机制（0.5.7 源码分析）

参考材料已归档：`reference/upstream/EFMITTL/`（`translucency.ini` 全量实现 + `shaders/*.hlsl` 源码；上游只经 GameBanana 附件分发，无公开 git 仓库）。TTL 不是简单的"透明材质替换"，而是一套独立的 OIT 近似渲染管线：

- **分层捕获**：每个 TTL draw 的 forward lit pass 被捕获到独立层（最多 4 层，第 5 个起共享末层、最近表面赢）；每层分 front/back 双面两个集合，各持 RGBA16F 颜色目标（游戏 shader 画的光照后颜色 RGB + opacity 写入 A）与 reversed-Z 深度目标。
- **不透明度写入**：第二个 draw 复用游戏 lit pass 的 vertex shader + 自定义 `alpha.hlsl`（depth EQUAL），把 `saturate(alpha × mask(uv))` 只写到该部件为该层最近表面的像素；mask 支持 `mask_channel`（0 R/1 G/2 B/3 A）与 `mask_invert`。
- **逐像素排序合成**：全屏 composite pass 读全部层表面（至多 8 个/像素），剔除被场景遮挡的，其余**按深度从远到近排序**后 alpha-over 混合：`blended = alpha×lit_rgb + (1-alpha)×blended`，输出 `(blended, through)`、blend state `(ONE, SRC_ALPHA)` 叠到场景色上。
- **阴影**：dithered 按 opacity 衰减（与游戏自身 dither 阴影同噪声模式）；`alpha=0` 连阴影也不画。
- **其它 pass 行为**：depth prepass/G-buffer 跳过（让背景正常受光）；outline 跳过（透明部件无描边）；`alpha>=1` 时完全等同原绘制（含描边、阴影、G-buffer）。
- **fallback**：游戏 shader hook 失效时回退为不透明原绘制而非消失。
- 0.5.x 另有 **glow 发光模块**（`$brightness`/`$h/$s/$v`/`$glow_mode` 等输入），本地语料暂无 mod 使用。

### 6.2 混合数学与游戏透明材质族的对应

对 `inputs/eff-character-sources` 19 个角色包 440 个官方 `.mat` 的实测统计，游戏内半透明是多**种**不同实现而非一种：

| 实现形式 | 代表 | 关键参数 |
|---|---|---|
| 预乘 alpha 透明布料 | liino/zhuangfy `cloth_04` | `Surface=1 BlendMode=4 SrcBlend=1(One)/Dst=10 AlphaPremultiply=1 ZWrite=1 ZTest=4 MVSrc=3/MVDst=6` |
| 标准 alpha 透明布料 | endminf `cloth_02` 等 22 个 | `Surface=1 BlendMode=0 SrcBlend=5(SrcAlpha)/Dst=10 ZWrite=0` 双面 |
| 毛发第二遍透明 pass | `hairt_01` 18 个 | 双材质渲染同一 submesh，`Surface=1 ZWrite=1 ZTest=2 Cull=2` |
| AlphaTest 镂空裁剪 | liino `cloth_01` 等 47 个 | `Surface=0 EnableAlphaTest=1`——像素裁剪而非混合 |
| Multiply 阴影叠加层 | `eyeshadow/hairshadow` 51 个 | `_UseGrayAsAlpha` + Multiply |
| 特效混合 | vfx 47 个 | `Surface=1 BlendMode=1` |
| 丝袜专用 shader 分支 | `_SilkStockings=1` | 独立着色路径 |

关键数学结论：TTL composite 的 `alpha×rgb + (1-alpha)×dst` 是**光照后**标准 alpha-over——与"标准 alpha 族"（SrcAlpha/OneMinusSrcAlpha）完全同构；而预乘族 `One/OneMinusSrcAlpha + _AlphaPremultiply=1` 由 shader 内部先执行 `RGB×alpha` 再混合，最终数学 `(RGB×a)+(1-a)×dst` **与标准族等价**。因此两族作为 TTL donor 在混合数学上都正确，差异只在 ZWrite/ZTest/Cull/排序等周边状态；`BlendMode=4` 并非混合方式标记（不透明镂空布料也是 4），更可能是角色布料 shader 变体选择。这也解释了 v6e 用预乘族 donor 实机有效的原因。

### 6.3 当前转换链的映射现状与已知缺口

已实现（与 TTL 数学同构的部分）：

- `$\EFMITTL\alpha`/`count`/`first`/`mask_channel` 解析，float cycle switch 驱动时按状态烘焙变体；
- `bake_ttl_diffuse`：RGB 保留、`saturate(alpha×mask)` 写入 straight alpha——与 `opacity.hlsli` 的 `ttl_opacity()` 一致；
- donor 克隆优先 `_SurfaceType=1`+`_BlendMode=4` 透明布料族，无 donor 时硬编码 `_SrcBlend=5/_DstBlend=10` 标准 alpha 近似；
- 多层按 draw 顺序分 `render_queue`/`_characterRenderQueue` 静态分层。

**已知缺口（均未实现，按优先级）**：

1. **`$\EFMITTL\mask_invert` 从未被解析**——`entry.py` 读取 `efmi_ttl_mask_invert`（默认 False），但 `command_parser.py` 没有对应解析代码；使用 invert mask 的 mod 烘焙方向会完全反转（透明↔不透明互换）。修法需沿 `pending_ttl_mask_channel` 的链路补一个并行 pending 变量（涉及 collect/replay 两函数与 if/elif/else 分支的 `saved_ttl`/`default_ttl` 五元组共 8+ 处打包点）。本地语料 2 个 TTL mod 均未使用 invert，故暂未实施。
2. **`alpha>=1` 无 mask 的边界语义**：TTL 此时是"原样不透明绘制"（含描边、实体阴影、G-buffer），当前链无条件套透明材质——会丢描边（`_EnableOutline=0`）、改排序、阴影变稀。修法：`resolved_ttl_alpha >= 1` 且无 mask 且无 float-switch 驱动时跳过 TTL 透明路径。有 mask 时即使 alpha=1 也必须走透明（mask 逐像素决定）。
3. **glow 发光模块未解析**：`$\EFMITTL\brightness/hsv/glow_mode` 等输入被完全忽略，可做 Emissive 近似。
4. **原理性天花板（EFF Format 3 限制）**：逐像素深度排序的多层 OIT 合成、正/背面分别捕获、dithered 阴影衰减均不可复刻；多层静态 render_queue 分层在穿插视角必然错序。

**donor 继承路径的通用局限**（不限 TTL）：替换部件的材质透明形式完全继承官方 donor，转换器不解析作者的透明意图。作者在官方不透明部件（如 AlphaTest 族 `cloth_01`）上用贴图 alpha 做半透明时，克隆产物仍是裁剪而非混合——目前无检测 warning。

## 7. 运行时换装、UI 开关解析、预览图与游戏内切换器

`--efmi-switches` 会同时解析两类换装控制：

1. **传统 `[Key*]` 按键开关**：从 EFMI INI 的 `[KeySwap_*]` / `[Key*]` 读取 key/type/values，创建 EFF switch collection，并把同一 Replacement 下不同状态的 mesh 写成多个 Part（空 state collection 也会保留）。
2. **UI 驱动部件开关（无 `[Key*]` section）**：针对大量使用自定义屏幕菜单/轮盘 UI 切换部件的 Mod（例如 `$\gujun\qiuli\gui\ui_show_*`、`$zfgui_show_*`、`$draw_component_*_<part>`、以及 `[CommandListProcessToggles]` 中的单变量与复合 `&&`/`||`/`!=` 别名），`studio/pipeline/efmi/parser.py` 会按默认常量求值修正各别名的真实默认可见性，并将同源复合条件折叠为干净的互斥多态变量；`studio/pipeline/blender/export/entry.py` 会自动为这些非静态 UI 变量合成 `[KeySwitchN]`，去除 `EFMI_`/`ui_show_`/`zfgui_show_`/`draw_component_N_<hash>_`/`swapvar_` 等前缀作为可读标签，并按 Mod 名称哈希偏移分配互不重叠的安全组合键（优先双修饰键 `CTRL+SHIFT+*` / `CTRL+ALT+*` / `SHIFT+ALT+*`，避开 `F9`/`F10`/`F11`/`F12`/`INSERT`/`HOME`/`END`/`ESCAPE`/`ALT+F4` 等全局保留键）。

3. **方向嵌套循环状态机（技能轮盘换装）**：EFMI v1 风格 mod（如 Tangtang Lil Undead）用游戏内轮盘+鼠标键正反向循环多态变量（5 态/4 态/3 态），draw 条件只引用 `[CommandList068]` 类翻译层每帧重算的派生布尔（`$v035 = $v039 == 3`）。`panel_cycles._directional_cycles` 识别方向嵌套循环并把变量域直接并入 `key_swaps`；`toggles` 的泛化翻译层提取把顶层无条件布尔赋值生成 `['expr', ...]` 别名，导出端四值布尔代数递归代入后产出运行时多态 `visible` 表达式（如 `(($switch_5 == 0) || ($switch_5 == 1)) && ($switch_8 == 0)`），网格不按状态组合枚举复制。Tangtang 实测 11 个换装变量全部恢复为独立开关，默认值与 `global persist` 初始值一致。

`--efmi-color-switches` 依赖重建时提取到的条件贴图绑定：既包括 draw 段内的 `$clothcolor/$underwearcolor -> Diffuse` 类分支，也包括非绘制贴图 helper 中按用户开关嵌套选择的直接 `ps-t* = ref Resource*` 绑定。由于上游 material switch 不能表达同一 target 内不同 Part 的独立颜色/贴图变量，当前实现复制变体 mesh Part，并让可见性同时满足原部件开关条件和贴图条件，例如 `($switch_7 == 0) && ($switch_11 == 1)`。变体贴图会完整打包；多部件共用同一贴图矩阵时包体和 Part 数会显著增大，但这是当前格式下保持逐部件语义正确的通用表示。

上游 `EFF_Blender` 在写出 `[KeySwitchN]` 时使用 Blender switch collection 的 `group.name` 作为 `label=`（忽略 `group['eiem_label']`）。因此 `studio/pipeline/blender/export/entry.py` 会直接将自定义显示名（UTF-8 长度裁剪至 58 字节以内并去重）设为 collection 名称，支持中文显示名。`--switch-overrides` 文件使用 `utf-8-sig` 读取以兼容带 BOM 的 JSON。

### 预览图复制与 `eff_mod_switcher` 集成控制

- `studio/ecosystems/eff/post_export.py`（由 `studio/cli/convert.py` 调用）在导出后会自动查找源 Mod 根目录（及最多两层包装父目录）中的 `preview.*` / `1.*` / `cover.*` 等预览图，缩放到 `<=768px` 并保存为导出包内的 `preview.jpg`（过滤 `Textures/` 与 `UI*.png` 等界面小图标）；桌面端 3D 查看器亦支持一键将当前 3D 镜头居中裁切为 4:3 高清 `preview.jpg`（`viewer.savePreview`）。
- `plugins/eff-mod-switcher/`（默认 `END` 键呼出，可在 `eff_mod_switcher.ini` 自定义）已集成：
  - 每个 Mod 卡片展示 `preview.jpg` 缩略图（采用内存流解码，不占用磁盘文件句柄，避免阻碍目录切换），点击右上角放大按钮可弹出全屏预览灯箱；
  - 生效中的 Mod 卡片下方直接**内联展开**自身的所有 `[KeySwitchN]` 部件开关胶囊与 `[ShapeControlN]` 连续体型滑条（无需独立全局下拉列表，也无需再打开 EFF 的第二个 `INSERT` 面板），通过 EFF v2.0.19+ 官方控制 API（`EFF_InvokeModBinding` / `EFF_SetModControlValue`）即时提交并同步 `<mod>/state.ini`；
  - 顶部栏提供**默认开启**的「热键已屏蔽 · 仅GUI」开关（持久化至 `eff_mod_switcher_state.ini` 的 `block_hotkeys=1/0`）：通过 `eff_hotkey_bridge.h` Hook `eff.dll` 的 `user32.dll!GetAsyncKeyState` IAT 槽位屏蔽所有物理键盘触发的 Mod 热键（放行 `eff.ini` 中的全局热重载 `F10` 与 GUI `INSERT` 键），避免多 Mod 键位冲突；需要原生键盘热键时可手动点按关闭屏蔽。

## 8. Physics 实验链

physics 不再应简单写成“完全未实现”。当前已验证的事实：

- 官方角色 prefab 里的 `BeyondDynamicBone`/`BeyondBoneCloth` 主要挂在 `MC_*` 控制对象上，直接驱动 hair/clothes/pants/tail 等骨骼链，而不是绑定某个具体 mesh renderer；
- 只替换 mesh 时，原皮 physics 理论上不会被自动删除；头发、尾巴、胸部等骨骼仍可能继续由原 physics 驱动；
- `include_physics=True` 导入官方包只会得到 `NATIVE_GROUP/NATIVE_COLLIDER`，这些不会被 exporter 直接写出；
- `studio/pipeline/blender/physics.py` 可以把官方 `physics/components.json` 转成可导出的 author `GROUP`；
- 场景里存在 author `GROUP` 后，EFF exporter 会根据导出 mesh 实际使用的骨骼自动把相关 physics 编进 Format 3 包。

庄方宜 v7 实验包已验证格式链路可通：

```powershell
blender -b work/blender/zhuangfangyi_conversion_static_v6.blend -noaudio `
  --python studio/pipeline/blender/physics.py -- `
  inputs/eff-character-sources/chr_0030_zhuangfy_postmodel.eff/physics/components.json `
  work/blender/zhuangfangyi_conversion_static_v6_physics.blend
```

随后按正常命令导出。v7 包中出现：

```text
[ResourcePhysics]
type=physics
targets=ReplaceS_actor_zhuangfy_cloth_01_lod0,ReplaceS_actor_zhuangfy_hair_01_lod0
```

限制：physics 只会驱动已经绑到对应物理骨链的顶点。当前泳装上衣/纱裙主要绑在躯干、骨盆、大腿和胸部骨骼上，没有绑 `clothes_base_*` 布料链；因此显式导出 physics 不等于纱裙会自动飘动。要让新衣服有真正布料物理，还需要把服装顶点重新绑到已有物理链，或用 EFF physics authoring 新建/移植布料链。

## 8.9 对象系统贴图 helper 的调用点变量环境求值（Si Ink Mist 类）

对象系统 Mod（如 Si Ink Mist）把贴图分发放在**没有 draw 的纯贴图 helper**（如 `CommandList019`）中，按 `$v076/$v077` 等内部分支变量选择 Diffuse/LightMap/NormalMap 三件套；这些变量在调用点（对象臂）逐个赋值。旧的 `_trace_texture_helper` 静态扫描不求值 `if/elif/else` 分支，导致互斥贴图按 first-seen 顺序污染所有 draw——不同对象部件错绑同一套贴图。现在：

- `_trace_texture_helper` 在扫描期间维护局部变量环境，`run` 递归时把调用点变量快照传入；`if/elif/else` 用三值求值（`_eval_sc`，支持 `&&`/`||`/括号/比较/真值，`false && x` 短路 false、`true || x` 短路 true），确定 false 的分支跳过、不确定的（含 `ps->cb_size` 等运行时 shader probe 或未赋值的对象检测变量 `$v1xx`）仍然探索；
- 未在环境中出现的变量视为不可求值（None），缺失命名空间变量按 leaf 名回退解析（`$\Persist\X
ame` → `$name`）；
- `ps-tN->Format == <num>` 数字 DXGI 格式（83=BC5、98=BC7 linear、99=BC7 sRGB 等）归一化为规范名称参与推断；解析器还会扫描全 INI 统计每个 `ps-t` 槽位的多数票 format，作为无 hint 绑定点的兜底（`TextureKindInference.slot_format_hints`）；
- `_classify_linear_dds` 的法线判定增加物理约束：切空间法线 xy 通道均值必须接近编码零点 0.5，避免把单通道接近满强度的打包 LightMap 误判为法线。

## 8.10 RabbitFX 跨 IB 双骨骼复制与身份跳板过滤（Last Rite Gratia 类）

RabbitFX 框架 Mod 会把同一套视觉几何提供**两套蒙皮拷贝**：body 骨骼版（主 IB，如 65007）与 chain 骨骼版（如 23694，mesh 注释名带 `_chain1`/`_chain2` 后缀）——后者把 blend 权重重映射到布料/链条骨骼 palette，由运行时 compute shader（`CustomShader_RecordBones/RedirectCB1`）驱动布料摆动。两个 buffer 的 position/index 逐字节相同，仅 blend 的骨骼索引不同；在静态转换中 chain 骨骼不存在，两层塌缩为完全重合的重复 shell，渲染上表现为 z-fighting 条纹的「胸骨架」双层壳。此外，跨 IB 机制依赖只有 6–8 个顶点的「身份跳板」占位 mesh（`*_res_copy`，12/6 根 index 的退化三角形）触发重定向，它们不是可见几何。

raw CrossIB 解析后处理（`parse_raw_crossib_components` 尾部）：

- 跨组件按 `(count, first)` 检测重复 draw；mesh 名匹配 `_chain\d` 且存在同范围非 chain draw 时，丢弃 chain 复制层（保留 body 骨骼版——静态正确近似，布料摆动本就超出静态转换能力）；
- mesh 名含 `_res_copy` 且 `commented_vertex_count <= 16`、`count <= 12` 的 draw 视为身份跳板直接丢弃（尺寸+命名双重条件，避免误伤合法小 mesh）；
- 日志打印 `CROSSIB_CHAIN_DUPLICATES_DROPPED n IDENTITY_MARKERS_DROPPED m`。

对 Last Rite Gratia 的效果：meshes 22 → 18（去掉 1 层 chain 皮肤壳 + 3 个身份跳板），皮肤镂空壳恢复单层。

## 9. 一键转换、三层配置、依赖和 source 生成

当前推荐入口是：

```powershell
python -m studio.cli.convert `
  --mod inputs/efmi-mods/zhuangfangyi-summer-1.1
```

配置采用三层分离结构（`studio/core/characters.py`）：

1. **角色与武器清单层 (`config/characters.json` + 自动扫描 `inputs/eff-character-sources/*.eff`)**：只描述游戏官方目标（`id`、中英显示名、内部编号 `chr_xxxx` / `wpn_*`、`prefab`、别名），覆盖 46 个官方角色/特殊形态条目与全部 **87 把图鉴武器**，不混入任何单个 Mod 参数；未传 `--character` 时会自动通过 `config/character_fingerprints.json` IB/网格指纹或目录名反推目标。
2. **管线通用自动层**：默认启用 `efmi_materials`、`switches`、`color_switches`、`lods=0,1,2,3` 和自动 TTL 透明导出；导出器在存在 `efmi_ttl_draw` 且未手动指定 `--ttl-material-token` 时，自动扫描该角色官方包里的透明布料材质（`_SurfaceType == 1` 且属于 `cloth`）作为 donor，找不到时回退通用近似；完全未修改的官方透传组件（如未改动的头发/脸部）自动跳过冗余替换，保留原生双材质 `hair_01 + hairt_01` 与表情 blendshapes。
3. **Mod 专属覆写层 (`--profile` / `<mod>/efmi2eff.json` / `work/mod-profiles/<mod>.json` / `config/mod-profiles/<mod>.json`)**：仅对单个 Mod 生效，存放该 Mod 独立的 `switch_overrides`、手动 `ttl_material_token` 与实验性 `cloth_weight_transfer` 规则，绝不污染同角色的其他 Mod。

编排层（`studio/ecosystems/eff/{orchestrator,source_gen,blender_runner,post_export,convert_cmd}.py`）按顺序执行 slot map、几何重建、骨骼命名、官方包挂接、可选 physics 和导出，并输出结构化 `[PROGRESS]` JSON 事件供前端（`apps/studio-desktop/` Tauri 桌面端，JSON-RPC sidecar 转发 `job.log`/`job.progress` 通知）实时展示下载速率/解压进度、索引构建进度与阶段进度。后端 JobManager 会把这些机器格式进度行同步镜像为人类可读的 `[progress] ...` 日志行，避免长时间任务在日志页看似完全无输出。

冻结版默认数据根位于 `%APPDATA%/Endfield-Studio/data`（Linux 为 XDG data），并支持通过 `%APPDATA%/Endfield-Studio/data-root.json`（安装器或主程序「设置 → 存储」调用 `settings.setDataRoot`）自定义数据目录，同时自动探测旧版 `Endfield-EFF-Studio` 或既有目录执行非破坏性合并迁移（不覆盖目标中已有文件）。受管依赖（Blender portable、AnimeStudio、EFF_Blender 副本、资产索引 workspace，体积可达数 GB）默认放在 `<数据根>/dependencies/`；已有外部安装的用户也可在「设置 → 生态」逐项指定 Blender、EFF_Blender、AnimeStudio、XXMI/BEM 等依赖路径，持久化在 `<数据根>/work/gui-settings.json`。

CLI 依赖解析规则：

- Blender 5.2：`--blender` → `EFMI_BLENDER` → `dependencies/blender/blender.exe` → 本机安装；缺失时先提示，确认后下载 Blender 5.2.5 portable 并校验 SHA256。探测不再只跑 `blender --version`：还会检查 `5.2/datafiles`、嵌入式 Python/`unicodedata.pyd` 等关键支持文件，并执行一次 `import unicodedata` 后台烟测；半解压/半拷贝的便携版会被视为缺失并自动重新安装。依赖解包先在同级 staging 目录完成，再用同卷 rename 原子替换旧目录，避免中断后留下能被浅层版本探测误认的半成品。
- EFF_Blender addon：`--eff-addon`/`EFMI_EFF_ADDON`、依赖目录或本机 addon；缺失时确认后下载固定版本（`v0.50.43`，revision `1497558`，定义于 `studio/deps/constants.py` 的 `EFF_ADDON_VERSION` / `EFF_ADDON_REVISION` / `EFF_ADDON_URL` / `EFF_ADDON_SHA256`）：先读取上游 continuous update feed，其 revision 或 SHA256 与固定值不一致即报错、不下载不安装；一致时只从 `EFF_ADDON_URL` 下载并按 `EFF_ADDON_SHA256` 校验。该版本导出 `script_version=2`，需要 EFF 运行时 `v2.0.26+`（`EFF_MIN_RUNTIME_VERSION`）。候选副本必须同时具备 `__init__.py`、`eiem_format.py`、`eiem_native_export.py` 与 `nativepack/author_source.py` 且版本可识别；仅有裸 `__init__.py`、半解压副本或低于 v0.50.43 的本机插件不再被误判为就绪，也不会阻止自动安装 continuous 版本。
- EFF shared native tools：使用 addon 自带 `ensure_native_tools()`（宿主侧可由 `studio/deps/native_tools.py` 断点续传直下并校验 SHA256）；缺少时先提示再下载准备，且应与 EFF runtime `v2.0.26+` 配套更新（插件导出 `script_version=2` + `assembly_version=1`）。
- AnimeStudio：只在需要生成官方 source 时解析；缺失时确认后下载 v1.9.9。
- 游戏目录：`--game`/`EFMI_GAME`，再扫描常见 GRYPHLINK 安装路径；仍找不到则交互输入。

如果官方 `.eff` source 不存在，CLI 使用 AnimeStudio：

1. `--update-eff-index` 前，先尝试下载最近发布的预建 Endfield index；
2. 预建索引与当前游戏内容不匹配时丢弃该包；
3. 回退到本地增量索引构建；
4. 再用 `--export-eff-prefab` 生成 source。

首次本地索引构建很慢且会产生数百 MB 缓存；缓存固定在当前数据根的 `dependencies/animestudio-workspace`，后续角色/重复生成会复用。`--animestudio-workspace` 可覆盖。既有 EFF 模组缺少官方源包时，3D 查看器 LOD 工作室也可直接触发同一生成链路：后端从模组 `target.path` 推断角色/武器 prefab，经 `eff.source.generate` 提交后台 AnimeStudio 任务并写入当前数据根，完成后重新检查 LOD 目标槽位。

### Source 与产物的版本追踪

- 每个 AnimeStudio 导出的 `.eff` source 包写入 `.eff-source-info.json`（AnimeStudio 版本、prefab、导出时间）；批量导出结束后 `inputs/eff-character-sources/.sources-manifest.json` 汇总批次结果。
- 转换时自动校验 source 版本：缺失标记或 AnimeStudio 版本落后于 `studio/core/source_versions.py` 的最低要求版本视为过期。注意 v1.9.9 的面部 morphMapping 走独立的 `--export-eff-animations` 导出 `.eanim`，不包含在 prefab source 包内；此处的版本门槛是为 source 格式演进准备的防线。CLI 交互模式询问是否重建（默认是），`--yes`/`--non-interactive`（GUI 路径）自动重建；无法定位 prefab 时仅警告并继续使用旧包。`--regenerate-source` 仍可随时强制重建。
- `scripts/batch/export_characters.py` 是全量维护入口：默认只重建缺失或过期的包，`--force` 强制全量；覆盖 `outputs/reports/character-postmodel-prefabs.json` 清单与本地已有的全部 `.eff`（含 `abilityentity_*` 伴生实体），逐包日志在 `inputs/eff-character-sources/_logs/`。
- Blender 官方包 `.blend` 缓存（`work/official-blend-cache/<eff>_<mod.ini-mtime>.blend`）随 source 重建自然失效，同名旧缓存会被自动清理。
- 转换产物根目录写入 `.eff-studio-export.json`（Studio 版本、`export_format_version`、source 包与其 AnimeStudio 版本、工具链版本）。Mod 库扫描据此评估每个包：导出格式版本落后为「需重建」(critical)，source 工具版本落后为「建议重建」(info)，桌面端 Mod 库以徽标展示。导出格式出现不兼容变更时递增 `studio/core/export_manifest.py` 的 `EXPORT_FORMAT_VERSION`。

`--work` 保留中间 `.blend`、贴图预览和阶段日志；`--reports` 控制 JSON 报告目录。结束输出 `DONE/WORK/LOGS/REPORTS`。自动化可用 `--yes --non-interactive`；禁止下载用 `--no-download`。

命令行显式传入的相对路径按启动 CLI 时的当前目录解析；角色 config 里的 `official_package` 等内置相对路径仍按程序目录解析。未显式传入 `--out/--work/--reports` 时，默认输出仍放在程序目录下。

## 10. 导出和安装

底层通用导出脚本仍是：

```powershell
blender -b <conversion.blend> -noaudio --python studio/pipeline/blender/export/entry.py -- `
  <bone_slot_map.json> <output_dir> --report <report.json> --lods 0 --efmi-materials
```

庄方宜透明布料额外使用：

```text
--ttl-transparent --ttl-material-token S_actor_zhuangfy_cloth_02_lod0
```

`--lods 0,1,2,3` 会使用上游 LOD view，把同一份 LOD0 几何发布到所有官方 LOD target。Format 3 不写多个 `Replace...lodN` section，而是在 lod0 section 内写 `lod.N.path/asset/bundle`。

游戏安装固定名：

```text
plugin\mods\梨诺-efmi-static-test
plugin\mods\zhuangfangyi-efmi-static-test
```

旧包应移到 `plugin\disabled_mods\`；不要放 `plugin\mods\_disabled`，EFF 仍会扫描。

### 形态滑条与原生网格复用（`--shape-probe` / `--bake-shapes`）

当 EFMI Mod 的身体网格与官方网格逐字节一致、只额外带形态键时（body_writing 类），EFF 运行时会直接复用原生几何，日志里是

```text
[SHAPE-RUNTIME-BIND] part=PartC6_Component6 vertices=0 channels=0 shapeCompatible=1 nativeShapesRetained=1
```

通道数 0 意味着所有滑条永远停在权重 0。`--shape-probe` 在导出前把每个带形态键的网格中与顶点 0 共位的整簇顶点平移 1 mm（肉眼不可见，且保持引擎的焊接结果），作者网格因此不再等同官方网格，运行时就会实例化它并注册通道。body_writing 实测（2026-12-05）：`SHAPE-RUNTIME-BIND … vertices=9068 channels=2`，`SHAPE-CAPTURE-WEIGHT channel=Boobsize_6_0 weight=100 / Pregnant_6_1 weight=0`，改 `mod.ini` 里的 `$efmi_shape_boobsize/$efmi_shape_pregnant` 后游戏内网格随之变化。这是首选方案：保留连续滑条。该 Mod 每种 `writing` 状态都自带全身体（`__cvar1..3`），自动补的官方身体底板只会重叠，所以 profile 同时关闭 `body_base`。

如果网格在运行时不支持形变（`channels` 仍为 0），才退回 `--bake-shapes`：把每个通道按用户当前 EFMI 权重（优先 `d3dx_user.ini` 的 live persist 值，其次 `[Constants]`/`shape_specs`）累加进顶点并删除形态键与 `[Control*]`/`shape.*`，得到静态默认体型。默认权重为 0 的通道同样移除，插值通道整体跳过。

两者都通过 Mod profile 启用：`body_writing.json` 使用 `{"shape_probe": true, "body_base": false, "bake_shapes": false}`；需要静态版时改成 `{"bake_shapes": true}`。

### 线性形态键与 RabbitFX 原版几何

除 EFMIv1 packed shape-key 外，导出器也识别 body_writing 类简单形变 shader：当 `[CustomShader*]` 的 `cs` 指向 `Shapes.hlsl`，并连续出现 `x88 = $Var` + `cs-t50/cs-t51` 时，每个 pass 的 `_VB0.boobs/.preg` 都会作为独立线性 morph target 导出（同一 `x88` 槽位不再只保留最后一组），并生成 `Boobsize`/`Pregnant` 滑条。

RabbitFX 类 Mod 的 `run = CommandList_Draw_ComponentN` 只设置 `Resource\RabbitFX\*` 再 `run = CommandList\RabbitFx\SetTextures`；这类回调没有 draw，但语义是保留官方头发/脸部几何并替换贴图。导出器现在把它判为 texture-only passthrough，而不是生成 `handling=skip` 把官方模型隐藏。

### 开关冻结与资源裁剪（`--collapse-switch`）

带几十档贴图选择器的 Mod 会把每个状态都展开成独立的 Part/Mesh/Material（Rossi_Bunny 的 `T`/`$switch_16` 有 40 档，共 2567 个 Part）。如果用户只需要其中一档，可在导出收尾把它冻结：

```bash
python3 -m studio.cli.convert ... \
  --collapse-switch T=31 \
  --drop-part 'PartBodyBase_*'
```

`--collapse-switch LABEL=VALUE` 在 `studio/pipeline/efmi/switch_collapse.py` 中把变量代入每个 Part 的 `visible` 表达式，删除恒为假的 Part，折叠 `[Replace] parts=` 列表，移除该 `[KeySwitchN]`、`[Constants]` 持久值和 `state.ini` 条目，然后裁剪不再被引用的 Mesh/Material/Texture 段与文件，最后再跑一次资源去重；`mod.ini.off`（模组库禁用包）同样支持，直接就地改写。其余开关、形态滑条和材质绑定保持不变。`--drop-part GLOB` 可额外删除仍指向其他贴图的自动底板（例如 `PartBodyBase_*`）。手工补回贴图时，`[Texture*]` 的 `linear=` 必须与 DDS 像素格式一致：`BC7_UNORM` 用 `linear=true`，`BC7_UNORM_SRGB` 用 `linear=false`；标反会把身体颜色压暗。

Rossi_Bunny 冻结 `T=31`（D8 身体贴图）并移除官方身体底板后：Part 2567 → 109、材质 57 → 18、贴图 50 → 11、包体 729 MB → 100 MB，`T` 开关从面板消失，身体材质固定为 `TextureD8`。需要切换身体贴图时，直接替换 `textures/` 下的 DDS 或在 `[Material*]` 中改 `texture._BaseMap` 即可；完整 40 档版本保留在备份目录。

### 资源去重（导出收尾）

带几十档贴图选择器和颜色变体的 Mod 会为每个 Part 各写一份 Mesh/Material，即使几何或有效材质完全相同（Rossi_Bunny：2567 Mesh = 94 份几何、2558 Material = 57 份有效材质）。`studio/pipeline/efmi/resource_dedupe.py` 在导出收尾按 Mesh 的 EFFMESH author 快照（加 `skeleton`）与 Material 的 payload + 段内 `texture.*`/属性分组，把多个 Part 重写到同一 `[Mesh*]`/`[Material*]` 段并删除重复 `.effres`；不改变 Part 数量、可见性和材质外观，只减少流式加载与运行时资源准备量。Bunny 包 2.3 GB → 729 MB，首载明显加快；仍保留 4K 贴图，需要进一步压缩可用 `--max-texture-size`（有损）。

### 自动 LOD1–3 生成（`meshoptimizer v1.3`）与贴图/UV 图集优化

转换完成后，或对任意已存在的 EFF Format 3 模组包，均可在**免 Blender** 条件下执行以下两项后处理优化：

1. **Format 3 自动 LOD1–3 生成（`studio/ecosystems/eff/lod_generator.py` + `studio/pipeline/shared/meshopt.py`）**：
   - 调用内置原生库 `studio/native/eff_meshopt.dll`（封装 MIT `zeux/meshoptimizer v1.3`）执行 `meshopt_simplifyWithAttributes` + `LockBorder`，在减面同时保持自定义法线、切线、UV 与 4 骨骼蒙皮权重。
   - 提供 3 档预设，全局默认 **`quality`（质量：75% / 50% / 28%）**，其余为 `balanced`（均衡：55% / 30% / 15%）与 `performance`（性能：40% / 20% / 10%）；支持脸/眼部拓扑保护（默认开启，直接复用 LOD0）与头发温和减面（默认开启，比例 +20%）。
   - 生成的新 LOD 网格复用 `eiem_format` + `nativepack` + `eff_author_assets.dll` 写出 Format 3 封套，并通过 `EFF_AuthorAssets_ValidateManifestW` 校验；自动跳过已有作者手工多 LOD（非 auto-lod）的模组，并在 `.studio-lod-backup/` 保留备份支持幂等重生成与一键还原。
   - CLI 参数：`--auto-lod`、`--auto-lod-preset quality|balanced|performance`、`--auto-lod-no-protect-face`、`--auto-lod-no-protect-hair`；RPC 接口：`eff.lod.{inspect,generate,revert}`。
2. **贴图显存优化与 UV 图集重排（`studio/ecosystems/eff/atlas_repacker.py` + `studio/core/texture_optimizer.py`）**：
   - 支持三档策略：`lossless`（原图无损 UV 重排，仅裁剪空白区域并装箱）、`tight4k`（优先 UV 重排，无法压缩至 4K 内时安全缩放至 4K）、`downscale`（直接缩放至 4K / 2K / 1K 上限），并可选补全缺失 Mipmap（修复 `Mip=1` 远景闪烁）与将未压缩 RGBA8 贴图压缩为 BC7/BC5。
   - 重排前统一按贴图分辨率通过 `_cell_px_for_dim()` 计算位图装箱网格粒度；备份保存至 `.studio-tex-backup/`（同时包含 `textures/` 与 `meshes/`），切换为 `downscale` 或执行还原时会同步恢复网格与贴图，避免 UV 错配。
   - 模组库「显存优化」工作台（`library.textureDiagnostics` / `library.optimizeTextures`）支持按批次同时执行贴图优化与自动 LOD1–3 生成。

### 官方骨架 sidecar 复制

`studio/ecosystems/eff/post_export.py` 的 `copy_official_skeletons()` 在导出收尾阶段把官方源包的 `skeletons/*.skeleton`（AnimeStudio EFFSKEL rest 层级 sidecar）复制进输出包。**这些文件是 viewer 专用 sidecar，绝不能注册为 `mod.ini` 的 `[Skeleton*]` 区块**（2026-12-04 实机定位）：EFF 运行时的 Format-3 清单解析要求 skeleton 区块携带 `type=skeleton`，且文件本体必须是 kind-8 Format-3 封套（内嵌 id/path/sha256 元数据）——我们复制的是裸 EFFSKEL 负载，任何不符都会在 catalog 构建期让整个 Mod 被 `DEMAND-AUTHOR-MOD-SKIP` 拒载（查看器和切换器 GUI 都不经过该校验，所以表现为"查看器正常、游戏拒绝加载"）。运行时只在 `[Mesh*]` 通过 `skeleton=<id>` 引用且骨架含非 source 新骨时才消费 author skeleton，EFMI 转换两者皆不涉及，注册对游戏毫无收益。viewer 端由 `studio/viewer/package_descriptor.py` 直接扫描 `skeletons/` 目录发现文件，不依赖 INI 注册。

viewer 侧需求不变：重建骨架 rest 依赖该 sidecar 提供无蒙皮权重骨骼（头发/布料物理骨的中间传递环节，如 `hair_L_d_01_jnt`——顶点只绑末端骨，中间骨无逆绑定条目）的 rest 变换；缺失时父链继承断裂，物理骨在动画中滞留 rest 位置，表现为上身/头发大面积"幕布"状拉伸（rest 姿势下不可见，且纯属 viewer 重建路径的问题——游戏内 prefab 自带完整骨架层级）。2026-05-31 Kay Sugar Rush 样本定位并修复，详见 `work/kay-verify/VERIFICATION-RESULTS.md`。`scripts/audit/batch_audit_packages.py` 的静态扫描会对任何缺 `type=skeleton` 的 `[Skeleton*]` 区块报 `SKELETON_REGISTRATION_REJECTS_MOD` 错误。

### 纯 Python BEM 转换

`studio/cli/convert_bem.py` 是不经过 Blender 的 EFMI → BEM 静态转换链路。它先用 BEM catalog 的 hash/index-count 直接匹配原生组件；对 hash 已改变、但由同一原生 index buffer 拆分出的额外套件组件，再用 `match_first_index + match_index_count` 是否恰好无缝覆盖原生 `original_index_count`、以及 merged palette 宽度是否等于原生 `bone_names` 数量来推断骨骼 donor。推断只用于解释 merged-skeleton 全局 slot（例如 Ardelia fur 的 component 12/13），不会把拆分组件错误地当成独立 replacement mesh 输出；若这些拆分组件只有 `count <= 3` 的退化 draw（以 `degenerate_draw_count` 为证据），BEM 目标组件按隐藏处理，而不是错误保留原生 mesh。

材质 Clear/Set 或颜色分支会把同一条 indexed geometry 复制成大量仅贴图/内部材质条件不同的 draw。BEM manifest 不表达这些 shader 级运行时材质变体，因此转换器使用解析器保留的展开前几何条件，把相同 `(first, count, vb0, vb1, vb2, ib)` 的 draw 折叠回一个几何 chunk，并对用户开关 predicate 取精确析取；这既不是按默认状态随便挑一条，也不会改变几何可见性的并集。

## 11. 验证策略

`studio/cli/convert.py --audit`（Studio 桌面端默认开启「Blender 三件套审查」）默认走单会话高速管线 `studio/pipeline/blender/fast_pipeline.py`（复用每目标官方 `.blend` 缓存 `work/official-blend-cache/`，单进程内完成重建、命名、挂接、导出、骨骼源审查与向量化导入几何审查），并在导出后执行完整门禁：

```text
studio/pipeline/blender/audits/exported_bone_sources.py   # 要求 bone_sources mismatch == 0 且 slot_collisions == 0
studio/pipeline/blender/audits/verify_import.py             # 要求官方 EFF importer 返回 FINISHED
studio/pipeline/blender/audits/import_geometry.py     # 要求坏顶点/坏权重/超长畸变边 (>0.85m) 均为 0
```

同时检查导出的 `mod.ini` 不存在 `F9`/`F10`/`INSERT`/`HOME`/`END` 等全局热键冲突，并在源包有 `.dds` 但导出 0 贴图时发出告警。批量并行转换时应为每个 worker 隔离 `TEMP`/`TMP` 并确保同角色任务落在同一队列或先预热官方 `.blend` 缓存，避免并发读写共享缓存或解包锁。

## 12. 当前限制

- OutfitMenu 文案/分组的进一步本地化仍未实现；当前 Format 3 只有 key switch label，没有独立 OutfitMenu section。
- `--physics inherit` 可导出原生 physics resource；庄方宜 `.007` 布料权重转移已作为实验性配置接入，但碰撞体和更复杂衣服布料链仍是高级手工调优项，默认不启用。
- `bpy-module` backend 已在项目 `.venv` 中验证可完整导出；发行 CLI 默认仍使用外部 Blender 5.2 `blender.exe`，因为 PyInstaller 内嵌 `bpy` 体积和复杂度过高。
- 桌面端 GUI 由 `apps/studio-desktop/`（Tauri 2 + `studio_backend` sidecar，PyInstaller 规格位于 `packaging/{studio-backend,efmi2eff-cli}.spec`）承载，旧版 PySide 外壳已移除，桌面端与 CLI 共享同一套 `studio/ecosystems/eff/` 编排实现。
- `CustomShader*`/`RabbitFx` 的任意自定义 HLSL、blend factor、取色器菜单和 2D 动态 UI 面板本身不会原样植入游戏；转换器提取其中的几何、缓冲/贴图状态、有限域布尔可见性开关、可识别的计算着色器叠层烘焙、UV Cutout 裁切及形态滑条/联动绑定。
- 深度 pass 与主材质 pass 共用一笔绘制时，若深度分支只绑定底色，且唯一完整的主材质分支以 DXGI 断言绑定同一底色及 P/N，默认导出材质补齐这两张贴图。
- EFMITTL 透明导出仍是材质近似：alpha 常数、mask channel、lit/unlit 双 pass 和严格排序语义未完整复刻。
- 对识别到的拆分图集，导出器在重建时把原 UV 换算写入网格，EFMI 预览复用相同的换算和配套贴图。
### 开关状态与源切线的验证

快速转换与分步重建均按绘制实际解码的基础 VB0 文件选择线性形变。压缩后的网格顶点通过源顶点索引查找位移；跨组件绘制沿用所绑定缓冲的索引空间。方宜有 8 组形变缓冲绑定，其中两个组件共用 Thigh 变量。导出包用 7 个 `[ControlN]` 声明控件，由各 Part 的 `shape.<通道>` 指向相应变量。

验证方宜产物时，先核对控件声明、部件通道和稀疏位移，再检查查看器画面。已解码的 29 个部件含 98 条绑定，每条绑定均有非零、有限且顶点索引有效的位移。查看器按部件应用变量值，在共享几何体上启用相对形变。七个滑杆的画面效果仍待使用修复后的后端复验。

工作台和 Blender 导出器共用开关排序、快捷键分配和值域计算。面板的绘制别名可映射到同一变量的多个状态，导出时同一网格可属于多个状态集合。EFF 插件会重新编号负状态，核验默认态时应同时比对源值、导出值和部件集合。

当面板命令先重置显隐标志、再按两个有限选择器赋值时，解析器按源分支顺序回放，保留后续覆盖。只有可见组合恰好等于两个选择器各自允许值的笛卡尔积，才将其写成 EFF 状态集合的交集。样本 B841EE3125 中，内搭 1 切到 3 会在两个组件间替换网格；核验这类开关应比较可见部件名称集合，单看部件数量会漏掉替换。

对于能识别的计算着色器，CLI 在 Blender 启动前按面板取值组合烘焙漫反射 DDS。身体 UV 叠层按叠层 alpha 与透明度的乘积混合线性 RGB，并保留底图 alpha。导出的材质引用线性纹理。方宜已验证的范围是关闭染色、投影贴花和额外叠层时的四种肤色与六种服装，其中服装 3、4 分别使用黑、白丝袜。

重建时按原始顶点索引提取带打包标志的切线，按位置和法线使用的约定镜像 X，保留源手性。方宜样本修复前在角点 8275 生成零切线，保留源切线后通过 Blender 重导入、几何和骨骼绑定审计。

对于只覆盖纹理的原版部件，导出器按官方纹理段名找到使用该纹理的材质槽。Format 3 的无网格 Part 只接受动画字段，因此有纹理替换的部件连同原版网格一起导出。克隆材质写入网格数据的材质槽；已有重建或隐藏规则的目标不再重复导出。逐绘制纹理绑定优先于全局静态替换。

伊冯样本的 10 个普通纹理目标中，9 个命中官方纹理。产物包含 9 张 DDS，脸部漫反射和高光分别绑定到脸部的 `_BaseMap` 和 `_HighlightMap`，虹膜漫反射绑定到虹膜的 `_BaseMap`。剩余一个哈希未匹配。Blender 重导入 23 个对象，离线审计通过；查看器已验证静态面部，动态表情尚待验证。
原生匹配段经多级命令调用的索引绘制归属于调用段。解析得到绘制范围只验证网格入口。自定义计算着色器写回 vs-t0 的私有骨骼调色板，需要另行验证与官方骨架的对应关系。
KatFXMatcap 的 Clear/Set 材质命令可在独立命令列表定义，调用后的连续索引绘制使用其文件贴图。布尔条件控制材质时，导出分别保留启用贴图和回到原材质的状态。

原始 CrossIB 命令中，若简单 if/else 的两侧各有一条实例化绘制，且索引数量、起始索引和基础顶点一致，静态导出只保留一份网格。仅改变实例数量和首实例的判断不生成用户开关。任一几何范围不同则保留分支。

### Alternate character forms

Select `zhuangfangyi_ult` for the Zhuang Fangyi combat prefab. Its LOD0 component 0 and 1 index counts are 8532 and 5088. The normal form uses separate meshes. Select `si_boss` for an authored SiBoss mod with the mapped-bone compute pass. The current converter matches the enemy LOD0 index streams, applies the full mapping tables and authored scale, and bakes four normalized native influences per vertex. Enemy effect renderers sharing a clothing index stream and the other LODs keep their native geometry. Mid and far require their own weight bakes.

### EFMITTL 透明贴图烘焙（无 Pillow 兼容）与浮点循环透明度

对于显式 `EFMITTL` 绘制，`bake_ttl_diffuse` 将底色 RGB 原样保留，把 `saturate(mask_channel * opacity)`（先乘后截断，支持可选反相）写入直通 Alpha 通道并保持源 sRGB/线性 DXGI 标记，同时将导出材质 `_VFXColorAlpha` 设为 `1`。当 `$\EFMITTL\alpha` 由浮点循环开关（`float_key_swaps` + `ttl_alpha_expr`，如 `$stocking_opacity / 0.3`）驱动时，导出器会按离散状态索引求值算术表达式并为各状态预烘焙独立 `TTL_*.dds` 变体（保留 sRGB `eiem_linear=false` 标记）。在外部 Blender 内置 Python（缺少 `PIL`）环境下，直接读取未压缩 RGBA8 DDS，并通过 `texconv.exe`（按源 DXGI sRGB 标记无损解码）与纯 NumPy 双线性缩放完成遮罩合成。

### 有限域布尔可见性求解、动态 UV 裁切、多槽位材质变体与无骨骼静态武器链路

1. **有限域布尔代数与无重叠可见性剖分（`studio/pipeline/blender/export/conditions.py`）**：完整递归下降解析 3DMigoto 布尔与算术表达式（`||`、`&&`、`!`、多层括号、`==`/`!=`/`<`/`<=`/`>`/`>=`、`+ - * / %`、整型与浮点字面量）。未绑定热键的 `persist` 变量在 `[Constants]` 默认值上静态求值；浮点循环开关映射为离散状态索引并保留真实浮点比较语义；`$lod_level` / `$mesh_lod` 固定在 `0` 以避免低级 LOD 与 LOD0 叠绘。任意可满足条件均在有限开关域上精确分解为两两互斥的笛卡尔盒覆盖（`disjoint_condition_boxes`），彻底消除跨变量析取（`$a == 1 || $b == 1`）与否定分支（`!(A || B)`）回退 `visible=1` 导致的 Z-fighting。
2. **静态零骨骼（`0`-Armature / `MeshS_*`）武器与道具导出（`bone_slots.py`、`reconstruct.py`、`official_attach.py`、`fast_pipeline.py`、`export/entry.py`）**：当官方包无骨架（`bone_paths == []`）或 Mod 绑定 `vb2 == vb0` / `$bones_count == 0` 时，按静态无权重网格重建并跳过 `EFF Armature` 约束与骨骼源上下文；自动收集 `ib_skip_only` 附属网格（如武器瞄具 `60`/`36` 索引）生成 `[Replace]` `handling=skip`，对包外全局特效 `TextureOverride` 仅告警跳过；对于角色包中未引用但仍在 merged-skeleton 占据槽位段的原生组件（`donor_only_components`），按未认领 LOD0 调色板宽度补齐跨组件蒙皮 donor，不额外导出或隐藏原版网格。
3. **多槽位复合材质变体、条件哈希替换与自发光激活（`export/textures.py`、`export/entry.py`）**：组件级 `comp.texture_refs` 仅对真正的组件级 `[TextureOverride_Texture*]` 生效，防止单绘制贴图跨分支串色。`color_bindings` 支持复合 `&&` 条件与全槽位覆盖（`Diffuse → _BaseMap`、`NormalMap → _BumpMap`/`_SplitNormalMap`、`LightMap → _MetallicGlossMap`、`HighLightMap → _HighlightMap`/`_LineMap` 且保护 1D `_SpecRampMap` LUT 不被 2D 高光图误覆盖、`Emissive/GlowMap → _EmissionMap`），并在部分状态覆盖时自动保留原材质补集分支；未改动几何的原版部件若命中条件全局哈希替换（`conditional_texture_sections`），自动按互斥开关状态克隆原版 LOD0 网格与材质。绑定非全黑自定义自发光贴图（含同几何范围 `CustomShader_*Emissive*` 叠加 pass 折叠）时自动开启 `eiem_float._UseEmission=1`、`keyword._EMISSION=1` 与非黑 `_EmissionColor`（忽略未修改的全黑原版占位贴图）。
4. **统一原生 UV 坐标系、像素级 Alpha 裁切与开关驱动形态键绑定（`efmi/buffers.py`、`reconstruct.py`、`export/cutouts.py`、`export/textures.py`、`export/shape_bindings.py`）**：Endfield EFMI `VB1`、`EFFMESH`（`eiem_coordinate_space='unity-y-up-left-handed'`）、`EFF_Blender` `UV0` 与 RabbitFX D3D11 HLSL（`int2(size * uv)`）共用同一原生 Unity/D3D11 UV 空间（`v = 0` 对应 DDS 第 `0` 行），解码与重建链路不再做互相抵消的双重 V 翻转（仅当网格显式声明 `eiem_coordinate_space == 'Blender'` 时才翻转 V）。针对 `ps-t61`/`ps-t116`/`RabbitFX\FXMap`/`Cutout` 遮罩，裁切阶段运行在颜色变体之后，先通过 2D 积分图（SAT）+ 10 点重心与三角形内部像素检验精确判断遮罩是否触及网格（未触及区域零开销跳过，100% 遮蔽状态直接剔除）；对支持原生 GPU 像素级 Alpha 测试的 `HGRP/CharacterNPR` 非皮肤/非丝袜材质，保持网格几何 100% 完整，将遮罩烘焙进内容寻址的 `Cutout_*.dds` `_BaseMap` Alpha 通道（`texconv` BC7 压缩；非 DDS 底图先按 D3D11 行序垂直翻转对齐）并激活 `eiem_float._EnableAlphaTest=1`、`eiem_keyword._ALPHATEST_ON=1` 与对应裁剪阈值/队列（不透明 `2450`，透明保持原队列）；仅对 `_BaseMap.a` 承担皮肤/丝袜着色掩码或非支持 Shader 的材质回退至按原生 UV 采样的无损几何三角形裁切。形态键支持 `max_value > 1.0` 超范围滑条与 `-9999` 哨兵默认值回退；由服装开关自动驱动的防穿模形态键通过 Format-3 计算型 `[ParameterEfmiDriven_*]` 与 `[BindingEfmiDriven_*]` 直接绑定到目标 `Part` 的 `shape.weight`。

**材质自定义属性直通警告（2026-12-04 实机定位）**：`EFF_Blender` 导出器把材质 datablock 上所有 `eiem_*` 自定义属性去前缀后**原样**写入 EFFMAT 编辑文本，不做任何白名单校验；而运行时 EFFMAT 解析器（`eiem_author_material_edits.h`）只接受 `float/int/value4/color/texture_scale/texture_offset/keyword/remove/tag/texture/render_queue` 这些 kind，遇到任何其他键（例如曾用于标注色彩空间的 `linear._BaseMap`）直接抛 `unsupported EFFMAT edit`。该异常在 `PrepareDependencyGroup` 阶段中止整个 prefab 依赖组，游戏回退加载原生资产——表现为 Mod 在日志里正常加载（`DEMAND-TARGET-DISCOVERED` 齐全）但实机完全无效，比 skeleton 注册中毒更隐蔽。材质色彩空间无需也无法在 EFFMAT 标注：DDS 像素格式（`*_SRGB`）和 INI `[Texture*]` 的 `linear=` 键已经承担该语义，且 `linear=false`（sRGB）本就是默认值。`scripts/audit/batch_audit_packages.py` 静态扫描会对材质 effres 内的非法 EFFMAT 键报 `UNSUPPORTED_EFFMAT_EDIT` 错误。

### LOD0 palette order rule (merged skeleton)

EFMI mod authors always skin against the **LOD0 palette order** of the official
mesh family (the framework remaps other LODs through LodRemaps). Hash matching
may pick a higher-LOD official mesh whose palette carries the same bones in a
different order; `bone_slots.py` therefore substitutes the family LOD0 palette
order whenever the bone set is identical. The family regex must strip optional
submesh numeric suffixes (`fur_01_lod0_20` / `fur_01_lod1_8`) — plain `_lodN$`
silently skips those meshes and mislabels merged slots in donor components
(T-pose looks perfect because rest skinning is self-cancelling; animation
exposes the mismatch as rigid spikes). Regression: `tests/test_lod_family_regex.py`.
