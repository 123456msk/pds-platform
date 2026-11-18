# 影像方向与层序标准化

本模块属于后端影像业务：网站导入、分析适配器与离线批处理共用 `app.modules.imaging.standardizer`，源码随项目维护，依赖由后端清单统一管理，无需单独安装或打包。批处理无需启动网站、数据库或模型，不登记平台病例，也不会修改输入文件；每个序列输出一份标准 NIfTI 和 JSON 记录。

## 规则

- 体素数组固定为 LPI：第一轴右→左，第二轴前→后，第三轴头→脚。头脚层序唯一依据是患者真实空间的 Z 坐标：按各标准层中心 Z 从大到小编号 1…N，第 1 层对应第三轴下标 0。阅片位置条按 Slicer 的 S/A/L 物理位置导航，原始 DICOM 层号独立记录显示。
- NIfTI 的 affine 仍使用 RAS 毫米坐标约定。LPI 是体素排列方向，不是把 NIfTI 坐标格式改为 LPS。
- 只做轴交换和翻转，同步更新 affine；不插值、不去斜、不配准、不改变实际强度。真实斜切保留，剪切网格拒绝自动处理。
- NIfTI 优先使用有效 sform，其次 qform；已知空间单位统一成毫米。缺少有效空间或单位时记为失败，不根据文件名猜方向。
- NIfTI header slope/intercept 应用一次，输出存实际强度。DICOM 每帧 RescaleSlope/Intercept 应用一次；不会自动把 PET 改成 SUV。
- 3D 和 4D NIfTI 均支持，第 4 维顺序不变。DICOM 按 Study/Series UID 组织；相同位置的多 b 值或时相按标签分组，组间网格必须相同。重复位置无法区分时记录错误。
- Mask 可使用同一规则独立转换；同网格的原图和 mask 会得到同网格输出。对多模态图像，统一方向不替代跨模态配准。
- `head_to_foot` 记录头脚轴、层数、是否反向以及首末层中心 Z 和每层 Z 步长，信息量固定，不加载全部体素。RAS 与 LPS 的 Z 均为正值朝头端。斜位的 Z 指层中心，完整 affine 仍保留；每一层并非严格等 Z 平面。原始冠状/矢状序列先按完整方向与位置重建、换轴，不能直接按原始 DICOM 的 Z 或文件名排序。

## 运行环境与工作目录

使用项目的 64 位 Python 3.11 环境，先按 [项目安装说明](../../../../../README.md#安装) 安装后端依赖。`numpy`、`nibabel`、`pydicom`、`SimpleITK` 已由后端依赖清单管理；不需要再安装独立的标准化包，也不需要模型推理依赖才能转换影像。

下面的 `python` 指已安装后端依赖的项目环境；所有批处理命令都在 `backend` 工作目录运行。从项目根目录进入：

```powershell
cd backend
python -m app.modules.imaging.standardizer --help
```

Windows 未激活根目录 `.venv` 时，可以直接选择项目解释器：

```powershell
..\.venv\python.exe -m app.modules.imaging.standardizer --help
```

Linux 已激活后端环境时使用相同的 `python -m` 命令，将下面示例的输入、输出路径替换为本机路径。

压缩增强 DICOM 如果本机缺少对应解码器，会明确报错；经典单帧压缩 DICOM可回退到 SimpleITK/GDCM 解码。普通多帧 DICOM 必须包含逐帧空间信息。

## 批量处理

输入和输出使用两个互不包含的目录。递归查找 `.nii`、`.nii.gz` 和 DICOM（支持无扩展名）；ZIP 数据先自行解压到输入目录。源文件只读，输出示例：

```text
D:\影像原件\              原始文件不变
D:\影像标准化\
  nifti\...\image.nii.gz   标准 NIfTI
  dicom\series-xxxx.nii.gz  一个 DICOM 序列一个文件
  *.nii.gz.json            每个文件旁的转换和来源记录
  batch-report.json        本次逐项结果
```

先检查头部与分组：

```powershell
python -m app.modules.imaging.standardizer "D:\影像原件" "D:\影像标准化" --dry-run
```

正式执行：

```powershell
python -m app.modules.imaging.standardizer "D:\影像原件" "D:\影像标准化"
```

再次执行会根据输入、输出哈希和空间契约跳过已完成文件。已通过校验的 `canonical-lpi-mm-v3` 标准文件只补齐缺失的 `head_to_foot` JSON，不重复转换像素。旧 DICOM 输出缺少层号等来源字段时，会按 SOP Instance UID 与实际帧号匹配源头信息，只补齐 JSON，不重写 NIfTI；报告用 `metadata_updated` 标记。个别序列失败不会停止整批。Ctrl+C 可取消；原文件与已完成结果保留，下次继续执行同一命令。中断发生在影像写完但记录尚未完成时，使用 `--overwrite-derived` 重建该派生文件；该选项仍禁止覆盖输入。

单个 mask 与原图先核验再转换：

```powershell
python -m app.modules.imaging.standardizer "D:\原件\mask.nii.gz" "D:\标准mask" --mask-for "D:\原件\t2w.nii.gz"
```

返回码：0 全部完成/跳过；1 有部分失败；2 参数或全局错误；130 用户取消。`--dry-run` 会创建输出目录和 `batch-report.json`，只检查头部与 DICOM 分组，不解码全部 DICOM 像素，不保证压缩像素可解码；使用 `--mask-for` 时还会读取 mask 标签以验证非负整数约束。

批处理不写入平台数据库，也不更新已有病例的文件引用。整理已有平台病例请使用 [影像空间契约](../../../../../docs/image-space-contract.md) 中的迁移流程。

## Python API

```python
from app.modules.imaging.standardizer import (
    standardize_nifti, canonicalize_image, describe_transform,
    head_to_foot_order, transform_range, verify_same_grid,
)

metadata = standardize_nifti(source_path, output_path)
```

- `canonicalize_image(nib_image)` 返回 `(标准 nibabel image, 变换记录)`。
- `describe_transform(nib_image)` 只读头部，返回原生/标准尺寸、RAS 毫米 affine 和双向下标矩阵。
- `head_to_foot_order(shape, affine_mm, axis=None)` 只根据尺寸和完整毫米矩阵生成头脚层序描述；返回 `axis`、`reverse`、`count`、`index_base=1`、`coordinate=patient_z_mm`、`order=descending`、`reference=slice_center`、`first_center_z_mm`、`last_center_z_mm`、`step_z_mm`。首末和负步长均按头→脚顺序表示。`axis=None` 时从矩阵推导头脚轴。
- `transform_range({"axis": 2, "start": 0, "end": 9}, metadata)` 将包含两端的原生范围映射到标准网格。范围始终从 0 开始；分析范围层序显示时再加 1，不能把它当作原始 DICOM 层号。
- `standardize_nifti(source, destination, overwrite=False, provenance=None, checkpoint=...)` 原子写入独立输出，返回源/输出 SHA256 等记录；不会暗中创建 JSON，由后端事务决定记录方式。
- `app.modules.imaging.standardizer.dicom.standardize_dicom(paths, destination, intensity_mode='rescaled')` 接收一个完整 DICOM 序列，默认按每帧 Rescale 生成实际强度。仅模型兼容适配器可显式使用 `intensity_mode='stored'` 恢复原始存储像素；两种模式使用相同几何和分组，不允许把已换算像素冒充原始像素。`stored` 模式缺少 pydicom 解码器时明确失败，不回退到会应用 Rescale 的解码路径。批处理命令始终使用默认 `rescaled`。
- `verify_same_grid(image, mask)` 检查物理空间和尺寸，单位统一到毫米再比较。

分割始终输入完整标准 T2WI。范围只供对齐使用。模型内部如需重采样或裁剪，适配器负责把输出 mask 恢复到对应标准影像的完整网格。

每个输出 JSON 记录双向下标矩阵、原始与标准 affine、单位、轴排列、源文件哈希。DICOM 记录逐帧位置、强度换算、原始 InstanceNumber（0020,0013）、增强 DICOM 帧号和原文件对应，便于追踪。InstanceNumber 是原始标签，可能不连续或与空间方向相反，不作为体素数组下标。不要删除旧转换记录后直接套用旧选区或旧 mask。

技术依据：[NiBabel 体素方向](https://nipy.org/nibabel/image_orientation.html)、[SimpleITK 方向调整](https://simpleitk.org/doxygen/latest/html/classitk_1_1simple_1_1DICOMOrientImageFilter.html)。
