# PDS 多模态影像诊断平台

PDS 提供患者与检查管理、MRI / CT / PSMA PET 影像导入、阅片和 Mask 编辑，以及前列腺分割、跨模态对齐、风险预测和报告管理。

前端使用 Vue 3、TypeScript、Vite 和 Element Plus；后端使用 FastAPI、SQLAlchemy 和 Alembic；数据存储使用 MySQL，影像导入与 AI 分析通过 Celery + Redis 执行。

## GitHub 下载、拉取和上传

项目使用 [私有仓库](https://github.com/123456msk/pds-platform) 的 `main` 分支。请使用有仓库权限的 GitHub 账号，并在本机安装 Git 和 Git LFS。

### 首次克隆

```powershell
git lfs install
git clone https://github.com/123456msk/pds-platform.git
Set-Location pds-platform
git lfs pull
```

### 拉取最新版本

在克隆得到的 `pds-platform` 根目录运行。先处理需要保留的本地改动，再拉取远端版本。

```powershell
git status --short
git switch main
git pull --ff-only origin main
git lfs pull
```

### 提交并上传改动

同样在仓库根目录的 `main` 分支操作。下面以提交 README 为例，将文件名和提交说明换成这次的实际改动。

```powershell
git status --short
git add -- README.md
git diff --cached --stat
git commit -m "更新项目文档"
git push origin main
```

提交前核对暂存列表，仅提交准备分享的项目文件。患者影像、数据库、备份和本地凭据存放在 Git 仓库之外。

## 主要功能

- **账号与病例**：管理员和医生账号、患者与检查管理、病例包导入导出、CSV 批量导入。
- **影像导入**：DICOM、NIfTI 和 ZIP，序列分类与核查、标准影像转换、上传及转换进度。
- **阅片与标注**：轴位 / 冠状位 / 矢状位、三维 Mask 表面、窗宽窗位、画笔、橡皮、Mask 平移与撤销重做。本地影像可独立打开，Mask 可保存回本地文件。
- **AI 分析**：T2WI 前列腺分区分割、跨模态 Mask 对齐、PET 影像组学与临床信息预测；各阶段支持查看、修改、确认、实际运行耗时和结果版本追溯。确认对齐后可将 PSMA PET 摄取分布反向映射到 T2WI 前列腺 Mask 内，显示连续热力图及高摄取区域的靶点位置，点击列表可定位 MRI 层号和坐标。
- **报告与统计**：医生版、患者版两种报告与 PDF，共用“免穿刺恶性 / 免穿刺良性 / 建议穿刺”三种情况；系统提供有依据的提示，医生填写决策依据并确认。检查数量、风险分布和医生登记检出结论用于统计。

## 目录结构

```text
pds-platform/
├─ backend/
│  ├─ app/
│  │  ├─ main.py             API 与本地 Worker 启动入口
│  │  ├─ cli.py              创建账号
│  │  ├─ celery_app.py       任务队列配置
│  │  ├─ core/               配置、数据库、安全、存储
│  │  └─ modules/            账号、病例、影像、阅片、分析、报告等模块
│  ├─ migrations/            数据库迁移
│  ├─ tests/                 后端回归检查
│  ├─ artifacts/models/      默认权重（Git LFS 下载）
│  ├─ data/                  影像、分析产物与本地备份（不入库）
│  ├─ requirements-web.txt   网站与影像处理依赖
│  └─ requirements.txt       完整 AI 依赖，包含网站依赖
├─ frontend/
│  ├─ src/                   页面、组件、接口与阅片逻辑
│  ├─ public/                静态资源与界面配置
│  └─ scripts/               本地保存与阅片性能回归检查
└─ .venv/                    本机 Python 环境（不入库）
```

## 本地启动（Windows PowerShell）

以下命令使用本项目现有的 Conda 前缀环境 `.venv`，解释器位于 `.venv\python.exe`。若依赖和数据库尚未准备好，先完成下方“首次安装与初始化”。

### 1. 确认 MySQL 与 Redis 已启动

当前电脑的服务名为 `MySQL`、`pds-redis`，默认端口分别为 `3306`、`6379`：

```powershell
Get-Service -Name MySQL,pds-redis
```

若显示 `Stopped`，在管理员 PowerShell 中启动对应服务：

```powershell
Start-Service -Name MySQL,pds-redis
```

其他电脑请使用实际安装的服务名，或自行启动本地 MySQL / Redis 实例。

### 2. 启动后端

打开一个 PowerShell 窗口：

```powershell
Set-Location C:\1Item\pds-app\pds-platform\backend
..\.venv\python.exe -B -m app.main
```

该命令在 `127.0.0.1:8200` 启动 API，并自动启动 `imaging`、`analysis` 两个 Celery Worker。API、Worker 和模型推理共用同一 Python 环境；Windows 下 Worker 使用 `solo` 模式。无需启动脚本或另外启动 Worker。保持终端打开，按 `Ctrl+C` 停止后端时会一并停止其 Worker 子进程。

### 3. 启动前端

再打开一个 PowerShell 窗口：

```powershell
Set-Location C:\1Item\pds-app\pds-platform\frontend
npm run dev
```

浏览器访问 [登录页面](http://127.0.0.1:5180/login)。前端通过 Vite 将 `/api` 请求代理到后端，请统一使用该前端地址操作系统。前端终端按 `Ctrl+C` 停止。

后端检查入口：[健康检查](http://127.0.0.1:8200/api/health)、[API 文档](http://127.0.0.1:8200/docs)。健康检查仅表示 API 可响应，不代表数据库、Redis 或模型已就绪。

## 首次安装与初始化

### 1. 准备基础环境

使用 64 位 Python 3.11、Node.js 24、MySQL 8.0 和 Redis 7 或以上版本。下例使用 Conda 创建项目内环境；已有 `.venv` 时直接复用。

在项目根目录执行：

```powershell
conda create --prefix .venv python=3.11 -y
.\.venv\python.exe -m pip install -r backend\requirements.txt
Set-Location frontend
npm ci
Set-Location ..
```

完整 AI 环境安装 `requirements.txt` 即可。仅需网站、影像导入、阅片和人工 Mask 编辑时，可将安装命令中的清单换成 `backend\requirements-web.txt`，此时无法运行完整模型分析。

如果使用标准库 `venv` 创建环境，Windows 解释器路径是 `.venv\Scripts\python.exe`，本文所有 Python 命令须相应替换。GPU 推理还需与现有模型、PyTorch 和本机驱动匹配的运行环境。

### 2. 配置连接与存储

配置从进程环境变量读取，程序不会自动加载 `.env` 文件。在执行迁移、创建账号和启动后端的同一个 PowerShell 窗口设置；新窗口需重新设置。

```powershell
# 按实际账号填写；连接串中的密码特殊字符需要 URL 编码。
$env:PDS_DATABASE_URL = 'mysql+pymysql://你的账号:你的密码@127.0.0.1:3306/pds?charset=utf8mb4'
$env:PDS_REDIS_URL = 'redis://127.0.0.1:6379/0'
$env:PDS_ENV = 'development'
$env:PDS_COOKIE_SECURE = 'false'
```

现有电脑若使用代码默认连接配置，可直接使用前面的本地启动命令；新环境应明确设置自己的数据库连接。

| 配置项                 | 默认值 / 用途                                                               |
| ---------------------- | --------------------------------------------------------------------------- |
| `PDS_DATABASE_URL`   | MySQL 连接串；本机默认数据库名为 `pds`，见 `backend/app/core/config.py` |
| `PDS_REDIS_URL`      | `redis://127.0.0.1:6379/0`                                                |
| `PDS_IMAGING_ROOT`   | `backend/data/imaging`；影像存储根目录，建议使用绝对路径                  |
| `PDS_MODEL_ROOT`     | `backend/artifacts/models`；模型根目录，建议使用绝对路径                  |
| `PDS_SKIP_WORKER`    | 默认启动 Worker；设为 `1` 或 `true` 时只启动 API                        |
| `PDS_IDLE_MINUTES`   | 会话空闲期限，默认 30 分钟                                                  |
| `PDS_ABSOLUTE_HOURS` | 会话最长有效期，默认 8 小时                                                 |

### 3. 创建数据库、迁移并创建管理员

首次在 MySQL 客户端中执行以下 SQL，并确保连接账号具备该库的建表和读写权限：

```sql
CREATE DATABASE IF NOT EXISTS pds CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
```

回到已设置连接环境变量的 PowerShell，从项目根目录进入后端：

```powershell
Set-Location backend
..\.venv\python.exe -B -m alembic upgrade head
..\.venv\python.exe -B -m app.cli create-user --username admin --name 管理员 --role admin
```

按提示输入并确认初始密码，首次登录需要修改密码。系统没有预设登录密码，也不会自动创建演示病例。已有管理员时无需重复创建；更新代码后若有新迁移，先停止后端及任务，再执行 `alembic upgrade head`。

### 4. 准备模型并启动

默认分割与预测权重通过 `git lfs pull` 下载到 `backend/artifacts/models/`。自备模型也可通过 `PDS_MODEL_ROOT` 指定位置，目录和文件名需满足 `backend/app/modules/analysis/providers.py` 的登记规则。缺少依赖或权重时，分析工作流会报告缺失项。

完成初始化后，按“本地启动”分别启动后端、前端。

## 数据与使用约定

影像原件、标准 NIfTI、Mask 和分析产物保存在影像存储卷中，数据库保存卷 ID 和相对路径，`volumes.json` 维护卷的位置。迁移数据时需要同时保留数据库、影像目录和卷配置。新增卷目前用于登记备用位置，新上传仍使用默认 `v01` 卷。

前端阅片与模型使用同一份标准影像。分析范围使用标准影像的 1 起始层号，不能用 DICOM 文件名或 `InstanceNumber` 替代。修改并保存患者的分割或对齐 Mask 会产生新结果版本，影响后续阶段的有效性，需重新确认或运行。

独立阅片工作台在浏览器本地读取文件，不自动写入患者库。推荐使用 Chrome / Edge；保存本地 Mask 时按浏览器提示授予文件写入权限。刷新或关闭标签前应保存修改，之后需重新选择本地文件。

远程大影像按当前切片读取，先显示只读小预览，再自动补齐原始分辨率；预览阶段禁止编辑。原始切片按原数据类型和强度无损传输，最近查看的层保存在有上限的内存缓存中，翻层取消过期请求。三维 Mask 按需加载采样表面，不下载完整灰度影像；这不改变模型输入、保存的 Mask 或原始影像。服务器首次打开压缩 NIfTI 仍需本地解压，缓存默认位于系统临时目录的 `pds-reading-cache`，可通过 `PDS_READING_CACHE` 指定位置。

单并发分析 Worker 启动后在后台预热两套分割模型。分割在独立常驻进程中使用 CUDA，连续任务复用模型；对齐和风险预测保留原有 CPU 算法。页面显示实际设备和阶段耗时，不根据等待时间模拟百分比。PSMA 热力图以连续冷暖色显示源 PET 摄取强弱，所有切片共用色标范围；支持显示范围、透明度、热力层与 Mask 边界开关。只有 PET Mask 内有效数据参与显示映射，颜色限制在 T2WI 的前列腺 Mask 内，不修改原影像或分割结果。当前逆向映射复用既有近似配准，医生须核对叠加位置。热力颜色不代表良恶性或病灶分级，系统不自动将其作为免穿刺依据。

已有热力图直接复用，只有主动选择“重新计算”才重新生成。较早生成的热力图可在后台补齐靶点位置，无需重跑模型。位置来自映射后高摄取区域的峰值，表格显示 MRI 层号、LPS 毫米坐标和映射摄取值；它们用于阅片定位，不自动判定病灶性质。

## 检查与常见问题

后端数据库结构检查（在 `backend` 目录，使用与启动相同的连接配置）：

```powershell
..\.venv\python.exe -B -m alembic current
..\.venv\python.exe -B -m alembic check
```

前端类型检查与构建（在 `frontend` 目录）：

```powershell
npm run build
node scripts/check-local-save.mjs
node scripts/check-reading-performance.mjs
node scripts/check-progressive-slices.mjs
```

后端回归检查使用临时合成数据，不修改正式病例（在 `backend` 目录）：

```powershell
..\.venv\python.exe -B -m unittest discover -s tests -v
```

- **登录或病例接口报数据库错误**：检查 MySQL 服务、数据库连接配置及迁移是否完成。
- **导入或分析一直排队**：检查 Redis 服务和后端终端中的两个 Worker；确保没有设置 `PDS_SKIP_WORKER=1`。使用 `python -m uvicorn app.main:app` 启动不会自动拉起 Worker，日常使用本文的 `python -m app.main` 命令。
- **页面无法连接 API**：检查 `8200`、`5180` 端口是否被其他程序占用，以及后端是否仍在运行。
- **本地 HTTP 登录异常**：检查是否误设置了 `PDS_ENV=production` 或 `PDS_COOKIE_SECURE=true`，修改后重启后端。
- **模型不可用**：查看工作流显示的缺失依赖、权重或输入序列，确认使用完整 AI 环境和正确模型目录。

后端结构与模型扩展见 [后端说明](backend/README.md)；标准影像规则和离线批处理见 [影像标准化模块说明](backend/app/modules/imaging/standardizer/README.md)。
