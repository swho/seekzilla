# SeekZilla

**開機就能用的整碟備份 Live USB：可瞬間開啟壓縮映像瀏覽單一檔案、只存變動區塊的差異備份，並用每顆磁碟一條時間軸管理所有備份時間點。**

![SeekZilla 歡迎畫面](docs/images/seekzilla/01-welcome.png)

SeekZilla 是以 [Rescuezilla](https://github.com/rescuezilla/rescuezilla) 為基礎發展的獨立專案，依 **GNU GPL v3.0 or later** 釋出。完整備份維持 Clonezilla / Rescuezilla 標準格式，原版工具可以直接還原；SeekZilla 在這個格式之上加入隨機存取索引、差異備份、備份集時間軸，以及唯讀的映像瀏覽器。本專案與官方 Rescuezilla 專案沒有隸屬或背書關係。

> 本頁所有介面截圖都是 **v2.4（commit `0d5808de`）實測時擷取的真實畫面**：歡迎畫面取自 release ISO 在 QEMU 開機後的畫面；其餘取自整合測試 ISO 在 VMware 虛擬機（1280×800 螢幕）中跑端對端測試時的畫面，並非示意圖。

---

## 目前版本：v2.4.6

| 項目 | 內容 |
|---|---|
| 標籤 | `2.7.0-seekzilla-v2.4.6`（commit `0cc9baa6`） |
| ISO 檔名 | `seekzilla-2.7.0-v2.4.6.amd64.noble.iso`（Ubuntu 24.04 Noble，64 位元，約 1.6 GB） |
| ISO SHA-256 | `3ceac1db147862fcad161f3050bf1bf33cf8e516cd6ea0556d32039f1809f918` |
| 桌面版 Browser | `seekzilla-browser-v2.4.6.tar.gz`（在一般 Linux 桌面上瀏覽備份；ISO 內已內建） |
| Browser SHA-256 | `d860207afba70244dea11f62e456ce3a3e8506db0bfd4eec146f191f30c1c753` |
| 下載 | [GitHub Releases](https://github.com/swho/seekzilla/releases) |
| 預設語言 | 繁體中文（開機選單也可改選其他語言） |

ISO 可以直接複製到 [Ventoy](https://www.ventoy.net/) 隨身碟開機，也可以用任何 ISO 燒錄工具寫入 USB。自行建置請見下方〈[從原始碼建置](#從原始碼建置)〉。

> **有 Btrfs 分割區的使用者請更新到 v2.4.5 或更新的版本。** 之前的版本（以及使用同一版 partclone 的 Rescuezilla 2.6.2）備份 Btrfs 時，映像可能不完整：還原後可能缺少整個資料夾，或無法掛載，但備份、驗證與還原都顯示成功。NTFS、FAT、ext4 等不受影響。
>
> 使用較久的 Btrfs，也可能在備份途中失敗，日誌顯示 `partclone: exit code 1`；v2.4.5 一併修正。
>
> 跨多個分割區或多顆磁碟的 Btrfs 影響更大：舊版的備份無法還原，請重新備份。
>
> 其他 Btrfs 請用新版再備份一次，**做差異備份就可以**：缺少的部分會存進這次的差異，所以第一次的差異會比平常大。舊的完整備份要保留（它是基準）；舊的時間點不會因此補齊。之後不要再用舊版 ISO 備份 Btrfs。

### v2.4 之後的更新

- **v2.4.6**：備份前先檢查目的地空間夠不夠；可選擇同時備份兩顆磁碟（預設關閉）；有分割區沒存下來時，摘要會明說這次備份不完整。
- **v2.4.5**：修正 Btrfs 映像不完整的問題；支援跨多個分割區或磁碟的 Btrfs；還原 Btrfs、XFS 後不再誤報「調整分割區大小失敗」；併入官方 Rescuezilla 在 2.6.2 之後的更新（硬體資訊工具失敗、分割區名稱含無效文字時，備份不再中斷）。
- **v2.4.4**：SeekZilla Browser 從 NTFS 備份還原檔案時，依照檔案在磁碟上的順序讀取。備份放在 USB 硬碟、還原 109,548 個檔案（21.4 GB）的實測，由 335 秒降為 171 秒，結果逐檔相同。
- **v2.4.3**：Browser 視窗不再超出筆電螢幕；FAT 分割區的檔案時間改用當地時區。
- **v2.4.2**：備份與差異比對加速；依螢幕像素密度放大文字；備份名稱使用當地時間。
- **v2.4.1**：Linux 把 `nvme0n1` 與 `nvme1n1` 對調時，仍能正確做差異備份。

---

## 和原版 Rescuezilla 有什麼不同

| | 原版 Rescuezilla | SeekZilla |
|---|---|---|
| **瀏覽壓縮映像中的檔案** | 壓縮映像必須從頭解壓，10 GB 以上幾乎無法瀏覽 | 備份時同步寫出 `.rzidx` 索引，用唯讀的 **SeekZilla Browser** 瞬間開啟分割區、勾選檔案還原，不需 root、不掛載原檔 |
| **差異備份** | 沒有，每次都是完整備份 | 只存變動的 1 MiB 區塊；差異點的基準一定是完整備份，**永遠不會修改基準** |
| **備份集與時間軸** | 每份備份各自一個資料夾，彼此沒有關聯 | 同一顆磁碟的後續完整／差異備份都放進同一個備份集；備份、還原、驗證、瀏覽都用 **每顆磁碟一條時間軸** 選時間點 |
| **刪除時間點** | 只能自己去刪資料夾 | 在備份第 4 步直接刪單一差異點或完整點；刪掉初始完整備份時，由下一個完整備份遞補成新的根目錄，並自動改寫其下差異點的基準路徑 |
| **多磁碟** | 一次只能備份一顆 | 第 1 步可勾選多顆磁碟，依序備份到各自的資料夾；第 6 步可改成同時備份（預設關閉，見〈[同時備份兩顆磁碟](#同時備份兩顆磁碟)〉） |
| **備份前檢查空間** | 沒有 | 第 7 步顯示目的地可用空間與這次的預估大小，可能不夠時會先問過再開始 |
| **壓縮** | 預設 `gzip`（pigz） | 預設 `zstd -3`（原生 `libzstd`，4 MiB 獨立幀）；`gzip` 改用原生 `libdeflate` |
| **介面** | 傳統介面 | 步驟進度列、流程圖示、彩色時間軸卡片；4K 螢幕開機自動切到易讀解析度 |
| **格式相容** | Clonezilla 標準映像 | 完整備份與 `merge` 合併後的映像都是標準 Clonezilla 格式，原版可直接還原 |

---

## 操作畫面（v2.4 實測）

### 1. 備份第 4 步：每顆磁碟一張卡片、一條時間軸

選好目的地後，SeekZilla 會自動找出這顆磁碟現有的備份集，預設做差異備份，並把整個備份集畫成時間軸：上排是完整備份（F1、F2），下排是以它為基準的差異點。這張圖是四個時間點（完整 → 差異 → 第二份完整 → 第二份差異）都備份完之後的畫面。**本次備份**會以虛線框標出要接在哪個基準下；點擊其他完整點可以改用它當基準，點 × 可以刪除該時間點。

![備份第 4 步時間軸](docs/images/seekzilla/02-backup-step4-timeline.png)

### 2. 還原第 2 步：選擇要還原的時間點

一個備份集在清單中只佔一列，選取後下方顯示同一條時間軸。差異點會依基準分組：選取的差異點以藍色標示，它的基準完整備份以綠色標示，一眼就看得出還原時會用到哪兩份資料。

![還原第 2 步時間軸](docs/images/seekzilla/03-restore-step2-timeline.png)

### 3. 驗證第 2 步：一次驗證全部時間點，或只驗證一個

![驗證第 2 步](docs/images/seekzilla/04-verify-step2.png)

### 4. SeekZilla Browser：唯讀瀏覽任何時間點的檔案

從歡迎畫面的「映像瀏覽器」開啟。左上列出備份集，中間是同一條時間軸，點選任一時間點即可開啟它的分割區（支援 NTFS、Btrfs、FAT32 等），勾選檔案或資料夾後還原到本機，並可在寫入後做 SHA-256 校驗。整個過程對來源映像只讀不寫。

![SeekZilla Browser](docs/images/seekzilla/05-seekzilla-browser.png)

### 5. 刪除時間點

刪除初始完整備份 F1 後，原本的 F2 遞補成新的根目錄，資料夾改名為 `…-1200-img-seekzilla`，原本以 F2 為基準的差異點自動改寫成以新根目錄為基準。測試中接著用 SeekZilla Browser 從這個差異點還原檔案，兩個分割區的內容與當時備份的 SHA-256 完全一致。

![刪除初始完整備份後由 F2 遞補](docs/images/seekzilla/06-delete-root-promote.png)

刪除單一差異點時只刪掉那一個資料夾，基準和其他時間點都不受影響；畫面上方會顯示釋放的空間。

![刪除單一差異點](docs/images/seekzilla/07-delete-diff.png)

> 已知外觀問題：在 1280×800 這類較矮的螢幕上，刪除後多出的提示列會讓卡片清單第二列貼到捲動區底邊（可捲動查看，不影響操作）；1080p 以上沒有這個問題。

---

## 備份前檢查空間

第 7 步會顯示目的地的可用空間，以及這次備份大約需要多少：

- **差異備份**：依同一基準的前幾次差異推算。第一次差異沒有資料可以推算，畫面會直接說無法預估。
- **完整備份**：依上一次完整備份的大小；沒有的話，依分割區已使用的空間估算。

可能放不下時會先詢問，由您決定要不要開始，也會列出刪掉後能騰出空間的舊差異點。這是估計值，不是保證；如果備份途中磁碟真的滿了，摘要會說明原因，這次的時間點會標示為未完成。

## 同時備份兩顆磁碟

選了兩顆以上的磁碟時，第 6 步會出現「同時備份這些磁碟機」，**預設不勾選**。

![第 6 步：同時備份的選項](docs/images/seekzilla/08-simultaneous-option.png)

所有備份都寫進同一顆目的地磁碟，所以只有「時間多半花在讀取」時才會變快。在虛擬機限制讀寫速度（來源各 100 MB/s、目的地 60 MB/s）的實測：

| 情況 | 每顆資料量 | 依序 | 同時 |
|---|---|---|---|
| 差異備份，一顆有變動、另一顆幾乎沒變 | 560 MB | 28 秒 | 16 秒 |
| 同上 | 1,120 MB | 41 秒 | 22 秒 |
| 兩顆都做完整備份 | 560 MB | 36 秒 | 26 秒 |
| 同上 | 1,120 MB | 57 秒 | 46 秒 |

完整備份省下的約 10 秒，是分割區之間的固定處理時間：資料加倍，省下的時間並沒有增加，所以大容量的完整備份幾乎不會變快。目的地若是機械硬碟，磁頭還要在兩份資料之間來回（資料多時，測試中的跳躍次數約為 2 倍），可能反而變慢；這點沒有在真的機械硬碟上測過。

**風險**：來源磁碟溫度較高、使用較多記憶體；中途取消或斷電時，正在備份的每一顆都會不完整，而不是只有一顆。最多同時備份兩顆；磁碟在同一顆實體硬碟上，或記憶體不足時，會自動改回依序備份。

---

## 備份集在磁碟上的樣子

```text
/mnt/backup/
├── PC1-Win11-nvme0n1/                  <-- 備份集：根目錄就是第 1 份完整備份（標準 Clonezilla 格式）
│   ├── parts, disk, blkid.list, Info-img-id.txt, ...
│   ├── nvme0n1p2.ntfs-ptcl-img.zst.aa  + Info-seekidx-nvme0n1p2.rzidx + Info-bhash-nvme0n1p2.rzbhash
│   └── snapshots/                      <-- 同一顆磁碟之後的時間點
│       ├── 2026-11-25-1830-diff/       差異（基準：根目錄）
│       ├── 2026-12-01-0900-full/       新的完整時間點
│       └── 2026-12-05-1400-diff/       差異（基準：2026-12-01-0900-full）
└── PC1-Data-nvme1n1/                   <-- 另一顆磁碟的備份集
```

- **差異點的基準**一律是完整時間點，不會是另一個差異點，也不會是不完整或被截斷的點。
- **整個備份集可以搬移或改名**：差異點記錄的是相對路徑。只把單一時間點搬出備份集則會找不到基準。
- **既有備份不需轉換**：原版 Rescuezilla / Clonezilla 或舊版 SeekZilla 的完整備份資料夾可以直接當備份集的根目錄；要做差異前，先在第 4 步按「建立索引」補建 `.rzbhash`（對原檔唯讀）。

### 與原版工具的相容性

- 原版 Rescuezilla / Clonezilla 會把備份集根目錄當成一般完整映像還原，看不到 `snapshots/` 裡的時間點。
- 差異點必須搭配它的基準使用。需要交給原版工具時，可用 `diff_synthesizer.py merge` 合併成獨立的標準完整映像（見下方 CLI）。
- 還原或校驗差異點時，會逐塊核對基準的 SHA-256，基準有任何損毀就拒絕還原（fail-closed）。

---

## 安全規則

- **不完整的時間點**（取消、分割區失敗、缺少完成標記）仍會列出並標示「未完成」，但永遠不會被當成差異的基準。
- **目的地不能選在備份集裡面**（包括經由符號連結），第 4 步會擋下並提示應改選的上層資料夾。
- **基準被拒絕時備份直接失敗**，不會默默改成完整備份。
- **被截斷的基準不會被使用**：會比對 `.rzidx` 記錄的壓縮長度與實際檔案大小。
- **刪除時間點前一定會確認**，刪除時拒絕符號連結與備份集以外的路徑。

## 已知限制

- 空間檢查是估計值：第一次差異備份無法預估；加密或無法辨識的分割區也可能無法估算。
- 同一份母片部署的電腦、或整顆複製出來的磁碟，檔案系統 UUID 相同，會被當成同一顆磁碟的備份集；目前沒有比對磁碟序號。
- 跨多個分割區或磁碟的 Btrfs：所有成員要一起備份、一起還原；還原到另一顆磁碟後，請先拔掉原本的磁碟再開機。SeekZilla Browser 不能瀏覽這種備份。
- v2.4.4 以前備份的 Btrfs，若檔案系統結構的第一份複本沒有存進映像，SeekZilla Browser 會無法開啟（顯示 fsid 不符），即使第二份複本完整。
- 沒有 `.rzidx` 的舊映像無法事先檢查是否被截斷，要到還原時才會被擋下。
- 時間軸依資料夾名稱中的時間排序；在第 5 步手動輸入較舊的時間，該點就會排在較舊的位置。
- 無法建索引的舊備份（bzip2 / lz4 / xz 壓縮、partclone.dd、ntfsclone）只能做完整備份。
- 尚未用原版 Rescuezilla / Clonezilla 實際還原 SeekZilla 的備份集根目錄，也尚未測試 Clonezilla `ocs-sr`。

---

## v2.4.6 如何驗證

| 項目 | 結果 |
|---|---|
| 單元測試（Ubuntu Noble Docker） | 539 個測試通過（3 個需要容器中沒有的工具，略過） |
| SeekZilla Browser | 程式與 v2.4.4、v2.4.5 相同 |
| 靜態檢查 | `ruff --select F` 無錯誤 |
| 發布前獨立審查 | Gemini 4 Hydrogen Medium 唯讀審查兩次：沒有阻擋發布的問題，確認成立的項目已修正 |
| VMware：同時備份（整合測試 ISO，ISO 內程式與 commit 逐檔相同） | 在精靈中勾選後，兩顆磁碟同時做完整備份與差異備份：四個時間點驗證通過；更改磁碟內容後，從差異還原其中一顆，45 個檔案全部相符。和依序備份比對，映像與雜湊檔逐位元相同，兩份日誌沒有混在一起 |
| VMware：同時備份中途取消 | 2 秒內停止，沒有殘留程序；兩個時間點都標示為未完成，原本的完整備份仍可當基準 |
| VMware：目的地空間不足 | 開始前先詢問；堅持開始後磁碟寫滿，摘要說明磁碟已滿、這次備份不完整 |
| VMware：先前版本的項目 | 四種 NTFS 格式的完整與差異備份、磁碟改名、還原資料流與原分割區相同、1920×1200 與 1280×800 的 Browser 視窗，全部通過 |
| v2.4.5 的 Btrfs 測試（v2.4.6 沒有重跑，`partclone` 沒有修改） | 11 種由 Linux 核心寫出的磁碟區、跨 2 到 4 個分割區的 Btrfs、舊的完整備份＋新的差異備份：還原後 `btrfs check` 無錯誤，比對的檔案全部相符 |
| VMware：備份集與刪除時間點 | 完整 → 差異 → 完整 → 差異四次備份；刪除差異點；刪除初始完整備份並由 F2 遞補；再用 Browser 從遞補後的差異點還原兩個分割區，檔案 SHA-256 全部相符 |
| Release ISO | 從標籤建置；不含 `openssh-server` 與測試用 SSH 金鑰；程式檔與標籤逐檔相同；QEMU 開機進到歡迎畫面並開啟 Browser |

---

## CLI 工具

```bash
# 一次備份兩顆 NVMe，各自輸出到獨立資料夾
sudo rescuezillapy backup \
  --source /dev/nvme0n1 --source /dev/nvme1n1 \
  --destination /mnt/backup/2026-11-28-img \
  --compression-format zstd --compression-level 3

# 為既有完整備份補建差異基準索引（來源唯讀）
python3 /usr/lib/python3/dist-packages/rescuezilla/block_hash.py build-from-image \
  --image-dir /mnt/backup/2026-11-27-img-nvme0n1 --partition nvme0n1p1

# 把差異備份合併成原版工具可用的獨立完整備份
python3 /usr/lib/python3/dist-packages/rescuezilla/diff_synthesizer.py merge \
  --diff-dir /mnt/backup/PC1/snapshots/2026-11-28-diff \
  --output-dir /mnt/backup/2026-11-28-standalone \
  --format zstd --level 3
```

啟動前設定 `RESCUEZILLA_SEEKABLE_INDEX=0` 可以關閉索引，退回原版的串流壓縮。

---

## 從原始碼建置

主線是 `main`，每個發布版本都有對應的 `2.7.0-seekzilla-vX.Y` 標籤。SeekZilla 獨立維護，不跟著官方分支同步；官方的改動用 `src/scripts/check-official.sh` 查看，需要的才個別採用。建置環境與步驟見 [`docs/build_instructions/BUILD.ISO.IMAGE.md`](docs/build_instructions/BUILD.ISO.IMAGE.md)（`make noble` 產生 Ubuntu 24.04 版本的 ISO）。

---

## 授權與致謝

- SeekZilla 以 **GNU General Public License v3.0 or later** 釋出，完整條款見 [`LICENSE`](LICENSE)。
- SeekZilla 衍生自 [Rescuezilla](https://github.com/rescuezilla/rescuezilla)（Shasheen Ediriweera 與貢獻者），Rescuezilla 則衍生自 Redo Backup and Recovery，並與 [Clonezilla](https://clonezilla.org/) 相容。原始著作權聲明完整保留在原始碼與 `debian/copyright` 中。
- 所有修改的檔案清單、修改說明與 GPLv3 聲明見 [`FORK_NOTES.md`](FORK_NOTES.md)；上游的版本歷史見 [`CHANGELOG.md`](CHANGELOG.md)。
- 本專案與官方 Rescuezilla 專案沒有隸屬或背書關係；需要官方版本請至 [Rescuezilla Releases](https://github.com/rescuezilla/rescuezilla/releases)。
