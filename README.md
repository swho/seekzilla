[![Rescuezilla banner](docs/images/banner.big.png)](https://rescuezilla.com)

# SeekZilla（瞬尋救援龍）— Seekable Index, Multi-Disk & Hybrid Differential Backup (`v2.3.1`)

> **非官方衍生分支聲明（GPL-3.0-or-later）**：**SeekZilla** 為 [rescuezilla/rescuezilla](https://github.com/rescuezilla/rescuezilla) 的社群衍生分支（分支 `feature/seekable-index`；最新定版標籤 [`2.7.0-seekzilla-v2.3.1`](https://github.com/swho/rescuezilla/releases/tag/2.7.0-seekzilla-v2.3.1)），與官方 Rescuezilla 專案無隸屬或背書關係。所有修改與全新設計視覺素材均依 **GNU GPL v3.0 or later** 釋出，詳細修改紀錄與實測證據請見 [`FORK_NOTES.md`](FORK_NOTES.md)。

---

## SeekZilla 多做了什麼？（與官方原版 Rescuezilla 差異總覽）

官方 Rescuezilla 備份單顆硬碟與整碟還原非常穩定，但在處理 **TB 級系統定期備份**與**多顆 NVMe 同時備份**時有三個核心痛點：
1. **壓縮映像無法快速單檔還原**：傳統單一串流 `.gz` / `.zst` 必須從頭線性解壓數百 GB 才能讀到檔案，官方亦標註 10 GB 以上壓縮映像瀏覽「慢到無法使用」。
2. **一次只能備份一顆磁碟**：擁有多顆硬碟時，必須守在電腦前等第一顆備份數小時結束，再手動重走一次精靈流程。
3. **每次都得重新寫入數百 GB 完整備份**：日常僅異動少數檔案，卻沒有基準點差異備份機制。

**SeekZilla (`v2.3.1`)** 在 **完整備份（Base）維持 100% 官方 Rescuezilla / Clonezilla 還原格式相容** 的前提下，新增以下能力：

| 功能項目 | 官方原版 Rescuezilla | SeekZilla (`v2.3.1`) |
|---|---|---|
| **隨機存取索引（`.rzidx`）** | 無（需 `O(N)` 整包線性解壓，常耗時數十分鐘～數小時） | **備份時同步原子寫入 `Info-seekidx-<part>.rzidx`**，支援 `O(1)` 毫秒級定位單幀（實測 1.18 TiB 實體備份 **0.000s～0.543s** 瞬開） |
| **混合區塊級差異備份（`.rzbhash` + `rzdiff`）** | 無（每次皆需重寫整顆磁碟完整備份） | **Step 4 選完目的資料夾即自動掃描並選擇完整／差異備份**，即時預覽各分割區 `DIFF`／`FULL`／`NEEDS INDEX` 計畫（3 區變 4 區、改格式、磁碟名稱漂移均清楚標示）；差異備份僅儲存異動 1 MiB 區塊（Depth-1，**永不修改 Base**），支援直接整碟還原、`partclone.chkimg` 校驗、一鍵 `merge` 合併回原版獨立完整映像、以及免解壓瞬開單檔瀏覽 |
| **舊版完整備份一鍵補建索引** | 無 | **Live USB Step 4 內建「Build Base Index (.rzbhash)...」即時補建按鈕**（利用 `.rzidx` 多核心並行解壓、即時顯示進度/MB/s/ETA、可安全取消、對原檔嚴格唯讀），亦可於 `SeekZilla Browser` GUI 或 CLI `block_hash.py build-from-image` 離線補建，一口氣完成補建＋差異備份 |
| **統一備份集資料夾與時間點還原（`v2.3`）** | 無（每份備份各自一個資料夾，彼此沒有關聯） | **同一顆磁碟的後續完整／差異備份都放進第一份完整備份的資料夾 `snapshots/` 內**；Backup Step 4 每顆磁碟一張卡片，自動挑出這顆磁碟的備份集並預設做差異；還原／驗證／Image Explorer 可選擇任一時間點 |
| **多磁碟一次備份** | Step 1 僅能單選 1 顆硬碟 | **Step 1 新增 `Backup` 勾選欄**，可一次勾選多顆硬碟，依序輸出為各自獨立標準目錄 `<基礎名稱>-<磁碟>`（單選維持原名無後綴） |
| **壓縮引擎與預設格式** | 預設 `gzip -6`（`pigz`） | **預設 `zstd -3` 原生 `libzstd.so.1`（4 MiB 獨立幀 + XXH64）**；`gzip -6` 亦導入原生 **`libdeflate.so.0`（1 MiB 獨立幀）**，並依可用核心與 RAM/CCtx 自動解鎖全核心 |
| **開機與介面視覺識別／4K 顯示自適應** | Rescuezilla 傳統介面（4K 螢幕字體極小） | 全新 **SeekZilla** 深海藍（`#0F172A`）+ 電光青（`#38BDF8`）向量視覺（GRUB、Plymouth、桌布、GTK 橫幅、Openbox 自動最大化）；**4K / HiDPI 螢幕開機自動切換至易讀 1080p（或 `seekzilla_display=720p` / `native`）**，支援 16:10／21:9／32:9 原生比例、單模式 4K 面板 2× 縮放與 `efifb`/安全模式 DPI 備援，GRUB 亦優先 720p/1024×768/1080p |
| **格式相容性** | 標準 Clonezilla 映像 | **完整備份（Base）與 `merge` 合併後映像 100% 產出標準 RFC 8878 `.zst.*` / RFC 1952 `.gz.*` 分割檔**，官方 Rescuezilla / Clonezilla 可直接還原 |

> **相容性提醒**：
> - **完整備份（Base）**：與官方 Rescuezilla / Clonezilla 100% 相容（`Info-seekidx-*.rzidx` 與 `Info-bhash-*.rzbhash` 皆以 `Info-*` 命名避開原版還原 glob）。
> - **差異備份（`rzdiff`）**：與 Base 為配對關係（`README-RZDIFF.txt` 有完整說明），請保留同層目錄的 Base 映像勿更動；還原／校驗時全程 fail-closed 核對 Base 每塊 SHA-256（任何 1-bit 損毀即拒絕還原）。若需交給原版 Rescuezilla / Clonezilla 獨立使用，執行 `diff_synthesizer.py merge` 即可無損合併回獨立完整映像。
> - **`v2.3` 備份集資料夾**：根目錄就是一份標準完整備份，原版 Rescuezilla / Clonezilla 會把它當一般映像，看不到 `snapshots/` 內的時間點；`v2.0`–`v2.2` 平鋪的 `*-diff-seekzilla` 資料夾仍可照舊掃描與還原。
> - 官方內建舊版 Image Explorer 僅支援 `gzip` / `xz` / `uncompressed` 完整備份；瀏覽 `zstd` 與 `rzdiff` 差異備份請搭配 **`SeekZilla Browser`**（`rescuezilla-browser`），或於 Step 6 選用 `gzip` 完整備份。

---

## v2.3.1：每顆磁碟的時間軸與預設繁體中文

依實機測試 `v2.3` 的回饋修正：

- **Backup Step 4 每顆磁碟一條時間軸**：由舊到新排列這顆磁碟現有的時間點，標出差異備份的「基準」，最右邊是「本次備份」；較舊的點收合成「更早 N 個」。狀態標籤改成白話（最新、N 個時間點、索引：已建立／尚未建立／未完成（1/2）、只能完整備份：原因），每個分割區這次怎麼存也用一句話說明，取代 `3 DIFF · 0 FULL · 1 waiting for .rzbhash`。
- **建索引中途取消**：已完成的分割區索引會保留（行為與 `v2.3` 相同）。卡片會明確顯示「索引未完成：2 個分割區中已有 1 個建立索引…」、按鈕變成「繼續建立索引…」，沒有索引的分割區這次存完整；取消時的說明框會列出已完成／未完成的分割區，一個都沒完成時則說明沒有保留任何索引。
- **預設繁體中文**：開機選單預設「中文(繁體)」。修正原版的問題：選繁體中文時程式其實會退回簡體翻譯；現在建置時會把繁中翻譯同時安裝成 `zh_TW`／`zh_HK`／`zh_MO`。SeekZilla 新增的所有介面文字都已翻成台灣用語（分割區、上一步／下一步、全形標點），並有測試防止日後新增的字串漏翻。
- **時間點面板**：欄位標題固定在清單上方；備份完成摘要用白話說明為什麼某個分割區存完整。

## v2.3：統一備份集資料夾與時間點還原

### 磁碟上的目錄結構

```text
/mnt/backup/
├── PC1-Win11-nvme0n1/                  <-- 備份集資料夾：根目錄就是第 1 份完整備份（標準 Clonezilla 格式）
│   ├── parts, disk, blkid.list, blkdev.list, nvme0n1-pt.parted, Info-img-id.txt, ...
│   ├── nvme0n1p2.ntfs-ptcl-img.zst.aa  + Info-seekidx-nvme0n1p2.rzidx + Info-bhash-nvme0n1p2.rzbhash
│   └── snapshots/                      <-- 同一顆磁碟之後的時間點
│       ├── 2026-11-25-1830-diff/       差異（base：根目錄，manifest relative_path = "../.."）
│       ├── 2026-12-01-0900-full/       新的完整時間點
│       └── 2026-12-05-1400-diff/       差異（base：2026-12-01-0900-full，relative_path = "../2026-12-01-0900-full"）
└── PC1-Data-nvme1n1/                   <-- 另一顆磁碟（或另一台電腦）的備份集
```

- **差異的 base**：一律是該備份集「最新的完整 Full 時間點」（根目錄或 `snapshots/*-full`），不會是差異點，也不會是不完整或被截斷的點。
- **搬移／改名**：manifest 存的是相對路徑，整個備份集資料夾搬到別顆硬碟或改名仍可還原；只把單一時間點搬出備份集則會斷鏈。
- **既有備份零遷移**：`v2.0`–`v2.2` 或原版 Rescuezilla / Clonezilla 的完整備份資料夾可直接當備份集根目錄；第一次加入時間點時會在裡面建立 `snapshots/`，若要做差異還需先補建 `.rzbhash`（寫入同一資料夾）。

### 與原版的相容性

- 原版 Rescuezilla / Clonezilla 只把根目錄當一般映像，看不到 `snapshots/` 內的時間點（依原版 `image_folder_query.py` 只掃描搜尋資料夾與其下一層的程式碼判斷）。例外：若在原版直接把 `snapshots/` 選為搜尋資料夾，每個時間點都會被列出，其中差異點在原版無法還原。
- `v2.0`–`v2.2` 平鋪的 `*-diff-seekzilla` 資料夾與原版映像維持原有行為（各自一列，沒有時間點面板）。

### 操作畫面上的變化

- **Backup Step 4：每顆磁碟一張卡片**。卡片列出 `New Folder (Full Backup)` 與目的資料夾中屬於**這顆磁碟**的備份集（以 `blkid.list` 的檔案系統 UUID、`disk` 檔、`blkdev.list` / `*-pt.parted` 的型號與容量比對；資料夾名稱的 `-<磁碟>` 後綴只在 `disk` 檔沒有寫出磁碟時才參考），每個備份集可選 `Differential` 或 `Full`（在 `snapshots/` 新增完整時間點），並顯示狀態標籤、時間軸與執行計畫。
- **預設**：對「最新、而且真的能做差異」的相符備份集做差異（磁碟名稱未漂移、有完整 Full、可建索引、至少一個分割區重疊、只含這一顆磁碟）；都沒有就 New Folder。
- **Step 5 命名與路徑預覽**：預設名稱為 `<時間>-img-seekzilla`（全部新資料夾）、`<時間>-diff`（全部差異）、`<時間>-full`（全部現有資料夾完整）或 `<時間>`（混合）。即時預覽每顆磁碟的確切目的路徑與差異 base。**一次備份兩顆以上磁碟時，每個新資料夾都帶 `-<磁碟>` 後綴**；只備份一顆時維持輸入的原名。
- **還原／驗證／Image Explorer Step 2：時間點面板**。清單中一個備份集只佔一列（描述欄標示 `[N points]`），選取後下方列出全部時間點（由新到舊，含類型、Base、資料量、資料夾、備註）。還原預設「最新的完整時間點」（標示 `(latest)`）；驗證可選全部時間點（由舊到新，略過不完整的差異點）或只驗證一個；Image Explorer 預設最新的完整 Full 時間點。

### 安全規則

- **不完整的時間點**：SeekZilla 只在整顆磁碟全部分割區都成功、而且沒有取消時才寫 `Info-img-id.txt`。`snapshots/` 內缺少這個檔案、差異點的 manifest 無法通過還原引擎的驗證、或完整點的 `parts` 有分割區沒有映像，都判為不完整；根目錄只在 `parts` 中有分割區完全沒有任何格式的映像時才判為不完整（swap、extended、LVM 實體卷與加密映像不算缺少）。不完整的點仍會列出並標示 `(incomplete)` / `[Incomplete]`，**永遠不會當差異的 base**；不完整的差異點不能被選來還原／驗證／掛載；不完整的完整點可以選，但會明確警告只能還原已儲存的分割區。沒有任何完整 Full 的備份集標示 `No complete Full · Full only`，Differential 不可選。
- **目的地不可選在備份集裡面**：選到備份集根目錄、它的 `snapshots/` 或更深的位置時，Step 4 會顯示應改選的上層資料夾並擋下 Next，Step 5 與路徑規劃也會再擋一次。經由符號連結指進備份集也一樣會被擋下。
- **base 被拒絕時備份失敗**：引擎拒絕差異 base 時，備份在建立任何檔案前就以失敗結束並顯示原因，不會默默改成完整備份。
- **被截斷的 base 不會被使用**：當成 base 之前，比對每個分割區 `.rzidx` 記錄的壓縮總長度與分割檔實際大小，不符就改用下一個完整的 Full 點。
- **無法建索引的舊備份只能完整備份**：bzip2 / lz4 / xz 壓縮、partclone.dd 或 ntfsclone 的備份標示 `Not indexable · Full only`，不當預設、Differential 不可選、不顯示補建按鈕。

### 已知限制

- **同一份母片部署的電腦、或整顆複製出來的磁碟，檔案系統 UUID 相同，會被當成同一顆磁碟的備份集**（另一台電腦的備份集甚至可能成為預設的差異目標）。這一版沒有比對磁碟序號或主機 UUID。
- **根目錄的完整性只能靠 `parts` 與映像檔比對**；舊版與原版工具寫出的根目錄沒有可靠的完成標記。舊版 SeekZilla 單碟備份若有分割區失敗，該根目錄現在會顯示 `No complete Full · Full only`；原版／Clonezilla 若以本程式不認得的命名存放某個分割區的映像，根目錄也會被判為不完整（Clonezilla `ocs-sr` 本身無法在此查證）。
- **沒有 `.rzidx` 的映像（或 `.rzidx` 無法讀取）無法檢查是否被截斷**，這種 base 要到還原時才會被擋下（fail-closed）。
- 單碟備份有分割區失敗時，畫面仍顯示「Backup succeeded with some errors」（與原本相同），但這個時間點會被標為不完整、不會當 base。
- 在最後一個分割區已完成後才按取消，備份會回報為已取消（不成功）；這個時間點保留但標為不完整，因為取消後的收尾步驟無法保證完成。
- 時間軸依資料夾名稱中的時間排序；在 Step 5 手動輸入較舊的時間，該點就會排在較舊的位置。
- 只把單一時間點搬出備份集會使它找不到 base；只支援整個備份集一起搬移或改名。
- 一般資料夾若剛好含有名為 `parts` 與 `disk`（或其他映像標記檔）的檔案，會被當成映像資料夾，無法當目的地。
- 目的資料夾的掃描在 GTK 主執行緒同步進行，大型冷啟動 USB 硬碟上的耗時尚未量測。
- 尚未測試原版 Rescuezilla / Clonezilla 實際還原 `v2.3` 備份集根目錄，也尚未測試 Clonezilla `ocs-sr`。

---

## 圖解一：Seekable Multi-Frame 與 `.rzidx` 索引架構

![Seekable Multi-Frame 壓縮與 .rzidx 隨機存取索引架構](docs/images/fork/architecture-seekable-index.png)

- **邊壓縮邊建索引，零二次掃描**：[`seekable_compressor.py`](src/apps/rescuezilla/rescuezilla/usr/lib/python3/dist-packages/rescuezilla/seekable_compressor.py) 將 `partclone` 串流切分為獨立壓縮幀（`zstd` 預設 **4 MiB**、`gzip` 預設 **1 MiB**），以 `ctypes` 直接呼叫 Ubuntu 24.04 Noble 預裝的 `libzstd.so.1` 與 `libdeflate.so.0`（釋放 GIL、零子行程開銷），並將每幀的 `(comp_offset, decomp_offset)` 與尾端 IEEE CRC32 原子寫入 `Info-seekidx-<分區>.rzidx`。
- **極低空間開銷**：每 1 TiB 未壓縮資料僅需約 **4 MiB**（`zstd` 4 MiB 幀）或 **16 MiB**（`gzip` 1 MiB 幀）的索引檔。
- **隨時可關閉**：啟動前設定環境變數 `RESCUEZILLA_SEEKABLE_INDEX=0` 即可退回官方原版 `pigz` / `zstd` 串流模式。

---

## 圖解二：多磁碟批次備份流程 與 v1.1 實測吞吐量對比

![多磁碟批次備份流程與 v1.1 實測壓縮吞吐量提升](docs/images/fork/multidisk-workflow-and-bench.png)

### 實測驗證摘要（均為實機／容器量測數據）

| 驗證環境與項目 | 實測數據 |
|---|---|
| **Ubuntu 24.04 Noble（6 核容器，64 MiB 真實系統執行檔語料）** | 舊 `zlib1g gzip -6 (8t, 1M)`：`189.5 MB/s` (41.24%) → 新 `libdeflate gzip -6 (auto, 1M)`：**`727.3 MB/s` (3.84×, 40.91%)** → 新預設 `libzstd zstd -3 (auto, 4M)`：**`1,745.6 MB/s` (9.21×, 39.66%)** |
| **VMware Live ISO 實機（2 vCPU / 2 GiB RAM，64 MiB 語料）** | 舊 `zlib1g`：`73.8 MB/s` (39.84%) → 新 `libdeflate`：**`243.6 MB/s` (3.30×, 39.25%)** → 新預設 `libzstd 4M`：**`715.9 MB/s` (9.70×, 33.70%)** |
| **實體雙 NVMe 裸機多磁碟備份稽核（i9-13980HX，2.271 TiB → 1.153 TiB）** | 9 個分區全數 `Partclone exit code: 0`、`Info-img-id.txt` SHA-512 100% 吻合、抽樣解壓 496 個 frame（含全部 314 個跨 4 GB split 邊界幀）**0 錯誤**；全部 8 個可瀏覽分區透過 `.rzidx` 於 **0.000s～0.543s** 瞬開 |
| **自動化單元測試與實機測試 (`v2.3.1`)** | Noble Docker 單元測試 **367 / 367 通過**、`ruff` 0 錯誤、繁中翻譯 641 條 `msgfmt -c` 通過；獨立審查以 3,000 組隨機輸入比對，介面重寫後交給備份引擎的參數與 `v2.3` 完全相同。以 commit `ebe58ffd` 建出的 Live ISO 在 VMware 以預設開機項目進入繁中（`LANG=zh_TW.UTF-8`），歡迎畫面與精靈皆為繁中；建索引在第一個分割區完成前／完成一個後取消、接著差異備份並還原，雜湊皆相符；四個時間點的還原回歸測試通過。最後兩個純顯示修正（commit `1a8d6286`）只以單元測試與主機渲染驗證。 |
| **自動化單元測試與實機測試 (`v2.3`)** | Noble Docker 單元測試 **341 / 341 通過**、`ruff` 0 錯誤；三次獨立審查（邏輯層、備份介面、修正複查），指出的問題（同母片 UUID 相同除外）均已修正並附回歸測試；主機上以 Xvfb 渲染真實 GTK3 畫面（`1920×1080`、`1280×666`）。VMware Live ISO 實機測試（以 commit `a9d15dd5` 建出的整合測試 ISO，ISO 內程式與 commit 逐檔比對相同；真實 `partclone` 與真實 GTK）：完整 → 差異 → 第二份完整 → 第二份差異共四個時間點，逐一還原後各分割區內容雜湊與當時相符，Verify 全數通過；由精靈啟動的雙磁碟差異備份與非預設時間點還原皆正確；時間點面板在 Live ISO 的 `1280×800` 下選取列可見、Base 欄完整、無水平捲軸。Release ISO 於打 tag 後建置，其檢查結果不記錄在本檔。 |
| **自動化單元測試與 Live E2E (`v2.2.2`)** | Noble Docker 單元測試 **224 / 224 通過** + **VMware Live ISO 實機 GTK3 Step 1→5 E2E 通過**（真實 `lsblk`/`parted` 雙碟掃描 381 MB 舊版無索引備份 → Step 4 自動辨識 `2/2 drives · Needs .rzbhash index` → 內建多核心即時補建 5 區 `.rzbhash` 且原檔 100% 零異動 → 自動轉為 `Ready` 進入 Step 5 `-diff-seekzilla`，並補齊 Step 4 返回 Step 3 同磁碟免重掛避開 `busy` 測試）+ `SeekZilla Browser` **217 / 217 通過**（`ruff` 0 錯誤）；VMware Live ISO 亦完成 FAT32 / Btrfs / NTFS Full Base → V2 異動 → 差異備份（大小僅為 Base 的 **8.8%**、Base 零異動）→ `VerifyManager` (`partclone.chkimg`) → 1-bit 基準損毀阻斷（exit `4`）→ `partclone.restore` V2 100% SHA-256 吻合 → `merge` 合併回原版完整映像 → `SeekZilla Browser` **0.002s～0.004s** 瞬開與 100% SHA-256 復原 |

---

## 實際操作畫面（Screenshots）

### 1. Step 1：一次勾選多顆來源硬碟（新增 `Backup` 勾選欄）
勾選多顆磁碟後，點「Next」即可一次串聯備份；若未勾選任何方塊，仍相容原版「反白單列直接下一步」操作，且在勾選欄雙擊不會誤觸二次翻轉。

![Step 1 多磁碟勾選畫面](docs/images/fork/ui-step1-multidisk.png)

### 2. Step 2：清楚標示 `[磁碟]` 前綴的全部分區清單
一次檢視所有已勾選硬碟的分區（自動加上 `[nvme0n1]`、`[nvme1n1]` 前綴），並於下一步 **Step 3 目的地清單中自動排除全部已選來源碟**，防止誤覆蓋來源磁碟。

![Step 2 多磁碟分區前綴畫面](docs/images/fork/ui-step2-partitions.png)

### 3. Step 6：v1.1 全新預設 `zstandard (default)` 等級 3
開箱即預設採用 `zstandard` 等級 3（原生 `libzstd.so.1` + 4 MiB 獨立幀 + XXH64），兼顧最高壓縮速度與更小備份體積；需要舊版相容時亦可直接切換為 `gzip`（原生 `libdeflate.so.0`）。

![Step 6 預設 zstandard 等級 3 設定畫面](docs/images/fork/ui-step6-compression.png)

### 4. Step 7：獨立 `<基礎名稱>-<磁碟>` 輸出路徑確認頁
逐一列出 `[1/2]`、`[2/2]` 每顆磁碟各自對應的獨立標準目錄，並在執行前檢查是否已有同名資料夾避免覆蓋。

![Step 7 批次備份確認畫面](docs/images/fork/ui-step7-confirm.png)

### 5. 搭配 `.rzidx` 索引：免 root 唯讀毫秒級瞬開瀏覽與單檔還原
備份完成後，透過 `rescuezilla-browser`（純唯讀、免 root、免系統掛載）讀取 `Info-seekidx-*.rzidx`，畫面左下狀態列實測 **`已開啟 sda2（耗時 0.005 秒）`**，可直接勾選單一檔案或資料夾並執行落盤後 SHA-256 校驗復原：

![rescuezilla-browser 透過 .rzidx 毫秒級瞬開畫面](docs/images/fork/ui-browser-instant-open.png)

---

## CLI 進階工具：多磁碟備份、補建 `.rzbhash` 與合併差異映像

### 1. 多磁碟批次備份
`rescuezillapy backup --source` 亦已擴充支援多顆磁碟，並於建立任何目錄前完成正規化、去重與 `--partitions` 預檢：

```bash
# 一次依序備份兩顆 NVMe 至各自獨立目錄：
#   /mnt/backup/2026-11-28-img-nvme0n1/
#   /mnt/backup/2026-11-28-img-nvme1n1/
sudo rescuezillapy backup \
  --source /dev/nvme0n1 \
  --source /dev/nvme1n1 \
  --destination /mnt/backup/2026-11-28-img \
  --compression-format zstd \
  --compression-level 3
```

### 2. 為既有完整備份離線補建 `.rzbhash` 差異基準索引（唯讀來源）
```bash
# 針對舊版 v1.0 / v1.1 完整備份的單一分區補建 Info-bhash-<part>.rzbhash：
python3 /usr/lib/python3/dist-packages/rescuezilla/block_hash.py build-from-image \
  --image-dir /mnt/backup/2026-11-27-img-nvme0n1 \
  --partition nvme0n1p1
```

### 3. 將差異備份合併為獨立的官方相容完整備份（`merge`）
```bash
python3 /usr/lib/python3/dist-packages/rescuezilla/diff_synthesizer.py merge \
  --diff-dir /mnt/backup/2026-11-28-diff-seekzilla-nvme0n1 \
  --output-dir /mnt/backup/2026-11-28-standalone-nvme0n1 \
  --format zstd --level 3
```

---

## 相關文件與授權（GPL-3.0-or-later）

- 完整修改明細、實測數據與 GPLv3 聲明：[`FORK_NOTES.md`](FORK_NOTES.md)
- 完整授權條款：[`LICENSE`](LICENSE)
- Live ISO 建置說明：[`docs/build_instructions/BUILD.ISO.IMAGE.md`](docs/build_instructions/BUILD.ISO.IMAGE.md)

---

# Upstream Rescuezilla Documentation

The following is the original upstream Rescuezilla README preserved for reference and attribution.

---

# Rescuezilla [![Build Status](https://github.com/rescuezilla/rescuezilla/actions/workflows/build-rescuezilla-iso.yml/badge.svg?event=push&branch=master)](https://github.com/rescuezilla/rescuezilla/actions/workflows/build-rescuezilla-iso.yml) [![Integration Test Suite](https://github.com/rescuezilla/rescuezilla/actions/workflows/run-integration-test-suite.yml/badge.svg)](https://github.com/rescuezilla/rescuezilla/actions/workflows/run-integration-test-suite.yml) [![Translation status](https://hosted.weblate.org/widgets/rescuezilla/-/svg-badge.svg)](https://hosted.weblate.org/engage/rescuezilla/)

Rescuezilla is an easy-to-use disk cloning and imaging application that's fully compatible with Clonezilla — the industry-standard trusted by tens of millions.

Yes, Rescuezilla is the Clonezilla GUI (graphical user interface) that you might have been looking for. But Rescuezilla is more than a Clonezilla GUI!

Disk imaging is the process of making a backup of your computer's hard drive which is managed as files stored on an external hard drive, and 'disk cloning' is the process of making a direct copy without needing a third drive for temporary storage.

For many people, the alternative open-source tools such as Clonezilla are intimidating and difficult to use, so Rescuezilla provides an easy-to-use graphical environment like the leading commercial tools, Acronis True Image and Macrium Reflect.

It's worth noting that hard drive imaging and cloning is a very specialized task that's not necessarily the best solution for every user: it's worth researching whether a traditional file-based backup approach is more suitable for the specific problem you are looking to solve.

Rescuezilla can be booted on any PC or Mac from a USB stick, and has been carefully developed to be fully interoperable with the Clonezilla. This means Rescuezilla can restore backups created by Clonezilla, and backups created by Rescuezilla can be restored using Clonezilla!

Rescuezilla was forked from _Redo Backup and Recovery_ (now called Redo Rescue) because it had been abandoned for 7 years. Rescuezilla is more than a trivial fork: it has been carefully rebuilt from the ground up to be fully compatible with the industry-standard Clonezilla.

## Features

* Simple graphical environment anyone can use
* Creates backup images that are fully interoperable with the industry-standard Clonezilla
* Supports images made by all known open-source imaging frontends, including Clonezilla (see 'compatibility' section of download page)
* Also supports virtual machine images: VirtualBox (VDI), VMWare (VMDK), Hyper-V (VHDx), Qemu (QCOW2), raw (.dd, .img) and many more
* Access files from within images (including virtual machine images) using 'Image Explorer (beta)'
* Fully supports advanced environments such as Linux md RAID, LVM and no partition table (filesystem directly-on-disk)
* Supports cloning (for direct 'device-to-device' mode without needing a third drive for temporary storage)
* Boots from Live USB stick on any PC or Mac
* Full system backup, bare metal recovery, partition editing, data protection, web browsing, and more
* Extra tools for hard drive partitioning, factory reset, undeleting files
* Web browser for downloading drivers, reading documentation
* File explorer for copying and editing files even if system won't boot
* Based on Ubuntu and partclone

Note: Rescuezilla does NOT yet _automatically_ shrink partitions to restore to disks _smaller_ than original. This feature will be added in future version.

## Supported Languages

You can help translate Rescuezilla on [Hosted Weblate](https://hosted.weblate.org/engage/rescuezilla/).

[![Translate status](https://hosted.weblate.org/widgets/rescuezilla/-/multi-auto.svg)](https://hosted.weblate.org/engage/rescuezilla/)

## Upstream Screenshots

<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/2.png"><img src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/2.png" alt="Easy point and click interface anyone can use"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/1.png"><img width=308 height=229 src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/1.png" alt="Select video mode, check CD integrity, or test RAM at boot"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/4.png"><img width=308 height=229 src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/4.png" alt="Save to hard drive, network shared folder, or FTP server"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/5.png"><img width=308 height=229 src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/5.png" alt="Select partitions to backup"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/6.png"><img width=308 height=229 src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/6.png" alt="Many powerful tools available from the start button"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/7.png"><img width=308 height=229 src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/7.png"  alt="Provides browser access even if you can't log into your PC"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/3.png"><img width=308 height=229 src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/3.png" alt="Backups up only the used space"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/8.png"><img width=308 height=229 src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/8.png" alt="Provides many more tools including GParted Partition Editor, undelete and more!"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/9.png"><img width=308 height=229 src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/9.png" alt="Easily mount Clonezilla images"></a>
<a href="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/10.png"><img src="https://raw.githubusercontent.com/rescuezilla/rescuezilla.github.io/master/media/screenshots/10.png" alt="Extract individual files from Clonezilla images"></a>

## History

Below table shows an abridged history of Rescuezilla. For more information, see the [CHANGELOG.md](https://github.com/rescuezilla/rescuezilla/blob/master/CHANGELOG.md) file.

| Release             | Release Date | Operating System | Notes |
| ------------------- | ---------- | ---------------- | ---------------------------------- |
| Rescuezilla Rolling | 2023-XX-XX | Ubuntu 24.04     | Periodic [rolling release](https://github.com/rescuezilla/rescuezilla/releases) with bleeding-edge features and translations
| Rescuezilla 2.5.1   | 2024-09-08 | Ubuntu 24.04     | Added command-line interface
| Rescuezilla 2.4.2   | 2023-03-05 | Ubuntu 22.04     | Began compiling latest partclone
| Rescuezilla 2.3.1   | 2022-01-02 | Ubuntu 21.10     | Added 'Verify Image'
| Rescuezilla 2.2     | 2021-06-04 | Ubuntu 21.04     | Added 'Clone', VM image support.
| Rescuezilla 2.1     | 2020-12-12 | Ubuntu 20.10     | Added Image Explorer (beta)
| Rescuezilla 2.0     | 2020-10-14 | Ubuntu 20.04     | Added Clonezilla image support
| Rescuezilla 1.0.6   | 2020-06-17 | Ubuntu 20.04     |
| Redo Rescue 2.0.0   | 2020-06-12 | Debian 9 Stretch | Redo author [resurfaces](https://sourceforge.net/p/redobackup/discussion/general/thread/d0e37c4750/) after 7.5 year absence
| Rescuezilla 1.0.5.1 | 2020-03-24 | Ubuntu 18.04.4   |
| Rescuezilla 1.0.5   | 2019-11-08 | Ubuntu 18.04.3   | Rescuezilla [fork](https://sourceforge.net/p/redobackup/discussion/general/thread/116063b485/?limit=25#610c) revives project
| Community updates   | Various    | Various          | Sporadic community [updates](https://github.com/rescuezilla/rescuezilla/wiki/Bugs-in-unofficial-Redo-Backup-updates#identifying-redo-backup-versions) for Redo
| Redo Backup 1.0.4   | 2012-11-20 | Ubuntu 12.04.1   | Last release by Redo author for 7.5 years
| Redo Backup 0.9.8   | 2011-03-10 | Ubuntu 10.10     | Redo author [deleted](https://sourceforge.net/p/redobackup/discussion/help/thread/4ea6ca31/) v0.9.2-v0.9.7
| Redo Backup 0.9.2   | 2010-06-24 | xPUD             |

## Reviews and testimonials

Please consider posting a review of Rescuezilla on the very useful website [AlternativeTo.Net](https://alternativeto.net/software/rescuezilla/reviews/). Consider giving the project a like too! :-)

## Building

See [Building ISO image](docs/build_instructions/BUILD.ISO.IMAGE.md)

## Future development

Rescuezilla features are prioritized according to the [roadmap](https://github.com/rescuezilla/rescuezilla/wiki/Rescuezilla-Project-Roadmap). Please consider becoming a [Patreon to help fund Rescuezilla's continued development](https://www.patreon.com/join/rescuezilla)!

## Support

If you need help, start by checking the [frequently asked questions](https://rescuezilla.com/help), then proceed to the [Rescuezilla forum](https://sourceforge.net/p/rescuezilla/discussion/).

## Upstream Downloads

[Download the latest official Rescuezilla ISO image on the upstream GitHub Release page](https://github.com/rescuezilla/rescuezilla/releases/latest)
