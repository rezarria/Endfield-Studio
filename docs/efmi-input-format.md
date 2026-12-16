# EFMI/XXMI 输入格式说明

本文档记录当前转换器依赖的输入格式事实，只覆盖本仓库样例已经验证过的部分。不要把它当成完整 EFMI 规范。

## 包结构

典型角色 mod root：

```text
<mod root>/
├─ mod.ini                  # 或角色专用 ini，例如 zhuangfangyi.ini
├─ Buffers/
│  ├─ <component>.vb0
│  ├─ <component>.ib
│  └─ ...
└─ Textures/
   └─ *.dds / *.png / 其他贴图
```

解析入口：`studio/pipeline/efmi/parser.py::parse_mod()`。

如果一个 root 中有多个 INI，解析器会自动过滤 `DISABLED*` 和辅助插件 INI（`IBSkip`、`HairOutlineSkip`、`CrossIBClassifier`、`ChestDrag`、`RabbitFX`、`LensTransparency`、`ColorPanel` 等），按内容评分自动选择包含主角色 `TextureOverride` 与 `drawindexed` 的主 INI；转换器会把高质量重建几何发布到所有官方 LOD target，而不是分别转换 XXMI 的 LOD INI。仍无法唯一判断时会显式报错。

选定主 INI 后，解析器还会把 mod 目录树（递归）里所有其他 `*.ini` 的 section 并入命名空间——3dmigoto 会加载整个目录树的 ini，入口 INI 里的 `run = <section>` 经常指向兄弟文件中的命令列表。典型布局如 Kay：`mod.ini` 只有 `[Constants]` + `TextureOverride_EntryPoint_*` 入口和 `[Resource*]` 网格缓冲声明，真正的 `drawindexed` 段在 `Main/Main.ini`、贴图 `Resource` 定义在 `Main/Resources.ini`、按键/toggle 常量在 `UI_*.ini`。合并规则：组件入口发现只扫主 INI（避免兄弟 INI 的 `TextureOverride_IB_*` 段产生重复组件）；资源、`copy_desc`、key/toggle 常量、`run =` 目标查找、draw 段遍历覆盖全部 INI；同名 section/资源以主 INI 为准；`disabled*`/`backup*` 文件名不作为活跃 secondary INI 合并；非主 INI 中的 `filename =` 相对该 ini 所在目录解析（自动改写成根相对路径）。与主 INI 关联的备份/原始副本（如 `mod.ini.bak`、`mod.backup.ini`、`mod.ini.persistbak`）会单独解析到 `ParsedMod.backup_ini_sections`：它们不参与 draw/resource 收集，当前只把其中的 `[Constants]` 作为活跃 INI 缺失 persist 默认值时的补源，完整 section 结构保留给前置改写分支语义分析。

当前已支持的入口与绘制格式包括：
- EFMI 标准 / Alpha-7 / Alpha-8：`TextureOverride_EntryPoint_Component<N>`、`TextureOverride_EntryPoint_Component<N>_LOD0`、`TextureOverride_Component<N>`（优先采用 section 内显式 `$\EFMIv1\component_id = N` 与 `Callback_Component_DrawCustom` / `run = CommandList_Draw_*` 映射）；
- EFMI MergedSkeleton LOD EntryPoint：`TextureOverride_EntryPoint_LOD<n>.<hash>_<count>_<first>` + `CommandList_Draw_LOD<n>...`；LOD1+/LOD2+ 入口用 section 内 `$draw_component_id`（或 `$\EFMIv1\component_id`）声明组件号、用 `$draw_lod_level` 声明档位——只携带 LOD1/LOD2 档位的 mod（如赛希）按最佳可用档位转换，index count 匹配负责找到对应官方 LOD mesh；
- 手写 EFMI 包装：`TextureOverrideEntry<tier>_<idx>`（component_id 写在 section 内 `$\EFMIv1\component_id`）；同一 component_id 的多个 tier 组是 LOD0/LOD1 几何变体，只保留最低 tier 的 draw 与 match 信息（管线会把重建几何发布到所有 LOD）；
- 动态分发：`TextureOverride<N>` + `post run = CommandListD<N>`（真组件配置在 post 执行的命令列表里；支持 `CommandList450 = ref CommandList002` 变量间接与 `run =` 嵌套解析。若间接目标本身绑定 `ib/vb*` 但把最终绘制继续委托给下级 CommandList/CustomShader，该几何绑定 helper 会作为组件 draw root 回放，buffer/变量/贴图状态随调用链传递，如 Si_Ink_Mist 的 Component3/5/14）；
- 数字编号直写：`TextureOverride<N>` section 内直接出现 `component_id` 赋值（典型为 `if $v010 && DRAW_TYPE == 4` 守卫块内的 `$\EFMIv1\component_id = <cid>`，如 Tangtang Lil Undead）时，该 section 本身就是正式组件入口——走与命名入口一致的 `run =` / `Callback_Component_DrawCustom` draw 关联路径，不再要求 `post run` 间接结构；
- 原生 XXMI / SSMT CrossIB 直写：`TextureOverride_<hash>_<count>` 与 `TextureOverride_LOD0.<hash>_<count>_<first>`（按局部骨骼调色板映射）；
- 手写 TextureOverride 直写：`TextureOverride_IB_<hash>_<名称>_Component1`（hash/计数在 section 内 `hash =`、`match_index_count =`），以及任何直接包含 `drawindexed` 行的 `TextureOverride*` 段（如 `TextureOverrideEndministratorNear`、`TextureOverrideUpper_LOD0`）；
- 绘制语句同时支持 `drawindexed = <count>, <first>, 0` 与 `drawindexedinstanced = <count>, INSTANCE_COUNT, <first>, ...`，其中 count/first 可以是先行赋值的 `$var` 整数变量（如 `$count = 81654` + `drawindexedinstanced = $count,1,0,0,0`，以及对象系统 mod 中 `drawindexed = $v034, $v037, 0` 这类在 `run =` 调用点之间逐臂赋值的参数对）；回放目标 section 内的 `run = <helper>` 会携带调用方的 buffer 绑定、条件栈与变量表递归展开。`if` 块内的整数变量赋值按**分支作用域**生效：赋值对同一分支臂内后续的 `run =` / `drawindexed` 可见，不会泄漏到 `elif/else` 兄弟臂；`endif` 后只保留默认状态实际会执行臂的终态，含 `ps->`/`vs->` 等运行时探针的不可求值分支在 `endif` 后恢复进入分支前的值。因此对象系统 mod 可以在每个 shader 分支内临时设置 `$v954/$v955` draw range，而不会把上一条分支的 stale range 错用到当前绘制；
- 贴图绑定除 `Resource\EFMITTL\*` / `Resource\RabbitFx\*` 外，也兼容单层/多层辅助贴图 CommandList（`run = CommandListSetTextures*`、`CommandListZfModifiedTextureSlotsApply_*`、`CommandList*Material*`）、资源别名间接引用（`ResourceSelectedDiffuse = ref Resource_Texture_*`）、非绘制 helper 中直接绑定最终资源的高槽位 `ps-t70/71/72`（常见于 RabbitFX save/bind/restore 包装，按资源名/DDS 语义推断 Diffuse、LightMap、NormalMap）、`ps-t*->Format == DXGI_FORMAT_*` 格式提示、DDS 文件头 DXGI 格式探测，以及 `[TextureOverride_Texture*]` 的组件范围回退；非绘制辅助 CommandList 中由用户开关嵌套 `if/elif/else` 选择的直接 `ps-t* = ref Resource*` 绑定会保留为按条件分派的 `color_bindings`，运行时/LOD/着色器 pass 守卫会被滤除，默认态分支仍只写基础贴图，非默认分支才生成材质变体；
- 对同一绘制前以不同 GPU pass 为条件的贴图分支，若静态默认分支只绑定底色，且另一分支通过正向 DXGI 判断明确绑定同一底色及完整 P/N，转换器会补齐缺失的 P/N。候选不唯一或改用了其它底色时保留默认分支；后续槽位还原会清除补齐的绑定。
- 拆分图集的 UV 识别要求计算着色器把换算结果写回绘制使用的顶点常量缓冲区，并且命令表能把换算、绘制条件和材质贴图对应起来。
- 同目录下非 `DISABLED*` 的 `IBSkip*.ini` 中的 `handling = skip` 节会自动吸收为空绘制隐藏组件，确保原皮中被跳过但未在主 INI 重绘的子部件（例如 `cloth_02`/`cloth_05`）同步隐藏。兄弟 `LOD*.ini` 中重复声明同一 Component 的 entrypoint 时，主 INI 的 LOD0 entrypoint 优先，次级 LOD 文件不会被误当作替换主网格重放。

INI 不是标准键值配置，很多 section 是命令脚本。当前解析器会同时保存：

- `kv`：标准 `key=value` 行；
- `lines`：命令式原始行，用于 `drawindexed`、条件判断和 merged-skeleton 初始化。

## Component 和资源

Component 由 EFMI command list 定义，常见字段：

- `match_hash` 或对应 hash；
- `match_index_count`：用于匹配官方 mesh 的总 index count；
- `match_first_index` / `match_first_vertex`；
- `vb0 = Resource_...` 或 `vb0 = ref Resource_...`；
- `ib = Resource_...` 或 `ib = ref Resource_...`；
- 贴图引用，例如 `Resource\EFMITTL\Diffuse = ref Resource-...`。

`[Resource*]` 给出二进制文件路径、stride/format/type。当前解析器支持：

- `vb0 = Resource_X`
- `vb0 = ref Resource_X`
- `ib = Resource_X`
- `ib = ref Resource_X`
- 资源名只要求 `Resource` 前缀（`Resource87ef5d44Position`、`Resource-CH_...` 都合法，不限定 `Resource_` 下划线形式）；
- `post <Resource> = copy_desc <Source>` 运行时别名（如 Fadmin 的 `post Resource_X = copy_desc Resource_X_0`）：解析期把源的 filename/stride 继承到别名上，使 buffer 解码能直接找到磁盘文件。

不要把 `ref` 当成已经解开的别名；它只是资源引用语法。

## Draw range

一个 Component 可以有多条 `drawindexed`。每条 draw 记录：

- `count`：使用多少个 index；
- `first`：起始 index offset；
- 条件表达式：决定默认状态是否显示；
- mesh name：通常来自 `if ... checktextureoverride ...` 附近上下文；
- INI 注释里的 vertex count：只作为审计线索，不能直接当作真实 unique vertex count。

当前重建会为每个 draw range 生成一个独立 mesh。暂时按 `np.unique(ib[first:first+count])` 提取 compact vertex set；这意味着共享顶点或异常 draw range 必须单独审计。`vb0/vb1/vb2` 不要求等长：D3D11 各 vertex stream 本来可以独立定长，合法 mod 可能复用长 position/blend stream 同时绑定较短的 UV stream（Si_Ink_Mist Component14）；校验标准是 draw range 实际引用的最大 vertex index 不得越出最短 stream，而不是所有 stream 长度相等。

EFMI 1.45/1.46 样例中已确认 command list 是状态式的：同一个 `CommandList_Draw_Component<N>` 内可以在两条 draw 之间重新绑定 `ib/vb0/vb1/vb2`，也可以重新绑定 RabbitFx/EFMITTL/ps-t* 贴图。解析器按 draw 保存 resource/texture snapshot，且只有非 LOD0 分支（如 `$lod_level == 1`）不覆盖 LOD0 buffer；`if $lod_level == 0` 内的跨组件 buffer 切换必须正常更新 `vb0/vb1/vb2`（否则会用错误组件的 VB 解码新 IB 导致几何炸模）。在 Raw XXMI 的 `if $var == N` 分支内，`ps-t*` 贴图绑定严格按分支作用域隔离，避免自定义发型贴图泄漏到原皮分支。
- 外部 draw callback 内 `run = CommandList_SetTextures_ComponentN` 这类无 draw RabbitFX 贴图路由 helper 会在回放时把基础 `Resource\RabbitFx\*` 贴图与用户开关条件臂（如 `$s6/$s7` 的 `if/elif/else` 资源选择）传入后续 draw 的 `texture_refs` / `color_bindings`；`ps == <shadow filter>` / `rt_width == rt_height`（含 `||` 组合）按 shadow-pass 剪枝，`ps != <shadow filter> && rt_width != rt_height` 作为颜色 pass 保留。shadow filter token 由 Mod 自身声明推断（shadow 命名变量/常量、含 `shadow` 的 shader override `filter_index` 或 shadow 顶点缓冲绑定），不硬编码具体数字。

`drawindexed = 0, 0, 0` 是空绘制；`count <= 3` 的三角形在角色样例中是隐藏原组件的退化占位，不作为可见几何重建，但解析器会在 Component 上累计 `degenerate_draw_count` 作为“确实出现过退化 draw”的证据。匹配了官方 mesh 但没有重建 draw 的 Component 仍会在导出时隐藏对应官方 mesh。

已支持两种 TTL 半透明 draw 记述：旧的 `; EFMI TTL: drawindexed...` 注释形式，以及 EFMI 1.46 的：

```ini
$\EFMITTL\first = <first>
$\EFMITTL\count = <count>
run = CommandList\EFMITTL\Draw
```

TTL alpha、mask channel、lit/unlit 分支和精确 render queue 仍不是完整复刻；当前导出是透明材质近似，并在报告中记录 warning。

`run = CustomShader...` / `run = CommandList...Draw` 这类外部 command list 会继承调用点的 Component、buffer 和 texture 状态。转换器可以提取其中的几何和贴图绑定，但不会复刻自定义 HLSL、blend factor、compute shader 或 XXMI 菜单/UI。

KatFXMatcap/材质采样器的 Clear/Set 分支在解析层仍按「每条材质状态一份 draw」展开，因此同一条 `(first, count)` 几何可能在复杂嵌套颜色分支中复制出大量实例。此类 draw 现在带有 `material_variant=True` 和展开前的 `geometry_conditions`；前者说明复制只用于表达条件贴图绑定，后者才是几何本身的外部可见性条件。需要几何语义的消费者（如 BEM 转换）应按这两个字段折叠变体，需要材质状态的消费者仍可读取完整 `conditions` 与 `texture_refs`。

## Index buffer

已验证格式：

- `DXGI_FORMAT_R32_UINT` / 简写 `R32_UINT`（新版 XXMI/EFMI 工具）
- `DXGI_FORMAT_R16_UINT` / 简写 `R16_UINT`

stride 声明有两种语义：`2`/`4` 为单索引字节宽（新版工具），`6`/`12` 为三角形字节宽（旧版）。`format` 可能省略 `DXGI_FORMAT_` 前缀；解码必须做后缀归一化并同时接受两种 stride 语义（2026-11-27 修复前严格匹配完整前缀+三角形 stride，导致简写声明的 R32 IB 按 uint16 误读——索引与 0 交替排列，一半三角形退化、剩余乱连接形成跨越包围盒的超长边，是测试集批量炸模的根因）。

注意：`studio/pipeline/efmi/parser.py` 早期版本固定按 `uint32` 解码。梨诺 样例的 IB 是 `R16_UINT`，旧解码会把两个 index 拼错，造成严重网格错乱。当前代码按 resource `format`/stride 分派。

## Vertex buffer

当前静态重建需要：

- position；
- UV（转换为 Blender/EFF 方向时使用 `v = 1 - v`）；
- encoded normals；
- blend weights；
- blend indices。

具体 stride/layout 由 Resource 定义和解析器判断。新样例接入时必须先写 summary/audit，不能直接假定同 stride。

### 已验证的字节级布局（与 nahida-desktop 逆向独立互证，2026-11-29）

以下布局同时经本仓库样例与 nahida-desktop 模型查看器（对 EFMI 计算着色器
蒙皮管线的逆向）验证，两处实现一致：

- **VB0 基础顶点（t110），stride 16**：byte 0-11 为 float3 位置；byte 12-15
  为 uint32 打包法线——**10-bit 八面体编码**：x = bits[0:10]、y = bits[10:20]
  （各按 10 位有符号展开后除以 511），z = `1-|x|-|y|` 并做八面体折叠，最后归一化。
- **VB2 typed blend（t111），stride 16**：byte 0-7 为 4×u16 归一化权重
  （÷65535），byte 8-15 为 4×u16 骨骼索引。
- **VB2 compact blend，stride 12**：byte 0-7 同上权重；byte 8-11 为一个 u32
  内按字节打包的 4 个骨骼索引（`indices & 0xff` 等），因此 compact 的每顶点
  骨骼空间 ≤256。注意 typed 与 compact 两种 compute shader 变体的法线
  swizzle 方向相反（`(x,-z,y)` vs `(x,z,-y)`）。
- **pose 缓冲（t112），每骨骼每帧 stride 56**：float3 scale + float3 平移 +
  float4 qr（实部四元数）+ float4 qd（对偶四元数），即带缩放的对偶四元数
  蒙皮。缓冲布局为 `frameCount × boneCount` 个 entry，帧间线性插值
  （`frame`/`frame+1` 两个 pose 按时间小数混合，四元数点积为负时先翻号）。
  蒙皮在 compute shader 内完成，输入坐标 swizzle 为 `(x,z,-y)`，输出
  `(x,-z,y)`。本解析器目前不消费 pose 缓冲（静态重建用 bind pose），
  记录格式事实备交叉验证与动画研究。

merged skeleton 的 pose 侧语义（nahida 逆向，与本仓库全局槽位表结论互证）：
组件各自持有 pose 缓冲时，游戏侧按组件顺序把各缓冲**拼接进单一调色板**，
组件 boneOffset 为前序所有组件骨骼数之和；因此 VB2 中的组件局部骨骼索引
加上所属组件的 boneOffset 才是全局槽位。**参与合并的所有 pose 缓冲帧数
必须一致**，否则整套蒙皮不成立（nahida 实现中直接放弃变形器）。

## 条件表达式

样例中已见到的默认状态表达形式：

- `$flag` / `$\ns\flag`：非 0 为真（支持带命名空间路径的全局 UI 变量）；
- `!$flag` / `!($flag)`：0 为真；
- `$var == N`、`!=`、`>`、`<`、`>=`、`<=`；
- `&&` / `||` 组合（含 `[CommandListProcessToggles]` 中的复合别名赋值，如 `$alias = ($swapvar_toggle_0 == -1) && ($swapvar_toggle_7 == -1)`）。

`parse_mod()`（配合统一的开关状态解析模块 `studio/pipeline/efmi/switch_states.py`）会从前置 `global $xxx = N`、`[Constants]` 里的未注释 `global` 语句，以及 `[CommandListProcessToggles]` 的单变量与复合条件求值收集默认状态并生成 `toggle_aliases`（同源变量的多个互斥复合表达式自动折叠为单个多态开关，零值裸变量在默认态视为隐藏）。当活跃 INI 被自动化改写、persist 默认值只残留在主 INI 的 backup/original/persist 副本中时，这些副本的 `[Constants]` 只作为缺失默认值补源；活跃 INI 中仍存在的声明优先。`global` 初始值不等于最终默认值；梨诺、CB2057 等样例大量 `$draw_*`/随机别名变量会先写成 1，再由 `CommandListProcessToggles` 计算为 0/1。`default_condition_visible()` 仍只是默认状态近似：未知变量按可见处理，不猜测。

### 方向嵌套循环状态机与泛化翻译层（Tangtang 类 EFMI v1 技能轮盘换装）

Tangtang Lil Undead 等 EFMI v1 风格 mod 用游戏内技能轮盘驱动换装，其状态机写法与扁平 `if/elif/else` 链不同：每个状态的赋值嵌套在方向判断内（左/右键正反向走环），外层再套槽位条件：

```
if $v107 == 0 && $v105 == 1
    if $v039 == 0
        if $v106 >= 0
            $v039 = 1     ; 正向：0 -> 1
        else
            $v039 = 4     ; 反向：0 -> 4
        endif
    elif $v039 == 1
        ...
    else
        $v039 = 0         ; 防御性复位
    endif
endif
```

`studio/pipeline/efmi/panel_cycles.py` 的 `_directional_cycles` 识别此模式：要求所有状态显式 `elif` 列出、正向边形成单一闭环且状态连续；识别出的变量域直接进入 `key_swaps` 成为多态开关（不再依赖 draw 条件直接引用——Tangtang 的 draw 条件只引用派生布尔变量）。

配套的**泛化翻译层**提取位于 `studio/pipeline/efmi/toggles.py`：任意 `[CommandList*]`（不限于 `[CommandListProcessToggles]`）中满足以下条件的变量被视为纯派生 flag——全部写入点无条件（无 `if` 上下文）、赋值同一布尔表达式、表达式引用的变量闭合于已知域变量或已提取别名。这类变量生成 `['expr', ...]` 别名，导出端布尔求解器递归代入展开，支持链式派生（如 `$v025 = $v043 && $v073`，两者本身也是派生）。带条件写入的变量（状态机变量、reset flag）不会被误吸收。


## Shape Keys 池化位置缓冲（EFMIv1 ShapeKeys 系统）

部分 mod（如 Rossi writing 系）使用 EFMIv1 的 shape key 形变系统：

```ini
[CommandList_Draw_Component3]
vb0 = ref Pool_ShapeKeyedPositionsRW[$shapekeyed_position_uid]
vb3 = ref Pool_ShapeKeyedPositionsRW[$shapekeyed_position_uid]
```

`vb0`/`vb3` 不绑定静态 `Resource_*`，而是绑定运行时池化 RW 缓冲——游戏运行时
由 `CommandList_ShapeKeys_*` 系列将形变后的位置写入该池。池的初始内容复制自
组件基础 `Resource_ComponentN_VB0`，因此静态重建的正确输入就是该基础缓冲
（bind pose 正确）；shape key 运行时变形效果本身超出静态转换范围，属于
EFF blendshape 的后续增强方向。伴随资源通常还有
`ComponentN_ShapeKeyBatchConfigs.buf` / `ShapeKeyVertexIds.buf` / `ShapeKeyVertexOffsets.buf`。

注意 bind 解析：此类行不匹配 `Resource_` 前缀，vertex buffer 键会缺失，
重建时必须回退到 `Resource_ComponentN_VB0`，而不是按"数据缺失"丢弃组件。

对象系统组件的原版几何保持语义：当 `TextureOverride` 声明 `$\EFMIv1\skip_skeleton_override = 1`，或 callback 命令列表为空（仅 `run = CommandList\EFMIv1\OverrideTextures`）、或绘制仅为 `drawindexed = INDEX_COUNT, FIRST_INDEX, 0` 透传时，该组件在运行时使用**游戏原版几何**绘制（3DMigoto 保留原始管线 ib/vb 绑定），mod 不提供替换网格——转换器正确行为是不输出替换几何，让官方部件保持原皮（典型如 Tangtang 的 fur/eyebrow/eyeshadow/cloth_02/cloth_04）。此类 mod 中可能存在顶点规格与官方完全一致的未引用 `Resource*` 缓冲（作者导出残留的死数据），不应据此反推几何绑定关系。`CommandList\EFMIv1\OverrideTextures` 属于 XXMI 内置核心库、不随 mod 分发，其贴图覆盖语义超出静态解析范围。

对象系统风格的 mod（如 Tangtang Lil Undead）使用数字编号池 + 显式 copy 初始化：

```ini
[CommandList020]  ; shape-key 初始化，按 `$v004 = <component_id>` 段归属
$v021 = $v004 * $\EFMIv1\cfg_sk_max_lod_level_count
Pool008[$v021] = copy Resource033   ; 静态基础位置缓冲的运行时副本
```

解析器预扫描全部命令列表收集 `Pool<NNN>[...] = copy <Resource*>` 初始化（按前行
`$v004 = <cid>` 赋值归属组件），`vb0/vb1/vb2/vb3/ib = ref Pool<NNN>[...]` 绑定据此
回退到 copy 源静态资源；shape key 运行时形变仍超出静态转换范围。

### 稀疏增量字节格式（nahida-desktop 逆向，2026-11-29 记录）

shape key 形变是**稀疏顶点增量**，三个伴随缓冲的布局：

- `ShapeKeyBatchConfigs.buf`：固定 **(2+33)×16 = 560 字节**。byte 32 处的 u32
  是 batchStart 基址；byte 48 起是 128 个 u32 的范围表（按 shape key id 索引，
  上限 127 个 key + 末尾哨兵）。key N 的 entry 区间为
  `[batchStart + table[N], batchStart + table[N+1])`。
- `ShapeKeyVertexIds.buf`：每 entry 一个 u32 顶点索引（stride 4）。
- `ShapeKeyVertexOffsets.buf`：每 entry 三个 float16（xyz 位置增量），
  共 6 字节；entry 总数 = ids 数，要求 `offsets 字节数 == ids 条目数 × 6`。
- 应用方式：蒙皮**之前**对基础位置按 id 稀疏累加增量；同一 key 可跨多个
  component 的段合并。

驱动语义：部分呼吸/摆动类 shape key 值由 `(sin($var+phase)+1)/2` 形式的正弦表达式驱动
（`phase` 可省略），`$var` 是随时间累加的变量，速率与环绕点由 INI 中的 accumulator 赋值决定；
而用户可控滑条与 `[Present]` 服装联动形变则由 `studio/pipeline/efmi/packed_shapes.py` 与 `deformers.py` 提取增量数据及驱动参数，导出为 EFF Format 3 `[Control*]`/`[Binding*]` 或 BEM 1.3 `mesh_deformations`。

## merged skeleton 与非合并骨架（Non-Merged-Skeleton / CrossIB）

`[CommandListInitializeMergedSkeleton]` 不是每个 Component 的私有 palette，而是全局共享槽位表。关键字段：

```ini
$component_id = <cid>
$Pool_MergedSkeleton_Component_VertexGroupOffsets[$component_id] = <offset>
$Pool_MergedSkeleton_Component_VertexGroupCounts[$component_id] = <count>
```

手写包（如赛希）也可以直接写字面量下标 `$Pool_MergedSkeleton_Component_VertexGroupOffsets[0] = 0`，此时方括号内的数字即组件号。

语义：

- 每个 Component 在全局 merged-skeleton 数组中占 `[offset, offset+count)`；
- draw 中 vertex group 的数字值是这个全局 slot；
- 一个 Component 的顶点可能引用另一个 Component 范围内的骨骼 slot，例如衣服 mesh 借身体骨；
- 因此不能只用“当前 Component 的 offset/count”解释所有 vertex group；
- hash 未知的拆分替换组件仍可能占有一段完整 palette。若多个组件的 `match_first_index/match_index_count` 恰好无缝覆盖同一个原生组件的原始 index buffer，且 merged count 等于该原生组件的 palette 宽度，BEM slot resolver 可把这些区间推断为同一 donor palette 的副本；该推断只服务骨骼 slot 解译，不等于几何 hash 匹配成功。

**非合并骨架（无 `[CommandListInitializeMergedSkeleton]` 的 EFMI / VELO CrossIB 包）**：

- 这类包（如 `CB2057` 诀、`A537D9` 弭弗、`2DD045` 莱万汀 Twin Flames、`1548EA` 弹弓比基尼、`D477A2` 洁尔佩塔）的 `VB2` 多为 `stride=12`（u8 局部骨骼索引）或 `stride=4`（u32 单骨刚性索引），索引都是**从 0 开始的组件局部编号**；
- `studio/pipeline/blender/reconstruct.py` 在缺少 `[CommandListInitializeMergedSkeleton]` 时必须为每个 Component 分配互不重叠的全局槽位基址 `cid * 4096`，否则所有组件 `offset = 0` 会在 `bone_names.py` / `audits/exported_bone_sources.py` 中相互覆盖，导致身体/服装顶点绑到其他组件的骨骼上（实机表现为严重炸模或姿态扭曲）；
- 跨组件借用 buffer（例如 VELO CrossIB 中 Consumer `Component 3` 绑定 `vb2 = ref Resource_Component0_VB2`）在非合并骨架模式下必须按 `vb2` 源组件 ID（`src_cid * 4096`）加偏置，而不是按调用方 `cid * 4096`；
- VELO CrossIB 的 Provider 组件在 `vs == 200 || vs == 201 || vs == 204 || vs == 205`（或 `$slot_pass` / `$efmi_guard_*_pass` 同等非主色 pass）中绘制被借用 submesh，而 Consumer 组件在 `vs == 202 || vs == 203`（主色 pass）重绘同一几何；转换器过滤纯非主色 pass 的重复绘制，避免衣服与皮肤在主色 pass 叠模 z-fighting，并在默认可见性/开关提取时忽略 `$slot_pass`/`$efmi_guard_*_pass`/`vs`/`$lod_level` 等运行时 pass 守卫变量。

`studio/pipeline/shared/bone_slots.py`（`studio/pipeline/blender/bone_slots.py` 重导出）负责把全局 slot 映射到官方 EFF mesh palette 的 local index 和 bone path，并硬性校验各组件全局 slot 不可冲突。官方 mesh 匹配必须包含 `*_lod0*.mesh`，不能只匹配严格的 `*_lod0.mesh`；Ardelia 的高质量 fur mesh 文件名是 `S_actor_ardelia_fur_01_lod0_20.mesh`，component12/13 分别对应它内部两个 submesh。匹配按 lod0→lod4 全档扫描（先整 mesh、再 submesh），因此只携带 LOD1/LOD2 入口的 mod 仍能绑定到正确档位的官方 mesh 并取其 palette；若同一 mesh 族（去 `_lodN` 后缀）被多个组件分别匹配到不同 LOD 文件，保留最低 LOD 档位的组件、丢弃其余（重建几何本来就发布到全部 LOD，重复绑定会双重覆盖）。

同一骨骼 path 可能重复出现在多个 Component palette。`studio/pipeline/blender/bone_names.py` 会在同一个 mesh object 内合并这些完全同 path 的重复 vertex group；否则 Blender 会自动生成 `<bone>.001` 名称，导出器会把它误当成不存在的骨骼。不同 path 但 leaf 相同的骨骼仍保留确定性后缀。

## EFF bone_sources 约束

导出给游戏运行时使用时，Format 3 mesh 的每个骨骼 path 还要有一个 `bone_sources` donor，表示该 palette entry 来自哪个官方 mesh/slot。

约束：

- 同一 bone path 可能出现在多个官方 mesh palette 中；
- merged slot 的 donor 必须取该 slot 所属 Component 对应的官方 mesh；
- 不能从共享骨架的所有 Mesh 候选里随便取第一个；
- 错误的 donor 在 Blender rest pose 下通常看不出，但游戏运行时会产生拉丝。

当前元数据链路：

1. `studio/pipeline/shared/bone_slots.py`：slot → Component → official palette；
2. `studio/pipeline/blender/bone_names.py`：vertex group → slot/path/component；
3. `studio/pipeline/blender/export/entry.py`：按对象限定 candidate catalog；
4. `studio/pipeline/blender/audits/exported_bone_sources.py`：导出后逐 vertex group 审计。

## 贴图资源语义

### 官方贴图后缀体系（解包 `.mat` 权威映射，2026-11-29 挖掘）

终末地官方贴图命名是系统化的：`T_actor_<角色>_<部位>_<序号>_<后缀>`。
以下「后缀 → 材质槽」映射从 `inputs/eff-character-sources` 全部角色的 `.mat`
文件统计得出（`.mat` 是权威来源，直接写明每个槽位绑定的贴图）：

| 后缀 | 材质槽 | 用途 |
|---|---|---|
| `_D` | `_BaseMap`（另有 `_ShadowLutTex`/`_EmotionMap` 特例） | 漫反射 albedo |
| `_RD` | `_DiffRampMap` | diffuse ramp（窄条，alpha 为受光覆盖率） |
| `_RS` | `_SpecRampMap` | specular ramp（2D，alpha 全不透明） |
| `_N` | `_BumpMap` | 法线 |
| `_HN` | `_SplitNormalMap` | 拆分法线（发型等） |
| `_P` | `_MetallicGlossMap` | 金属度/光泽打包图（社区惯称 "lightmap"） |
| `_ST` | `_OutlineMask` / `_StrokeMap` | 描边遮罩/笔触 |
| `_E` | `_EmissionMap` | 自发光 |
| `_lut_D` | `_ShadowLutTex` | 阴影色阶 LUT |
| `_cm_M` | `_SDFMask` | 面部 SDF 遮罩 |
| `_SDF` | `_SDFLightmap` | 面部 SDF 光照图 |
| `_hl_M` | `_HighlightMap` | 高光（面部等） |
| `_sw_M` | `_HairBrowMask` | 眉发遮罩 |
| `_MRO` | `_MROMap` | 金属/粗糙度/遮罩打包 |
| `_M` | 多用途（`_LineMap`/mask/`_MainTex` 等） | **歧义后缀**，不能仅凭名字分类 |

mod 贴图常沿用官方命名，该表是分类器的第一优先级依据；`_M` 歧义与命名
不合规的自定义贴图才需要像素内容启发式兜底。`.mat` 还带有完整 shader 参数
（`float._AlphaClipThreshold`、`_BlendMode`、各向异性参数等）与
`texture_scale/offset`，是 donor 材质参数校正的权威输入。

### mod 内的两类贴图机制

当前样例里至少有两类贴图机制，不能混为一谈：

1. `CommandList*TexturesBeginC*` / RabbitFx 或 EFMITTL 命名资源，例如 `Resource_body_DiffuseMap`、`Resource_body_NormalMap`、`Resource_body_LightMap`。这类资源与 draw command 直接绑定，是第一优先级的语义化材质输入。
2. `TextureOverride_Texture*` + `Textures/Components-* t=<hash> *.dds`。这类文件按 3dmigoto texture hash 在 `$object_detected` 时替换原 texture，文件名只说明受影响 Component 集合，不直接说明 `_BaseMap`/`_BumpMap` 等材质槽。
   - **重要实测结论（`_EmissionMap` 与 `9750205d` 表情叠加图均同为 `BC7-sRGB`）**：终末地组件常同时拥有多张 `BC7-sRGB` 贴图——`_EmissionMap`（90–100% 纯黑，仅局部发光色块，常排在前面）、全局共用 2×2 透明脸部表情叠加图 `t=9750205d`（83.9% 像素透明，含红晕与眼部阴影），以及真正的 `_BaseMap`。解析器现对未命名 `BC7-sRGB` 做 32×32 RGBA 缩略采样：高透明叠加图（`trans_alpha > 65%` 且 `alpha_mean < 0.30`）与 `9750205d` 直接排除出漫反射；极暗稀疏图（`rgb_mean_max < 0.03` 且 `nonzero < 12%`）归类为 `Emissive`（映射至 `_EmissionMap`）；多候选按分辨率与非零覆盖率优选；同时支持主 INI 内 `[TextureOverride_IB_*]` `handling = skip`、`drawindexed = INDEX_COUNT` 共享原生透传段、`$color` 条件分支默认贴图保留，以及 `$outfit_draw` 变量分发式 `[TextureOverride_Texture*]` 绑定。

当前第一版 EFF 材质映射：

- `Diffuse → _BaseMap`（仅当源官方材质存在 `_BaseMap` 槽时写入；不存在时跳过并记 warning，避免无 `_BaseMap` 特殊材质导出报错）
- `Emissive → _EmissionMap`（次选 `_EmissiveTex`，仅当源官方材质存在对应槽时写入）
- `NormalMap → _BumpMap`；donor material 没有 `_BumpMap` 但有 `_SplitNormalMap` 时使用 `_SplitNormalMap`；两者都不存在时跳过并记录 warning，不能强行创建一个上游 exporter 无法证明的 normal slot
- `LightMap → _MetallicGlossMap`（语义近似，过滤 `<512×512` 与全黑掩码图，需要实机验证）
- `FXMap` / `Cutout`（绑定至 `ps-t61` / `ps-t116`）由 `studio/pipeline/blender/export/cutouts.py` 在 DirectX UV 空间采样并按开关状态裁剪紧缩三角面；其余未证明对应槽位的 `Mask` 跳过并记录 warning；`CommandList\RabbitFX\SetTextures`/`Run` 属于外部 XXMI 运行时辅助插件（不在 mod INI 内定义），mod 中的 `Resource\RabbitFX\Diffuse/NormalMap/LightMap` 已由直接正则解析。

## 空绘制/隐藏替换

有些 Component 会匹配官方 mesh，但没有 draw range 或只用于拦截原生绘制。当前样例已验证：

- 庄方宜：`Component2 → hairshadow_01`，`Component8 → cloth_02`；
- 梨诺：`Component17 → cloth_02`。

这些不是解析漏掉的 mesh；导出时应对目标 official mesh 输出 `handling=skip`/隐藏替换语义。

## 新样例接入检查清单

1. 跑 `parse_mod()` 并写 `*-parsed-summary.json`；
2. 确认 INI 入口文件名、默认值、Component 数量、资源绑定；
3. 检查 VB/IB format 和 stride；
4. 跑 `studio/pipeline/shared/bone_slots.py`，确认每个 Component 都能匹配官方 mesh 或明确属于隐藏替换（或静态无骨骼 `wpn_*` 武器网格）；
5. 对比 draw count、triangle count、commented vertex count 和重建 unique vertex count；
6. 再进入 Blender 重建和导出。
### 已验证的面板循环与打包切线

面板按钮可以在命令段内用整数加一和上限回绕表达状态循环。应依据写入逻辑确定完整值域，再用各个绘制谓词计算每态可见的部件集合。没有可见部件的状态仍是有效选项。Si OG GUI v1.1 的袖子源值为 -1、0、1，对应 3、1、0 个受控部件。

面板还可以用显式的 `if/elif/else` 逐态赋值形成闭环。取得完整值域后，应在这个值域内计算 `!=` 的补集。B841EE3125 的鞋型值域为 0–3，其中 `!= 1` 覆盖 0、2、3。显隐标志也可能在同一命令后段被覆盖，例如宽袖在身体状态 2、3 下被清零。

计算着色器的有效绑定要在实际执行的 `Dispatch` 处读取。调用方和辅助命令可设置叠层与透明度，着色器段本身可绑定底图和输出，并在派发后清空槽位。比较命名空间变量时忽略大小写，生成材质条件时沿用源 INI 声明的拼写，避免同一变量形成重复开关。Raw CrossIB 的 `Resource*` 引用同样按大小写不敏感归一到已声明资源名（例如 `Resource-body01_a_d` → `Resource-Body01_A_D`），否则贴图会因找不到 filename 被静默丢弃。

只调用 `CommandList\EFMIv1\OverrideTextures` / `CommandList\RabbitFX\*` 或仅做 `$object_detected = 1` 探测、且不含 `handling = skip` / 几何绘制指令的入口均属于直通组件（`texture_only_passthrough`），保留原版网格绘制并对其应用已解析的贴图覆盖，不能仅凭没有替换 draw 就隐藏该组件。对于 Raw CrossIB 中将 `handling = skip` 写在条件分支内（如 `if $gui03_ears == 0: handling = skip` 或 `if $swapkey3 == 0: handling = skip`）的入口，补集状态仍绘制原版网格，导出器自动为补集状态补齐原版网格副本（含 `else` 分支贴图）；`CommandList*Init*` 中绑定的中性默认资源别名（如 `ResourceColorAtlasActive = ref Resource-...-DiffuseMap`）也会在 `ps-t*` 贴图类型推断时穿透还原。

主 INI 的 `TextureOverride` 可通过 `this = Resource*` 或 `this = ref Resource*` 替换纹理。当前支持无条件赋值和单层 `if $object_detected` 守卫。对已验证的 BC7 sRGB、BC7 线性和 BC5 线性官方纹理，从 manifest 指向的压缩流读取 mip 0，与 D3D11 纹理描述符依次计算 CRC32C，据此匹配官方材质引用。遇到同一哈希的冲突绑定、其他条件分支或未命中的哈希时，保留诊断信息。

对于带 bit 30 打包标志的 16 字节 VB0，末尾 32 位字的低两个 10 位字段表示八面体法线，第三个 10 位字段表示切线方向，bit 31 表示手性。方宜 Component 4 的 39,795 个源顶点均有该标志。
手写的 TextureOverride 可以仅声明原生 hash 和 match_index_count，将 drawindexedinstanced 委托给多级 CommandList。应跟踪最终绘制时的 IB/VB 绑定。只有纹理替换与 EFMI 框架调用的 DDS 包可以作为纯贴图跳过。
语料预扫的 pose_t112 结构标记要求同一命令段绑定 cs-t110、cs-t111、cs-t112 和 cs-u5，对应基础顶点、蒙皮、姿态和输出。gs-t112 面板文字、ps-t112 遮罩与深度各自属于独立着色阶段。
面板按钮可以先对命名空间变量加一，再在大于上限时回到起点。若仅一个命名空间声明该全局变量，局部绘制中的短变量名沿用同一值域。

The SiBoss compute pass reads each mapping row as one global author joint followed by native-palette coefficients. Pool entries declare the row and column counts per component and source tier. Components may use joints outside their own mapping table. The full, mid, far and player-far streams address different native palettes.

材质命令可以先把 DDS 资源绑定到 ResourceD、ResourceN、ResourceL，再由另一条命令写入像素着色器槽位。解析时按绘制顺序跟踪这些绑定。遇到条件分支时，各分支从入口处的材质开始，分支结束后的绘制继续使用实际选中分支的材质。

直接采样材质命令（如 `CommandListSetTexturesComponent*`、`CommandListSkinSlots` / `CommandListClothSlots`）可先采样 `Resource*Diffuse/NormalMap/LightMap` 或短角色名 `ResourceCurrentD/N/M` 并在同一命令末尾将其清零；解析器在调用点先采样再清零，忽略仅含渲染 Pass/着色器状态变量（如 `$pass`、`$lod_level`、`vs`）的外层守卫，并在赋予非文件备份资源时清空该槽位防止跨绘制泄漏。对于在同段内先按命名空间/叶名开关变量赋值 `ResourceCurrentD/L/N`（含跨命名空间别名 `Resource\<ns>\CurrentD/L/N` 与一级选择辅助命令 `run = CommandList\<ns>\Choose*`）再绑定 `ps-t*` 的自包含材质命令（如 `CommandListBind_*`），解析器直接内联提取其多色材质选择并在非纹理辅助命令（如姿态/交互绑定）间保持生效，直至遇到恢复/清零命令；内部渲染变量 `$pass` 不导出为用户开关。

对于按 `$\EFMIv1\component_id == N` 或绘制段内唯一组件作用域变量（如 `$texture_scope = 1/2`）分发 `this = Resource*` / `run = CommandListMaterial_*` 的 `[TextureOverride*]`，解析器直接按目标组件号回收静态贴图及开关多色变体（不将非开关作用域变量误导为用户开关）。对于动态分发的编号 `[TextureOverride<N>]`（`post run = CommandListD<N>`），同一 `component_id` 出现多个 LOD 入口时保留 `match_index_count` 更高的高模入口，避免 LOD1 覆盖 LOD0 哈希与索引计数指纹。

### 通用 3DMigoto / EFMI 语义与扩展能力（2026-12 验证）

- **大小写不敏感键值与 `condition = 0` 占位热键**：非 `$` 前缀的普通 INI 配置项键名（如 `Key = 9`、`Type = cycle`、`Condition = 0`、`Handling = skip`、`Hash = ...`）统一按小写归一化解析；`$var` 变量名与 `data = "..."` 字符串保留原始大小写。当 `[Key*]` 段声明 `condition = 0` 时，保留其 `$var` 循环值域供面板开关导出，但清空物理热键绑定（`key = ''`），避免禁用热键占位抢占真实按键。
- **`persist` 状态变量与运行时守卫严格分离**：`[Constants]` 中声明为 `persist` 的变量、整数/浮点按键循环变量（`key_swaps`、`float_key_swaps`）以及 2D 面板开关变量一律归入用户状态（`persist_variables`），绝不进入运行时瞬态变量集 `dynamic_variables`；仅渲染 Pass、LOD 与在场检测标志（如 `$pass`、`$lod_level`、`$lod_detected`、`$mesh_lod`、`$object_detected`、`$slot_active`、`vs`）视为运行时状态。
- **`if / elif / else / endif` 先前分支取反累积与结构化材质变体**：`command_parser.py` 与 `raw_crossib.py` 均通过 `BranchTracker` 在 `elif` / `else if` / `else` 分支自动累积前序分支取反（`!(A) && B`、`!(A) && !(B)`）。不含 `drawindexed` 的用户开关条件块（含单变量与 `$a == X && $b == Y` 多变量合取、`else` 值域补集）若在各分支绑定不同贴图资源（跨 `Diffuse`、`NormalMap`、`LightMap`、`HighLightMap`、`Emissive` 等任意槽位），一律按结构识别为材质变体写入 `DrawRange.color_bindings`，仅将默认态命中的分支合入后续基础材质并在 `endif` 严格还原进入块前的贴图/缓冲快照。包含绘制调用的条件块在 `endif` 始终还原 `saved_tex`，并跟踪 `ps-t<N> = null` 与 `Resource*Backup*` 槽位备份恢复，确保局部 `ps-t*` / `RabbitFX` 绑定绝不污染组件级 `ComponentDef.texture_refs` 或前后相邻的原皮透传绘制。
- **动态裁剪遮罩（`cutout_refs`）与浮点 TTL 透明度表达式**：绘制作用域内绑定到 `ps-t61` / `ps-t116` / `ResourceCutoutSelected` / `FXMap` 的裁剪遮罩按激活条件栈记录到 `DrawRange.cutout_refs`。`$\EFMITTL\alpha` 同时计算默认值 `ttl_alpha`（支持引用 `persist` 浮点变量如 `$stocking_opacity / 0.3`、`$gauze_op * 10.2`）并保留原始代数表达式 `ttl_alpha_expr`；浮点循环值域独立记录在 `ParsedMod.float_key_swaps`。
- **`res` / `reference` 引用语法、不透明像素统计与官方哈希材质槽优先**：资源与槽位绑定全面接受 `ref` / `res` / `reference` 前缀。`ps-t*` 优先按资源名、官方后缀、文件名与 DDS 像素特征（`infer_texture_kind`，其中 `HighLightMap` 优先于 `LightMap`，`GlowMap`/`glow` 映射至 `Emissive`）判定槽位，再回退到槽号映射；支持 `.dds`/`.png`/`.jpg` 尺寸头解析。`BC7-sRGB` 采样仅在不透明纹素（`alpha > 16/255`）上统计亮度与非零占比，避免透明背景的稀疏 UV 贴图被误判为 `Emissive` 或丢弃；`[TextureOverride_Texture*]` 组件回退收集优先服从官方 `.texture-hashes.json` + `.mat` 权威槽位，排除 `_ParallaxTex` 等非基础材质槽与全黑零发光转储。`resolve_texture_sections` 放行任意纯运行时作用域守卫（如 `if $slot_active == 1`），并将用户开关控制的哈希贴图替换提取至 `ParsedMod.conditional_texture_overrides`。
- **静态无骨骼网格（`bones_count == 0`）、LOD 别名入口、跨命名空间形变与开关驱动形态键**：`load_mesh_buffers` 支持缺失 `vb2` 或 `vb2` 复用 `vb0` 的静态网格（返回 `(N, 0)` 权重/索引与 `blend_mode = 'static'`）；纯 `handling = skip` 的子网格覆盖标记 `ComponentDef.ib_skip_only = True`（如武器瞄具/配件隐藏）；叠加型 `CustomShader_*Emissive*` 同区间发光重绘自动折叠至主绘制的 `Emissive` 槽位。存在显式 `[TextureOverride_EntryPoint_*]` 时自动跳过未被引用的孤立 `CommandList_Draw_ComponentN`，并将指向已注册 LOD0 绘制段的 `_LOD1+` 入口标记为 LOD 别名。`packed_shapes.py` 与外部命名空间控制器查找支持跨 INI `$\Namespace\var` 插值形变；`deformers.py::scan_shape_controls` 提取 `ShapeControlSpec`（保留 `> 1.0` 滑条上限与 `[Present]` 开关驱动形态键映射 `driver_var` / `driver_values`）；严格同源同域同步翻转的冗余开关变量自动合一并继承面板行标签。

