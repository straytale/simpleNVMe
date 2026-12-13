# simpleNVMe

simpleNVMe 是 Linux 上的輕量級 NVMe Controller Registers 解析工具，透過 sysfs PCI `resource0` 以 `mmap` 唯讀映射 BAR0，依 NVMe 2.1 欄位表逐欄解碼 CAP、VS、CC、CSTS 等暫存器，適合在無驅動或驅動異常情境下快速比對硬體實際行為與規範。

本專案為實用除錯工具（原型成熟度）：唯讀解碼已可用，寫入類操作（Reset／Shutdown）尚未實作，見「功能特色」的規劃中項目。

## 功能特色

- 輸入 PCI BDF（支援省略 domain 的短格式，如 `04:00.0`），自動驗證格式、確認裝置為 NVMe 並定位 BAR0
- 唯讀 dump Controller Registers，逐欄位顯示 bit 範圍、RO/RW/WO 屬性與解碼值；WO 暫存器（INTMC、NSSR）明確跳過並註明原因
- 附人類可讀換算：VS 版本字串（如 `1.2.1`）、MQES+1 佇列深度、CAP.TO 逾時毫秒、doorbell 間距、SHST 狀態文字、ASQ/ACQ 基底位址、CMB 大小
- 僅使用 Python 標準庫，單檔即可攜帶至測試機執行
- 透過 sysfs `resource0` 存取，無需 `/dev/mem` 或第三方工具
- 適合韌體 bring-up、規範比對與硬體除錯
- （規劃中）Controller Reset 子命令：切換 `CC.EN` 並以 `CAP.TO` 為逾時輪詢 `CSTS.RDY`
- （規劃中）NSSR（NVM Subsystem Reset）子命令：寫入 `NSSR` 並確認 `CSTS.NSSRO`
- （規劃中）Shutdown 流程：設定 `CC.SHN`，監控 `CSTS.SHST`
- （規劃中）`--list` 裝置探索、`--json` 輸出、快照 diff、doorbell 與 PMR 暫存器覆蓋

## 前置需求

- 作業系統：Linux（使用 sysfs PCI 介面與 `mmap`）
- Python 3.8 以上（僅標準庫：`argparse`、`mmap`、`os`、`re`、`struct`、`sys`）
- 權限需求：讀取 `/sys/bus/pci/devices/<BDF>/resource0` 通常需要 root／sudo
- 硬體需求：一顆 NVMe SSD（PCI class `0x0108`）；可用 `lspci` 先查 BDF。無硬體時可跑單元測試驗證解碼邏輯（見「測試」）
- 注意：唯讀 dump 可在 kernel `nvme` 驅動綁定下進行；未來的寫入類功能（規劃中）必須先解除驅動綁定，否則會與驅動衝突

## 建置 / 安裝

無需建置或安裝，取得原始碼後直接執行：

```bash
git clone https://github.com/straytale/simpleNVMe.git
cd simpleNVMe
python3 simpleNVMe.py -h
```

## 使用方式

```bash
sudo python3 simpleNVMe.py -s 04:00.0
```

參數說明：

| 參數 | 說明 |
|---|---|
| `-s`, `--show BDF` | 要 dump 的 NVMe 裝置 PCI BDF；可省略 domain（`04:00.0` 會正規化為 `0000:04:00.0`），大小寫皆可 |
| `-h`, `--help` | 顯示說明 |

結束碼：成功 `0`；參數格式錯誤 `2`；裝置不存在、非 NVMe、權限不足或讀取失敗 `1`（錯誤訊息輸出至 stderr）。

### 輸出範例

以下為**範例輸入**（一組手算的暫存器值：CAP `0x00000021040101FF`、VS `0x00010201`、CC `0x00460001`、CSTS `0x00000001`、AQA `0x003F003F`、ASQ `0x0000000020000000`、ACQ `0x0000000020010000`、CMBLOC `0x00010002`、CMBSZ `0x00100010`、INTMS `0x00000000`）依本程式解碼邏輯產生的輸出，欄位值皆可由範例輸入逐欄推得；實際裝置數值會依硬體而異。

```
[0x00] [CAP] : 0x00000021040101FF
         -- [15:0] [RO] MQES : 0x1FF
         -- [16:16] [RO] CQR : 0x1
         -- [18:17] [RO] AMS : 0x0
         -- [23:19] [RO] RESERVED : 0x0
         -- [31:24] [RO] TO : 0x4
         -- [35:32] [RO] DSTRD : 0x1
         -- [36:36] [RO] NSSRS : 0x0
         -- [44:37] [RO] CSS : 0x1
         -- [45:45] [RO] BPS : 0x0
         -- [46:46] [RO] CRWMS : 0x0
         -- [47:47] [RO] CRIMS : 0x0
         -- [51:48] [RO] MPSMIN : 0x0
         -- [55:52] [RO] MPSMAX : 0x0
         -- [57:56] [RO] PMRS : 0x0
         -- [58:58] [RO] CMBS : 0x0
         -- [63:59] [RO] RESERVED : 0x0
         -> MQES+1 = 512 entries, TO = 2000 ms, doorbell stride = 8 bytes
[0x08] [VS] : 0x00010201
         -- [7:0] [RO] TER : 0x1
         -- [15:8] [RO] MNR : 0x2
         -- [31:16] [RO] MJR : 0x1
         -> Version 1.2.1
[0x0C] [INTMS] : 0x00000000
         -- [31:0] [RW] IVMS : 0x0
[0x10] [INTMC] : (WO, skipped - write-only, read value not meaningful)
[0x14] [CC] : 0x00460001
         -- [0:0] [RW] EN : 0x1
         -- [3:1] [RW] RESERVED : 0x0
         -- [6:4] [RW] CSS : 0x0
         -- [10:7] [RW] MPS : 0x0
         -- [13:11] [RW] AMS : 0x0
         -- [15:14] [RW] SHN : 0x0
         -- [19:16] [RW] IOSQES : 0x6
         -- [23:20] [RW] IOCQES : 0x4
         -- [24:24] [RW] CRIME : 0x0
         -- [31:25] [RW] RESERVED : 0x0
         -> SQ entry = 64 bytes, CQ entry = 16 bytes
[0x1C] [CSTS] : 0x00000001
         -- [0:0] [RO] RDY : 0x1
         -- [1:1] [RO] CFS : 0x0
         -- [3:2] [RO] SHST : 0x0
         -- [4:4] [RO] NSSRO : 0x0
         -- [5:5] [RO] PP : 0x0
         -- [6:6] [RO] ST : 0x0
         -- [31:7] [RO] RESERVED : 0x0
         -> SHST: Normal operation (no shutdown in progress)
[0x20] [NSSR] : (WO, skipped - write-only, read value not meaningful)
[0x24] [AQA] : 0x003F003F
         -- [11:0] [RW] ASQS : 0x3F
         -- [15:12] [RW] RESERVED : 0x0
         -- [27:16] [RW] ACQS : 0x3F
         -- [31:28] [RW] RESERVED : 0x0
         -> ASQ entries = 64, ACQ entries = 64
[0x28] [ASQ] : 0x0000000020000000
         -- [11:0] [RW] RESERVED : 0x0
         -- [63:12] [RW] ASQB : 0x20000
         -> Base address 0x0000000020000000
[0x30] [ACQ] : 0x0000000020010000
         -- [11:0] [RW] RESERVED : 0x0
         -- [63:12] [RW] ACQB : 0x20010
         -> Base address 0x0000000020010000
[0x38] [CMBLOC] : 0x00010002
         -- [2:0] [RO] BIR : 0x2
         -- [11:3] [RO] RESERVED : 0x0
         -- [31:12] [RO] OFST : 0x10
         -> BAR2 offset 0x10000
[0x3C] [CMBSZ] : 0x00100010
         -- [3:0] [RO] SZU : 0x0
         -- [4:4] [RO] CQS : 0x1
         -- [5:5] [RO] CDPCILS : 0x0
         -- [6:6] [RO] CDPLMS : 0x0
         -- [7:7] [RO] CDMMMS : 0x0
         -- [8:8] [RO] WDS : 0x0
         -- [9:9] [RO] RDS : 0x0
         -- [10:10] [RO] CMSE : 0x0
         -- [11:11] [RO] RESERVED : 0x0
         -- [31:12] [RO] SZ : 0x100
         -> CMB size = 1048576 bytes
```

## 專案結構

| 檔案 | 說明 |
|---|---|
| `simpleNVMe.py` | 主程式：NVMe 2.1 欄位表、純解碼函式、sysfs `resource0` mmap 讀取與 CLI |
| `test_simpleNVMe.py` | 已知向量單元測試（標準庫 `unittest`，無需硬體） |
| `README.md` | 本文件 |
| `LICENSE` | MIT 授權全文 |
| `.gitignore` | Python 產物排除清單 |

## 運作原理

- 以 BDF 組出 sysfs 路徑，先讀 `/sys/bus/pci/devices/<BDF>/class` 確認 PCI class 為 `0x0108`（Mass Storage / NVM），再以 `O_RDONLY` 開啟同目錄的 `resource0` 並以 `PROT_READ` 唯讀 `mmap` BAR0（長度對齊系統 page size）。
- 核心是表格式欄位定義 `NVME_REGS`：每個暫存器記錄 offset、寬度（4 或 8 bytes）與欄位表 `(lo, hi, 名稱, RO/RW/WO)`，欄位 bit 範圍依 NVMe Base Specification 2.1 的 Controller Registers 定義。
- 解碼邏輯抽成純函式 `decode_reg(val, fields)`，與 I/O 分離，因此可用已知暫存器值離線驗證，不需硬體。
- WO 暫存器（INTMC、NSSR）讀值無意義，dump 時明確跳過；ASQ/ACQ 解碼出佇列基底位址（bits 63:12）。

## 安全與限制

- 本工具全程唯讀（`O_RDONLY` + `PROT_READ`），不會寫入裝置；Reset／NSSR／Shutdown 等寫入功能為規劃中，尚未實作。
- 僅覆蓋 BAR0 前段 Controller Registers（offset `0x00`–`0x3C`）；doorbell 區與 PMR 暫存器尚未覆蓋（規劃中）。
- 需 root／sudo 才能開啟 `resource0`；權限不足時程式會提示改用 sudo 並以非零結束碼退出。
- BAR0 未配置或裝置無回應時，CAP 可能讀到全 1（`0xFFFFFFFFFFFFFFFF`），程式會發出警告，欄位值在此情況下不可信。
- 欄位表以 NVMe 2.1 為準；較舊或較新規格版本若欄位定義不同，解碼結果需自行對照該版本規格。
- 未來實作寫入功能時，必須先檢查 kernel `nvme` 驅動綁定狀態：驅動綁定中寫入 `CC.EN` 等暫存器會與驅動衝突，可能造成裝置異常或資料遺失。

## 測試

```bash
python3 -m unittest test_simpleNVMe -v
```

測試以標準庫 `unittest` 撰寫，使用手算的已知向量驗證解碼輸出，失敗時以非零結束碼報錯。覆蓋範圍：

- VS：`0x00010201` → 版本 `1.2.1`（MJR/MNR/TER 逐欄斷言）、`0x00020000` → `2.0.0`
- CAP：MQES/CQR/AMS/TO/DSTRD/NSSRS/CSS/MPSMIN/MPSMAX/PMRS/CMBS 欄位位置
- CC：CSS/MPS/AMS/SHN/IOSQES/IOCQES/CRIME 欄位位置與寬度
- CSTS：SHST（bits 3:2）、NSSRO、PP、ST 與 SHST 文字換算
- AQA、ASQ/ACQ 基底位址、CMBLOC（BIR/OFST）、CMBSZ（SZU/CQS/SZ 與 CMB 大小換算）
- `decode_reg` 遮罩行為、WO 暫存器標記、BDF 正規化與非法格式拒絕

## 授權

MIT License，見 [LICENSE](LICENSE)。欄位定義依 NVMe Base Specification 2.1（NVM Express, Inc.）整理。
