# PDS 多模态影像诊断平台

PDS 提供患者与检查管理、MRI / CT / PSMA PET 影像导入、阅片和 Mask 编辑、前列腺分割、跨模态对齐、风险预测、PSMA 摄取与靶点、报告和统计。

容器部署请参阅 [Docker 部署指南](DOCKER.md)。本文为本机安装与启动说明。

Stop-Process -Id 25564 -Force

```Shell
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*C:\1Item\pds-app\pds-platform*' } | ForEach-Object { Get-NetTCPConnection -OwningProcess $_.ProcessId -State Listen -ErrorAction SilentlyContinue } | Format-Table LocalAddress,LocalPort,OwningProcess
```

## 部署需要的内容

- MySQL 8 和 Redis 7。
- Python 3.11 及 `backend/requirements.txt` 中的依赖。完整模型分析需要匹配的 PyTorch / CUDA 环境和 GPU 驱动。
- Node.js 24 及前端 npm 依赖。
- 你自行导入的数据库 SQL，包含当前平台的表结构及可登录账号。
- `backend/artifacts/models/` 中的模型权重和配套文件。
- 迁移已有病例时，复制数据库引用的影像、分析结果和存储卷配置。默认位置为 `backend/data/imaging/`，其中 `volumes.json` 记录各卷的位置。

「前列腺分割」使用 `segmentation/` 内的 MRI 权重生成全腺和分区掩膜，使用 CT Dataset701 生成 CT 定位参考掩膜。两边的掩膜都可预览和编辑，并从保存后的掩膜计算质心。部署时，从交接包 `assets/nnunet/` 将 `Dataset701_ProstateCT` 目录复制到模型根目录的 `ct_segmentation/` 下，保留 `nnUNetTrainer__nnUNetPlans__2d/` 内的 `plans.json`、`dataset.json` 和 `fold_0/checkpoint_final.pth`。

「跨模态对齐」读取已确认的 MRI 全腺和 CT 参考掩膜的三维物理质心差，将 MRI 全腺及分区掩膜迁移到 CT。已核验 CT/PET 空间关系时，同一套 MRI 掩膜也会迁移到 PET。各模态的覆盖层序由映射后的掩膜计算。

## 下载代码和模型

项目仓库为 `https://github.com/123456msk/pds-platform.git`。使用有权限的 GitHub 账号，以及 Git 和 Git LFS。

```powershell
git lfs install
git clone https://github.com/123456msk/pds-platform.git
Set-Location pds-platform
git lfs pull
```

## 安装项目依赖

以下命令在项目根目录执行，使用 Conda 创建项目环境。已有本机 `.venv` 时复用该环境。

```powershell
conda create --prefix .venv python=3.11 -y
.\.venv\python.exe -m pip install -r backend\requirements.txt
Set-Location frontend
npm ci
Set-Location ..
```

只使用网站、影像导入、阅片和人工 Mask 编辑时，可安装 `backend/requirements-web.txt`。完整 AI 分析使用 `backend/requirements.txt`。

标准库 venv 的解释器位置为 `.venv\Scripts\python.exe`，使用该环境时替换下文的解释器路径。

## 配置连接

在 `backend` 目录创建或编辑 `application.yml`，填写实际数据库连接。当前电脑已有该文件时直接编辑。

```yaml
app:
  environment: development

database:
  host: 127.0.0.1
  port: 3306
  name: pds
  username: 你的数据库账号
  password: '你的数据库密码'
  charset: utf8mb4

redis:
  url: redis://127.0.0.1:6379/0

session:
  idle_minutes: 240
  absolute_hours: 24

storage:
  imaging_root: data/imaging

models:
  root: artifacts/models
```

密码使用引号括起，特殊字符无需 URL 编码。文件中的相对路径以配置文件所在目录为基准。

API 和后台任务共用该文件，修改后重启后端。既有 `PDS_*` 环境变量优先于对应文件配置。`application.yml` 包含本机连接信息，已被 Git 忽略。

登录会话默认允许闲置 4 小时，最长有效期为登录后 24 小时。`PDS_IDLE_MINUTES` 和 `PDS_ABSOLUTE_HOURS` 可分别覆盖对应配置。

## 导入数据库和迁移影像

使用 MySQL 客户端或数据库管理软件，自行导入准备好的 SQL。系统启动时使用已导入的表结构和账号。登录使用 SQL 中已有账号的密码。

导入旧数据库后，执行 `SHOW COLUMNS FROM patients LIKE 'age';`。若 `Null` 为 `NO`，在该库执行 [患者年龄可空迁移](backend/migrations/20261201_nullable_patient_age.sql)，使只填写姓名的新患者可以保存。

迁移已有病例时，将原影像目录、分析结果和 `volumes.json` 一起复制到新机器，并核对卷中记录的实际路径。数据库中的路径引用需要对应的磁盘文件。

## 启动

先启动 MySQL 和 Redis。当前电脑的 Windows 服务名为 `MySQL` 和 `pds-redis`，其他电脑使用实际安装的服务名。

在项目根目录打开第一个 PowerShell 窗口，启动后端。

```powershell
Set-Location backend
..\.venv\python.exe -B -m app.main
```

API 监听 `127.0.0.1:8200`，自动启动 `imaging` 和 `analysis` 两个 Celery Worker。按 `Ctrl+C` 停止 API、本次启动的 Worker 和模型子进程，终端显示停止结果。

在项目根目录打开第二个 PowerShell 窗口，启动前端。

```powershell
Set-Location frontend
npm run dev
```

浏览器打开 `http://127.0.0.1:5180/login`。局域网电脑使用前端终端显示的 Network 地址。前端通过 `/api` 代理到后端；前端在自己的终端按 `Ctrl+C` 停止。

独立阅片工作台通过可信 HTTPS 或运行 PDS 的电脑的本机地址打开，可授权直接写回本地 Mask。普通局域网 HTTP 下的「保存修改」会下载工作区 ZIP。

病例中心、患者、检查及其返回入口在当前标签页中切换。阅片有未保存的 Mask 修改时，返回、切换病例、退出登录、刷新或关闭页面会提醒；选择继续编辑可保留当前修改。本地阅片切换序列会保留草稿，返回后可继续保存。

## 目录

```text
backend/
  app/                  业务代码、API、任务和模型推理
  application.yml       本机运行配置
  artifacts/models/     模型权重及配套文件
  data/                 影像、分析结果和存储卷
  requirements.txt      完整运行依赖
  requirements-web.txt  网站和影像处理依赖
frontend/
  src/                  页面、组件和阅片逻辑
  public/               静态资源与显示配置
  package.json          前端依赖和启动命令
```
