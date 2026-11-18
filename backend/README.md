# 后端结构与 AI 分析

`app/modules/` 按业务功能组织。API、数据库模型、输入/输出校验和异步任务留在所属模块里；`app/core/` 只放跨模块共用的配置、安全、数据库、任务会话和存储卷能力。`app/models.py` 是 SQLAlchemy 元数据的统一导入入口，迁移创建表时必须导入它。

## 分析目录

```text
modules/analysis/
  api.py                 分析工作台、任务提交/查询/取消、产物下载
  schemas.py             分析请求与临床字段校验
  service.py             输入归属、核查状态、模型输入和文件摘要校验
  tasks.py               Celery 任务锁、进度、取消、重试和结果落盘
  contracts.py           定位/分割/配准/预测的提供器协议与共享数据类型
  providers.py           受信任算法登记、版本与模型文件快照
  pipeline.py            分步执行与产物校验；不实现具体模型算法
  geometry.py             影像网格、三 mask 及空间信息校验
  algorithms/
    localization/         MRI 前列腺切片范围
    segmentation/         MRI T2W 的 nnU-Net 推理和三分区结果
    alignment/             将 T2W mask 映射到 CT、PET、DWI、ADC
    prediction/            PET 影像组学与临床变量预测
```

## 当前分析流程

1. **定位范围。** `LocalizationProvider.locate()` 返回 T2W、CT、PET 的零起始、闭区间切片范围和来源记录。分割始终使用完整 T2WI；医生提供的 MRI/CT 范围只在对齐阶段生效。PET 范围通过 CT 选区的真实物理坐标映射计算，不按文件名或层数比例推算。更换自动定位模型时，实现同一协议并在 `providers.REGISTRY` 登记版本即可。
2. **分割 T2W。** `SegmentationProvider.segment()` 在 MRI T2W 上运行 nnU-Net，输出同一 T2W 网格上的三个独立二值 mask：`wg`（完整前列腺）、`pz`（外周带）、`tz`（移行带/内周带）。WG 包含 PZ 和 TZ；PZ 与 TZ 不重叠。每个 mask 和概率图均保留为分析产物。
3. **跨模态对齐。** `AlignmentProvider.align()` 接收 T2W 影像及三套 mask，返回每个选中模态各一套 mask。MRI/CT 沿用第一版股骨头定位算法，CT/PET 使用真实空间坐标和必要的配准变换；DWI/ADC 使用独立的三维刚体互信息配准。4D DWI 默认使用 b 值最低的已登记体积做配准，三套 mask 映射到共享空间网格，不做逐 b 值运动校正。对齐内部可裁剪 ROI，发布时各 mask 无插值地放回对应标准影像的完整网格。替换配准算法时保持 `MaskSet` 输出契约。
4. **预测。** `PredictionProvider.predict()` 使用 PET 影像与三套对齐 mask 的影像组学特征、前列腺分区体积和年龄/PSA/游离 PSA 比值运行已登记的 GBDT 模型。当前预测模型不使用 DWI/ADC 特征；结果标记为待医生核查。

每个阶段通过 `contracts.py` 的 Python `Protocol` 隔离，并由 `providers.py` 的受信任注册表创建。请求不能传入 Python 模块名或任意路径。更换实现需要新增提供器、注册唯一 ID/版本及其依赖/模型文件，再通过 `PDS_LOCALIZATION_PROVIDER`、`PDS_SEGMENTATION_PROVIDER`、`PDS_ALIGNMENT_PROVIDER` 或 `PDS_PREDICTION_PROVIDER` 选择。提交任务时会记录算法版本和模型 SHA-256；运行中的任务如果模型文件改变会失败，不会静默切换权重。

运行时输入先复制到工作区并核对摘要。分析结果写入同一检查目录下 `analysis/<job>/attempt-*`，成功后原子发布；清单、范围、每个模态的图像和 mask、配准信息、预测特征及校验信息一同保存。三 mask 的空间网格和约束在分割及每次对齐后验证。

### 分割执行与耗时

平台每个分割任务只有一个完整 T2WI。每个分析 Worker 持有一个隔离的常驻分割子进程，首次任务加载两个 nnU-Net 模型，后续任务复用已加载的网络；任务串行执行，每次使用独立工作目录，并明确切换输入输出路径。模型身份包含执行前完整核验的权重 SHA-256；权重变化、任务取消、超时或推理失败会终止该子进程，下次任务重新加载。正常关闭 Worker 会释放子进程，父进程退出后子进程的输入管道关闭，也会结束待命。GPU 显存由该进程持有至 Worker 停止。

单病例在隔离进程内顺序调用原有预处理、推理和导出函数，省去额外启动预处理进程、进程管理器及导出进程池的开销。多病例调用仍使用原批量路径。模型权重、fold 0、TTA、滑窗步长 0.5、高斯融合、概率图和后处理保持不变。对齐仍使用 CPU 上的原配准实现；预测仍使用 CPU 影像组学和 GBDT，已加载的预测模型按已核验身份缓存，未替换算法。

`segmentation/t2w/runtime.json` 记录设备名称、CUDA 峰值已分配显存、总耗时及阶段耗时；`timings_seconds.models` 区分模型加载、预处理、实际推理与导出。结果元数据记录 `resident_reused`。当前 RTX 3060 Laptop GPU 上，同一病例含标准网格恢复的分割提供器实测冷启动 22.06 秒、常驻复用 7.05 秒；三个 Mask、三份概率图逐体素一致，且与独立进程基线输出一致。该病例 CUDA 峰值已分配约 1087 MiB。这些时间不包含任务排队、平台输入准备及最终产物发布，其他病例以实际记录为准。

三个阶段的 `result.execution` 保存设备、实际阶段耗时和总耗时；分析页显示已排队/已运行时间、完成耗时及阶段详情。运行中使用每秒一次的轻量状态查询，不重复发送整份影像工作流。没有可测分母的步骤显示活动状态，不由时间推算百分比。提交时仅读取本阶段模型身份，复用文件版本对应的摘要；Worker 执行前仍对实际文件完整校验。确认复用与产物摘要绑定的成功几何校验，部分编辑及旧结果仍进行严格校验，耗时校验在获取检查写锁前完成，并在提交确认前再次核对结果版本。

## 运行环境

API 与 Celery worker 使用 64 位 Python 3.11。依赖只保留两份，通用依赖在一处固定版本：

- `requirements-web.txt`：网站、影像导入、阅片和人工 Mask 编辑所需的依赖。
- `requirements.txt`：通过 `-r requirements-web.txt` 复用网站依赖，再增加 PyTorch、nnU-Net、MedProIO 和预测依赖；本机完整 AI 环境安装这一份。

两份清单对应不同功能范围，不需要重复安装。仅安装网站依赖时不包含 AI 推理运行时；启用模型分析时须另行安装完整清单和兼容权重。固定 Python 次版本是为了让已序列化的 scikit-learn 模型和原生影像依赖采用相同运行环境。通过 `PDS_DATABASE_URL`、`PDS_REDIS_URL`、`PDS_IMAGING_ROOT` 和 `PDS_MODEL_ROOT` 指向当前机器的 MySQL、Redis、影像卷与模型目录。`PDS_ENV=production` 只启用 cookie/服务安全检查，不选择另一份算法实现。使用 CUDA 时，在同一个 Python 3.11 环境中先安装与驱动及模型相配的 PyTorch wheel，再安装完整清单。

模型默认目录为 `backend/artifacts/models/`，权重文件需与当前算法和依赖版本匹配。`GET /api/examinations/{id}/workflow` 返回所需序列、核查状态和算法就绪情况；若依赖或权重未装齐，提交前会返回缺失项。


## 当前项目运行环境

环境随当前后端放在 项目根目录的 `.venv/`，Python 3.11，API、两个 Celery 队列和 nnU-Net 子进程共用它。运行环境不提交到 Git。启动：

```powershell
# 从项目根目录进入后端
Set-Location backend
..\.venv\python.exe -B -m app.main
```

该入口自动启动 API 和 imaging / analysis 两个 Celery Worker，按 Ctrl+C 停止时一并结束子进程。首次安装、数据库迁移、账号初始化和前端启动见 [系统 README](../README.md)。标准库 venv 环境请将解释器路径改为 `..\.venv\Scripts\python.exe`。

## 在页面中替换模型

检查详情的“AI 分析”入口提供分割、跨模态对齐、风险预测三个模型选择框。选项来自后端 `REGISTRY`，每个 `ProviderSpec` 同时登记名称、说明、版本、模型文件、依赖和需要医生填写的范围。新增实现并登记后，前端自动出现选项，不必修改页面。

分步请求通过 `phase` 和 `provider_id` 指定阶段与模型，页面默认选项来自后端配置。任务提交会保存所选模型的版本和权重摘要，执行阶段只读取该快照。未登记的 ID 返回 422。定位算法仍须返回 `RangeSelection` 契约；未来接入自动定位时可复用此接口。

同一算法换权重时，可以复用实现类，在 `ProviderSpec.configuration` 中指定 `model_subdir`，并给新权重登记独立 ID、版本及 `artifacts` 路径。例如分割模型可指定 `configuration={"model_subdir": "segmentation_v2"}`，旧任务继续使用旧模型目录。提供器构造参数也随任务保存，改变配置必须重新提交任务。


## 分步执行与确认

四个页面入口为影像导入与核查、AI 分析、诊断报告、归档。`GET /api/examinations/{id}/workflow` 统一返回卡片状态、已确定的序列、当前阶段任务和报告。影像信息的本地预览继续即时展示。

核查页通过 `workflow/confirm-series` 批量确认分类明确、转换成功且患者标识一致的序列；重复模态只提示医生删除多余序列，保留一个有效序列后自动使用。PSA 和 f/tPSA 在 AI 分析页开始分割前填写，随任务快照传递，后续步骤自动沿用。修改输入会递增检查的流程版本，让旧分析退出当前流程。

`POST /api/examinations/{id}/analysis/stages` 每次只提交一个阶段。分割使用完整 T2WI，随后由医生查看结果，再通过 `POST /api/analysis-jobs/{id}/confirm` 确认。对齐和预测只能从当前流程中已确认的父任务创建。产物以新任务目录保存，父任务的文件摘要在复用前校验。重新执行上游阶段后，下游旧结果保留为历史，不能继续确认或归档。

结果可通过鉴权的 `analysis-jobs/{id}/views` 与切片 PNG 接口快速预览，也可进入 CPU/Canvas 阅片工作台查看体积并编辑 mask，无需 WebGL。报告需医生确认后才能归档，归档检查禁止影像修改及再次分析。

`modules/reading/api.py` 的 `GET /api/examinations/{id}/reading` 返回原始影像及阶段结果目录，包含鉴权文件 URL、尺寸、间距、当前版本与编辑状态。目录仅读取 NIfTI 文件头，并复用模型输入及分析产物下载接口。`POST /api/examinations/{id}/reading/revisions` 接收 `job_id`、`kind`、`base_source_id` 和 `changes`；每个差异为 `{index, label}`，index 始终是原始 NIfTI 的 x-fast 次序，label 为 0 背景、1 WG 独有区域、2 PZ、3 TZ，与屏幕方向无关。

`revisions.py` 在检查行锁内拒绝过期基线、归档及进行中的任务，复制并校验原产物摘要，保持 affine 保存三个二值 mask，验证空间网格、非空、包含和互斥关系。发布新 `EDIT-*` AnalysisJob，并保留原阶段的父任务 ID；现有 `current_jobs()` 自然切换新版本并使下游链失效。新版本必须重新确认。模型提供器和原始数据不修改，也不需要新数据库表。

当前默认使用分步模式。未来一键模式可顺序调用现有分步接口。所有阶段继续遵守 `contracts.py`；新增模型在 `REGISTRY` 中登记名称、版本、依赖、权重路径和构造参数，无需修改页面。

实际启动使用根目录 `.venv/python.exe`（项目内 Conda 环境），API 和 worker 共用同一环境。


## 标准影像与旧数据迁移

影像标准化核心位于 `app/modules/imaging/standardizer/`，网站导入、分析适配器和批处理命令共用同一份实现。依赖由后端清单统一管理，无需额外安装独立包；代码内统一从 `app.modules.imaging.standardizer` 导入。

导入后保留 `original/` 原件，只新建 `nifti/*_lpi_v3.nii.gz`。数组轴为 LPI（右到左、前到后、头到脚），NIfTI affine 仍使用 RAS 毫米坐标。标准化仅交换/翻转轴，不插值、不配准；各模态仍有各自的尺寸、间距和物理网格。DICOM 按位置和方向排序，RescaleSlope/Intercept 应用一次；PET 不自动改成 SUV。原生强度模型通过独立适配器读取原始计数，模型契约记录强度与空间版本。

前端和模型使用同一标准影像。分析范围第 1 层对应数组 z=0，范围为包含首尾层的闭区间。阅片滑条独立按 Slicer 的物理位置导航：轴位向 S、冠状位向 A、矢状位向 L 增加；滑条位置反向不改变数组、模型范围或 mask。原始 DICOM 层号从 InstanceNumber（0020,0013）读取，按位置、方向和体积标签映射到当前网格，通过 `image.slice_provenance` 返回。层号可能倒序或跳号；缺少可信来源时不根据文件名或数组下标虚构编号。

模型适配器内部若需要不同轴向、裁剪或重采样，必须将输出 mask 恢复至输入标准影像网格。保存 mask 同时校验形状、affine、影像版本和编辑基线。影像 URL 与缓存带文件版本，避免迁移后复用旧缓存。

迁移先停 API 与两个 worker，确保无导入或分析正在执行。在 `backend` 目录运行：

```powershell
..\.venv\python.exe -m app.modules.imaging.migrate_canonical
..\.venv\python.exe -m app.modules.imaging.migrate_canonical --apply
```

默认只预检；`--apply` 写新文件并切换数据库引用，保留原件、旧派生文件和迁移记录。历史结果只做空间迁移，不把旧算法结果标为新算法验证通过。迁移后重启 API/worker，旧页面需重新打开影像。

批处理无需启动网站、数据库或模型。在 `backend` 目录使用当前后端 Python 环境运行，输入和输出目录必须分开：

```powershell
..\.venv\python.exe -m app.modules.imaging.standardizer "D:\影像原件" "D:\影像标准化" --dry-run
..\.venv\python.exe -m app.modules.imaging.standardizer "D:\影像原件" "D:\影像标准化"
```

完整参数、输出记录及几何/强度契约见 [标准化模块说明](app/modules/imaging/standardizer/README.md)。批处理只生成独立文件，不登记或修改平台数据库；已有平台病例整理仍使用上面的迁移命令。
