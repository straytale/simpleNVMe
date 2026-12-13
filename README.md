# simpleNVMe

simpleNVMe 是 Linux 上的輕量級 NVMe Controller Registers 工具，透過 sysfs PCI `resource0` 以 `mmap` 映射 BAR0，依 NVMe 2.1 欄位表逐欄解碼 CAP、VS、CC、CSTS 等暫存器，並提供 JSON 快照、快照比對與 Controller／Subsystem Reset 子命令，適合在無驅動或驅動異常情境下快速比對硬體實際行為與規範。

本專案為實用除錯工具（原型成熟度）：`dump`／`snapshot`／`diff` 為唯讀操作；`reset` 會寫入裝置，執行前有步驟預覽與確認提示，且預設在 kernel 驅動綁定中拒絕執行（見「安全與限制」）。Shutdown 流程仍為規劃中。

## 功能特色

- 輸入 PCI BDF（支援省略 domain 的短格式，如 `04:00.0`），自動驗證格式、確認裝置為 NVMe 並定位 BAR0
- 唯讀 dump Controller Registers，逐欄位顯示 bit 範圍、RO/RW/WO 屬性與解碼值；WO 暫存器（INTMC、NSSR）明確跳過並註明原因
- 附人類可讀換算：VS 版本字串（如 `1.2.1`）、MQES+1 佇列深度、CAP.TO 逾時毫秒、doorbell 間距、SHST 狀態文字、ASQ/ACQ 基底位址、CMB 大小
- 僅使用 Python 標準庫，單檔即可攜帶至測試機執行
- 透過 sysfs `resource0` 存取，無需 `/dev/mem` 或第三方工具
- 子命令化 CLI：`dump`（預設，向後相容舊用法 `-s BDF`）、`snapshot`、`diff`、`reset`
- `snapshot`：把暫存器原始值與逐欄解碼輸出為 JSON 快照（schema `simpleNVMe-snapshot/1`，含 BDF、UTC 時間戳、每暫存器的 raw 值與欄位清單），可寫入檔案（`-o`）或輸出到 stdout，適合存檔比對與自動化處理
- `diff`：比對兩份快照 JSON，逐欄列出變化（舊值→新值）；無變化時明確顯示；結束碼區分有無差異（見「使用方式」）
- `reset`：Controller Reset（`CC.EN` 0→1，輪詢 `CSTS.RDY`，逾時預設取 `CAP.TO`×500ms）與 NVM Subsystem Reset（寫 `NSSR` magic 值 `0x4E564D65`，需 `CAP.NSSRS=1`，輪詢 `CSTS.NSSRO` 後重新啟用）；寫入前顯示步驟並要求確認（`--yes` 可跳過），驅動綁定中預設拒絕（`--force` 可覆寫），reset 後自動 dump 驗證 `CSTS.RDY=1`
- 適合韌體 bring-up、規範比對與硬體除錯；reset 前後各拍一份快照再 `diff`，即可量化 reset 造成的狀態變化
- （規劃中）Shutdown 流程：設定 `CC.SHN`，監控 `CSTS.SHST`
- （規劃中）`--list` 裝置探索、doorbell 與 PMR 暫存器覆蓋

## 前置需求

- 作業系統：Linux（使用 sysfs PCI 介面與 `mmap`）
- Python 3.8 以上（僅標準庫：`argparse`、`contextlib`、`datetime`、`json`、`mmap`、`os`、`re`、`struct`、`sys`、`time`）
- 權限需求：讀取 `/sys/bus/pci/devices/<BDF>/resource0` 通常需要 root／sudo
- 硬體需求：一顆 NVMe SSD（PCI class `0x0108`）；可用 `lspci` 先查 BDF。無硬體時可跑單元測試驗證解碼邏輯（見「測試」）
- 注意：Linux 下唯讀的 `dump`／`snapshot` 同樣需先解除 kernel `nvme` 驅動綁定——驅動綁定時 kernel 會拒絕 sysfs `resource0` 的 mmap（EINVAL）與 read（EIO），程式會在錯誤訊息中附上 unbind 指令（`echo <BDF> > /sys/bus/pci/drivers/nvme/unbind`）；`reset` 是寫入操作，同樣必須先解除驅動綁定，程式在驅動綁定中預設拒絕 reset（`--force` 才覆寫），且必須確認該裝置上沒有掛載中的檔案系統

## 建置 / 安裝

無需建置或安裝，取得原始碼後直接執行：

```bash
git clone https://github.com/straytale/simpleNVMe.git
cd simpleNVMe
python3 simpleNVMe.py -h
```

## 使用方式

```bash
sudo python3 simpleNVMe.py -s 04:00.0            # 舊用法，等同 dump
sudo python3 simpleNVMe.py dump -s 04:00.0       # 顯式子命令
sudo python3 simpleNVMe.py snapshot -s 04:00.0 -o before.json
python3 simpleNVMe.py diff before.json after.json   # diff 不需硬體與 sudo
sudo python3 simpleNVMe.py reset -s 04:00.0      # Controller Reset
sudo python3 simpleNVMe.py reset -s 04:00.0 --method subsystem
```

子命令：

| 子命令 | 說明 |
|---|---|
| `dump` | 唯讀 dump 並逐欄解碼 Controller Registers（預設；無子命令的舊用法 `-s BDF` 等同此命令，子命令寫在參數前後皆可） |
| `snapshot` | 唯讀擷取暫存器，輸出 JSON 快照（schema `simpleNVMe-snapshot/1`：BDF、UTC 時間戳、每暫存器的 `raw`／`raw_hex`／逐欄解碼；WO 暫存器 `raw` 為 `null` 並標記 `skipped`） |
| `diff` | 比對兩份快照 JSON，列出有變化的暫存器與欄位（舊值→新值）；不存取硬體 |
| `reset` | 觸發 reset：`--method controller`（預設）做 `CC.EN` 0→1 並輪詢 `CSTS.RDY`；`--method subsystem` 寫 `NSSR=0x4E564D65`（需 `CAP.NSSRS=1`，否則不寫入直接報錯）並輪詢 `CSTS.NSSRO` 後重新啟用。寫入前顯示步驟並要求確認，成功後自動 dump 驗證 |

參數說明：

| 參數 | 說明 |
|---|---|
| `-s`, `--show BDF` | NVMe 裝置 PCI BDF（`dump`／`snapshot`／`reset` 必填）；可省略 domain（`04:00.0` 會正規化為 `0000:04:00.0`），大小寫皆可 |
| `-o`, `--output FILE` | `snapshot` 的輸出檔；省略時輸出到 stdout（純 JSON，可直接 pipe） |
| `OLD NEW` | `diff` 的兩個快照檔（舊、新） |
| `--method controller\|subsystem` | `reset` 方式，預設 `controller` |
| `--yes` | `reset` 跳過互動確認（仍會印出步驟與警告；腳本中使用前請自行確保裝置可 reset） |
| `--force` | `reset` 在 kernel 驅動綁定中仍執行（預設拒絕；強烈不建議） |
| `--timeout SEC` | `reset` 每段輪詢的逾時秒數；預設取 `CAP.TO`×500ms（`CAP.TO=0` 時用 5 秒） |
| `--poll-interval SEC` | `reset` 輪詢 `CSTS` 的間隔秒數，預設 `0.01` |
| `-h`, `--help` | 顯示說明（各子命令另有自己的 `-h`） |

結束碼：

| 情境 | 結束碼 |
|---|---|
| `dump`／`snapshot`／`reset` 成功 | `0` |
| `diff` 兩份快照無差異 | `0` |
| `diff` 有差異 | `1` |
| 裝置不存在、非 NVMe、權限不足、讀取失敗 | `1` |
| `reset` 被使用者取消、驅動綁定中拒絕、逾時（`CSTS` 未達預期狀態）、`CSTS.CFS=1`、Subsystem Reset 不支援（`CAP.NSSRS=0`） | `1` |
| 參數格式錯誤（BDF 格式、`--timeout` 為負等）、快照檔不存在或格式不符 | `2` |

錯誤訊息輸出至 stderr。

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

### snapshot / diff 範例

以下為**合成資料實測輸出**（以單元測試的假暫存器空間 `FakeMem` 跑出，CAP `0x00000031040101FF`、CC `0x00460001`、CSTS `0x00000001`、AQA `0x003F003F`，非實機數據；實際裝置數值會依硬體而異）。

`snapshot` 輸出（節錄前段）：

```json
{
  "schema": "simpleNVMe-snapshot/1",
  "bdf": "0000:04:00.0",
  "timestamp": "2026-12-13T12:00:00Z",
  "registers": {
    "CAP": {
      "offset": 0,
      "size": 8,
      "raw": 210520572415,
      "raw_hex": "0x00000031040101FF",
      "skipped": false,
      "note": "MQES+1 = 512 entries, TO = 2000 ms, doorbell stride = 8 bytes",
      "fields": [
        {
          "name": "MQES",
          "lo": 0,
          "hi": 15,
          "access": "RO",
          "value": 511
        },
        ...
      ]
    },
    ...
  }
}
```

`diff before.json after.json`（after 模擬 `CC.EN` 清除、`CSTS.RDY` 掉落、`AQA.ACQS` 改為 `0x7F` 後的狀態；結束碼 `1`）：

```
3 register(s) differ (before.json -> after.json):
[0x14] CC: 0x00460001 -> 0x00460000
         -- [0:0] EN : 0x1 -> 0x0
[0x1C] CSTS: 0x00000001 -> 0x00000000
         -- [0:0] RDY : 0x1 -> 0x0
[0x24] AQA: 0x003F003F -> 0x007F003F
         -- [27:16] ACQS : 0x3F -> 0x7F
```

無差異時輸出 `No differences: all registers match.`，結束碼 `0`，可直接用在腳本判斷 reset 前後狀態是否一致。

### reset 範例

以下為同一組**合成資料（mock 暫存器空間）**跑 `reset --method subsystem --yes` 的實測輸出節錄（mock 會依 `CC.EN`／`NSSR` 寫入同步更新 `CSTS`，但不模擬真實硬體的時序與 AQA/ASQ/ACQ 清除；實機行為未驗證）：

```
Reset plan for 0000:04:00.0 (method: subsystem):
  1. Read CAP; abort without writing if CAP.NSSRS=0
  2. Read CC (saved for re-enable)
  3. Write NSSR = 0x4E564D65 ("NVMe") to trigger subsystem reset
  4. Poll CSTS.NSSRO until 1 (timeout applies)
  5. Write CC with EN set (other CC bits preserved)
  6. Poll CSTS.RDY until 1 (timeout applies); check CSTS.CFS
  7. Dump all registers to verify the post-reset state
  8. Note: AQA/ASQ/ACQ are cleared by subsystem reset; the host driver must reconfigure admin queues before I/O resumes
WARNING: reset interrupts device operation. ...
  CAP.NSSRS=1; writing NSSR=0x4E564D65 ("NVMe")
  waiting for CSTS.NSSRO=1
  re-enabling controller (CC.EN=1)
  waiting for CSTS.RDY=1
Reset complete; CSTS=0x00000011 (RDY=1). Post-reset dump:
...
[0x1C] [CSTS] : 0x00000011
         -- [0:0] [RO] RDY : 0x1
         -- [4:4] [RO] NSSRO : 0x1
```

不加 `--yes` 時，步驟與警告印出後會出現 `Proceed with reset? [y/N]` 提示，輸入 `y`／`yes` 才寫入，否則中止且不寫入任何暫存器。

## 專案結構

| 檔案 | 說明 |
|---|---|
| `simpleNVMe.py` | 主程式：NVMe 2.1 欄位表、純解碼函式、暫存器收集／快照／比對、reset 流程、sysfs `resource0` mmap 存取與子命令 CLI |
| `test_simpleNVMe.py` | 單元測試（標準庫 `unittest`，無需硬體）：已知向量解碼＋假暫存器空間（`FakeMem`）驗證 snapshot／diff／reset |
| `README.md` | 本文件 |
| `LICENSE` | MIT 授權全文 |
| `.gitignore` | Python 產物排除清單 |

## 運作原理

- 以 BDF 組出 sysfs 路徑，先讀 `/sys/bus/pci/devices/<BDF>/class` 確認 PCI class 為 `0x0108`（Mass Storage / NVM），再開啟同目錄的 `resource0` 並 `mmap` BAR0（長度對齊系統 page size）：`dump`／`snapshot` 用 `O_RDONLY`＋`PROT_READ`，`reset` 用 `O_RDWR`＋`PROT_READ|PROT_WRITE`。
- 核心是表格式欄位定義 `NVME_REGS`：每個暫存器記錄 offset、寬度（4 或 8 bytes）與欄位表 `(lo, hi, 名稱, RO/RW/WO)`，欄位 bit 範圍依 NVMe Base Specification 2.1 的 Controller Registers 定義。
- 解碼邏輯抽成純函式 `decode_reg(val, fields)`，與 I/O 分離，因此可用已知暫存器值離線驗證，不需硬體。
- WO 暫存器（INTMC、NSSR）讀值無意義，dump／snapshot 時明確跳過；ASQ/ACQ 解碼出佇列基底位址（bits 63:12）。
- 暫存器收集抽成 `collect_registers(mem)`：`dump` 格式化、`snapshot` 序列化（`build_snapshot`）、`diff` 比對（`diff_snapshots`，欄位以 `(name, lo, hi)` 配對，重複的 RESERVED 不會混淆）都共用同一份收集結果，彼此不會漂移。
- reset 流程是對映射物件操作的函式（`controller_reset`／`subsystem_reset`＋`wait_for_csts` 輪詢），逾時預設取 `CAP.TO`×500ms；輪詢的 sleep／時鐘可注入，單元測試以假時鐘確定性地驗證等待與逾時路徑。CLI 層的 `mem_factory` 同樣可注入，測試因此能在無硬體下跑完整子命令流程。
- CLI 以 argparse subparsers 實作；`normalize_argv` 把無子命令的舊用法（`-s BDF`）補上預設 `dump`，子命令寫在參數前後皆可。

## 安全與限制

- `dump`／`snapshot` 全程唯讀（`O_RDONLY` + `PROT_READ`），不會寫入裝置；只有 `reset` 會以可寫映射（`O_RDWR` + `PROT_READ|PROT_WRITE`）寫入 `CC` 或 `NSSR`。
- 唯讀不代表可在驅動綁定下執行：Linux 下 kernel `nvme` 驅動綁定時會拒絕 sysfs `resource0` 的 mmap（EINVAL）與 read（EIO），`dump`／`snapshot` 執行前同樣需先解除綁定（`echo <BDF> > /sys/bus/pci/drivers/nvme/unbind`）；遇到這兩種錯誤時，程式會在錯誤訊息中附上該 unbind 指令。
- **reset 會中斷裝置運作**：執行中的 I/O 會失敗，掛載中的檔案系統可能損毀。reset 前必須確認該裝置上沒有掛載中的檔案系統、沒有進行中的 I/O，並先解除 kernel `nvme` 驅動綁定；程式在驅動綁定中預設拒絕 reset，`--force` 覆寫此保護的風險自負。
- reset 寫入前會印出完整步驟與警告並要求確認（`--yes` 跳過確認但不跳過警告輸出）；Subsystem Reset 在 `CAP.NSSRS=0` 時不寫入任何暫存器直接報錯。
- Subsystem Reset 會清除 `AQA`／`ASQ`／`ACQ`：本工具只完成 reset 與 `CC.EN` 重新啟用握手，admin queue 需由 host 驅動重新設定後 I/O 才能恢復（通常重新綁定驅動即可）；reset 後的 dump 是驗證 `CSTS.RDY=1` 與狀態，不是 I/O 可用證明。
- reset 逾時（`CSTS` 未在 `CAP.TO` 預算內達預期狀態）或 `CSTS.CFS=1` 時以非零結束碼報錯；逾時發生在重新啟用階段時，`CC.EN` 已寫入但裝置未確認就緒，不可假設裝置可用。
- Shutdown 流程（`CC.SHN`）仍為規劃中，尚未實作。
- 僅覆蓋 BAR0 前段 Controller Registers（offset `0x00`–`0x3C`）；doorbell 區與 PMR 暫存器尚未覆蓋（規劃中）。
- 需 root／sudo 才能開啟 `resource0`；權限不足時程式會提示改用 sudo 並以非零結束碼退出。
- BAR0 未配置或裝置無回應時，CAP 可能讀到全 1（`0xFFFFFFFFFFFFFFFF`），程式會發出警告，欄位值在此情況下不可信。
- 欄位表以 NVMe 2.1 為準；較舊或較新規格版本若欄位定義不同，解碼結果需自行對照該版本規格。
- reset 的實機行為（真實 BAR0 可寫 mmap、裝置對 `CC.EN`／`NSSR` 的反應時序）尚未在真實硬體驗證；邏輯層以 mock 暫存器空間測試涵蓋（見「測試」），首次實機使用請在可承受裝置中斷的環境進行。

## 測試

```bash
python3 -m unittest test_simpleNVMe -v
```

測試以標準庫 `unittest` 撰寫，失敗時以非零結束碼報錯。**所有測試都不碰真實硬體**：解碼用手算已知向量，reset／snapshot／diff 用 bytearray 假暫存器空間（`FakeMem`，模擬 `CSTS.RDY` 隨 `CC.EN` 變化、`NSSR` magic 觸發 `NSSRO`）與假時鐘。覆蓋範圍：

- VS：`0x00010201` → 版本 `1.2.1`（MJR/MNR/TER 逐欄斷言）、`0x00020000` → `2.0.0`
- CAP：MQES/CQR/AMS/TO/DSTRD/NSSRS/CSS/MPSMIN/MPSMAX/PMRS/CMBS 欄位位置
- CC：CSS/MPS/AMS/SHN/IOSQES/IOCQES/CRIME 欄位位置與寬度
- CSTS：SHST（bits 3:2）、NSSRO、PP、ST 與 SHST 文字換算
- AQA、ASQ/ACQ 基底位址、CMBLOC（BIR/OFST）、CMBSZ（SZU/CQS/SZ 與 CMB 大小換算）
- `decode_reg` 遮罩行為、WO 暫存器標記、BDF 正規化與非法格式拒絕
- `write_reg`：寫入後讀回、超出暫存器寬度的值與越界 offset 拒絕（且不留下部分寫入）
- Controller Reset：寫入順序（清 `EN`→等 `RDY=0`→設 `EN`→等 `RDY=1`，其餘 CC bits 保留）、`RDY` 永不就緒時的逾時路徑（不重設 `EN`）、reset 後 `CFS=1` 報錯、`CAP.TO` 換算逾時
- Subsystem Reset：寫入順序（`NSSR=0x4E564D65`→等 `NSSRO=1`→設 `EN`→等 `RDY=1`）、`CAP.NSSRS=0` 時報錯且零寫入、magic 值位元組序
- snapshot：schema 欄位、JSON round-trip、WO 暫存器 `raw=null`、UTC 時間戳格式
- diff：欄位級變化（舊值→新值）、無差異、單邊缺少暫存器的報告
- CLI 端到端（注入假 `mem_factory`）：舊用法 `-s BDF` 等同 `dump`、snapshot→改暫存器→snapshot→diff 全流程與結束碼（有差異 `1`、無差異 `0`、檔案錯誤 `2`）、snapshot 輸出到 stdout 為純 JSON、reset 未確認不寫入、`--yes` 寫入並在 reset 後 dump、Subsystem Reset 不支援時 CLI 報錯且零寫入
- 驅動綁定錯誤提示：`resource0` 開啟／mmap 遇 EINVAL（22）或 EIO（5）時，`dump`／`snapshot` 錯誤訊息含 unbind 指令（實際 BDF）；其他 errno（如 EACCES 13）維持原訊息、不含 unbind 提示

## 授權

MIT License，見 [LICENSE](LICENSE)。欄位定義依 NVMe Base Specification 2.1（NVM Express, Inc.）整理。
