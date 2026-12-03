# EFF Blender

EFF panels appear in the 3D View sidebar. Move the pointer over a 3D View, press **N**, then select the **EFF** tab. Panels in Material, Object, and Mesh Data Properties remain in their matching Properties contexts.

### VMD 动画

选中 EFF 导入的游戏骨架或绑定该骨架的网格，然后使用 **N → EFF → EFF 动画 → 导入 VMD 到游戏骨架**。动作组提供播放、停止、编辑、导出范围和游戏快捷键。在 Blender 的 Action 编辑器调整关键帧。

- VMD 以 30 fps 计时。导入用 VMD 贝塞尔插值求重定向姿势，再按误差精简 Blender 关键帧。**编辑 Action** 将源曲线绑定到对象，可在 Blender 的 Graph Editor 编辑。**游戏导出采样率**另行控制 Format 3 播放数据的采样。
- **VMD 位移比例**为 0 时按目标腿长自动换算，也可手动指定单位比例。**原地播放**去掉全亲与中心的水平移动，保留 Groove 局部位移、高度与转身。
- 启用的 VMD 脚部目标默认转换为腿骨曲线，保留 IK 开关切换点。VMD 没有脚部目标时沿用 FK 曲线。游戏内原生 IK 继续求解。身体重定向用预设参考姿态，带独有骨架或附加约束的动作可能还需手调。
- 常见眨眼、口型和眉形映射为 **游戏表情** 曲线。游戏用角色现有的 SkeletalMorph 计算，导出无需游戏表情动画或 Avatar JSON。Blender 可选本角色的**表情预览 Avatar JSON**，用系数预览面部骨骼。其余表情可选择映射到网格的同名形态键。
- 给各骨架绑定想要组合的 Action，选中这些骨架，点击 **从所选新建动画组**。如需加入形态键，选中绑定形态键 Action 的网格，再点击 **将所选对象加入此组**。一份 Mod 可以导出多个组，组内 Action 共用帧范围、采样率和播放设置。
- 在物体模式选中目标游戏骨架。需要追加模型时，多选它们的骨架，并让目标游戏骨架最后选中。执行 **导出所选 Mod**，勾选了 **导出** 且属于所选骨架和网格的组一并导出。通过这个入口导出的骨骼、表情和形态键共用动画组的时间轴。
- 在 3D 视图的物体模式按 **Shift+E** 打开同一个导出窗口。单击 **导出所选 Mod** 下方显示的按键，再按下新组合即可修改。旁边的复选框可启用或停用快捷键。该设置也可在 Blender 的 **偏好设置 → 键位映射** 中修改。
- 追加骨架上由已选蒙皮使用的 EFF 物理组会随动画包导出。游戏用该动画的骨骼姿态作为原生物理的输入，物理组可作用于已有关键帧的骨骼。
- 游戏内用 **Ins → 动画组** 下拉框直接切组。给多个组设置同一个 **切换按键** 可循环切换，循环按导出的组 ID 排序。单独绑定到一个组的按键用于切到该组或关闭它。

骨骼与面部控制器映射参考 [Sasye/EIEM](https://github.com/Sasye/EIEM/tree/1bc9baa15df9eef712e53c9ee57efc7c14cf8436/src) 的 Direct VMD 与 SkeletalMorph 实现。

EFF Blender is the authoring add-on for AnimeStudio source packages. Install its release archive from [EFF Blender Releases](https://github.com/ssice-a/EFF-blender/releases).

For effects, selecting a root exports its complete current effect. Selecting emitters exports those emitters, their descendants and referenced sub-emitters, while preserving the transforms needed for placement. Selecting the root together with a child exports the complete root. This does not change scene visibility or emitter enable flags. Copying an emitter preserves its edited Materials, Meshes and images; unchanged game resources retain logical references.

The supported Blender version and current authoring workflow are documented in the [EFF main repository](https://github.com/ssice-a/EFF), including the [Mod tutorial](https://github.com/ssice-a/EFF/blob/main/Mod%20Tutorial.md) and [shared tools and index setup](https://github.com/ssice-a/EFF/blob/main/docs/shared-tools-and-indexes.md).

After installing the add-on, select the AnimeStudio unpack index location in **3D View > N > EFF > AnimeStudio 解包索引**. This is separate from add-on installation and does not require selecting the extracted-output directory. Blender targets 5.2; shared executable tools are downloaded from EFF Releases to the user-selected resource root.

Exports use Format 3 only and remove unused skin palette slots without editing the scene. To remove unused authoring groups explicitly, select Mesh objects in Object Mode and use **Mesh Data > EFF 网格 > 清理空顶点组**. This undoable operation removes only groups without positive weights, including zero-only groups. It preserves tiny positive weights and isolates shared Mesh datablocks before remapping group indices.

**Material Properties > EFF 材质 > 导入 EFF 材质** accepts an AnimeStudio EFFSOURCE `.mat` or a Format 3 Mod Material `.effres`. Keep the surrounding package and `mod.ini`: source materials bind their extracted images through Texture `path`, while Mod materials bind DDS through Texture `dds`. Only images referenced by the selected material are loaded. The material is assigned to the active slot without modifying the previous Material datablock. Mod material edits remain sparse; exporting them again requires the matching EFFSOURCE baseline, selected in the export dialog or inherited from the target Mesh's source package.

**Mesh Data Properties > EFF > 材质覆盖范围** controls where the exported Part's material is applied. **可见渲染** is the default and leaves the game's dedicated ShadowsOnly Renderer on its original material. **专用投影** applies the material only to those renderers. **全部用途** applies it to every Renderer matched by the Part's Mesh rule. The exporter records the original logical material slots available in the source for each Mesh target. If a recorded slot differs in the current prefab, that Renderer inherits its original material. Targets without a source slot record use the selected rendering scope. Mesh replacement and visibility controls still apply to each matched Renderer.
