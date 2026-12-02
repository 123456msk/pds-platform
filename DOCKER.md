# PDS Docker 部署指南

使用 Docker Compose 启动六个服务。浏览器访问 Web 容器，Web 将 `/api/` 请求转发给 API。影像导入和 AI 分析分别由两个 Celery Worker 执行，API 和 Worker 共用 MySQL、Redis、影像目录和模型目录。

从空机开始，依次完成第 1 至第 6 步。首次安装在第 5 步创建空库和初始管理员，迁移已有系统时在同一步恢复 SQL 和影像。命令默认从项目根目录 `pds-platform` 执行。

## 1. 准备 Docker 环境

本文使用 **x86_64 Linux 容器**，可运行在 Ubuntu 服务器或 Windows 的 Docker Desktop 上。完整 AI 镜像包含 PyTorch，首次构建需要访问 Docker Hub、PyPI、npm 和 PyTorch 官方软件源。主机建议至少准备 16 GB 内存，并给 Docker 数据盘和影像盘留足空间。数据库、原始 DICOM、转换后的 NIfTI 和分析结果会分别占用磁盘。处理大量影像时应将影像目录放到容量足够的 SSD。

### Ubuntu 24.04

宿主机准备 **Docker（含 Compose 和 Buildx）、Git、Git LFS** 即可。Python、Node.js、MySQL 和 Redis 由容器提供。已有可用 Docker 时，保留原安装，直接执行本节末尾的验证命令。

全新 Ubuntu 24.04 可直接使用 Ubuntu 软件源安装：

```bash
sudo apt-get update
sudo apt-get install -y docker.io docker-buildx docker-compose-v2 git git-lfs
sudo systemctl enable --now docker
git lfs install
```

`docker-buildx` 用于构建项目镜像，`docker-compose-v2` 提供后续使用的 `docker compose` 命令。使用这组 Ubuntu 软件包时，无需手工配置 Docker 官方密钥和软件源。精简系统若提示找不到这些包，先确认已启用 Ubuntu 的 `universe` 软件源。[Ubuntu Docker 软件包](https://packages.ubuntu.com/search?arch=amd64&keywords=docker&searchon=names&suite=noble-updates)

已经通过 Docker 官方源安装 `docker-ce` 的机器继续使用现有版本，不要再混装 `docker.io`。需要安装官方版时，按 [Docker 官方 Ubuntu 安装说明](https://docs.docker.com/engine/install/ubuntu/) 操作。

以下命令需要部署账户可以访问 Docker。若出现 `permission denied`，由管理员授权该账户，随后重新登录终端，或在本指南的 Docker 命令前统一使用 `sudo`。

### Windows 11

安装 Git for Windows 与 Git LFS，安装 Docker Desktop，使用 **Linux containers** 和 **WSL 2** 后端。启动 Docker Desktop，等到引擎启动成功，再在 PowerShell 7 打开项目。 [Docker Desktop 安装说明](https://docs.docker.com/desktop/setup/install/windows-install/) · [WSL 2 后端说明](https://docs.docker.com/desktop/features/wsl/)

### 验证安装

```text
git --version
git lfs version
docker version
docker compose version
docker buildx version
docker info --format '{{.OSType}}/{{.Architecture}}'
```

`docker version` 应同时显示 Client 和 Server，`docker info` 应显示 Linux 和 x86_64。Windows 若提示 `dockerDesktopLinuxEngine` 不存在，先启动 Docker Desktop 并等引擎就绪。

## 2. 准备源码和模型

从有权限的仓库拉取包含本指南及 `compose.yaml` 的版本，或将这份工作区作为交付源码复制到服务器。仓库地址和 Git LFS 命令如下。

```text
git lfs install
git clone https://github.com/123456msk/pds-platform.git
cd pds-platform
git lfs pull
```

项目根目录应有 `compose.yaml`、`deploy/docker/`、`backend/`、`frontend/`。如果克隆后缺少部署文件，切换至含本指南的交付分支或提交，随后再次执行 `git lfs pull`。完整 AI 部署需要模型目录中的下列文件。两个 MRI 检查点、CT Dataset701 检查点和 PET 预测模型都由 Git LFS 管理，配套的 `dataset.json`、`plans.json` 和 `radiomics_params.yaml` 随源码下载。

```text
backend/artifacts/models/
  segmentation/
    Dataset016_WgSegmentationPNetAndPicai/
      nnUNetTrainer__nnUNetPlans__3d_fullres/
        dataset.json
        plans.json
        fold_0/checkpoint_final.pth
    Dataset019_ProstateZonesSegmentationWgFilteredLessDilated/
      nnUNetTrainer__nnUNetPlans__3d_fullres/
        dataset.json
        plans.json
        fold_0/checkpoint_final.pth
  ct_segmentation/
    Dataset701_ProstateCT/
      nnUNetTrainer__nnUNetPlans__2d/
        dataset.json
        plans.json
        fold_0/checkpoint_final.pth
  prediction/
    prostate_cancer_pipeline.pkl
    radiomics_params.yaml
```

如果权重文件只有约百字节，说明仍是 Git LFS 指针。先确认账号可下载 LFS，再拉取实际文件。模型在容器内以只读方式挂载到 `/models`，可以在主机上检查文件大小。

## 3. 配置端口与数据目录

从项目根目录复制环境模板。

```bash
# Ubuntu / WSL
cp deploy/docker/env.example .env
mkdir -p .runtime/docker/imaging
sudo chown 10001:10001 .runtime/docker/imaging
chmod 600 .env
```

```powershell
# Windows PowerShell
Copy-Item deploy/docker/env.example .env
New-Item -ItemType Directory -Force .runtime/docker/imaging | Out-Null
```

编辑根目录的 `.env`，先填写两个独立的数据库密码。建议使用各 32 字符以上的随机十六进制值，以便安全放进数据库连接串。Ubuntu 可分别运行两次 `openssl rand -hex 24`；若提示未找到 `openssl`，先执行 `sudo apt-get install -y openssl`。Windows PowerShell 可用下面的命令生成，复制输出，再执行一次生成另一组。

```powershell
[Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(24))
```

| 配置项                                      | 应填写的值                                                                 |
| ------------------------------------------- | -------------------------------------------------------------------------- |
| `PDS_MYSQL_PASSWORD`                      | 应用用户 `pds` 的随机密码                                                |
| `PDS_MYSQL_ROOT_PASSWORD`                 | 独立的 MySQL 管理员密码                                                    |
| `PDS_WEB_PORT`                            | 默认 `8080`。端口被占用时可改为 `8088`，随后访问地址也改用该端口       |
| `PDS_BIND_ADDRESS`                        | 默认 `127.0.0.1`，供本机访问、SSH 转发或主机上的 HTTPS 代理使用          |
| `PDS_IMAGING_DIR`                         | 主机影像目录，默认 `./.runtime/docker/imaging`。可改为已创建的绝对路径   |
| `PDS_MODELS_DIR`                          | 主机模型目录，默认 `./backend/artifacts/models`                          |
| `PDS_ENV` / `PDS_COOKIE_SECURE`         | 本机 HTTP 验证使用 `development` / `false`。上线 HTTPS 后按第 7 节切换 |
| `PDS_BACKEND_MODE` / `PDS_TORCH_FLAVOR` | 默认 `full` / `cpu`。有 NVIDIA GPU 按第 4 节改为 `full` / `cu126`  |

两个主机挂载目录必须存在。Linux 上容器用户 UID/GID 为 `10001:10001`，影像目录须可写，模型目录须可读。Windows 绝对路径使用 `D:/pds-storage/imaging` 形式。在只部署网页、导入、阅片和人工掩膜编辑的环境中，可设 `PDS_BACKEND_MODE=web`，将 `PDS_MODELS_DIR` 指向一个已创建的空目录。**要演示完整分析和出报告，保留 `full` 并准备模型。** 前端镜像在容器内使用 Node.js 24 进行干净构建。

`compose.yaml` 只发布 Web 端口。MySQL、Redis 和 API 在 Compose 内部网络中通过 `db`、`redis` 和 `api` 服务名访问。

## 4. 选择 CPU 或 NVIDIA GPU

默认配置使用 CPU 版 PyTorch，可直接进入第 5 步。完整分割在 CPU 上耗时较长。需要使用 NVIDIA GPU 时，先确认宿主机驱动，再配置容器 GPU。

### 4.1 让 Docker 访问 GPU

Ubuntu 上先确认宿主机的 `nvidia-smi` 能看到显卡，再用下面的命令安装 NVIDIA Container Toolkit。已有 Toolkit 的主机从 `nvidia-ctk` 那一行开始。重启 Docker 会影响主机上已运行的容器，应在部署窗口操作。 [NVIDIA Container Toolkit 安装说明](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | sudo gpg --dearmor -o /etc/apt/keyrings/nvidia-container-toolkit.gpg
printf '%s\n' 'deb [signed-by=/etc/apt/keyrings/nvidia-container-toolkit.gpg] https://nvidia.github.io/libnvidia-container/stable/deb/$(ARCH) /' | sudo tee /etc/apt/sources.list.d/nvidia-container-toolkit.list > /dev/null
sudo apt-get update
sudo apt-get install -y nvidia-container-toolkit
sudo nvidia-ctk runtime configure --runtime=docker
sudo systemctl restart docker
```

Windows 使用支持 WSL 2 的 NVIDIA 驱动和 Docker Desktop 的 WSL 2 后端。在 Windows 安装驱动并更新 WSL，Docker Desktop 提供 GPU 透传。 [Docker Desktop GPU 支持](https://docs.docker.com/desktop/features/gpu/)

本部署的 CUDA 构建使用 PyTorch 2.12.0 的 CUDA 12.6 轮子。建议 NVIDIA 驱动不低于 CUDA 12.6 GA 对应版本，Linux 为 560.28.03，Windows 为 560.76。用下列命令验证容器能识别显卡，输出应列出型号与显存。 [CUDA 12.6 驱动要求](https://docs.nvidia.com/cuda/archive/12.6.0/cuda-toolkit-release-notes/index.html) · [PyTorch CUDA 12.6 轮子](https://download.pytorch.org/whl/cu126/torch/)

```text
nvidia-smi
docker run --rm --gpus all python:3.11-slim-bookworm nvidia-smi
```

### 4.2 启用分析容器的 GPU

在 `.env` 中设置 `PDS_BACKEND_MODE=full` 和 `PDS_TORCH_FLAVOR=cu126`。复制 GPU 配置为默认的本地覆盖文件。

```bash
# Ubuntu / WSL
cp deploy/docker/compose.gpu.yaml compose.override.yaml
```

```powershell
# Windows PowerShell
Copy-Item deploy/docker/compose.gpu.yaml compose.override.yaml
```

后续 `docker compose` 命令会自动读取覆盖文件，GPU 仅分配给 `analysis`。改回 CPU 时，将 `PDS_TORCH_FLAVOR` 改回 `cpu`，并把覆盖文件改名为 `compose.override.yaml.disabled`。然后重新构建 API 镜像并启动。 [Docker Compose GPU 配置](https://docs.docker.com/compose/how-tos/gpu-support/)

## 5. 构建镜像和初始化数据库

### 5.1 构建应用，先启动 MySQL 和 Redis

```text
docker compose config --quiet
docker compose pull db redis
docker compose build api web
docker compose up -d --wait db redis
docker compose ps
```

`config --quiet` 成功时通常没有输出。`db` 和 `redis` 应显示 `healthy`。构建模型镜像会下载并安装 Python 依赖，第一次耗时取决于网络。前端产物随 Web 镜像构建。API、导入 Worker 和分析 Worker 复用同一个后端镜像。

### 5.2 新部署与旧系统迁移选一种

#### 新部署空库

```text
docker compose run --rm --no-deps api python bootstrap_db.py --username admin
```

命令创建当前版本的表，并打印初始管理员名和随机临时密码。请保存密码，首次登录后修改。已有账号时脚本会停止，继续使用数据库里的账号。Docker 的数据库卷初始化后，恢复服务仍使用卷内的数据库内容。 [MySQL 官方镜像初始化行为](https://hub.docker.com/_/mysql)

#### 恢复已有数据库和病例影像

在旧平台停止业务写入后，准备**同一时间点**的应用库 SQL 和影像卷备份。SQL 应包含应用库完整表和数据。下面是用旧服务器账号导出的示例，`旧数据库服务器`、`旧库账号` 和最后的 `pds` 分别替换成源服务器、账户和源库名。只导出应用库，导出的 SQL 由 Docker 端导入到 `pds`。 [MySQL mysqldump 选项](https://dev.mysql.com/doc/refman/8.4/en/mysqldump.html)

```bash
mysqldump -h 旧数据库服务器 -u 旧库账号 -p --default-character-set=utf8mb4 --single-transaction --no-tablespaces --set-gtid-purged=OFF pds > pds.sql
```

将本机备份文件 `pds.sql` 放在项目下的 `.runtime/docker/` 中，使用下面的命令导入 Docker 的空数据库。导入前确认 `SHOW TABLES` 结果为空。

```bash
docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql -u "$MYSQL_USER" "$MYSQL_DATABASE" -e "SHOW TABLES"'
docker compose cp .runtime/docker/pds.sql db:/tmp/pds-restore.sql
docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql --default-character-set=utf8mb4 -u "$MYSQL_USER" "$MYSQL_DATABASE" < /tmp/pds-restore.sql'
docker compose exec -T db rm /tmp/pds-restore.sql
docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql -u "$MYSQL_USER" "$MYSQL_DATABASE" -e "SHOW COLUMNS FROM patients"'
```

查输出中 `patients.age` 的 `Null` 列。若为 `NO`，执行仓库的可空迁移。若已经是 `YES`，直接进入影像卷恢复。其它老版本的结构差异需使用与本版本兼容的完整 SQL。

```bash
docker compose cp backend/migrations/20261201_nullable_patient_age.sql db:/tmp/pds-age.sql
docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysql -u "$MYSQL_USER" "$MYSQL_DATABASE" < /tmp/pds-age.sql'
docker compose exec -T db rm /tmp/pds-age.sql
```

将旧影像根的内容复制到 `.env` 指定的 `PDS_IMAGING_DIR`。例如 `v01/PT0032/...` 在新影像根下仍然是 `v01/PT0032/...`。原始影像、NIfTI、JSON 侧车、分析结果和阅片修订一起复制。下面以默认目标路径为例，把源地址换成实际备份路径。注册了多个存储卷时，保留每个卷 ID，并把相应数据放进挂载根下它自己的目录。

```bash
# Ubuntu / WSL。-H 保留硬链接，源目录结尾的 / 表示复制目录内容
sudo apt-get install -y rsync
rsync -aH /path/to/backup/imaging/ .runtime/docker/imaging/
```

```powershell
# Windows PowerShell。Robocopy 返回 0–7 表示已检查或复制，8 及以上表示失败
robocopy 'D:\pds-backup\imaging' '.runtime\docker\imaging' /E /COPY:DAT
if ($LASTEXITCODE -ge 8) { throw "影像复制失败，错误码 $LASTEXITCODE" }
```

编辑复制后的 `volumes.json`，把各卷的 `root` 改成容器内绝对路径。以下示例适用于默认卷和一个额外卷，按实际卷数量填写。

```json
{
  "v01": { "id": "v01", "root": "/data/imaging/v01", "label": "默认卷" },
  "v02": { "id": "v02", "root": "/data/imaging/v02", "label": "第二存储卷" }
}
```

Linux 默认路径的权限示例。使用其他路径时换成自己的目标影像目录。

```bash
sudo chown -R 10001:10001 .runtime/docker/imaging
```

迁移完成后使用原平台账户登录。SQL 与影像是配套备份，测试恢复时先在独立 Compose 项目中验收。

## 6. 启动并按顺序验收

```text
docker compose up -d --wait
docker compose ps
docker compose logs --tail=80 api imaging analysis
```

预期 `db`、`redis` 和 `api` 为 `healthy`，`web`、`imaging` 和 `analysis` 为运行状态。

1. **验证 API 和 Web。** Ubuntu 执行 `curl -fsS http://127.0.0.1:8080/api/health`（若未安装 curl，先执行 `sudo apt-get install -y curl`），Windows 执行 `Invoke-RestMethod http://127.0.0.1:8080/api/health`。应得到 `status=ok`。浏览器打开 [本机登录页](http://127.0.0.1:8080/login)。使用临时密码时，按页面提示先修改密码，再刷新「病例中心」确认路由可用。
2. **验证两个 Worker。** 执行下方的 Celery 命令。预期分别看到 `imaging@...` 和 `analysis@...` 返回 `pong`。刚启动时等数秒再查一次。
3. **验证中文 PDF 与影像目录。** 执行下方的 Python 命令。预期输出 `ReportChinese` 并成功在挂载目录创建、删除临时测试文件。这一步检查容器中的实际字体和写权限。
4. **验证导入和阅片。** 新建测试患者及检查，用合成或获准用于测试的影像导入 MRI、CT、PET。等待转换完成，核查序列，点击「查看」并翻层。恢复旧病例时，再抽查一个已有病例能打开原图和结果。
5. **验证完整 AI。** 使用带共同坐标关系的同次 PET/CT DICOM 和对应 MRI。核查后依次检查分割、对齐、风险评估和 PSMA，或使用「一键分析并生成报告」。确认报告能打开及导出 PDF。选择 GPU 部署时，先确认下方的 GPU 命令显示 `available=True`，再核对分割阶段的设备与日志。

```text
docker compose exec -T api python -m celery -A app.celery_app:celery inspect ping --timeout=10
docker compose exec -T api python -c "import tempfile; from app.core.config import IMAGING_ROOT; from app.modules.reports.pdf import font; print(font()); tempfile.TemporaryFile(dir=IMAGING_ROOT).close()"
```

完整 AI 模式可检查模型文件和依赖是否齐全。

```text
docker compose exec -T api python -c "from app.core.config import Settings; from app.modules.analysis.providers import catalog; print([(s['id'], [(o['ready'], o['problems']) for o in s['options']]) for s in catalog(Settings.from_env()) if s['id'] != 'localization'])"
```

GPU 部署时再执行。

```text
docker compose exec -T analysis python -c "import torch; print('available=', torch.cuda.is_available(), 'CUDA=', torch.version.cuda); print(torch.cuda.get_device_name(0) if torch.cuda.is_available() else 'CPU')"
```

服务器默认只监听回环地址。从自己的电脑先行验收时可使用 SSH 转发，地址仍是 `http://127.0.0.1:8080/login`。如本机 8080 被占用，把转发命令左边的端口改为 `18080`。

```text
ssh -N -L 8080:127.0.0.1:8080 用户名@服务器IP
```

## 7. 配置正式访问的 HTTPS

有可信域名和证书时，将 HTTPS 反向代理接到 Docker Web 的回环端口。保持 `PDS_BIND_ADDRESS=127.0.0.1`。下面以 **Ubuntu 宿主机 Nginx** 为例，假定已有证书和私钥。如尚未安装 Nginx，先执行 `sudo apt-get install -y nginx`。将 `pds.example.com`、反代端口和证书路径换成实际值，将配置保存到 `/etc/nginx/sites-available/pds`。

```nginx
server {
    listen 443 ssl;
    server_name pds.example.com;
    ssl_certificate /实际路径/fullchain.pem;
    ssl_certificate_key /实际路径/privkey.pem;
    client_max_body_size 21g;
    client_body_timeout 300s;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_request_buffering off;
        proxy_buffering off;
        proxy_send_timeout 300s;
        proxy_read_timeout 600s;
    }
}
```

启用站点，使域名指向服务器，并在防火墙开放受控网段的 443，然后执行。

```bash
sudo ln -s /etc/nginx/sites-available/pds /etc/nginx/sites-enabled/pds
sudo nginx -t
sudo systemctl reload nginx
```

确认浏览器可访问域名、证书被信任后，修改 `.env`。

```dotenv
PDS_ENV=production
PDS_COOKIE_SECURE=true
```

执行 `docker compose up -d --wait` 应用新环境。从 HTTPS 地址重新登录一次，并再次测试提交资料和上传影像。独立阅片工作台需要可信 HTTPS 或浏览器所在电脑的本机地址才能直接写回本地掩膜。 [Nginx 代理模块说明](https://nginx.org/en/docs/http/ngx_http_proxy_module.html)

## 8. 日常维护

### 重启、升级和查看日志

```text
docker compose ps
docker compose logs -f --tail=80 api imaging analysis
docker compose restart api imaging analysis
```

改过 `.env` 后执行 `docker compose up -d --wait`，重新创建采用新配置的容器。更新源码前备份并确认分析队列已完成，再构建新版本。`stop` 和普通 `down` 会保留数据库命名卷，`down -v` 会删除该部署的数据库卷，应仅在确定要销毁该环境时使用。

```text
docker compose build api web
docker compose up -d --wait
```

### 从 GitHub 更新模型权重

在当前部署的项目根目录执行。先等待导入和分析任务全部完成，再更新；停止业务容器期间网页暂不可用。以下步骤适用于 `.env` 的 `PDS_MODELS_DIR` 使用默认仓库模型目录的部署。

```bash
docker compose stop web api imaging analysis
git pull --ff-only origin main
git lfs pull origin main
git lfs fsck
docker compose up -d --wait
docker compose ps
```

每条命令成功后再执行下一条；若 Git 提示本地有修改或 LFS 下载失败，先解决报错，不要继续启动分析。MySQL 和 Redis 在此过程中继续运行。权重以只读目录挂载到 `/models`，仅替换权重时无需重建镜像；重新启动分析 Worker 后，常驻模型进程会从更新后的文件加载权重。若此次拉取还包含应用代码或依赖的变化，在 `docker compose up -d --wait` 前先执行 `docker compose build api web`。

如果 `PDS_MODELS_DIR` 指向自定义目录，`git lfs pull` 只更新仓库中的模型，须将上面第 2 节列出的模型及配套配置同步到自定义目录，再启动服务；也可把 `.env` 改回 `PDS_MODELS_DIR=./backend/artifacts/models` 后重新创建容器。更新模型会影响之后生成的分析，已有病例的结果需要重新执行分析才会更新。

### 导出数据库并备份影像

确认所有导入和分析任务结束。临时停止业务入口和 Worker，让数据库与影像备份保持一致。

```bash
docker compose stop web api imaging analysis
docker compose exec -T db sh -c 'MYSQL_PWD="$MYSQL_PASSWORD" mysqldump -u "$MYSQL_USER" --default-character-set=utf8mb4 --single-transaction --no-tablespaces --set-gtid-purged=OFF "$MYSQL_DATABASE" > /tmp/pds-backup.sql'
docker compose cp db:/tmp/pds-backup.sql .runtime/docker/pds-backup.sql
docker compose exec -T db rm /tmp/pds-backup.sql
```

将 SQL、`PDS_IMAGING_DIR` 的数据及其 `volumes.json` 一并备份。保存版本和受保护的部署配置。影像备份完成后执行 `docker compose up -d --wait` 恢复服务。恢复备份时使用第 5 步的空库导入流程。

## 9. 常见问题

| 现象                                                  | 检查方法                                                                                                                            |
| ----------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `env` 配置缺失或 `Set PDS_MYSQL_PASSWORD in .env` | 确认当前目录为项目根目录，`.env` 中两个密码都已有值                                                                               |
| `port is already allocated`                         | 换 `PDS_WEB_PORT`，执行 `docker compose up -d --wait`，用新端口访问                                                             |
| MySQL 健康检查失败、`Access denied`                 | 执行 `docker compose logs --tail=120 db`。现有 MySQL 卷内的账户密码在首次初始化时写入，改 `.env` 后需同步改库内密码或使用原密码 |
| 页面打开但登录或其他 POST 返回 403                    | 检查外层反代是否保留 `Host`，尤其是带端口的访问地址。使用浏览器地址栏里的完整地址作为统一入口                                     |
| 登录后回到登录页                                      | 检查 HTTPS 和 `PDS_COOKIE_SECURE`。生产模式需要使用可信 HTTPS，在本机 HTTP 验证时按第 3 步配置                                    |
| 出现 502 或健康检查失败                               | 依次查 `docker compose ps`、`docker compose logs --tail=120 api web`，先确认 API 启动并能处理 `/api/health`                   |
| 导入或分析长时间显示排队                              | 执行 Celery ping，分别查 `imaging` 或 `analysis` 的日志，确认 MySQL 和 Redis 健康                                               |
| 上传返回 413 或大文件传到一半停住                     | 检查外层和容器 Nginx 的请求体上限与超时，应用默认单批 20 GiB。若出现磁盘空间不足，检查 Docker 数据盘和影像盘的可用空间              |
| 报“存储卷不存在”或已有影像打不开                    | 核对 `volumes.json` 中的容器路径、卷 ID 和原有相对目录，以及容器是否能读写影像根                                                  |
| 量化分析缺模型，或报 checkpoint 损坏                  | 核对第 2 步精确路径，执行 `git lfs pull` 和 `git lfs fsck`。检查模型实际大小及 `PDS_MODELS_DIR`；更换权重后重启分析 Worker，改模型挂载路径后重新创建容器                                        |
| 预期 GPU 但显示 CPU                                   | 检查宿主机 `nvidia-smi`、GPU 覆盖配置与 `PDS_TORCH_FLAVOR=cu126`，用第 6 步的容器命令核对                                       |
| 只导入 CT/PET 两个 NIfTI，一键分析提示空间关系待核验  | 完整流程使用同次检查且具备共同坐标关系的 PET/CT DICOM。风险评估还要求对应的 PET 原始存储强度                                        |
