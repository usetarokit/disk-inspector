# TaroKit 磁碟巡覽

TaroKit Disk Inspector 是 Windows 10／11 的本機磁碟分析工具。雙擊 `Start Disk Inspector.cmd` 啟動，使用 Windows 版 Python 3.12 和內建 Tk、SQLite。也可以使用 `py -3.12 app.py` 從終端機啟動，查看啟動錯誤。

目前版本為 **0.1.2**。後續沿用 `0.1.x`，第三段持續遞增，例如 `0.1.9`、`0.1.10`、`0.1.11`、`0.1.12`、`0.1.13`。「關於」提供版本、TaroKit 官網和 Ko-fi 連結。

介面依 Windows 主螢幕的 DPI 原生繪製。若有多台螢幕且縮放比例不同，將視窗移到其他螢幕時，Windows 可能會再次套用縮放。

## 開始整理

1. 選擇「所有本機固定磁碟」、單一磁碟或資料夾，按「開始掃描」。掃描中會分批更新檔案、資料夾用量及略過項目，也會顯示平均掃描速度。選取列或翻到後續頁面時，表格會暫停自動刷新。停止後可保留部分結果。
2. 「大檔案」預設從 2 GiB 開始，由大到小排序。點選檔案可看完整路徑和處理建議。類型依副檔名推定。
3. 「重複檔案」可使用相同的大小門檻，或輸入更小的數字。按「比對內容」後，程式先按大小分組，再比對檔頭、中段和檔尾，最後串流讀取候選檔案並計算完整 SHA-256。不同路徑指向同一個硬連結檔案時只算一份。磁碟讀取量取決於候選檔案大小，作業可停止。
4. 「空間總覽」可點矩形圖或雙擊資料夾往下查看。「檔案類型」和「檔案年代」可雙擊分類看明細。另有下載資料夾、久未修改、搜尋、欄位排序與匯出 CSV。CSV 包含目前篩選的所有頁面，以 UTF-8 BOM 編碼。
5. 「暫存與快取」可切換 Windows 暫存、Windows Update、傳遞最佳化、Office 更新、安裝維護快取，以及使用者暫存、Chrome／Edge／Brave／Firefox 磁碟快取、DirectX 著色器快取和當機傾印。超過 7 天未修改的已知使用者暫存標成清理候選，仍請先關閉相關程式。

## NTFS MFT 快速掃描

以滑鼠右鍵點選 `Start Disk Inspector.cmd`，選「以系統管理員身分執行」。勾選「NTFS MFT 快掃（需要管理員）」，再選整個本機磁碟。程式會以唯讀方式分塊讀取 NTFS MFT，先顯示索引進度，再逐批顯示檔案和資料夾。底部會標明各磁碟實際使用的掃描方式。清理仍使用既有的 Windows 路徑查驗與資源回收筒流程。 [Microsoft NTFS MFT 說明](https://learn.microsoft.com/en-us/windows/win32/devnotes/master-file-table)

資料夾掃描、其他檔案系統、權限不足或無法可靠讀取的 MFT 都會使用一般模式。這版支援 Windows 的 NTFS 3.1，MFT 記錄上限為 300 萬筆。當磁碟活動造成資料不一致，或 MFT 自身的資料區需要額外的延伸配置記錄，會自動回到一般模式。 [Microsoft 磁碟配置介面](https://learn.microsoft.com/en-us/windows-hardware/drivers/ddi/ntifs/ns-ntifs-ntfs_volume_data_buffer)

## 找出空間變化與整理候選

- **空間變化**。完成掃描後按「儲存本次基準」。下次掃描相同範圍後，載入 `.diskscan` 就能看到這次新出現、增大或縮小的檔案。權限變更會影響可見檔案。基準包含路徑和大小，保存在你選擇的位置。
- **清理計畫**。選磁碟、填目標 GiB，再按「產生計畫」。先列已知快取，其次列完成內容比對且有保留位置的重複副本，並顯示目標差額。估算會考慮 Windows 回報的壓縮檔及稀疏檔大小，實際可用容量須以 Windows 為準。
- **AI 開發產物**。分別列出 Python、Next.js 等開發快取、Hugging Face 下載快取、Jupyter 備份和訓練產物，以及 ComfyUI 暫存與輸出。訓練紀錄、模型和輸出可能是作品或重現素材，可在檔案總管查看位置。
- **Python 編譯檔**。在「AI 開發產物」的下拉選單切換「Python 位元組碼」或「Python 編譯中間檔」。`__pycache__` 內能核對到 `.py` 的 `.pyc` 會附上原始碼路徑。獨立的 `.pyc`／`.pyo`、找不到原始碼的快取，以及 `build/temp.*-cpython-*` 下的原生編譯中間檔會標示原因，供逐筆檢查。

## 核對 ComfyUI 模型引用

1. 選「ComfyUI 模型 → 範圍與比對」。按「偵測本機 ComfyUI」可填入常見安裝與共享資料夾。也可手動加入多個模型或工作流資料夾。請納入 `extra_model_paths.yaml` 設定的自訂模型路徑，以及分散在其他專案的工作流。
2. 模型使用檔名或相對路徑核對。讀取流程圖 JSON、API JSON、子圖與 PNG 中的工作流或 Prompt，顯示直接引用、同名待核對、引用檔未找到與未找到直接引用。已選模型資料夾內的 Windows 檔案連結和資料夾接合點可作為別名，實體模型只列一次。選取模型後可查看引用文件清單。
3. 同一資料夾內檔名後綴符合 `-v1`、`-v2.1` 等命名時，會提示同系列較高版本的檔名。檔名只提供線索。動態字串、自訂節點、其他媒體格式中的內嵌引用以及範圍之外的工作流需要另外核對。模型檢查頁可匯出 CSV 並開啟檔案位置。

## 清理方式

- 程式會列出系統、備份、虛擬磁碟、資料庫與專案等項目的用途提醒。Windows 更新殘留和舊版 Windows 安裝請從左側「Windows 儲存空間」管理。
- 回收功能適用於辨識出的清理候選及標準個人資料夾內可逐筆確認的檔案。選取後先查看清單，再明確確認。程式在交給 Windows Shell 前重查路徑、檔案狀態和硬連結，已比對的重複組必須保留一份能核對完整內容的副本。若 Windows 詢問是否永久刪除，請取消。
- 可從 Windows 資源回收筒復原。磁碟可用容量通常在清空資源回收筒後才增加。成功移動後，先前的重複結果會清除，可重新比對。
- 同步資料請用雲端程式的「釋出空間」。掃描略過重解析點、離線項目和沒有權限的位置，可在「略過的項目」查看原因。已配置磁碟代號的磁碟可另外掃描。

檔案、資料夾和副本大小均使用邏輯位元組數。NTFS 壓縮、稀疏檔案、硬連結和系統保留空間會使它與 Windows 磁碟用量不同。整碟掃描無須以系統管理員啟動。掃描索引存於本機暫存資料夾，正常結束時清除。

## 功能參考

- 磁碟容量圖、資料夾用量、檔案種類與年代、報告匯出。[TreeSize 官方功能](https://www.jam-software.com/treesize/features.shtml)
- 大檔和快取的整理方式、雲端檔案與 Windows 暫存。[Microsoft Storage Sense](https://support.microsoft.com/en-gb/windows/experience/storage-filemanagement/manage-drive-space-with-storage-sense)
- 磁碟矩形圖、大檔排序及大小統計。[WizTree 官方版本記錄](https://diskanalyzer.com/whats-new)
- 開源磁碟分析、重複搜尋與應用程式快取清理。[WinDirStat](https://github.com/windirstat/windirstat) · [Czkawka](https://github.com/qarmin/czkawka) · [BleachBit](https://github.com/bleachbit/bleachbit)
- Microsoft 365 Apps 的 Download 與 Apply 更新流程、Windows Installer 保留用途。[Office 更新流程](https://learn.microsoft.com/microsoft-365-apps/updates/overview-update-process-microsoft-365-apps) · [Windows Installer 維護快取](https://learn.microsoft.com/en-us/troubleshoot/windows-client/application-management/missing-windows-installer-cache)
- 工作流中繼資料和共享模型路徑。[ComfyUI 工作流中繼資料](https://github.com/Comfy-Org/docs/blob/main/development/api-development/workflow-metadata.mdx) · [ComfyUI 共享模型設定範例](https://github.com/Comfy-Org/ComfyUI/blob/master/extra_model_paths.yaml.example)
