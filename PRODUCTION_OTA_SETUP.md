# 現場安裝與 OTA 指南

- [全新主機](#fresh-install)：先安裝辨識服務，再接入 OTA。
- [已有辨識服務](#ota-enrollment)：保留設定與資料，接入或維護 OTA。
- [已接入 OTA](#ota-status)：查進度、驗收與處理失敗。

使用實際運行服務的桌面帳號執行安裝及 `systemctl --user` 指令。準備 Linux x86_64、Python 3.12 與 venv、相機、業務 API、MQTT、建檔照來源及 SMTP。OTA 工具使用系統 Python 3.10 以上，主機需能對外連線至 GitHub HTTPS 和 SMTP。Ubuntu 22.04 請先 [確認 Python 3.12 環境](README.md#python312-on-jammy)。

`helmet-only-clothes-check` 主機若需保留只戴安全帽即可通過的規則，先維持原部署。通用 OTA 依 Git tags 選版，接入後服務會執行通用套件。

下列指令採用預設路徑。自訂部署請換成該台實際的共享專案與 OTA 狀態目錄。依所選流程在同一個終端操作，先設定路徑與固定的初裝來源。

```bash
FACIAL_PROJECT="$HOME/facial_recognition"
FACIAL_STATE="$HOME/.local/share/facial-ota"
FACIAL_REPO=https://github.com/yangtandev/facial_recognition.git
FACIAL_BOOTSTRAP_TAG=v1.5.2
FACIAL_BOOTSTRAP_COMMIT=736968aeb453298f443724d8dfe684c4170b62a5
```

<a id="fresh-install"></a>

## 全新主機

本流程適用於沒有專案、設定及辨識服務的 Ubuntu 24.04 桌面主機。安裝腳本會使用系統 `python3` 建立 venv，先確認它是 Python 3.12。

```bash
sudo apt update &&
sudo apt install -y git git-lfs python3.12-venv pciutils &&
python3 -c 'import sys, venv, ensurepip; raise SystemExit(sys.version_info[:2] != (3, 12))' &&
test "$(uname -m)" = x86_64 &&
test ! -e "$FACIAL_PROJECT" &&
test ! -L "$FACIAL_PROJECT" &&
git clone --branch "$FACIAL_BOOTSTRAP_TAG" --single-branch "$FACIAL_REPO" "$FACIAL_PROJECT" &&
cd "$FACIAL_PROJECT" &&
test "$(git rev-parse HEAD)" = "$FACIAL_BOOTSTRAP_COMMIT" &&
bash install.sh --preflight
```

盤點的 `config_exists` 應為 `false`。確認環境與磁碟空間後執行安裝：

```bash
cd "$FACIAL_PROJECT" &&
test ! -e config.json &&
test ! -L config.json &&
bash install.sh &&
venv/bin/python -c 'import sys; raise SystemExit(sys.version_info[:2] != (3, 12))'
```

1. 正式機選 `production`，現場測試機選 `test`。填入 [OTA 與 SMTP 資料](#ota-settings)，並確認收到測試信。
2. 填入該台的照片來源、API、location ID 與 IN／OUT RTSP。以現場資料為準。
3. 確認辨識服務、畫面及實際進出正常，再依下節接入 OTA。桌面連線失敗時，參考 [Qt 排錯](README.md#qt-display)。

<a id="ota-enrollment"></a>

## 接入或維護 OTA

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

取得獨立的 OTA 工具。首次接入用上面指定的固定來源。維護 agent 時，將 `FACIAL_BOOTSTRAP_TAG` 及 `FACIAL_BOOTSTRAP_COMMIT` 換成管理者核准的一組工具來源。

```bash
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
