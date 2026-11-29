# TaroDisk

[English](#english) · [正體中文](#正體中文)

![TaroDisk — 磁碟巡覽](docs/images/tarodisk-banner.png)

## English

Find out what fills your Windows drive and what it would take to recover the space. Quick Clean inventories known caches. A folder or drive scan reveals large files, duplicate content, old project outputs and locally stored AI models. The Games page lists how much space each installed PC game uses, with no drive scan needed.

[![Quick Clean showing reclaimable space, safety ratings and cleanup methods](docs/images/quick-clean-en.png)](docs/images/quick-clean-en.png)

| Dev Project Artifacts | AI Models |
| --- | --- |
| [![Dev Project Artifacts showing stale node_modules, .venv and Cargo targets](docs/images/projects-en.png)](docs/images/projects-en.png) | [![AI Models showing Hugging Face, Ollama, LM Studio and ComfyUI duplicates](docs/images/ai-models-en.png)](docs/images/ai-models-en.png) |

[![Games showing per-game sizes across Steam, HoYoPlay, Epic, Xbox and Riot with drive-move guides](docs/images/games-en.png)](docs/images/games-en.png)

### Dashboard

The app opens on a dashboard: free space on each fixed drive, caches that are safe to delete or need a decision, long-unused project artifacts, duplicate results, the space used by games, AI models and project artifacts, up to three suggested next steps, and the last cleanup and drive scan. It shows the latest saved results with their time, marks results from a stopped run as partial, and shows “—” instead of zero when something has not been calculated. Opening it never scans, measures or deletes anything: on first launch it is empty until you press Refresh All or run a page. It reads only the saved results, when you open the page or when a task finishes. **Refresh All** updates Quick Clean, project artifacts, AI models and games in turn. After two or more complete scans of the same scope, it also charts total size over time and lists the folders that grew most.

[![Dashboard with drive usage, cleanup figures, suggested next steps and the space trend (demo data)](docs/images/dashboard-en.png)](docs/images/dashboard-en.png)

### Install v0.3.3

Download the installer or portable ZIP from [GitHub Releases](https://github.com/usetarokit/tarodisk/releases/tag/v0.3.3), then choose a method below. Both packaged editions include the runtime and support x64-compatible Windows 10 and 11.

| Edition | Getting started |
| --- | --- |
| Installer | Double-click `TaroKit-DiskInspector-Setup-0.3.3.exe`, complete the wizard, then open **TaroDisk** from Start (v0.3.3 binaries still carry the `TaroKit Disk Inspector` filename). |
| Portable | Extract all of `TaroKit-DiskInspector-Portable-0.3.3.zip` together. Run `TaroKitDiskInspector.exe` inside the extracted folder. |
| Source | Install Windows Python 3.12 with Tk and the Python launcher. From the folder containing `app.py`, run `py -3.12 app.py` or double-click `Start Disk Inspector.cmd`. |

> **Windows SmartScreen:** The v0.3.3 installer is unsigned. Windows may show “Windows protected your PC” the first time you open it. If you obtained the installer from a source you trust and want to continue, select **More info → Run anyway**.

**Install from PowerShell.** Open PowerShell in the folder containing the installer and run the command below. It waits for silent installation to finish. Open the app from Start afterward.

```powershell
Start-Process -Wait -FilePath ".\TaroKit-DiskInspector-Setup-0.3.3.exe" -ArgumentList "/VERYSILENT","/NORESTART","/SP-"
```

### First scan

Select a drive or folder and start a scan. Use the treemap to find the largest folders, or inspect duplicate files by full BLAKE3 hash. A source run without the BLAKE3 wheel uses SHA-256. For developer caches, open Quick Clean and read the cleanup method for each item before selecting it. Some caches can be rebuilt, while removing a model can require a large download. Start with ordinary user permissions. The NTFS MFT fast scan and certain cleanup operations require elevation.

Quick Clean previews the actual cache roots and cleans only the files recorded before confirmation. For command-only targets such as pnpm and Conda, run the tool directly to review its scope. In AI Models, matching names and sizes are candidates for full-content verification. Removing a verified duplicate requires a separate verified copy to remain.

**Games.** Open the Games page to see installed games from Steam, HoYoPlay, Epic, Xbox, Riot, GOG, EA, Ubisoft, Battle.net and standalone installs such as Genshin Impact or Wuthering Waves. It reads launcher libraries directly, so it needs no drive scan. A treemap or bar chart ranks games by size, and you can filter by platform or drive. Games are never deleted by the app. **Uninstall** hands off to Steam or Windows Settings, and the **Move to D: Guide** walks through each launcher's own move or library-folder option.

### How it works

| Layer | Design |
| --- | --- |
| Desktop UI | Python and Tk render the interface. Background workers send progress events to the UI while scans run. |
| Storage analysis | `engine.py` indexes file metadata in SQLite. `ntfs.py` provides the optional NTFS fast scan. Scan results and settings are stored locally in `%LOCALAPPDATA%\TaroKit\DiskInspector`. |
| Cleanup rules | `cleaners.py` defines known targets and cleanup methods. `verdict.py` classifies findings and explains them. Project markers help identify rebuildable dependency folders. |
| AI models | The inventory covers Hugging Face, Ollama and LM Studio. The ComfyUI audit compares model names against references in the workflow JSON and PNG files it finds. |
| Games | `games.py` reads launcher manifests and install records to list games and their sizes. `gametitles.py` holds the bundled localized game names. |
| Distribution | PyInstaller packages the app and resources. Inno Setup builds the installer. The interface supports English, Traditional Chinese (Taiwan and Hong Kong), Simplified Chinese, Japanese, Korean, Spanish and Brazilian Portuguese. |

### Build from source

Use Windows x64 Python 3.12. The Windows workflow builds with Python 3.12.10, hash-locked wheels, and Inno Setup 6.6.1. From the source directory, run:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: --require-hashes -r requirements-build.txt
.\build.ps1 -PythonExe .\.venv\Scripts\python.exe
```

The script runs locale and regression checks, writes the portable ZIP and its SHA-256 checksum to `release\`, and includes the installer and its checksum if Inno Setup is available. Pass `-RequireInstaller` when both packages are required. The workflow uploads unsigned packages for review, checks portable startup, and tests an upgrade from the published 0.2.2 installer. To check a download locally, run `Get-FileHash -Algorithm SHA256 <file>` and compare it with the published `SHA256SUMS-<version>.txt`.

The packaged Python runtime includes its license at `_internal/licenses/python/LICENSE.txt`.

### How it compares

✅ Offered · 🟡 Partial or conditional · ➖ Not listed on official pages, or not offered

| Aspect | TaroDisk | WizTree | WinDirStat | DiskRaptor | TreeSize Free |
| --- | --- | --- | --- | --- | --- |
| Price & license | ✅ Free, open source (GPL-3.0), commercial use included | 🟡 Free (personal) / Paid (commercial) | ✅ Free, open source (GPL) | ✅ Free, open source (MIT), optional Pro | 🟡 Free edition: personal, non-commercial only |
| Tech stack | Python + Tk (+ Rust BLAKE3) | Native app | Native C++ | Rust + Tauri 2 | Windows desktop app |
| Platforms | Windows 10/11 only | ✅ Windows / macOS / Linux | Windows only | ✅ Windows / macOS / Linux | Windows only |
| Scan engine | ✅ NTFS MFT fast scan (admin) + SQLite | ✅ Reads the NTFS MFT directly | ✅ Directory scan; NTFS MFT option since 2.5 | ✅ Native multi-threaded | ➖ Not stated on official pages |
| Visualization | ✅ Treemap, ranked bars, stacked charts | ✅ Treemap | ✅ Treemap | ✅ Treemap, 3D Galaxy view | ✅ Treemap |
| Duplicate finder | ✅ Full-content BLAKE3 (multi-threaded) | 🟡 Name / size / date only, not content | ✅ Yes (selectable hash) | ✅ Yes (xxHash3) | ➖ Not in Free (paid editions have it) |
| **Cleanup risk ratings** | ✅ **Green / Amber / Red ratings + reasons** | ➖ Not listed | ➖ Not listed | ➖ Not listed | ➖ Not listed |
| **Dev caches & build artifacts** | ✅ **50+ caches + `node_modules` / `.venv` / `target`** | ➖ Not listed | 🟡 Custom cleanup commands only | ➖ Not listed | ➖ Not listed |
| **Local AI models & ComfyUI** | ✅ **HF / Ollama / LM Studio + ComfyUI workflow audit** | ➖ Not listed | ➖ Not listed | ➖ Not listed | ➖ Not listed |
| **PC game library** | ✅ **Steam / HoYoPlay / Epic / Standalone + move guides** | ➖ Not listed | ➖ Not listed | ➖ Not listed | ➖ Not listed |
| Space growth & cleanup plan | ✅ Auto baseline diff + target-GB plan | ➖ Not listed | 🟡 Exports scan snapshots | ➖ Not listed | 🟡 Snapshot comparison is paid |

“Not listed” means the official pages read in November 2026 did not mention it, not that it is certainly missing. This table covers only the tools shown; some newer open-source tools also clean developer caches or AI models. Sources: [WizTree](https://diskanalyzer.com/guide) · [WinDirStat](https://github.com/windirstat/windirstat) · [DiskRaptor](https://github.com/SunMe1977/DiskRaptor) · [TreeSize editions](https://www.jam-software.com/treesize/editions.shtml)

> Consider WizTree or DiskRaptor if you mainly want general-purpose disk scanning, a 3D view, or macOS/Linux support. Choose TaroDisk if you want Windows-focused cleanup guidance for developer caches, local AI models, and PC games.

### Design inspiration

- Exploring disk usage — [WinDirStat](https://github.com/windirstat/windirstat) · [WizTree](https://diskanalyzer.com/)
- Finding duplicate files — [Czkawka](https://github.com/qarmin/czkawka)
- Reviewing cleanup targets — [BleachBit](https://github.com/bleachbit/bleachbit)
- Identifying build artifacts and dependency folders — [npkill](https://github.com/voidcosmos/npkill) · [kondo](https://github.com/tbillington/kondo)

### Update check and privacy

Disk inspection runs 100% locally: scanning, duplicate detection and cleanup advice never upload your files, file names or paths. Only the two features below go online.

**Game names.** The Games page translates common titles with data bundled in the app. **Look Up Names Online** contacts the Steam store only after you press it and confirm. It sends Steam app IDs, or the game name for non-Steam games.

**Update check.** Once a day the app reads the static `release.json` manifest on `tarokit.com` to check whether a newer version exists and shows a banner if one does. No installation ID, telemetry, file names, paths, or personal data are sent. Turn off **Check for updates automatically** in About to disable update checks completely.

### Support

Enjoying my project? [Please support it on Ko-fi!](https://ko-fi.com/M4H82A8SOS)

### Technical references

- [Hugging Face cache management](https://huggingface.co/docs/huggingface_hub/guides/manage-cache)
- [ComfyUI model search paths](https://github.com/Comfy-Org/ComfyUI/blob/master/extra_model_paths.yaml.example)

### License

Copyright © 2026 TaroKit. Licensed under the [GNU General Public License v3.0](LICENSE).

The TaroKit name, logo, and mascot artwork in `assets/` are not licensed for rebranding or implying endorsement without permission.

## 正體中文

TaroDisk（磁碟巡覽）協助 Windows 開發者與本機 AI 使用者找出佔空間的檔案，並說明清理後可能需要重新下載或重建哪些內容；「遊戲空間」頁則不用掃描就能看出每款 PC 遊戲佔多少空間。

[![一鍵清理的正體中文介面，列出可釋放空間、安全程度及清理方式](docs/images/quick-clean.png)](docs/images/quick-clean.png)

| 開發專案產物 | AI 模型 |
| --- | --- |
| [![開發專案產物頁面，依技術棧找出久未使用的 node_modules、.venv 與建置輸出](docs/images/projects-zh-tw.png)](docs/images/projects-zh-tw.png) | [![AI 模型頁面，統一盤點 Hugging Face、Ollama、LM Studio 與 ComfyUI 重複模型](docs/images/ai-models-zh-tw.png)](docs/images/ai-models-zh-tw.png) |

[![遊戲空間頁面，一覽 Steam、HoYoPlay、Epic、Xbox 與 Riot 等平台遊戲容量並附搬移到 D 槽教學](docs/images/games-zh-tw.png)](docs/images/games-zh-tw.png)

### 儀表板

程式開啟後先進入儀表板：各固定磁碟剩餘空間、可刪除與看情況的快取、久未使用的專案產物、重複檔案結果、遊戲／AI 模型／專案產物的佔用量、最多三條建議下一步，以及上次清理與磁碟掃描紀錄。數字取自各頁最近一次的結果並標示時間；中途停止的結果會標為「部分結果」，尚未計算的項目顯示「—」而不是 0。開啟本頁不會掃描、計算或刪除任何東西：第一次使用時是空的，按「全部重新整理」或執行各頁後才有資料。只在切到本頁或工作完成時讀取已存的結果。「全部重新整理」依序更新一鍵清理、開發專案產物、AI 模型與遊戲空間。同一掃描範圍完成兩次以上的掃描後，還會顯示總容量趨勢和增加最多的資料夾。

[![儀表板顯示磁碟用量、清理指標、建議下一步與空間趨勢（示範資料）](docs/images/dashboard-zh-tw.png)](docs/images/dashboard-zh-tw.png)

### 安裝 v0.3.3

從 [GitHub Releases](https://github.com/usetarokit/tarodisk/releases/tag/v0.3.3) 下載安裝版或可攜版，適用於相容 x64 的 Windows 10／11。安裝版與可攜版均內含 Python。

| 方式 | 操作 |
| --- | --- |
| 安裝版 | 雙擊 `TaroKit-DiskInspector-Setup-0.3.3.exe`，依精靈完成安裝，再從開始功能表開啟 **TaroDisk**（v0.3.3 安裝檔與執行檔仍沿用原檔名）。 |
| 可攜版 | 將 `TaroKit-DiskInspector-Portable-0.3.3.zip` 完整解壓縮到同一資料夾，執行其中的 `TaroKitDiskInspector.exe`。 |
| 原始碼 | 安裝包含 Tk 與 Python 啟動器的 Windows 版 Python 3.12，在含有 `app.py` 的資料夾執行 `py -3.12 app.py` 或雙擊 `Start Disk Inspector.cmd`。 |

> **Windows SmartScreen 提示：** v0.3.3 安裝檔尚未使用程式碼簽章憑證簽署。首次開啟時，Windows 可能顯示「Windows 已保護您的電腦」。確認安裝檔來自可信來源後，可點選「其他資訊」→「仍要執行」繼續安裝。

**PowerShell 靜默安裝。** 在安裝檔所在的資料夾開啟 PowerShell 並執行以下指令。安裝完成後，從開始功能表開啟程式。

```powershell
Start-Process -Wait -FilePath ".\TaroKit-DiskInspector-Setup-0.3.3.exe" -ArgumentList "/VERYSILENT","/NORESTART","/SP-"
```

### 設計與建置

介面使用 Python 與 Tk，背景掃描透過事件佇列回報進度。`engine.py` 將檔案資訊寫入 SQLite，`ntfs.py` 提供 NTFS 快速掃描。`cleaners.py` 管理已知清理項目與方法，`verdict.py` 提供判斷原因。程式會依專案標記辨識開發產物，並比對 ComfyUI 工作流內的模型引用。

如要自行建置，請使用 Windows x64 版 Python 3.12。Windows CI 固定使用 Python 3.12.10、具 SHA-256 雜湊鎖定的相依套件及 Inno Setup 6.6.1。在專案根目錄執行：

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --only-binary=:all: --require-hashes -r requirements-build.txt
.\build.ps1 -PythonExe .\.venv\Scripts\python.exe
```

腳本會檢查八種語系與回歸測試，將可攜版及 SHA-256 校驗清單寫入 `release\`。偵測到 Inno Setup 時也會產生安裝程式並納入校驗清單。需要兩種套件時可加上 `-RequireInstaller`。CI 會驗證可攜版啟動，並從已發布的 0.2.2 安裝檔測試原地升級。下載後可用 `Get-FileHash -Algorithm SHA256 <檔案>` 比對發布的 `SHA256SUMS-<版本>.txt`。

### 清理判斷

每個結果都會說清楚「這是什麼」，並用顏色標出能不能刪：

| 顏色 | 意思 | 例子 |
|---|---|---|
| 🟢 可刪除 | 可重建的快取、當機傾印、編譯輸出、30 天前下載的安裝檔 | npm／pip／uv 快取、`.pdb`、Downloads 裡的 `.exe` |
| 🟠 看情況 | 你自己的資料、刪了要重新下載或高重建成本項目 | AI 模型、DirectX／顯卡著色器快取、影片、Hugging Face 快取、最近下載的檔案 |
| 🔴 不能刪 | 系統檔、已安裝的程式、虛擬磁碟，或單獨刪一個檔案就會壞掉的依賴 | `pagefile.sys`、Docker／WSL 的 `.vhdx`、`node_modules` 裡的單一檔案、Steam 遊戲檔 |

## 清理（不需要掃描）

- **一鍵清理**：概念類似 Windows「磁碟清理」的勾選清單，涵蓋約 50 個已知位置：Windows 暫存、Windows Update、當機傾印、縮圖快取、顯示卡著色器快取、資源回收筒、Chrome／Edge／Brave／Firefox 快取、npm／Yarn／pnpm／Bun／pip／uv／Poetry／Conda／NuGet／Gradle／Maven／Cargo／Go／Flutter／Composer 快取、VS Code／Cursor／Visual Studio／JetBrains 快取，以及 Hugging Face、PyTorch、Triton 快取。
  - 確認視窗會列出實際的清理路徑，只處理預覽前記錄的檔案。pnpm、Conda 和傳遞最佳化等需用官方工具的項目會提供手動指引，由你在工具內確認範圍。
  - 暫存檔只刪超過時間門檻的檔案，被程式鎖定的會略過；偵測到瀏覽器或 IDE 正在執行時會提示，預設不勾選。
  - 需要系統管理員權限的項目會標出來，可以按「以系統管理員重新啟動」。
  - Docker、WSL、Ollama、Windows.old、休眠檔這類項目只列出大小和正確的處理方式，不會由程式直接刪除。
- **開發專案產物**：功能類似 npkill／kondo。在程式碼資料夾裡找 `node_modules`、`.venv`、`target`、`bin`／`obj`、`build`、`.next`、`.gradle`、`.dart_tool`、`__pycache__` 等資料夾。旁邊必須有 `package.json`、`Cargo.toml`、`*.csproj` 之類的專案檔才會列出。項目預設不勾選，永久刪除前會顯示重建方式。
- **AI 模型**：一個模型一列，涵蓋 Hugging Face 快取（依 repo 列出）、Ollama（用 `ollama rm` 移除）、LM Studio（會讀取它的下載資料夾設定）、ComfyUI／Stability Matrix／共享模型資料夾和 PyTorch Hub。同名同大小的模型經完整內容雜湊確認後才標成重複，移除前會檢查是否另有可驗證的副本。
- **ComfyUI 模型**：自動偵測 ComfyUI、ComfyUI Desktop、Stability Matrix 和 `extra_model_paths.yaml`，然後比對工作流 JSON 和 PNG 裡記錄的模型引用。沒有被引用的標綠色，被引用的標紅色。
- **遊戲空間**：免全碟掃描，直接讀取各平台的安裝紀錄，列出 Steam、HoYoPlay、Epic、Xbox、Riot、GOG、EA、Ubisoft、Battle.net 與獨立安裝遊戲（原神、星鐵、絕區零、異環、鳴潮等）。
  - 方塊圖或長條圖依容量排行，可依平台或磁碟篩選，遊戲名稱會顯示成中文。
  - 程式不會直接刪除遊戲：「解除安裝」交給 Steam 或 Windows 設定處理；「搬移到 D 槽教學」說明各平台內建的搬移或遊戲庫資料夾設定。

清理結果會分別顯示已處理項目的預估大小、移至資源回收筒的項目，以及觀察到的磁碟可用空間變化。清理中關閉視窗時，可以等到完成，或在下一個安全停止點結束。最近一次清理結果會保存在程式資料夾的 `last-cleanup.json`。

## 磁碟分析（需要掃描）

空間總覽（矩形圖）、大檔案（預設 0.5 GB 以上）、重複檔案、下載資料夾（會找出被移到其他磁碟的下載資料夾）、久未修改、檔案類型、檔案年代、空間變化、清理計畫、全部檔案、略過的項目。發行套件內含 BLAKE3；直接執行原始碼且未安裝 BLAKE3 時，會以 SHA-256 比對完整內容。

- 掃描結果會保留下來，下次開啟時直接顯示，並標出掃描時間。按「開始掃描」才會重新掃描。
- 停止掃描時可選擇在本次使用期間查看部分結果。下次啟動仍會載入最後一次完整掃描。
- 用系統管理員身分執行時，可以啟用 NTFS MFT 快速掃描。
- 符號連結和資料夾連結會在「略過的項目」顯示指向的目標。實際檔案會在目標位置計算，不會重複計算。
- 從大檔案頁刪除的檔案會移到資源回收筒，可以復原。

## 資料位置

結果和設定存放在 `%LOCALAPPDATA%\TaroKit\DiskInspector`。

磁碟檢查功能 100% 本機執行：掃描、重複檔案比對與清理建議都不會上傳檔案、檔名或路徑。只有以下兩項功能會連網。

**遊戲名稱。** 遊戲空間頁以程式內建資料翻譯常見遊戲名稱。只有按下「線上查詢名稱」並確認後才會連上 Steam 商店，送出 Steam 遊戲編號；非 Steam 遊戲則送出遊戲名稱。

**更新檢查。** 程式每天最多一次讀取 `tarokit.com` 上的靜態 `release.json` 清單來確認是否有新版本，有的話在視窗上方顯示提示。不會傳送安裝代碼、遙測資料、檔名、路徑或個人資料。在「關於」取消「自動檢查更新」即可完全停用。

發行檔內附 Python 執行環境授權，位置為 `_internal/licenses/python/LICENSE.txt`。

### 與常見磁碟分析工具比較

✅ 有提供 · 🟡 部分提供或有條件 · ➖ 官方頁面未列出或未提供

| 比較項目 | TaroDisk | WizTree | WinDirStat | DiskRaptor | TreeSize Free |
| --- | --- | --- | --- | --- | --- |
| 價格與授權 | ✅ 免費開源（GPL-3.0），商用也免費 | 🟡 個人免費／商用付費 | ✅ 免費開源（GPL） | ✅ 免費開源（MIT），另有選購 Pro | 🟡 免費版限個人非商用 |
| 技術架構 | Python + Tk（重複比對用 Rust BLAKE3） | 原生程式 | 原生 C++ | Rust + Tauri 2 | Windows 桌面程式 |
| 支援平台 | 僅限 Windows 10／11 | ✅ Windows／macOS／Linux | 僅限 Windows | ✅ Windows／macOS／Linux | 僅限 Windows |
| 掃描引擎 | ✅ NTFS MFT 快掃（管理員）+ SQLite | ✅ 直讀 NTFS MFT | ✅ 目錄掃描；2.5 起可選 NTFS MFT | ✅ 原生多執行緒 | ➖ 官方頁面未說明 |
| 視覺化圖表 | ✅ 矩形圖、容量排行長條圖、堆疊分布圖 | ✅ 矩形圖 | ✅ 矩形圖 | ✅ 矩形圖、3D Galaxy 檢視 | ✅ 矩形圖 |
| 重複檔案比對 | ✅ 完整內容 BLAKE3（多執行緒） | 🟡 比名稱／大小／日期，不比內容 | ✅ 有（可選雜湊演算法） | ✅ 有（xxHash3） | ➖ 免費版沒有（付費版有） |
| **刪除風險分級** | ✅ **綠／橘／紅安全分級＋說明原因** | ➖ 未列出 | ➖ 未列出 | ➖ 未列出 | ➖ 未列出 |
| **開發快取與建置產物** | ✅ **50+ 快取＋`node_modules`／`.venv`／`target`** | ➖ 未列出 | 🟡 僅自訂清理指令 | ➖ 未列出 | ➖ 未列出 |
| **本機 AI 模型與 ComfyUI** | ✅ **HF／Ollama／LM Studio＋工作流引用核對** | ➖ 未列出 | ➖ 未列出 | ➖ 未列出 | ➖ 未列出 |
| **PC 遊戲空間專頁** | ✅ **Steam／HoYoPlay／Epic／獨立版＋搬移教學** | ➖ 未列出 | ➖ 未列出 | ➖ 未列出 | ➖ 未列出 |
| 空間變化與清理計畫 | ✅ 自動基準比對＋依目標 GB 產生清單 | ➖ 未列出 | 🟡 可匯出掃描快照 | ➖ 未列出 | 🟡 快照比較需付費版 |

「未列出」指查證時（2026 年 11 月）所讀的官方頁面沒有寫到，不代表一定沒有。本表只比較上列工具；部分較新的開源工具也提供開發快取或 AI 模型清理。 資料來源：[WizTree](https://diskanalyzer.com/guide) · [WinDirStat](https://github.com/windirstat/windirstat) · [DiskRaptor](https://github.com/SunMe1977/DiskRaptor) · [TreeSize 版本比較](https://www.jam-software.com/treesize/editions.shtml)

> 若主要需要通用磁碟掃描、3D 檢視，或要在 macOS／Linux 使用，WizTree 與 DiskRaptor 值得考慮；若主要在 Windows 整理開發快取、本機 AI 模型與 PC 遊戲且希望先看安全建議，TaroDisk 會更貼近需求。

### 設計啟發

- 瀏覽磁碟空間分布 — [WinDirStat](https://github.com/windirstat/windirstat) · [WizTree](https://diskanalyzer.com/)
- 找出重複檔案 — [Czkawka](https://github.com/qarmin/czkawka)
- 檢視可清理項目 — [BleachBit](https://github.com/bleachbit/bleachbit)
- 辨識專案的建置產物與相依套件資料夾 — [npkill](https://github.com/voidcosmos/npkill) · [kondo](https://github.com/tbillington/kondo)

### 支持贊助

喜歡我的專案嗎？[請到 Ko-fi 上支持贊助！](https://ko-fi.com/M4H82A8SOS)

### 技術參考

- [Hugging Face 快取管理文件](https://huggingface.co/docs/huggingface_hub/guides/manage-cache)
- [ComfyUI 模型搜尋路徑設定範例](https://github.com/Comfy-Org/ComfyUI/blob/master/extra_model_paths.yaml.example)

### 授權條款

Copyright © 2026 TaroKit。本專案採用 [GNU General Public License v3.0](LICENSE) 授權。

`assets/` 內的 TaroKit 名稱、標誌與吉祥物圖像不隨程式碼授權，未經許可不得用於重製品牌或暗示官方背書。

### CLI 掃描與效能紀錄

在專案目錄以 PowerShell 執行下列指令。掃描整顆本機 NTFS 磁碟時，以系統管理員開啟 PowerShell 可嘗試 MFT 快掃。子目錄使用一般掃描。

```powershell
py -3.12 scan_cli.py C:\ D:\ --log scan-detail.jsonl
py -3.12 scan_cli.py C:\Windows\System32
```

`--log FILE` 會建立新的 UTF-8 JSON Lines 檔，請為每次測試指定新檔名。`--standard` 可強制一般掃描，方便在相同磁碟與權限下比較。CLI 使用獨立暫存資料庫，結束後清除，既有 UI 掃描紀錄會保留。一般 UI 掃描和省略 `--log` 的 CLI 掃描均不寫診斷紀錄。

同一個父目錄與檔名若對應多筆 MFT 記錄，掃描會略過該路徑，繼續處理其他項目。被略過的路徑不會進入這份掃描的清理清單；若是目錄，也會略過其子樹。UI 僅在遇到此情況時追加寫入 `%LOCALAPPDATA%\TaroKit\DiskInspector\mft-conflicts.jsonl`。CLI 的 `--log` 也包含這些事件。`mft_name_conflict` 記錄候選識別碼，遇到可達路徑時，`mft_name_resolution` 另記核對當下的 Windows 識別碼及略過結果。識別碼包含記錄序號，後續核對無法追溯確切的變更時間。

- `method` 記錄每個根目錄實際採用的 `mft` 或 `directory`，以及選擇原因。
- `mft_attempt` 的 `read_seconds` 包含區塊讀取與複製，`setup_parse_build_seconds` 包含開啟磁碟、解析、建立記憶體索引與進度通知。失敗的嘗試也會留下耗時與已讀位元組數。
- `root_done` 記錄每個根目錄的檔案數、略過數及耗時。`walk_classify_write_seconds` 包含走訪、分類和批次寫入，`file_insert_seconds` 是其中 SQLite 寫入呼叫的累計時間。一般掃描的走訪執行緒與寫入可能同時工作，這兩個時間不能相加，也無法單靠相減算出分類的 CPU 時間。
- `folder_totals`、`sqlite_indexes` 和 `commit` 是整次掃描共用的最後階段。索引在同一筆交易中建立，最後的交易提交另計於 `commit`。
- `complete` 是 CLI 掃描總時間，包含暫存資料庫的關閉與清除。比較前後速度時，使用同一範圍、同一權限，並區分首次和快取後的掃描。
