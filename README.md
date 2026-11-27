# TaroKit Disk Inspector

[English](#english) · [繁體中文](#繁體中文)

![TaroKit Disk Inspector — 磁碟巡覽](docs/images/disk-inspector-banner.png)

## English

Find out what fills your Windows drive and what it would take to recover the space. Quick Clean inventories known caches. A folder or drive scan reveals large files, duplicate content, old project outputs and locally stored AI models.

[![Quick Clean showing reclaimable space, safety ratings and cleanup methods](docs/images/quick-clean-en.png)](docs/images/quick-clean-en.png)

### Install v0.2.1

Download the installer or portable ZIP from [GitHub Releases](https://github.com/usetarokit/disk-inspector/releases/tag/v0.2.1), then choose a method below. Both packaged editions include the runtime and support x64-compatible Windows 10 and 11.

| Edition | Getting started |
| --- | --- |
| Installer | Double-click `TaroKit-DiskInspector-Setup-0.2.1.exe`, complete the wizard, then open **TaroKit Disk Inspector** from Start. |
| Portable | Extract all of `TaroKit-DiskInspector-Portable-0.2.1.zip` together. Run `TaroKitDiskInspector.exe` inside the extracted folder. |
| Source | Install Windows Python 3.12 with Tk and the Python launcher. From the folder containing `app.py`, run `py -3.12 app.py` or double-click `Start Disk Inspector.cmd`. |

> **Windows SmartScreen:** The v0.2.1 installer is unsigned. Windows may show “Windows protected your PC” the first time you open it. If you obtained the installer from a source you trust and want to continue, select **More info → Run anyway**.

**Install from PowerShell.** Open PowerShell in the folder containing the installer and run the command below. It waits for silent installation to finish. Open the app from Start afterward.

```powershell
Start-Process -Wait -FilePath ".\TaroKit-DiskInspector-Setup-0.2.1.exe" -ArgumentList "/VERYSILENT","/NORESTART","/SP-"
```

### First scan

Select a drive or folder and start a scan. Use the treemap to find the largest folders, or inspect duplicate files by full SHA-256 hash. For developer caches, open Quick Clean and read the cleanup method for each item before selecting it. Some caches can be rebuilt, while removing a model can require a large download. Start with ordinary user permissions. The NTFS MFT fast scan and certain cleanup operations require elevation.

### How it works

| Layer | Design |
| --- | --- |
| Desktop UI | Python and Tk render the interface. Background workers send progress events to the UI while scans run. |
| Storage analysis | `engine.py` indexes file metadata in SQLite. `ntfs.py` provides the optional NTFS fast scan. Scan results and settings are stored locally in `%LOCALAPPDATA%\TaroKit\DiskInspector`. |
| Cleanup rules | `cleaners.py` defines known targets and cleanup methods. `verdict.py` classifies findings and explains them. Project markers help identify rebuildable dependency folders. |
| AI models | The inventory covers Hugging Face, Ollama and LM Studio. The ComfyUI audit compares model names against references in the workflow JSON and PNG files it finds. |
| Distribution | PyInstaller packages the app and resources. Inno Setup builds the installer. The interface supports English, Traditional Chinese (Taiwan and Hong Kong), Simplified Chinese, Japanese, Korean, Spanish and Brazilian Portuguese. |

### Build from source

With Windows Python 3.12, PyInstaller and Inno Setup 6 installed, run the following commands from the source directory. The build writes the portable ZIP to `release\` and creates the installer when it finds the Inno Setup compiler.

```powershell
py -3.12 check_i18n.py
.\build.ps1
```

The packaged Python runtime includes its license at `_internal/licenses/python/LICENSE.txt`.

### Design inspiration

- Exploring disk usage — [WinDirStat](https://github.com/windirstat/windirstat) · [WizTree](https://diskanalyzer.com/)
- Finding duplicate files — [Czkawka](https://github.com/qarmin/czkawka)
- Reviewing cleanup targets — [BleachBit](https://github.com/bleachbit/bleachbit)
- Identifying build artifacts and dependency folders — [npkill](https://github.com/voidcosmos/npkill) · [kondo](https://github.com/tbillington/kondo)

### Technical references

- [Hugging Face cache management](https://huggingface.co/docs/huggingface_hub/guides/manage-cache)
- [ComfyUI model search paths](https://github.com/Comfy-Org/ComfyUI/blob/master/extra_model_paths.yaml.example)

## 繁體中文

磁碟巡覽協助 Windows 開發者與本機 AI 使用者找出佔空間的檔案，並說明清理後可能需要重新下載或重建哪些內容。

[![一鍵清理的繁體中文介面，列出可釋放空間、安全程度及清理方式](docs/images/quick-clean.png)](docs/images/quick-clean.png)

### 安裝 v0.2.1

從 [GitHub Releases](https://github.com/usetarokit/disk-inspector/releases/tag/v0.2.1) 下載安裝版或可攜版，適用於相容 x64 的 Windows 10／11。安裝版與可攜版均內含 Python。

| 方式 | 操作 |
| --- | --- |
| 安裝版 | 雙擊 `TaroKit-DiskInspector-Setup-0.2.1.exe`，依精靈完成安裝，再從開始功能表開啟 **TaroKit Disk Inspector**。 |
| 可攜版 | 將 `TaroKit-DiskInspector-Portable-0.2.1.zip` 完整解壓縮到同一資料夾，執行其中的 `TaroKitDiskInspector.exe`。 |
| 原始碼 | 安裝包含 Tk 與 Python 啟動器的 Windows 版 Python 3.12，在含有 `app.py` 的資料夾執行 `py -3.12 app.py` 或雙擊 `Start Disk Inspector.cmd`。 |

> **Windows SmartScreen 提示：** v0.2.1 安裝檔尚未使用程式碼簽章憑證簽署。首次開啟時，Windows 可能顯示「Windows 已保護您的電腦」。確認安裝檔來自可信來源後，可點選「其他資訊」→「仍要執行」繼續安裝。

**PowerShell 靜默安裝。** 在安裝檔所在的資料夾開啟 PowerShell 並執行以下指令。安裝完成後，從開始功能表開啟程式。

```powershell
Start-Process -Wait -FilePath ".\TaroKit-DiskInspector-Setup-0.2.1.exe" -ArgumentList "/VERYSILENT","/NORESTART","/SP-"
```

### 設計與建置

介面使用 Python 與 Tk，背景掃描透過事件佇列回報進度。`engine.py` 將檔案資訊寫入 SQLite，`ntfs.py` 提供 NTFS 快速掃描。`cleaners.py` 管理已知清理項目與方法，`verdict.py` 提供判斷原因。程式會依專案標記辨識開發產物，並比對 ComfyUI 工作流內的模型引用。

如要自行建置，先準備 Windows 版 Python 3.12、PyInstaller 與 Inno Setup 6，再於專案根目錄執行以下指令。腳本會檢查八種語系、打包程式並將 ZIP 寫入 `release\`。偵測到 Inno Setup 編譯器時也會產生安裝程式。

```powershell
py -3.12 check_i18n.py
.\build.ps1
```

### 清理判斷

每個結果都會說清楚「這是什麼」，並用顏色標出能不能刪：

| 顏色 | 意思 | 例子 |
|---|---|---|
| 🟢 可刪除 | 可重建的快取、當機傾印、編譯輸出、30 天前下載的安裝檔 | npm／pip／uv 快取、DirectX 著色器快取、`.pdb`、Downloads 裡的 `.exe` |
| 🟠 看情況 | 你自己的資料，或刪了要重新下載 | AI 模型、影片、Hugging Face 快取、最近下載的檔案 |
| 🔴 不能刪 | 系統檔、已安裝的程式、虛擬磁碟，或單獨刪一個檔案就會壞掉的依賴 | `pagefile.sys`、Docker／WSL 的 `.vhdx`、`node_modules` 裡的單一檔案、Steam 遊戲檔 |

## 清理（不需要掃描）

- **一鍵清理**：概念類似 Windows「磁碟清理」的勾選清單，涵蓋約 50 個已知位置：Windows 暫存、Windows Update、當機傾印、縮圖快取、顯示卡著色器快取、資源回收筒、Chrome／Edge／Brave／Firefox 快取、npm／Yarn／pnpm／Bun／pip／uv／Poetry／Conda／NuGet／Gradle／Maven／Cargo／Go／Flutter／Composer 快取、VS Code／Cursor／Visual Studio／JetBrains 快取，以及 Hugging Face、PyTorch、Triton 快取。
  - 有官方清除指令的工具會優先使用指令，例如 `npm cache clean`、`pip cache purge`、`uv cache clean`、`go clean -cache`、`dotnet nuget locals`、`conda clean`。pnpm 只執行 `store prune`。
  - 暫存檔只刪超過時間門檻的檔案，被程式鎖定的會略過；偵測到瀏覽器或 IDE 正在執行時會提示，預設不勾選。
  - 需要系統管理員權限的項目會標出來，可以按「以系統管理員重新啟動」。
  - Docker、WSL、Ollama、Windows.old、休眠檔這類項目只列出大小和正確的處理方式，不會由程式直接刪除。
- **開發專案產物**：功能類似 npkill／kondo。在程式碼資料夾裡找 `node_modules`、`.venv`、`target`、`bin`／`obj`、`build`、`.next`、`.gradle`、`.dart_tool`、`__pycache__` 等資料夾。旁邊必須有 `package.json`、`Cargo.toml`、`*.csproj` 之類的專案檔才會列出，並依專案多久沒變動，預先勾選久未使用的。
- **AI 模型**：一個模型一列，涵蓋 Hugging Face 快取（依 repo 列出）、Ollama（用 `ollama rm` 移除）、LM Studio（會讀取它的下載資料夾設定）、ComfyUI／Stability Matrix／共享模型資料夾和 PyTorch Hub。同名且同大小的重複模型標成綠色。
- **ComfyUI 模型**：自動偵測 ComfyUI、ComfyUI Desktop、Stability Matrix 和 `extra_model_paths.yaml`，然後比對工作流 JSON 和 PNG 裡記錄的模型引用。沒有被引用的標綠色，被引用的標紅色。

## 磁碟分析（需要掃描）

空間總覽（矩形圖）、大檔案（預設 0.5 GB 以上）、重複檔案（完整 SHA-256 比對）、下載資料夾（會找出被移到其他磁碟的下載資料夾）、久未修改、檔案類型、檔案年代、空間變化、清理計畫、全部檔案、略過的項目。

- 掃描結果會保留下來，下次開啟時直接顯示，並標出掃描時間。按「開始掃描」才會重新掃描。
- 用系統管理員身分執行時，可以啟用 NTFS MFT 快速掃描。
- 符號連結和資料夾連結會在「略過的項目」顯示指向的目標。實際檔案會在目標位置計算，不會重複計算。
- 從大檔案頁刪除的檔案會移到資源回收筒，可以復原。

## 資料位置

結果和設定存放在 `%LOCALAPPDATA%\TaroKit\DiskInspector`。

發行檔內附 Python 執行環境授權，位置為 `_internal/licenses/python/LICENSE.txt`。

### 設計啟發

- 瀏覽磁碟空間分布 — [WinDirStat](https://github.com/windirstat/windirstat) · [WizTree](https://diskanalyzer.com/)
- 找出重複檔案 — [Czkawka](https://github.com/qarmin/czkawka)
- 檢視可清理項目 — [BleachBit](https://github.com/bleachbit/bleachbit)
- 辨識專案的建置產物與相依套件資料夾 — [npkill](https://github.com/voidcosmos/npkill) · [kondo](https://github.com/tbillington/kondo)

### 技術參考

- [Hugging Face 快取管理文件](https://huggingface.co/docs/huggingface_hub/guides/manage-cache)
- [ComfyUI 模型搜尋路徑設定範例](https://github.com/Comfy-Org/ComfyUI/blob/master/extra_model_paths.yaml.example)
