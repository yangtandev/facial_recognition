# 現場安裝與 OTA 指南

- [全新主機](#fresh-install)：先安裝辨識服務，再接入 OTA。
- [已有辨識服務](#ota-enrollment)：保留設定與資料，接入或維護 OTA。
- [已接入 OTA](#ota-status)：查進度、驗收與處理失敗。

使用實際運行服務的桌面帳號執行安裝及 `systemctl --user` 指令。準備 Linux x86_64、Python 3.12 與 venv、相機、業務 API、MQTT、建檔照來源及 SMTP。OTA 工具使用系統 Python 3.10 以上，主機需能對外連線至 GitHub HTTPS 和 SMTP。Ubuntu 22.04 請先 [確認 Python 3.12 環境](README.md#python312-on-jammy)。

整合版支援 `Clothes_gate_mode`：`helmet_only` 只需安全帽、`helmet_and_vest` 需安全帽＋反光背心。
只檢查安全帽時仍顯示帽子和背心圖示，兩者同步反映安全帽的通過資格。
桌面與網頁配置介面皆提供二選一；服裝檢查未啟用時不攔截，出口沿用原本放行規則。
未設定或無效模式預設為 `helmet_and_vest`，OTA 合併設定時保留現場明確選擇。

`helmet-only-clothes-check` 舊機須等含此功能的 tag 發布並完成測試後再接入；先備份現場設定，
在接入前將 `Clothes_gate_mode` 設為 `helmet_only`，並明確設定 `Clothes_model=leeyunjai_ppe-11s.pt`、
`Clothes_model_helmet_class=0`、`Clothes_model_vest_class=4`。只改主線預設不會覆寫舊機的模型設定。
通用 OTA 不依分支自動推斷規則，仍按角色選 tag；正式機須等待含整合功能的正式 tag。
驗收須涵蓋戴帽／未戴帽、背心有無、遠近距離、雙模式切換與真人進出；模型類別相容不代表現場準確率已驗收。

兩種服裝模式皆以入口畫面中央 50% 寬度做初次推論，保留全高。雙項模式下，低信心或橫跨人體兩側的背心框
會用全畫面核對原本的中央目標。複核未確認背心時，撤銷該次服裝通過資格。一般模式依入口的 `min_face` 判定
服裝距離；同一人有臉框時使用實際臉寬，沒有臉框時用人體寬度估算。遠距模式可在更遠處檢查；
若找不到人，或人較遠且裝備未確認，會對同一區域以較大的模型輸入再推論一次。
自訂模型需有獨立的 `person` 類別；人體寬度的估算及實際辨識距離需用現場鏡頭確認。
設定「服裝通過有效時間」為 5 秒時，同一人可先在遠處通過，再靠近並達到最小臉寬完成臉辨。
雙項模式的綠勾反映各裝備仍有效的確認狀態；個別到期或明確判為缺少時撤銷該項，換人或失去追蹤時兩項皆清除。
只有同一幀完整符合條件的偵測才會續期刷入資格；短暫漏檢不會延長個別圖示或刷入資格。
入口啟用服裝偵測或顯示服裝框時，採用中央 50% 辨識範圍；純臉辨與出口使用中央 35%。
若綠勾仍在未著裝時閃現，可查 `[PPE observation]` 的原始狀態與信心值，搭配當下畫面確認模型誤判。
具備 `no-helmet`／`no-vest` 等負向類別的模型，若同一人相應部位的「未穿戴」信心不低於
正向結果，會否決該結果。中央區域有多個人，或目標與旁人重疊時，會清除通過資格。
這是矛盾結果防護，仍須以現場未著裝與正確著裝影像驗證，不能保證模型完全不誤判。

下列指令採用預設路徑。自訂部署請換成該台實際的共享專案與 OTA 狀態目錄。依所選流程在同一個 Bash 終端操作。先設定路徑和遠端 repo，後續會從遠端 Git tags 自動選最新正式版。

```bash
FACIAL_PROJECT="$HOME/facial_recognition"
FACIAL_STATE="$HOME/.local/share/facial-ota"
FACIAL_REPO=https://github.com/yangtandev/facial_recognition.git

facial_latest_stable() {
    local refs
    refs=$(git ls-remote --tags --sort=-version:refname "$FACIAL_REPO") || return
    awk '
        {
            ref = $2
            sub(/\^\{\}$/, "", ref)
            if (ref !~ /^refs\/tags\/v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/) next
            if (!chosen) chosen = ref
            if (ref != chosen) next
            if ($2 == ref) oid = $1
            else peeled = $1
        }
        END {
            if (!oid) {
                print "遠端沒有正式 tag（vX.Y.Z）。" > "/dev/stderr"
                exit 1
            }
            sub(/^refs\/tags\//, "", chosen)
            print chosen, (peeled ? peeled : oid)
        }
    ' <<< "$refs"
}
```

<a id="fresh-install"></a>

## 全新主機

本流程適用於沒有專案、設定及辨識服務的 Ubuntu 24.04 桌面主機。安裝腳本使用 `python3.12` 建立 venv。下列指令自動選最新的正式 tag（`vX.Y.Z`，跳過 RC），並顯示這次使用的 tag 和完整 commit。正式機須等包含 MediaPipe 安裝修正的正式版發布後再安裝。若要在測試機驗收 RC，請以核准的 RC tag 與完整 commit 取代自動選版步驟，並選 `test` 角色。

```bash
sudo apt update &&
sudo apt install -y git git-lfs python3.12-venv pciutils &&
python3.12 -c 'import sys, venv, ensurepip; raise SystemExit(sys.version_info[:2] != (3, 12))' &&
test "$(uname -m)" = x86_64 &&
test ! -e "$FACIAL_PROJECT" &&
test ! -L "$FACIAL_PROJECT" &&
FACIAL_INSTALL_RELEASE=$(facial_latest_stable) &&
read -r FACIAL_INSTALL_TAG FACIAL_INSTALL_COMMIT <<< "$FACIAL_INSTALL_RELEASE" &&
printf '初裝版本 %s (%s)\n' "$FACIAL_INSTALL_TAG" "$FACIAL_INSTALL_COMMIT" &&
git -c advice.detachedHead=false clone --branch "$FACIAL_INSTALL_TAG" --single-branch "$FACIAL_REPO" "$FACIAL_PROJECT" &&
cd "$FACIAL_PROJECT" &&
test "$(git rev-parse HEAD)" = "$FACIAL_INSTALL_COMMIT" &&
git switch --no-track -c facial-installed &&
bash install.sh --preflight
```

`facial-installed` 是由已核對的 commit 建立的本機分支。如果先前依 tag clone，`git branch` 顯示 `(no branch)` 是因為 Git 直接停在該 tag 的 commit。可在原 checkout 執行 `git switch -c facial-installed` 建立分支，版本仍是原本的 tag。

盤點的 `config_exists` 應為 `false`。確認環境與磁碟空間後執行安裝：

```bash
cd "$FACIAL_PROJECT" &&
test -n "${FACIAL_INSTALL_COMMIT:-}" &&
test "$(git rev-parse HEAD)" = "$FACIAL_INSTALL_COMMIT" &&
test ! -e config.json &&
test ! -L config.json &&
bash install.sh
```

若先前安裝中斷且腳本提示 venv 不相容，先將專案內的 `venv` 改名備份，再重跑 `bash install.sh`。

若 pip 從 `files.pythonhosted.org` 下載時出現 `Read timed out`，可在原目錄執行 `PIP_TIMEOUT=120 bash install.sh`，沿用現有 venv 和已完成下載的快取。新版安裝腳本預設等待 120 秒，也可用 `PIP_TIMEOUT` 覆寫。

1. 正式機選 `production`，現場測試機選 `test`。填入 [OTA 與 SMTP 資料](#ota-settings)，並確認收到測試信。
2. 填入該台的照片來源、API 專案名稱（例如 `demosite`）、location ID 與 IN／OUT RTSP。安裝程式會組成 `https://<專案名稱>.api.ginibio.com/api/v1`。
3. 確認辨識服務、畫面及實際進出正常，再依下節接入 OTA。桌面連線失敗時，參考 [Qt 排錯](README.md#qt-display)。

<a id="ota-enrollment"></a>

## 接入或維護 OTA

### 舊版正式機的一次性自動接入

已在運行的正式機（包括只可用 AnyDesk 操作的主機）可使用單檔腳本
[`enroll_ota.py`](enroll_ota.py)。把腳本複製到主機的專案目錄以外，登入目前運行
辨識的桌面帳號，在維護時段執行：

```bash
python3.12 ~/Downloads/enroll_ota.py
# 專案不在 ~/facial_recognition 時
python3.12 ~/Downloads/enroll_ota.py --project /path/to/facial_recognition
```

適用於已有 `facial_recognition.service`、`config.json`、Git LFS、Python 3.12
與 venv 的 Linux x86_64 主機，OTA 狀態使用預設目錄。首次執行會在連網前
先用隱藏提示收取 GitHub token 和 Gmail 應用程式密碼，暫存在記憶體，稍後交給
OTA 精靈使用。公開 repo 的 token 可留空。精靈再詢問其他設定；Gmail 的主機、
TLS 和連接埠填 `smtp.gmail.com`、`starttls`、`587`。選擇寄測試信後確認實際收件。
重跑保留既有帳密，如需修改請加 `--configure`，帳密欄按 Enter 可沿用原值。

腳本會核對固定來源的 OTA 工具、備份舊機設定、補入已知會遇到 PyPI 404 的鎖定
MediaPipe wheel，並用既有 OTA 選擇正式 tag、準備和驗收。已知的舊 LFS 問題或
MediaPipe 404 符合補救條件時只重試一次；其他失敗會停止並保留日誌。

只有 15 秒健康檢查通過才會切 `main`。若舊版仍追蹤 `config.json` 或
`data/pending_api_calls.json`，會短暫停止辨識、私下備份這些檔案、切分支後還原
並重新驗收。其他已追蹤的業務檔、其他已追蹤修改及無法快轉的本機 `main` 需先人工
處理。Git 切換若中斷並留下 `main-cutover.json`，請依
`~/.local/share/facial-ota/main-cutover.json` 記載的備份位置核對現行檔案，
確認資料和服務已恢復後再清除該記錄。不要直接用舊備份覆蓋新增的待送資料。

看到 `完成：OTA …，Git main …` 才算腳本驗收通過。之後仍需實測真人進出、語音與
建檔照同步。一般版本更新由 OTA 背景輪詢執行。以下是需要逐步維護時的手動流程。

`facial_recognition` 仍承載共用設定與業務資料，OTA 的 `current/data` 等目錄會連到這裡。
在此目錄執行 Git 切分支或 pull 前，先檢查 `git ls-files -- data media voice log reports img_log config.json`；
若有輸出，先備份並釐清版本切換是否會刪除或覆蓋資料。`.gitignore` 不會保護已追蹤的檔案。
取得 OTA 工具優先使用下列獨立目錄流程。

確認原服務正常，並在維護時段操作。先保留該台的設定備份：

```bash
test -f "$FACIAL_PROJECT/config.json" &&
test "$(uname -m)" = x86_64 &&
python3.12 -c 'import venv, ensurepip' &&
systemctl --user is-active facial_recognition.service &&
FACIAL_BACKUP=$(mktemp -d "$HOME/facial-ota-before.XXXXXX") &&
install -m 600 "$FACIAL_PROJECT/config.json" "$FACIAL_BACKUP/config.json" &&
printf '設定備份：%s\n' "$FACIAL_BACKUP"
```

從最新正式 tag 取得獨立的 OTA 工具。若管理者指定工具版本，可用核准的 `FACIAL_BOOTSTRAP_TAG` 和 `FACIAL_BOOTSTRAP_COMMIT` 取代下列自動選版步驟。

```bash
FACIAL_BOOTSTRAP_RELEASE=$(facial_latest_stable) &&
read -r FACIAL_BOOTSTRAP_TAG FACIAL_BOOTSTRAP_COMMIT <<< "$FACIAL_BOOTSTRAP_RELEASE" &&
printf 'OTA 工具版本 %s (%s)\n' "$FACIAL_BOOTSTRAP_TAG" "$FACIAL_BOOTSTRAP_COMMIT" &&
FACIAL_TOOLS=$(mktemp -d "$HOME/facial-ota-tools.XXXXXX") &&
git -C "$FACIAL_TOOLS" init --quiet &&
git -C "$FACIAL_TOOLS" remote add origin "$FACIAL_REPO" &&
git -C "$FACIAL_TOOLS" fetch --depth=1 origin tag "$FACIAL_BOOTSTRAP_TAG" &&
test "$(git -C "$FACIAL_TOOLS" rev-parse "$FACIAL_BOOTSTRAP_TAG^{commit}")" = "$FACIAL_BOOTSTRAP_COMMIT" &&
git -C "$FACIAL_TOOLS" archive --format=tar --output="$FACIAL_TOOLS/tools.tar" "$FACIAL_BOOTSTRAP_TAG" -- ota &&
tar -xf "$FACIAL_TOOLS/tools.tar" -C "$FACIAL_TOOLS" &&
cd "$FACIAL_TOOLS" &&
python3 -m ota.diagnostics preflight --project "$FACIAL_PROJECT"
```

從這個工具目錄執行 `python3 -m ota.setup --status --project "$FACIAL_PROJECT"`。若顯示尚未設定 OTA，先填設定。有接入或更新進行中時，等作業結束。若 `blocked=true`，先做 [故障處理](#ota-troubleshooting)。

<a id="ota-settings"></a>

### OTA 與 SMTP

需要新增或更新設定時執行：

```bash
cd "$FACIAL_TOOLS" &&
python3 -m ota.configure --project "$FACIAL_PROJECT"
```

| 欄位 | 填寫方式 |
| --- | --- |
| 主機角色 | 正式機填 `production`，現場測試機填 `test`。 |
| GitHub | repo 填 `yangtandev/facial_recognition`，私有 repo 使用唯讀 token。 |
| SMTP | 填主機、TLS 模式、連接埠、帳號、密碼與寄件信箱。 |
| 通知收件人 | 填該現場的管理員信箱，多位以逗號分隔。 |
| 測試信 | 選 `y`，確認收件人實際收到。 |

按 Enter 可保留既有值。各台主機使用自己的 `config.json`、主機 ID 與 OTA 狀態。帳密使用精靈輸入，勿放在 Git URL 或命令列。

設定完成後，從工具目錄啟動接入或維護：

```bash
cd "$FACIAL_TOOLS" &&
python3 -m ota.setup --project "$FACIAL_PROJECT"
```

接入可能短暫切換辨識服務。正式機以正式 tags 選版。日常 app 更新由背景輪詢完成，獨立 agent 維護才需要從核准的工具目錄執行 setup。

<a id="ota-status"></a>

## 狀態與驗收

有 `current` 時從已安裝套件查狀態；首次接入尚無 `current` 時，從上面的工具目錄執行同一條 status 指令。

```bash
cd "$FACIAL_STATE/current" &&
python3 -m ota.setup --status --project "$FACIAL_PROJECT"
```

| 狀態 | 操作 |
| --- | --- |
| `waiting_release` | 保留原服務，查 `last_poll` 的查詢及選版結果。 |
| `preparing`、`switching`、`validating` | 等作業完成，用日誌查進度。 |
| `managed`、`phase=success` | 查 `selected_build` 的 tag 與 commit，再做即時診斷。 |
| `failed`、`rollback_failed` 或 `blocked=true` | 依 [故障處理](#ota-troubleshooting) 查原因。 |

正式機等作業完成後執行下列命令，測試機將 `production` 改為 `test`。需要驗收特定版本時，加入 `--expect-version` 並填該台核准的 tag。

```bash
cd "$FACIAL_STATE/current" &&
python3 -m ota.diagnostics check --project "$FACIAL_PROJECT" --expect-role production --seconds 15
```

看 JSON 的 `result`。出現 `pass` 後，再實測兩路影像、進出方向、真人辨識、語音、建檔照及特徵同步。有 `warning` 時排查相機或待寄通知；出現 `waiting_release` 時繼續等背景輪詢。

<a id="ota-troubleshooting"></a>

## 故障處理

OTA 自動回退涵蓋更新切換與啟動驗證失敗；已成功結案後的執行期異常不會重新觸發版本回退。
`latest_update.service_healthy` 是該次更新結案時的結果，`last_health` 也可能是舊快照；
確認目前狀態請執行即時 `ota.diagnostics check`，不要只看 systemd 的 `active`。

若兩路 comparison 停止，而日誌出現 `FileExistsError` 指向 `current/data`，先確認它連到
`$FACIAL_PROJECT/data` 且目標目錄遺失。保留日誌並確認是否有待恢復的佇列備份；
不要直接重送 Git 中的歷史佇列。確認後可重建目錄並重啟服務：

```bash
test -L "$FACIAL_STATE/current/data" &&
test "$(readlink "$FACIAL_STATE/current/data")" = "$FACIAL_PROJECT/data" &&
test ! -e "$FACIAL_PROJECT/data" &&
test ! -L "$FACIAL_PROJECT/data" &&
mkdir -p "$FACIAL_PROJECT/data" &&
systemctl --user restart facial_recognition.service
```

重啟後依上節執行 15 秒即時驗收，再實測真人進出與 API 紀錄。新版程式會重建遺失的
佇列目標目錄；若儲存仍失敗，會阻止該次成功語音與開門，並回報 `checks.api_queue=false`。

```bash
journalctl --user -u facial_recognition.service -u facial-ota-setup.service \
  -u facial-ota-poll.service -u facial-ota-notify.service \
  --since "30 minutes ago" -n 100 --no-pager
```

- **誤進完整安裝精靈**：按 Ctrl+C，回到 [狀態與驗收](#ota-status) 使用 OTA 工具。
- **下載或模型驗證失敗**：確認 GitHub 連線、Git LFS、磁碟空間及工具來源。若暫存模型仍是 LFS 指標，使用含模型展開修正的核准工具維護 agent，再重試失敗版本。
- **SMTP 待寄**：檢查連線、TLS、帳密及收件地址，從設定精靈寄測試信。保留待寄紀錄，背景服務會補寄。
- **回退失敗或更新受阻**：保留日誌、設定備份及 OTA 狀態。先修復並驗收辨識服務，再解除阻擋。回報日誌時遮蔽現場私密資料。

沒有進行中作業時，如需暫停或恢復背景更新，使用 `systemctl --user stop facial-ota-poll.service` 或 `systemctl --user start facial-ota-poll.service`。通知服務可繼續運行。

確認問題已排除後，可在已安裝的 agent 目錄指定重試失敗的 tag。重試由下次輪詢執行：

```bash
cd "$FACIAL_STATE/agent" &&
read -r -p '要重試的失敗 tag：' FACIAL_RETRY_TAG &&
test -n "$FACIAL_RETRY_TAG" &&
python3 -m ota.updater --config "$FACIAL_STATE/agent.json" retry --version "$FACIAL_RETRY_TAG"
```

更新受阻時，待辨識服務修復並完成現場驗收，再從同一目錄執行 `python3 -m ota.updater --config "$FACIAL_STATE/agent.json" resume`。
