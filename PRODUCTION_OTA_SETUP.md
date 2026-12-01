# 正式機安裝、OTA 接入與驗收

本文件以 **v1.5.3** 為本次 app 驗收目標，不代表日後的最新版本。下載工具與全新機初裝固定使用已驗證 v1.5.2；接入後由 OTA 自行更新到 v1.5.3。兩版程式、模型、依賴及部署契約相同，只有文件不同。

- app 目標 tag：`v1.5.3`，commit 依開發端發布結果核對。
- 初裝／工具來源：`v1.5.2`，commit `736968aeb453298f443724d8dfe684c4170b62a5`。開發整合在 `main`，正式機以已放行的正式 tag 選版。
- 適用所有專案，包含 `jenyi-xg`；正式機角色維持 `production`，不安裝 RC。
- 應用程式需要 Linux、`x86_64`、Python `3.12`；OTA 工具需要系統 Python `3.10+`。
- 每台沿用自己的 API、location ID、攝影機、照片來源、UUID 與資料。
- 本版不含另行演練的斷網自動重試修改。

## 適用範圍：特殊功能分支不能直接接入通用版

「適用所有專案」指 API／地點不同的主機可使用相同通用版本，不代表保留每個 Git 分支的功能。現行 OTA 按同一 repo 的正式 tags 選版，不讀原專案目前的 branch，也沒有已實作的 branch／channel 設定。

若主機使用 `helmet-only-clothes-check`，且需保留其安全帽單獨通過服裝 gate 的行為，**不要直接執行本文件第 4 節接入通用 OTA**。工具下載不會切換原專案 branch，但接入後服務會改成執行正式 tag 的套件；原目錄仍顯示 helmet-only branch，並不代表實際執行的程式仍有 helmet-only 功能。

需先為該功能分支補齊 OTA 健康／部署整合與獨立發布通道，驗證只收該通道的正常正式版。通道仍可涵蓋所有專案，不是恢復 API 專案白名單。現行通用 agent 不支援自訂 tag 前綴；不能只填一個 branch／channel 欄位就視為已隔離，也不能在同一 repo 發布一般 `vX.Y.Z` 的 helmet 專用 tag，以免現有通用 agent 誤收。這些通道功能目前尚未實作／發布。

接入前可唯讀確認原分支與實際服務路徑：

```bash
git -C "$HOME/facial_recognition" branch --show-current
systemctl --user show facial_recognition.service -p WorkingDirectory -p MainPID
```

已接入者依第 5 節查 selected_build 與服務實際版本，不只看原專案 branch；如已切換成通用版，須另行核對備份與還原方案，不以切換原目錄 Git branch 代替服務恢復。

## 1. 選擇流程

| 主機現況 | 執行方式 |
| --- | --- |
| helmet-only-clothes-check 等特殊功能分支，需保留分支行為 | 暫不接入通用版；先完成專用 OTA 通道與分支整合 |
| 已納管且已升級 v1.5.3 | 直接執行第 5 節驗收，不重跑安裝 |
| 已有辨識程式與 config，但尚未接入 OTA | 從第 2 節開始 |
| 已接入舊版 OTA，需要維護獨立 agent | 從第 2 節開始；有進行中作業先等待 |
| 全新主機，完全沒有專案與 config | 先執行第 7 節，再接第 2 節 |

所有使用者服務指令，均在原桌面服務帳號下執行。不使用 `sudo bash install.sh` 或 `sudo systemctl --user`。首次接入及新版切換會短暫中斷辨識，請在維護時段逐台操作。

下列路徑採預設值：原專案為 `$HOME/facial_recognition`，OTA 狀態為 `$HOME/.local/share/facial-ota`。自訂部署須替換成該台實際路徑。第 2～4 節請使用同一個終端，保留變數。

## 2. 既有正式機：檢查與備份

```bash
FACIAL_PROJECT="$HOME/facial_recognition"
cd "$FACIAL_PROJECT" &&
test -f config.json &&
whoami &&
hostname &&
uname -m &&
python3 --version &&
python3.12 -c 'import venv, ensurepip; print("Python 3.12 OK")' &&
systemctl --user show facial_recognition.service -p ActiveState -p MainPID -p NRestarts -p WorkingDirectory
```

應看到 `x86_64`、`Python 3.12 OK`、`ActiveState=active`、`MainPID` 大於 0，並確認原辨識畫面正常。

若缺少 Python 3.12、找不到 config、服務異常或路徑不符，停止後續步驟，先排查。Ubuntu 22.04 的 Python 3.12 並裝方式見 [README 第 2.4 節](README.md#python312-on-jammy)，不要替換系統預設 Python。

保存這台自己的設定備份：

```bash
umask 077
FACIAL_OTA_BACKUP=$(mktemp -d "$HOME/facial-ota-before.XXXXXX") &&
cp -L --preserve=mode "$FACIAL_PROJECT/config.json" "$FACIAL_OTA_BACKUP/config.json" &&
chmod 600 "$FACIAL_OTA_BACKUP/config.json" &&
printf '現場設定備份：%s\n' "$FACIAL_OTA_BACKUP"
```

這只是額外的 config 備份；更新器切換前仍會自動備份服務與設定。含帳密的備份不加入 Git、不貼到對話。

## 3. 取得固定正式版工具並設定角色

### 3.1 在獨立目錄取得工具

不執行原專案的舊版 `install.sh`，不切換原專案 Git 分支，也不覆寫現場程式。此流程只取得 `ota/` 工具，原專案即使沒有 Git 資料也可使用；主機仍需有 Git。

```bash
FACIAL_OTA_TOOLS=$(mktemp -d "$HOME/facial-ota-tools.XXXXXX") &&
git -C "$FACIAL_OTA_TOOLS" init --quiet &&
git -C "$FACIAL_OTA_TOOLS" remote add origin https://github.com/yangtandev/facial_recognition.git &&
git -C "$FACIAL_OTA_TOOLS" fetch --depth=1 origin tag v1.5.2 &&
test "$(git -C "$FACIAL_OTA_TOOLS" rev-parse 'v1.5.2^{commit}')" = "736968aeb453298f443724d8dfe684c4170b62a5" &&
git -C "$FACIAL_OTA_TOOLS" archive --format=tar --output="$FACIAL_OTA_TOOLS/tools.tar" v1.5.2 -- ota &&
tar -xf "$FACIAL_OTA_TOOLS/tools.tar" -C "$FACIAL_OTA_TOOLS" &&
cd "$FACIAL_OTA_TOOLS" &&
printf 'OTA 工具目錄：%s\n' "$FACIAL_OTA_TOOLS"
```

任何一步出錯就停止，不執行下一節。私有 repo 在 Git 要求驗證時使用有權限的唯讀憑證；不要把 token 放進 URL、shell 指令或對話。

### 3.2 盤點環境與既有 OTA 作業

```bash
python3 -m ota.diagnostics preflight --project "$FACIAL_PROJECT"
python3 -m ota.setup --status --project "$FACIAL_PROJECT"
```

- `preflight` 是盤點，不代表部署驗收通過；核對磁碟空間與 Git，缺模型時還需要 Git LFS。
- 「尚未設定 OTA」：首次接入的正常情況，繼續下一步。
- 已有 OTA：確認沒有進行中的接入／更新，且 `blocked=false`。
- `requested`、`preparing`、`switching`、`validating` 等非終態：等原作業完成，不重啟服務或重複派工。
- `failed`、`rollback_failed` 或 `blocked=true`：先保留輸出及排查，不直接重試。

### 3.3 設定 production 與通知

```bash
python3 -m ota.configure --project "$FACIAL_PROJECT" --role production
```

精靈填寫方式：

| 欄位 | 填寫內容 |
| --- | --- |
| 角色 | `production`（指令已指定） |
| GitHub repo | `yangtandev/facial_recognition` |
| GitHub token | 此 repo 的唯讀 token；已有正確值按 Enter 保留 |
| SMTP | 寄信主機、TLS、port、帳號、密碼與寄件信箱 |
| 管理員收件信箱 | 該現場管理員，多位以逗號分隔 |
| 測試信 | 選 `y`，確認信箱實際收到 |

已有正確設定時按 Enter 保留。每台首次設定自動產生不同 UUID；不複製另一台的 agent 設定、state 目錄或資料庫。此精靈不重寫辨識程式的 `config.json`。

## 4. 接入／維護 OTA，觀察自動安裝

仍在第 3 節的工具目錄中執行：

```bash
python3 -m ota.setup --project "$FACIAL_PROJECT"
```

首次接入會準備輪詢與通知，之後自行取得適用正式 tag、安裝並切換；已有 OTA 者會維護獨立 agent。已有較新正式版時可能自動選較新版，本指令不是強制釘住 v1.5.2 或允許降版。

查詢狀態與進度：

```bash
python3 -m ota.setup --status --project "$FACIAL_PROJECT"
journalctl --user -u facial-ota-setup.service -u facial-ota-poll.service --since "30 minutes ago" -n 100 --no-pager
```

| 狀態 | 判讀 |
| --- | --- |
| `waiting_release` | 已待命，尚未安裝首個正式版本；核對查詢、角色及相容性，不能當作升級成功 |
| `preparing` | 可能下載模型／wheels 或建立環境；保留原作業，不因時間較長就重啟 |
| `operation=agent_upgrade` | 獨立更新器維護完成，不等於 app 已升級 |
| `phase=success`、`enrollment_state=managed` | 安裝成功並納管，仍須核對版本及即時健康 |

有 token 時預設約每 5 分鐘查詢；沒有 token 至少約 20 分鐘，另加隨機延遲及作業時間。不要為催更新而重啟正在執行的 poll／setup。

首次從舊程式接入時，`from_version=legacy` 正常。`last_poll.action=enrollment_requested` 是派工紀錄；後續 setup 已 complete、更新已 success、狀態已 managed，就表示安裝已完成。

## 5. 安裝後統一驗收指令

完成安裝後，從 **已安裝套件的 current 目錄**執行。這段不使用原專案舊版 `install.sh`，不需 sudo，也不啟動完整安裝精靈。

```bash
cd "$HOME/.local/share/facial-ota/current" &&
python3 -m ota.setup --status --project "$HOME/facial_recognition" &&
python3 -m ota.diagnostics check --project "$HOME/facial_recognition" --expect-role production --expect-version v1.5.3 --seconds 15
```

最後一段會等待約 15 秒取第二次健康樣本。應看到兩份 JSON，不能只看第一份狀態。

本次 v1.5.3 成功判準：

- `selected_build.version=v1.5.3`。
- `selected_build.commit` 與開發端發布 v1.5.3 tag 的完整 SHA 一致。
- `build_id=v1.5.3:該完整SHA`。
- `setup.phase=complete`、`enrollment_state=managed`、`blocked=false`。
- app 安裝紀錄為 `success`；若後續維護 agent，最近紀錄可為 `agent_upgrade`，需同時核對先前 app 成功紀錄及目前版本。
- 診斷 `result=pass`、`role=production`、`update_ready=true`、`camera_ok=true`。
- 三個服務均為 `active / enabled`，`pending=0`、`warnings=[]`。

`warning` 必須查原因；`waiting_release` 不是安裝成功，單看結束碼 0 也不足。`last_health=null` 或舊快照不能單獨判定目前健康，以即時診斷為準。

若已安裝日後較新的正式版，先核對其核准 tag 與 commit，再將 `--expect-version` 改為實際目標；不要為通過舊版檢查而降版。

### 人工業務驗收

- 兩路影像正常。
- 真人 IN／OUT 辨識、進出方向、語音，以及現場原有門禁動作正常。
- 新增或更新一筆建檔照，確認照片／特徵同步後，實際可辨識。

自動診斷與人工業務均通過，才記錄該台「完整驗收通過」，再處理下一台。重開機恢復屬另一項演練；未做不得記為已通過。

建議逐台記錄：主機名稱、專案／地點、version／commit、attempt ID、診斷結果、人工實測結果與時間。`gini01-NUC13ANHi5` 已回報 v1.5.2 安裝與 15 秒診斷 pass；人工業務驗收須另行確認。

### v1.5.2 → v1.5.3 自動更新觀察

已納管 v1.5.2 的正式機不重跑接入。先記錄原 version／commit、attempt ID 與 PID；開發端發布 v1.5.3 後，現場只查 status／日誌，不執行 setup、git pull、retry 或重啟 poll。等背景輪詢自行完成，確認 from_version=v1.5.2、target_version=v1.5.3、phase=success，再執行本節診斷與人工實測。

```bash
cd "$HOME/.local/share/facial-ota/current" &&
python3 -m ota.setup --status --project "$HOME/facial_recognition"
journalctl --user -u facial-ota-poll.service -u facial_recognition.service --since "30 minutes ago" -n 100 --no-pager
```

此時 setup.target_version 可保留首次接入版本；依 selected_build、更新紀錄與即時診斷判定目前版本。v1.5.3 發布成功不代表這項現場測試已通過。

## 6. 失敗或誤進安裝精靈

### v1.5.2／v1.5.3 工具的 Git LFS 展開問題

若首次接入失敗為 `Model integrity check failed`，且準備副本中的模型仍是約百餘 bytes 的 LFS 指標，可能是隔離全域 Git 設定後，暫存 repo 未設定本地 LFS filters。Git LFS 3.4.1 的 checkout 可能在這種情況回報未安裝但以 0 結束，不能只看退出碼。

已在本機重現並加入修正：下載缺少模型前，僅在暫存 repo 執行 `git lfs install --local --skip-repo`，保留後續大小／SHA256 驗證。此修正尚未隨新 tag 發布；現場需使用經核對的修正工具維護獨立 agent，再人工 retry 原失敗版。不只重跑 setup、不刪失敗紀錄、不覆寫原程式模型，也不以全域 git lfs install 代替隔離 repo 設定。

若執行原專案 `install.sh --ota-status` 卻出現 sudo、伺服器 IP 等安裝問題，先按 **Ctrl+C** 中止，不填設定、不按 Enter 繼續，改用第 5 節。

原因是 app OTA 不會自動替換原專案的舊 `install.sh`，也不會自動替換獨立 agent。需要維護 agent 時使用第 2～4 節，不重跑完整安裝。

更新或驗收失敗時保留證據：

```bash
cd "$HOME/.local/share/facial-ota/current" &&
python3 -m ota.setup --status --project "$HOME/facial_recognition"
systemctl --user show facial_recognition.service -p ActiveState -p MainPID -p NRestarts
journalctl --user -u facial_recognition.service -u facial-ota-setup.service -u facial-ota-poll.service -u facial-ota-notify.service --since "30 minutes ago" -n 100 --no-pager
```

若 current 尚不存在，改在第 3 節的工具目錄執行 status，不自行建立 current 連結。回報前遮蔽日誌中的現場私密資訊，不貼整份 config 或帳密。

確認原服務是否保留／恢復，不直接 retry／resume、不改成 test、不刪資料庫或回退紀錄。成功更新不寄失敗信，沒有收到信不代表更新成功。

## 7. 全新主機：先安裝辨識程式

只適用完全沒有原專案與設定的主機。使用日後執行服務的桌面帳號，準備該台的 API、地點、照片來源、相機及 SMTP 設定。

固定版安裝腳本以系統預設的 `python3` 建立 venv。以下完整初裝流程適用於 Ubuntu 24.04／x86_64，且 `python3` 必須是 3.12。Ubuntu 22.04 並裝 Python 3.12 後，既有主機依 OTA 接入流程選擇相符的 Python，保留系統預設 Python。

```bash
sudo apt update &&
sudo apt install -y git git-lfs python3.12-venv &&
python3 -c 'import sys; raise SystemExit(sys.version_info[:2] != (3, 12))' &&
test "$(uname -m)" = x86_64
```

只有 `$HOME/facial_recognition` 不存在時才下載；已存在就回到第 1 節判定，不刪除重裝：

```bash
test ! -e "$HOME/facial_recognition" &&
git clone --branch v1.5.2 --single-branch https://github.com/yangtandev/facial_recognition.git "$HOME/facial_recognition" &&
cd "$HOME/facial_recognition" &&
test "$(git rev-parse HEAD)" = "736968aeb453298f443724d8dfe684c4170b62a5" &&
bash install.sh --preflight
```

確認 `config_exists=false`、Python／架構及環境正確後，執行完整安裝。命令會在安裝前後檢查 Python 版本。

```bash
cd "$HOME/facial_recognition" &&
test ! -e config.json &&
test ! -L config.json &&
python3 -c 'import sys; raise SystemExit(sys.version_info[:2] != (3, 12))' &&
bash install.sh &&
venv/bin/python -c 'import sys; raise SystemExit(sys.version_info[:2] != (3, 12))'
```

精靈填 `production`、GitHub 唯讀 token、SMTP 並測信，再填這台自己的照片來源伺服器、IN／OUT RTSP、媒體路徑、API 與 location ID。`jenyi-xg` 使用其真實現場資料，不接受不相符的 demosite 預設值；伺服器帳密是照片來源伺服器的資料。

完整安裝會安裝系統套件、模型與 requirements，可能下載 CUDA 依賴；不等同 OTA 的鎖定 CPU 環境。完成後先確認桌面及辨識服務正常：

```bash
systemctl --user status facial_recognition.service --no-pager
journalctl --user -u facial_recognition.service -n 100 --no-pager
```

若 Qt 無法連到桌面，依 [README 第 7.4 節](README.md#qt-display) 核對該台 DISPLAY／授權，不一律整機重開。確需重開機時另排維護時間，之後登入原使用者桌面。

最後從第 2 節開始接入 OTA，完成第 5 節技術與人工驗收。只看到完整安裝結束或服務 active，還不算 OTA 已納管成功。
