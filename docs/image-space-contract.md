# 影像头脚层序与模型输入

## 唯一的头脚编号规则

患者物理坐标的 Z 轴正方向朝头端。按标准切片中心的实际 Z 从大到小编号：第 1 层在头端，第 N 层在脚端。DICOM InstanceNumber、原始文件名、原生 IJK 和这个从 1 开始的层序分别保留，范围输入使用头脚层序。

每个序列独立保存一份 LPI/mm 标准 `.nii.gz`。第三维递增时层中心 Z 递减。前端读取、分析输入和输出 mask 共同引用这份标准影像网格。不同模态可以具有不同层数、间距和覆盖范围，相同层号不表示同一位置或已经完成配准。

DICOM 先根据完整 ImagePositionPatient、ImageOrientationPatient 和逐帧信息重建空间体积，再统一轴向。原始矢状/冠状数据不能直接用原始切片的 Z 单列排序。NIfTI 以有效空间矩阵和单位确定方向。斜位保留完整 affine，层序按层中心 Z 确定，不会暗中去斜或插值。

`geometry.head_to_foot` 是固定大小的只读描述，包含 `axis`、`reverse`、`count`、`index_base=1`、`coordinate=patient_z_mm`、`order=descending`、首末层中心 Z 和负的 Z 步长。生成该描述只读文件头，不加载体素。

## 阅片、范围与历史记录

- 数据信息区显示从头到脚层序、实际位置、IJK 和原始层号。轴位使用当前层；冠状/矢状位使用定位点对应的头脚层。
- Slicer 风格的位置条继续按 S/A/L 物理位置递增，数值和头脚编号分别展示。
- 范围在界面从 1 开始，包含首尾两层。提交仍使用零基 `start/end/axis/grid_id`；标准 LPI 的第 1 层对应 `k=0`。
- 后端根据任务绑定的网格重新校验，记录 `head_to_foot_range` 和 `boundary_z_mm`。历史记录按其保存的输入几何派生显示，不能拿后来上传的影像重新解释旧范围。
- 分割使用完整 T2WI。人工 MRI/CT 范围仅供跨模态对齐。

## Mask、PET 与模型替换

模型通过 `MaskSet` 接口返回结果。通用流水线校验序列身份、完整标准网格、对应标准影像内容，以及 mask 的空间与分区有效性。模型可以在内部准备张量、裁剪或重采样，发布结果时须返回标准影像完整网格；保存修订继续校验基准网格和影像内容哈希。

标准化只交换/翻转空间轴，同步修改 affine。DWI 第四维分组保持不变。PET 的 Rescale/header slope/intercept 仅应用一次；热色表不改变模型强度，旧预测模型需要的强度适配由对应 provider 明确处理。

## 整理已有平台数据

沿用平台原有根目录 `.venv` 与相同数据库、存储卷配置。先停止 API 及其 worker，避免维护期间修改序列。

在 `backend` 目录只读检查：

```powershell
..\.venv\python.exe -B -m app.modules.imaging.migrate_slice_order
```

已是标准网格的数据补齐 JSON 层序信息与检查清单：

```powershell
..\.venv\python.exe -B -m app.modules.imaging.migrate_slice_order --apply
```

可加 `--examination-id 30` 限定某次检查。发布前校验标准 NIfTI 哈希以及已有结果的影像/mask 网格；原始文件、NIfTI、mask 和历史任务快照不改写。旧 JSON 备份在该检查的 `maintenance/head_to_foot_v1/`，发生发布错误会恢复原 JSON。重复执行没有变化时不重写文件。

若检查提示尚未标准化，先使用已有的完整空间迁移命令进行只读规划与整理：

```powershell
..\.venv\python.exe -B -m app.modules.imaging.migrate_canonical
..\.venv\python.exe -B -m app.modules.imaging.migrate_canonical --apply
```

完整空间迁移保留旧文件，依来源哈希映射旧范围，并校验 mask 的物理网格；历史对齐结果不能仅凭文件换轴自动视作重新核查通过。

## 独立批处理

可解压 `deliverables/PDS-image-standardizer-3.1.0.zip`，按随附 README 处理其他数据。它与网站导入共用同一核心库；输入、输出目录分开，每个序列生成标准 NIfTI 与转换记录，原始文件保持只读。已有 3.0.0 标准输出再次执行只补 JSON，影像不重复转换。

源码与命令说明见 [独立工具](../tools/image_standardizer/README.md)。
