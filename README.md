# EFF Blender

EFF panels appear in the 3D View sidebar. Move the pointer over a 3D View, press **N**, then select the **EFF** tab. Panels in Material, Object, and Mesh Data Properties remain in their matching Properties contexts.

### 动画

在 **N → EFF → 动画** 查看工程中带关键帧的 Action。点击 **加入** 使用该 Action 已绑定的骨架、形态键、EFF 材质或特效挂点；**合播所选对象的 Action** 将多个对象当前绑定的 Action 放到同一时间轴。只有加入列表并启用导出的动画才会随对应资源导出。未绑定的 Action 也可查看，绑定目标后再加入。粒子模块自身的曲线标为 **随特效导出**，属于特效资源。

选中游戏骨架后，也可以在这里 **导入 VMD**，导入即加入动画列表。动画设置可编辑 Action、预览、调整播放范围和导出采样率。

- VMD 以 30 fps 计时。导入用 VMD 贝塞尔插值求重定向姿势，再按误差精简 Blender 关键帧。**编辑 Action** 将源曲线绑定到对象，可在 Blender 的 Graph Editor 编辑。**游戏导出采样率**另行控制 Format 3 播放数据的采样。
- **VMD 位移比例**为 0 时按目标腿长自动换算，也可手动指定单位比例。**原地播放**去掉全亲与中心的水平移动，保留 Groove 局部位移、高度与转身。
- 启用的 VMD 脚部目标默认转换为腿骨曲线，保留 IK 开关切换点。VMD 没有脚部目标时沿用 FK 曲线。游戏内原生 IK 继续求解。身体重定向用预设参考姿态，带独有骨架或附加约束的动作可能还需手调。
- 常见眨眼、口型和眉形映射为 **游戏表情** 曲线。游戏用角色现有的 SkeletalMorph 计算，导出无需游戏表情动画或 Avatar JSON。Blender 可选本角色的**表情预览 Avatar JSON**，用系数预览面部骨骼。其余表情可选择映射到网格的同名形态键。
- 要给已有动画追加其他骨架、形态键或材质，选中已绑定所需 Action 的对象，再点 **追加所选对象的 Action**。这些 Action 共用帧范围、采样率和播放设置。
- 要导出切换组，选中组内网格和该组动画用到的其他蒙皮网格，再执行 **导出所选 Mod**。只导出独立动画资源时，可选中目标游戏骨架以及追加模型的骨架，并让目标游戏骨架最后选中。通过这个入口导出的骨骼、表情和形态键共用动画的时间轴。
- 在 3D 视图的物体模式按 **Shift+E** 打开 **导出所选 Mod**。快捷键可在 **Mod 包详细** 页签或 Blender 的 **偏好设置 → 键位映射** 中修改。
- 追加骨架上由已选蒙皮使用的 EFF 物理组会随动画包导出。游戏用该动画的骨骼姿态作为原生物理的输入，物理组可作用于已有关键帧的骨骼。
- 游戏内用 **Ins → 动画组** 下拉框直接切换播放。

### 表情控制

在 **N → EFF → 表情控制** 中，导入带 `face/` 目录的 AnimeStudio 源包时会自动绑定对应角色的原生 `SkeletalMorph` Avatar 与可用表情预设（武器/道具骨架自动跳过，不误绑）。也可手动加载本地 `avatar.json` / `presets.json`。

- **实时解算**：拖动眼部/眉毛/嘴部/材质情绪滑块时，纯 NumPy 向量化解算器实时同步驱动面部骨骼、网格矫正形态键（Corrective BlendShapes）以及材质情绪预览节点（绝不修改导出的 `eiem_float.*` 序列化基线）。支持交互单侧自动 **左右镜像**（播放时间轴时自动禁用以保护不对称眨眼）和 **排除眼球骨骼**。
- **3D 表情控制板**：点击 **生成 3D 表情控制板** 在角色头部旁生成独立的轻量化控制骨架（`*_FacePicker`，按正面视图左右对齐并父级挂载到角色骨架），不在游戏骨架上写入任何 Blender Driver，支持无帧滞后动画回放与一键烘焙到 `EFF 表情 · *` 曲线，且自动被动画组与导出清单忽略。
- **预设与产出**：支持应用/叠加 `Pose`/`Emotion` 预设（可按部位遮罩和强度缩放）、保存自定义预设、将动态 `Anim` 曲线加载至当前或新建 Blender 5.2 Slotted Action，并支持 4 种导出形态：① 保留原生 `EFF 表情 · *` 曲线随动画 Mod 导出；② 烘焙为面部骨骼 Pose Action；③ 隔离身体姿势与无关形态键的精确网格 `ShapeKey` 烘焙；④ 导出符合 `script_version=2` 与 128 规则上限的 EFF INI `[Rule]` 代码片段。详见主仓库 [表情系统与面部操控文档](../../docs/facial-expression-rig-and-control.md)。

### 导出与更新

在 **N → EFF → 导出 Mod**，用 **导出所选 Mod** 从当前选择生成整包。用 **按列表导出** 从 **Mod 包详细** 页签中的清单生成整包。两种方式都在文件选择器确认输出位置。

清单保存在 Blender 工程里。清单为空时，成功执行 **导出所选 Mod** 会把本次导出的资源加入清单。可加入当前所选对象，也可搜索添加网格、骨架、骨链物理组、特效根或发射器、已启用的动画，并移除任意一项。按列表导出使用清单内的物理组、特效和动画，网格实际引用的材质、贴图和骨架随包导出。

同一游戏目标下，如果多个部件的几何、蒙皮、骨架和形态键一致，完整导出会让它们共用一份 Mesh 文件。每个 Part 各自保留材质、显隐和挂载。再次导出同一个 Mod 时，未改动的文件会保留。

### 切换组

点 **新建切换组**，填写名称和游戏快捷键。创建时可加入所选网格，也可以留空。通过 **切换操作** 引用动画版块已加入的动画、挂载特效或材质方案。已有网格切换组可直接添加这些操作。

材质候选项在网格对象属性的 **EFF 材质方案** 中编辑。用切换组的 **添加材质切换** 指定按键触发时要循环的方案。

动画支持播放、暂停和停止，挂载特效支持显示和隐藏。状态留空时，每次触发都执行；指定状态时，只在该状态执行。例如建立「关闭 → 开启」两个状态，分别添加停止和播放同一动画的操作。纯操作组也能循环状态。同一时机的操作按列表顺序处理。

导出纯特效组时选中关联特效，导出纯动画组时选中对应骨架。混合组选择网格和动画依赖，组引用的挂载特效随包导出。快捷键操作在运行时使用 Format 3 的按键、规则和动作。特效初始外观由 **游戏中初始显示** 决定，动画初始播放由动画设置决定。

Blender 导出的 Mod 使用 `script_version=2`。材质参数和材质关键帧用 `[Rule…]` 声明。导出和游戏加载都需要支持脚本 v2 的 EFF 组件；更新旧包时先完整导出一次。

切换组的游戏按键支持录制键盘和鼠标。点旁边的编辑按钮可输入手柄或通用控制器键名，例如 `PAD_LB`、`JOY_BUTTON1`，也可输入 `Ctrl+MOUSE4` 之类的组合。使用新增键名的 Mod 需要支持这些输入的 EFF DLL。

网格导出读取对象实际材质槽。贴图可在 EFF 材质面板明确指定；如果该槽仍继承游戏原图，会识别直接接入 Principled 预览的颜色、发光、法线图和可明确识别的通道打包图。

骨骼与面部控制器映射参考 [Sasye/EIEM](https://github.com/Sasye/EIEM/tree/1bc9baa15df9eef712e53c9ee57efc7c14cf8436/src) 的 Direct VMD 与 SkeletalMorph 实现。

EFF Blender is the authoring add-on for AnimeStudio source packages. Install its release archive from [EFF Blender Releases](https://github.com/ssice-a/EFF-blender/releases).

For effects, selecting a root exports its complete current effect. Selecting emitters exports those emitters, their descendants and referenced sub-emitters, while preserving the transforms needed for placement. Selecting the root together with a child exports the complete root. This does not change scene visibility or emitter enable flags. Copying an emitter preserves its edited Materials, Meshes and images; unchanged game resources retain logical references.

The supported Blender version and current authoring workflow are documented in the [EFF main repository](https://github.com/ssice-a/EFF), including the [Mod tutorial](https://github.com/ssice-a/EFF/blob/main/Mod%20Tutorial.md) and [shared tools and index setup](https://github.com/ssice-a/EFF/blob/main/docs/shared-tools-and-indexes.md).

After installing the add-on, select the AnimeStudio unpack index location in **3D View > N > EFF > AnimeStudio 解包索引**. This is separate from add-on installation and does not require selecting the extracted-output directory. Blender targets 5.2; shared executable tools are downloaded from EFF Releases to the user-selected resource root.

Exports use Format 3 only and remove unused skin palette slots without editing the scene. To remove unused authoring groups explicitly, select Mesh objects in Object Mode and use **Mesh Data > EFF 网格 > 清理空顶点组**. This undoable operation removes only groups without positive weights, including zero-only groups. It preserves tiny positive weights and isolates shared Mesh datablocks before remapping group indices.

**Material Properties > EFF 材质 > 导入 EFF 材质** accepts an AnimeStudio EFFSOURCE `.mat` or a Format 3 Mod Material `.effres`. Keep the surrounding package and `mod.ini`: source materials bind their extracted images through Texture `path`, while Mod materials bind DDS through Texture `dds`. Only images referenced by the selected material are loaded. The material is assigned to the active slot without modifying the previous Material datablock. Mod material edits remain sparse; exporting them again requires the matching EFFSOURCE baseline, selected in the export dialog or inherited from the target Mesh's source package.

**Mesh Data Properties > EFF > 材质覆盖范围** controls where the exported Part's material is applied. **可见渲染** is the default and leaves the game's dedicated ShadowsOnly Renderer on its original material. **专用投影** applies the material only to those renderers. **全部用途** applies it to every Renderer matched by the Part's Mesh rule. The exporter records the original logical material slots available in the source for each Mesh target. If a recorded slot differs in the current prefab, that Renderer inherits its original material. Targets without a source slot record use the selected rendering scope. Mesh replacement and visibility controls still apply to each matched Renderer.
