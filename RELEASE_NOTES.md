# EFF Blender v0.50.44

- **多形态键与多动画导出大幅提速与瘦身**：
  - 形态键导出全面向量化（`foreach_get('co')` + NumPy 差分）并新增 `0.01 mm` 浮点微尘过滤，自动剔除未动顶点的浮点噪声。
  - `nativepack` TypeTree 改用定长 `RawArray` 直写 `BlendShapeVertex` 与向量化动画样本校验/打包，彻底消除百万级 Python 对象开销；骨骼动画逐帧采样时自动挂起无关网格求值。
  - 可编辑网格快照升级为 **EFFMESH v7（zlib 压缩封装）**，完全向下兼容旧版 v6 快照，并在旧版共享作者工具 DLL 下自动无损降级兼容；配合新版 `EFF_Native_Tools`（`eff_author_assets.dll`）时可同时开启原生 Mesh 128 KiB 倒置 LZ4 块压缩与 ACL 形态键自适应精度压缩。
- **VMD 动作 / 表情 / 舞台镜头导入导出全面升级**：
  - 集成 PMX 2.0/2.1 源骨架解析与高精度重定向（支持源骨架 FK/IK 求解、手指/肩膀/跨体型比例适配、多角色舞台与无损原版 VMD 镜头曲线 `camera.curve=1` 导出）。
  - 升级 VMD 表情映射与眼动/口型混合保幅，完善舞台镜头高度参考缩放模式与动画导出细节。

## EFF Blender v0.50.43

- 「导出」页签提供「导出所选 Mod」与「按列表导出」。「Mod 包详细」页签保存可手动增减的网格、骨架、特效、动画与物理组清单。
- 重复导出时复用未修改的贴图转换结果和网格文件。同一游戏目标下的相同网格共用一份资源，材质方案和网格副本各自保留 Part。
- 两个入口使用 Format 3 的 INI 脚本 v2（`script_version=2`）与紧凑装配（`assembly_version=1`），需要 **EFF v2.0.26 或更新版本**及配套共享作者工具。材质参数和材质关键帧导出为 `[Rule…]`。升级旧包的导出语法时，选齐资源后完整导出一次。
- 多骨骼粒子特效共用一份压缩的作者快照。新版插件可继续导入旧快照。重新导出后，`author=` 写在挂载关系上，`author_mount=` 指向副挂点。
- 新增可配置 VMD 表情查表（`vmd_face_map.json` / `EFF_VMD_FACE_MAP/1`，支持自定义映射表、原生通道直通与 Avatar 感知回退）以及「游戏表情通道」手动 K 帧与权重预览面板，可将具体原生表情通道关键帧写入动作并随 Mod 导出。
- 改进重命名 Mod 目录导出时的控制声明比对，避免因多行缩进差异或改名复用历史基线触发误报冲突；新建切换组改为直接录制游戏快捷键，切换组款式支持点击手柄上下移动/滚轮/方向键及右侧 `↑`/`↓` 调序，并在「EFF 形态键控制」面板恢复独立增/减方向按键录制与速度设置。

## EFF Blender v0.50.36 (local)

- Material animation contributions retain their own Action and slot. Switching or clearing the editor's active Action cannot change previously registered samples; deleted live channels remain omitted.
- Imported mixed animation channels retain one shared playback group, compatible sample-rate settings and their original INI variable names on re-export.
- Effect reimport follows current INI texture declarations. Newly added/shared DDS resources, Material rebindings and Photoshop edits survive re-export; unreachable removed declarations no longer block import.

## EFF Blender v0.50.35 (local)

- Animation export follows the exported Meshes and their used materials, rigs and selected effect mounts. Sharing an Action no longer requires exporting every owner in the project.
- Unused or removed materials and unrelated stale Action slots cannot block selected Mesh export. Shared Action playback settings, merged channels and the export switch are retained.

## EFF Blender v0.50.34 (local)

- Action curves now determine the channel list and export. Adding or deleting Shape Key, Bone/Empty or Material curves needs no second EFF channel edit; the action export switch still controls the complete animation.
- Deleted material curves are skipped and partially animated vectors retain their unkeyed component values. Existing action timing, playback and key settings remain available.
- The native geometry writer follows the readable Part/Mesh/Material names published by INI, including names whose internal identity suffixes were removed.

## EFF Blender v0.50.32 (local)

- Replaced the separate animation editors with one action list, channel list and shared playback/key settings.
- One Blender Action can include Shape Key, Bone/Empty and Material slots and export as one EFF Animation.
- Removed the old material-animation panel, parameter picker and redundant type-specific controls. Existing source Actions and keyframes remain editable.
- Added real Blender coverage for mixed-slot actions, atomic channel imports, channel removal/reimport and panel drawing.

## EFF Blender v0.50.6

This release adds author-controlled bone animation resources, multi-skeleton export, and effect block clipboard round trips. Effect preview output now preserves VAT lookup UVs, vertex colors, tangent handedness, and native submesh metadata. The package remains Python-only and uses the shared native tools from the coordinated EFF release.

## EFF Blender v0.50.5

配套 EFF v2.0.6、AnimeStudio v1.9.1；Windows x64 / Blender 5.2。

- 按坐标约定往返 Mesh UV：游戏原生坐标保持原值，Blender 作者坐标仅在写回时转换一次。
- DDS 未修改时逐字节保留；PNG 压缩显式声明并应用 Unity 纹理行序。
- Format 3 包缺少 Skeleton 区段时，仍从 Mesh 骨骼路径恢复顶点组权重，并在导出时保留骨骼完整路径。
- 增加 Blender 5.2 的来源网格 UV 往返和 Format 3 权重导入测试。

## EFF Blender v0.50.2

配套 EFF v2.0.5、AnimeStudio v1.9.1；Windows x64 / Blender 5.2。

- 正确识别 `packages/` 与 `assets/` 下的游戏资源身份，支持 package 来源贴图和 Mesh 目标的 Format 3 导入、保留与导出。
- 将游戏资源身份与本地图片路径区分，避免把 package 贴图误判为需要重建的图片文件。
- 增加非法路径校验与 package 资源路径回归测试。

## EFF Blender v0.50.1

配套 EFF v2.0.4、AnimeStudio v1.9.1；Windows x64 / Blender 5.2。

- 导入 AnimeStudio `EFFSOURCE` 解包包中的网格、材质和贴图，同时保留 Format 3 Mod 导入。
- 保持 AnimeStudio 来源贴图的行方向；修改后的 DDS 从 Blender 当前像素重新编码，未修改 DDS 原样保留。
- 明确区分 Format 2、Format 3 和 `EFFSOURCE` 输入，不把解包包误判为 Format 2 Mod。
- 补充包类型、贴图回写和 Blender 5.2 插件注册回归测试。

## EFF Blender v0.50.0

配套 EFF v2.0.0、AnimeStudio v1.9.0；Windows x64 / Blender 5.2。

- 统一导出 Format 3 自描述目录，运行时不再需要旧编译缓存。
- 使用公共资源目录和经 SHA256 校验的共享作者工具；插件 ZIP 仅包含 Python 和格式模块。
- Mesh、材质、贴图、物理、特效和按键控制保持同一导出事务。
- 修复特效挂载的 Part 标识。
- 自动压缩导出后实际使用的骨骼调色板，连同 bindpose、hash、来源与索引一并重映射；不改动作者原权重。
- Mesh 属性面板新增“清理空顶点组”，对所选可编辑网格执行，可撤销；仅移除没有任何正权重的组，保留微小正权重并隔离共享网格数据。

预览为离线近似，游戏内材质、物理和特效仍需实机验证。旧工程可继续编辑，导出结果统一为 Format 3。
