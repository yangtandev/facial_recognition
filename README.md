# 人臉辨識系統操作手冊

- **開發機或本機操作**：從 [開發機安裝](#development-host) 開始。
- **正式機或現場測試機**：依 [現場安裝與 OTA 指南](PRODUCTION_OTA_SETUP.md) 安裝或接入。
- **已在運行的主機**：直接看 [設定與日常操作](#operations) 或 [OTA 狀態與健康檢查](#ota-check)。

<a id="development-host"></a>

## 開發機安裝

使用 Ubuntu 桌面環境、Python 3.12 與 x86_64。以下套件命令適用於 Ubuntu 24.04。若使用 Ubuntu 22.04，先 [確認 Python 3.12 環境](#python312-on-jammy)。

```bash
sudo apt update &&
sudo apt install -y build-essential git git-lfs python3.12-venv ffmpeg \
  libxcb-xinerama0 libxcb-xfixes0 libxcb-shape0 libxkbcommon-x11-0 \
  libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0
```

只有尚無專案時才下載。已有專案就進入現有目錄。

```bash
git clone --branch main https://github.com/yangtandev/facial_recognition.git &&
cd facial_recognition
```

在專案目錄下載模型並安裝依賴。若已有 Python 版本不符的 venv，先另外準備 Python 3.12 環境。

```bash
git lfs install --local &&
git lfs pull &&
(test -d venv || python3.12 -m venv venv) &&
venv/bin/python -c 'import sys; raise SystemExit(sys.version_info[:2] != (3, 12))' &&
venv/bin/python -m pip install -r requirements.txt
```

在專案目錄產生本機設定並開啟設定工具。已有 `config.json` 時會沿用。

```bash
if [ ! -e config.json ] && [ ! -L config.json ]; then
    venv/bin/python setting/build_config.py
fi &&
venv/bin/python ui/setting_tool.py
```

填入這台主機的設定後，在桌面終端啟動。若已透過使用者服務啟動，直接操作現有視窗。

```bash
venv/bin/python main.py
```

<a id="operations"></a>

## 設定與日常操作

從辨識介面的齒輪開啟設定。首次使用先填 IN／OUT 相機的 RTSP 位址、業務 API、location ID、建檔照來源主機及路徑。依現場需求調整排程、進出語音、辨識距離與服裝／安全帽偵測。儲存後，在設定的時段各做一次進、出辨識，確認方向、畫面、語音與後端紀錄。

### 入口服裝辨識模式

兩種模式都先找人，再檢查裝備。只看**畫面中央一半的寬度**，上下都保留。即使看不到臉，也能檢查裝備。

| 模式 | 何時檢查服裝 | 怎麼檢查 |
| --- | --- | --- |
| 一般（關閉「遠距服裝辨識」） | 人靠近到入口的臉辨距離後才判定服裝。看不到臉時，會用人在畫面中的大小估算距離。 | 檢查中央畫面一次。 |
| 遠距（開啟「遠距服裝辨識」） | 人還在臉辨距離之外時，就可檢查安全帽和背心。 | 先檢查中央畫面一次。找不到人，或人較遠且裝備還沒確認時，會保留更多影像細節，再檢查同一區域。 |

「服裝通過條件」可選「只需安全帽」或「安全帽＋反光背心」。刷入時，通過服裝檢查的人仍須靠近到入口的臉辨距離，完成身分辨識。實際能從多遠開始辨識，取決於相機角度、解析度和現場光線。

`config.json` 由各台主機保管。修改前先備份，OTA 更新時由更新器合併預設值。更新正在切換或驗收時，等作業完成再儲存設定。

以安裝時的桌面帳號查服務或日誌：

```bash
systemctl --user status facial_recognition.service --no-pager
journalctl --user -u facial_recognition.service -n 100 --no-pager
```

若設定變更需要重啟，先確認沒有 OTA 作業，再於維護時段執行 `systemctl --user restart facial_recognition.service`。手動啟動的程式則先關閉現有視窗，再執行 `venv/bin/python main.py`。

<a id="ota-check"></a>

## OTA 狀態與健康檢查

`development` 主機手動運行。現場 `test` 主機可接收候選與正式 tags，`production` 主機只接收正式 tags。接入、查詢進度、即時診斷、SMTP 與失敗處理見 [現場安裝與 OTA 指南](PRODUCTION_OTA_SETUP.md#ota-status)。

<a id="python312-on-jammy"></a>

## Ubuntu 22.04 的 Python 環境

讓系統管理員並裝 Python 3.12 與對應的 venv 套件，保留系統預設的 `python3`。使用下列指令確認可供應用程式使用：

```bash
python3.12 -c 'import sys, venv, ensurepip; print(sys.version)'
```

現場既有主機依 [OTA 接入](PRODUCTION_OTA_SETUP.md#ota-enrollment) 使用已安裝的 Python 3.12。全新正式機的安裝腳本明確使用 `python3.12`，請依 [全新主機流程](PRODUCTION_OTA_SETUP.md#fresh-install) 準備環境。

<a id="qt-display"></a>

## Qt 無法連線桌面

使用原服務帳號登入桌面，在該桌面終端執行 `printenv DISPLAY XAUTHORITY`。若手動啟動正常、服務啟動失敗，用 `systemctl --user cat facial_recognition.service` 核對服務的桌面環境設定。需要修正時，以 `systemctl --user edit facial_recognition.service` 設定該桌面的實際 `DISPLAY` 與 `XAUTHORITY`，然後在維護時段重新載入並重啟：

```bash
systemctl --user daemon-reload &&
systemctl --user restart facial_recognition.service
```

## 開發機測試

在專案目錄執行離線測試：

```bash
venv/bin/python -m unittest ota.test_ota ota.test_setup ota.test_diagnostics ota.test_tag_source
```

## 服裝辨識逐影格測試

### 雙鏡頭平行推論

在測試機關閉原本的程式後，設定「啟用排程控制／僅作為入口／雙鏡頭／服裝辨識開啟」，再執行：

```bash
PPE_TRACE=1 venv/bin/python main.py
```

在此設定組合下，兩支入口鏡頭預設各用一份相同權重的服裝模型。CPU 模式下，整個程式的 PyTorch 運算執行緒上限為 4，因此也要一起測人臉辨識速度。第二份模型初始化失敗時會退回共用模型，實際模式可在 `log/faceLog` 的模型載入記錄確認。在啟動時設定 `PPE_PARALLEL=0` 可切回共用模型。

`Clothes_device` 可單獨指定服裝推論裝置。設為 `cpu` 時使用 CPU；設為 `null` 時由推論程式自動選擇。變更後重啟，並從模型載入日誌確認裝置。

用兩人同時入鏡測試，比較兩路各自的服裝確認和開門時間。用 `python3 -m init.ppe_trace_summary log/faceLog --camera 1` 或 `--camera 2` 分開看服裝確認、模型等待與推論耗時的統計，並以 `--start`／`--end` 選出各次測試的時段。門禁測試同時核對兩人都合格、一人合格（兩路對調）和兩人都不合格。

帽子和背心各自需連續 3 張偵測影格合格才顯示綠勾，並各自維持到該項有效期結束。短暫漏檢不續期；明確判為缺少裝備時，撤銷該項綠勾。雙項模式的刷入資格仍要求兩件在同一段影格都合格才取得或續期。只需安全帽時，兩圖示一起跟隨安全帽資格。

在測試機的應用程式環境設定 `PPE_TRACE=1`，啟用入口服裝辨識後開始測試。每張實際執行服裝辨識的影格會寫一筆 `[PPE trace]` 到 `log/faceLog`，包括帽子與背心分數、框、模式和目標是否延續。診斷不存影像，也不改變放行條件。測試結束後移除環境變數。

每趟測試記下起訖時間和實際穿戴狀態。分開測試未戴帽、沒穿背心但有戴帽，以及正確穿戴，避免把途中戴上裝備的影格混進同一個時段。例如：

```bash
python3 -m init.ppe_trace_summary log/faceLog \
  --start 2026-12-03T15:34:20+08:00 --end 2026-12-03T15:34:24+08:00
```

`longest.required` 是同一目標、同一模式下，所有必需裝備同時合格的最長連續張數。`confirmations` 分別計算各連續區段首次達到 2 張或 3 張的次數，並列出從第一張合格到確認的最長額外毫秒數。未穿戴時段的確認次數是潛在誤放行，正確穿戴時段則用來檢查能否確認及增加多少等待。這些統計只比較取得服裝資格的條件，進入紀錄仍需看臉部辨識與實際放行日誌。若 `inference_failures` 大於零，先排除模型或執行問題再重測。
