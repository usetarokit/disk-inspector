# TaroKit AI開發人員磁碟巡覽

> 記憶體、硬碟好貴啊！

Windows 10／11 上給開發者和本機 AI 使用者用的磁碟清理工具。只需要 Windows 版 Python 3.12，介面用內建的 Tk，資料存在 SQLite。雙擊 `Start Disk Inspector.cmd` 就能啟動，也可以在終端機執行 `py -3.12 app.py` 查看錯誤訊息。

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

## 參考

[WinDirStat](https://github.com/windirstat/windirstat) · [WizTree](https://diskanalyzer.com/) · [Czkawka](https://github.com/qarmin/czkawka) · [BleachBit](https://github.com/bleachbit/bleachbit) · [npkill](https://github.com/voidcosmos/npkill) · [kondo](https://github.com/tbillington/kondo) · [huggingface-cli delete-cache](https://huggingface.co/docs/huggingface_hub/guides/manage-cache) · [ComfyUI extra_model_paths](https://github.com/Comfy-Org/ComfyUI/blob/master/extra_model_paths.yaml.example)
