# simpleNVMe

simpleNVMe 是 Linux 上的輕量級 NVMe Controller Registers 工具，透過 sysfs PCI `resource0` 以 `mmap` 映射 BAR0，依 NVMe 2.x（2.0c/2.1）欄位表逐欄解碼全部 Controller Registers（offset `0x00`–`0x68` 與 `0xE00`–`0xE18`，共 28 個暫存器），並提供 JSON 快照、快照比對、離線解碼、門鈴位址計算、狀態監看、CC 欄位編輯、受護欄保護的暫存器寫入，以及 Controller／Subsystem Reset 與 Shutdown 子命令，適合在無驅動或驅動異常情境下快速比對硬體實際行為與規範。

本專案為實用除錯工具（原型成熟度）：`dump`／`snapshot`／`diff`／`decode`／`info`／`watch`／`list` 為唯讀操作；`cc --set`／`write`／`reset`／`shutdown` 會寫入裝置，執行前有步驟預覽與確認提示，唯讀暫存器一律拒絕寫入，危險暫存器需明確確認，且預設在 kernel 驅動綁定中拒絕執行（見「安全與限制」）。

## 功能特色

- 輸入 PCI BDF（支援省略 domain 的短格式，如 `04:00.0`），自動驗證格式、確認裝置為 NVMe 並定位 BAR0；BDF 格式錯誤、裝置不存在、BAR0 太小都給清楚錯誤訊息而非 traceback
- 唯讀 dump 全部 Controller Registers：CAP、VS、INTMS/INTMC、CC、CSTS、NSSR、AQA、ASQ、ACQ、CMBLOC/CMBSZ、BPINFO/BPRSEL/BPMBL、CMBMSC/CMBSTS/CMBEBS/CMBSWTP、NSSD、CRTO、PMRCAP/PMRCTL/PMRSTS/PMREBS/PMRSWTP/PMRMSCL/PMRMSCU，逐欄位顯示 bit 範圍、RO/RW/WO 屬性與解碼值；WO 暫存器（INTMC、NSSR）明確跳過並註明原因
- 附人類可讀換算：VS 版本字串（如 `1.2.1`）、MQES+1 佇列深度、CAP.TO 與 CRTO 逾時、doorbell 間距、MPS 位元組數、SHST／BRS／PMR HSTS 狀態文字、ASQ/ACQ 與 BPMBL 基底位址、CMB 大小與 BAR 偏移、CMB/PMR 彈性緩衝大小與持續寫入吞吐量、Boot Partition 大小
- 僅使用 Python 標準庫，單檔即可攜帶至測試機執行
- 透過 sysfs `resource0` 存取，無需 `/dev/mem` 或第三方工具
- 子命令化 CLI：`dump`（預設，向後相容舊用法 `-s BDF`）、`snapshot`、`diff`、`decode`、`info`、`doorbell`、`watch`、`list`、`cc`、`write`、`reset`、`shutdown`
- `snapshot`：把暫存器原始值與逐欄解碼輸出為 JSON 快照（schema `simpleNVMe-snapshot/1`，含 BDF、UTC 時間戳、每暫存器的 raw 值與欄位清單），可寫入檔案（`-o`）或輸出到 stdout
- `diff`：比對兩份快照 JSON，逐欄列出變化（舊值→新值）；`--json` 輸出機器可讀格式（schema `simpleNVMe-diff/1`）；結束碼區分有無差異
- `decode`：離線解碼，不需硬體——讀快照 JSON 以現行欄位表重新解碼 raw 值（舊版快照或欄位記錄被改過也正確），或以 `--binary` 解碼原始 BAR0 映像檔（截斷映像會標記缺少的暫存器並警告）；`dump --from-file` 為等效用法
- `info`：一頁摘要——版本、MQES、逾時（CAP.TO／CRTO）、MPS 範圍、功能位、CC/CSTS 狀態、admin queue 大小與基底、CMB/PMR 摘要、Q0 門鈴位址
- `doorbell`：依 CAP.DSTRD 計算 SQyTDBL／CQyHDBL 位址（`0x1000 + 2y×stride`／`0x1000 + (2y+1)×stride`，stride = 2^(2+DSTRD)），可從 `--dstrd`、實機 `-s` 或快照 `--from-file` 取得 DSTRD；`--value` 可解碼門鈴暫存器值（SQT/CQH）
- `watch`：定時輪詢指定暫存器（預設 CSTS、CC），只在變化時輸出並附欄位級差異；`--interval`／`--count` 控制節奏，`--json` 輸出 JSONL 事件，Ctrl-C 乾淨結束
- `list`：掃描 sysfs 列出 NVMe PCI 裝置與其綁定驅動
- `cc`：顯示 CC 逐欄解碼與合法性檢查；`cc --set css=0,iosqes=6,iocqes=4` 以欄位名做 read-modify-write，寫入前依 CAP 驗證（MPS 範圍、SHN 保留值、IOSQES/IOCQES 最低值、CSS/AMS/CRIME 支援度），不合法拒絕寫入（`--force-invalid` 可覆寫），寫入後讀回驗證
- `write`：以名稱寫入單一暫存器（如 `write -s BDF INTMS 0x5`）；唯讀暫存器拒絕、值超出寬度拒絕、危險暫存器（CC、NSSR、NSSD、INTMS/INTMC、BPRSEL、BPMBL、CMBMSC、PMRCTL、PMRMSCL/U）需確認，寫入後讀回驗證（WO 暫存器除外）
- `reset`：Controller Reset（`CC.EN` 0→1）與 NVM Subsystem Reset（寫 `NSSR` magic 值 `0x4E564D65`，需 `CAP.NSSRS=1`）。兩者都會先擷取並驗證 `AQA`/`ASQ`/`ACQ`，在 `CSTS.RDY=0`（或 `NSSRO=1`）後、重新 `EN=1` 前把 admin queue 暫存器寫回並讀回驗證——reset 可能清除它們，嚴格照規範的控制器在未設定 admin queue 時可能拒絕啟用；擷取到的值不可用（如 ASQ 基底為 0）時預設在寫入任何暫存器前中止（`--allow-invalid-admin-queues` 可改為警告後繼續）。逾時預設取 `CAP.TO`×500ms，啟用等待優先用 `CRTO`（CRWMT／CRIMT）；寫入前顯示步驟並要求確認（`--yes` 可跳過），驅動綁定中預設拒絕（`--force` 可覆寫），reset 後自動 dump 驗證
- `shutdown`：Controller Shutdown（設定 `CC.SHN`，監控 `CSTS.SHST=2` 後清 `EN`）與 NVM Subsystem Shutdown（寫 `NSSD` 的 `"Nrml"`／`"Abpt"` magic，需 `CAP.NSSS=1`）
- 主要子命令支援 `--json` 機器可讀輸出（dump/decode 為 snapshot schema、diff 為 diff schema、watch 為 JSONL、reset/shutdown 為結果物件）
- 適合韌體 bring-up、規範比對與硬體除錯；reset 前後各拍一份快照再 `diff`，即可量化 reset 造成的狀態變化

## 前置需求

- 作業系統：Linux（使用 sysfs PCI 介面與 `mmap`）
- Python 3.8 以上（僅標準庫）
- 權限需求：讀取 `/sys/bus/pci/devices/<BDF>/resource0` 通常需要 root／sudo
- 硬體需求：一顆 NVMe SSD（PCI class `0x0108`）；可用 `lspci` 或本工具的 `list` 先查 BDF。無硬體時可用 `decode`／`diff`／`doorbell --dstrd` 與單元測試驗證解碼邏輯（見「測試」）
- 注意：Linux 下唯讀的 `dump`／`snapshot`／`watch` 同樣需先解除 kernel `nvme` 驅動綁定——驅動綁定時 kernel 會拒絕 sysfs `resource0` 的 mmap（EINVAL）與 read（EIO），程式會在錯誤訊息中附上 unbind 指令（`echo <BDF> > /sys/bus/pci/drivers/nvme/unbind`）；寫入操作（`reset`／`shutdown`／`cc --set`／`write`）同樣必須先解除驅動綁定，程式在驅動綁定中預設拒絕（`--force` 才覆寫），且必須確認該裝置上沒有掛載中的檔案系統

## 建置 / 安裝

無需建置或安裝，取得原始碼後直接執行：

```bash
git clone https://github.com/straytale/simpleNVMe.git
cd simpleNVMe
python3 simpleNVMe.py -h
```

## 使用方式

```bash
python3 simpleNVMe.py list                                  # 列出 NVMe 裝置
sudo python3 simpleNVMe.py -s 04:00.0                       # 舊用法，等同 dump
sudo python3 simpleNVMe.py dump -s 04:00.0 --json           # JSON 輸出
sudo python3 simpleNVMe.py dump -s 04:00.0 --reg CC,CSTS    # 只看指定暫存器
sudo python3 simpleNVMe.py info -s 04:00.0                  # 一頁摘要
sudo python3 simpleNVMe.py snapshot -s 04:00.0 -o before.json
python3 simpleNVMe.py decode before.json                    # 離線解碼快照
python3 simpleNVMe.py decode bar0.bin --binary              # 離線解碼 BAR0 映像
python3 simpleNVMe.py diff before.json after.json           # diff 不需硬體與 sudo
python3 simpleNVMe.py doorbell --qid 0 --count 4 --dstrd 1  # 門鈴位址
sudo python3 simpleNVMe.py watch -s 04:00.0 --interval 0.5  # 監看 CSTS/CC 變化
sudo python3 simpleNVMe.py cc -s 04:00.0                    # 顯示 CC 與合法性
sudo python3 simpleNVMe.py cc -s 04:00.0 --set iosqes=6,iocqes=4
sudo python3 simpleNVMe.py write -s 04:00.0 INTMS 0x5       # 受護欄保護的寫入
sudo python3 simpleNVMe.py reset -s 04:00.0                 # Controller Reset
sudo python3 simpleNVMe.py reset -s 04:00.0 --method subsystem
sudo python3 simpleNVMe.py shutdown -s 04:00.0              # Normal Shutdown
```

子命令：

| 子命令 | 說明 |
|---|---|
| `dump` | 唯讀 dump 並逐欄解碼 Controller Registers（預設；無子命令的舊用法 `-s BDF` 等同此命令，子命令寫在參數前後皆可）。`--from-file` 改讀快照 JSON，`--reg` 只顯示指定暫存器，`--json` 輸出 snapshot schema JSON |
| `snapshot` | 唯讀擷取暫存器，輸出 JSON 快照（schema `simpleNVMe-snapshot/1`：BDF、UTC 時間戳、每暫存器的 `raw`／`raw_hex`／逐欄解碼；WO 暫存器 `raw` 為 `null` 並標記 `skipped`） |
| `diff` | 比對兩份快照 JSON，列出有變化的暫存器與欄位（舊值→新值）；不存取硬體。`--json` 輸出 `simpleNVMe-diff/1` |
| `decode` | 離線解碼：快照 JSON（以現行欄位表重解 raw 值）或 `--binary` 原始 BAR0 映像（截斷時標記缺少的暫存器）。`--reg`、`--json` 同 dump |
| `info` | 一頁摘要：版本、能力、逾時、CC/CSTS、admin queues、CMB/PMR、Q0 門鈴。支援 `--from-file` 與 `--json` |
| `doorbell` | 計算 SQ/CQ 門鈴位址。DSTRD 來源：`--dstrd`、`-s` 實機或 `--from-file` 快照；`--qid`／`--count` 選佇列範圍，`--value`＋`--kind sq\|cq` 解碼門鈴值 |
| `watch` | 輪詢 `--regs`（預設 `CSTS,CC`），只輸出變化（附欄位差異）；`--interval` 秒、`--count` 次數（0 = 直到 Ctrl-C）；`--json` 輸出 JSONL。WO 暫存器不可監看 |
| `list` | 列出 sysfs 下的 NVMe PCI 裝置與綁定驅動（`--sysfs-root` 可改根目錄） |
| `cc` | 無 `--set` 時顯示 CC 解碼與合法性檢查；`--set 名=值,...` 做 read-modify-write（可編輯 `en/css/mps/ams/shn/iosqes/iocqes/crime`），寫入前依 CAP 驗證 |
| `write` | 寫入單一暫存器：`write -s BDF REG VALUE`（十進位或 `0x` 十六進位）。唯讀拒絕、危險暫存器需確認、寫後讀回驗證 |
| `reset` | `--method controller`（預設）：擷取並驗證 AQA/ASQ/ACQ → `CC.EN` 0→等 RDY=0→寫回並驗證 admin queues→`EN=1`→等 RDY=1；`--method subsystem`：寫 `NSSR=0x4E564D65`（需 `CAP.NSSRS=1`）→等 NSSRO=1→寫回 admin queues→重新啟用。寫入前顯示步驟並要求確認，成功後自動 dump |
| `shutdown` | `--method normal`（預設）／`abrupt`：設 `CC.SHN`（01／10）→等 SHST=2→清 EN→等 RDY=0；`subsystem-normal`／`subsystem-abrupt`：寫 `NSSD` magic（需 `CAP.NSSS=1`）→等 SHST=2 |

參數說明：

| 參數 | 說明 |
|---|---|
| `-s`, `--show BDF` | NVMe 裝置 PCI BDF；可省略 domain（`04:00.0` 會正規化為 `0000:04:00.0`），大小寫皆可 |
| `--from-file FILE` | `dump`／`info`／`doorbell` 改從快照 JSON 讀取，不存取硬體（與 `-s` 互斥） |
| `--reg A,B` | `dump`／`decode` 只顯示指定暫存器 |
| `--json` | 機器可讀輸出（格式見各子命令說明） |
| `-o`, `--output FILE` | `snapshot` 的輸出檔；省略時輸出到 stdout |
| `OLD NEW` | `diff` 的兩個快照檔（舊、新） |
| `--binary` | `decode` 把檔案當原始 BAR0 映像 |
| `--qid N` / `--count N` | `doorbell` 起始佇列 ID 與列出數量；`watch` 的 `--count` 為輪詢次數 |
| `--dstrd N` | `doorbell` 直接指定 CAP.DSTRD（0–15） |
| `--value V` / `--kind sq\|cq` | `doorbell` 解碼門鈴暫存器值 |
| `--interval SEC` / `--regs A,B` | `watch` 輪詢間隔與監看清單 |
| `--set 名=值,...` | `cc` 欄位編輯（如 `css=0,iosqes=6`）；`--force-invalid` 跳過合法性拒絕 |
| `REG VALUE` | `write` 的暫存器名與值（十進位或 `0x` 十六進位） |
| `--method ...` | `reset`：`controller`／`subsystem`；`shutdown`：`normal`／`abrupt`／`subsystem-normal`／`subsystem-abrupt` |
| `--allow-invalid-admin-queues` | `reset` 在 AQA/ASQ/ACQ 不可用時改為警告後繼續（預設中止且不寫入） |
| `--yes` | 跳過互動確認（仍印出步驟與警告；腳本中使用前請自行確保裝置可寫入） |
| `--force` | 寫入操作在 kernel 驅動綁定中仍執行（預設拒絕；強烈不建議） |
| `--timeout SEC` | `reset`／`shutdown` 每段輪詢的逾時秒數；預設 `CAP.TO`×500ms（`CAP.TO=0` 時 5 秒），reset 啟用等待優先用 `CRTO` |
| `--poll-interval SEC` | 輪詢 `CSTS` 的間隔秒數，預設 `0.01` |
| `-h`, `--help` | 顯示說明（各子命令另有自己的 `-h`） |

結束碼：

| 情境 | 結束碼 |
|---|---|
| 成功（`diff` 無差異） | `0` |
| `diff` 有差異 | `1` |
| 裝置不存在、非 NVMe、權限不足、讀取失敗、BAR0 太小 | `1` |
| 寫入被使用者取消、驅動綁定中拒絕、reset/shutdown 逾時、`CSTS.CFS=1`、Subsystem Reset/Shutdown 不支援、admin queue 不可用（reset 中止）、寫入讀回驗證失敗 | `1` |
| 參數格式錯誤（BDF 格式、未知暫存器、欄位賦值不合法、CC 驗證不通過、寫入唯讀暫存器、值超出寬度等）、快照檔不存在或格式不符 | `2` |

錯誤訊息輸出至 stderr。

### 輸出範例

以下為**範例輸入**（一組手算的暫存器值：CAP `0x00000021040101FF`、VS `0x00010201`、CC `0x00460001`、CSTS `0x00000001`、AQA `0x003F003F`、ASQ `0x0000000020000000`、ACQ `0x0000000020010000`、CMBLOC `0x0001000A`、CMBSZ `0x0001011F`、BPINFO `0x82000040`、BPRSEL `0x00008004`、BPMBL `0x00000000ABCD0000`、CMBMSC `0x0000000012345003`、CMBEBS `0x00000812`、CMBSWTP `0x00000303`、CRTO `0x000A0014`、PMRCAP `0x01050D98`、PMRCTL `0x00000001`、PMREBS `0x00000401`、PMRSWTP `0x00000202`、PMRMSCL `0xABCDE002`、PMRMSCU `0x12345678`，其餘為 0）依本程式解碼邏輯產生的輸出（節錄），欄位值皆可由範例輸入逐欄推得；實際裝置數值會依硬體而異。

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
         -- [47:46] [RO] CPS : 0x0
         -- [51:48] [RO] MPSMIN : 0x0
         -- [55:52] [RO] MPSMAX : 0x0
         -- [56:56] [RO] PMRS : 0x0
         -- [57:57] [RO] CMBS : 0x0
         -- [58:58] [RO] NSSS : 0x0
         -- [59:59] [RO] CRWMS : 0x0
         -- [60:60] [RO] CRIMS : 0x0
         -- [63:61] [RO] RESERVED : 0x0
         -> MQES+1 = 512 entries, TO = 2000 ms, doorbell stride = 8 bytes
[0x14] [CC] : 0x00460001
         -- [0:0] [RW] EN : 0x1
         -- [3:1] [RO] RESERVED : 0x0
         -- [6:4] [RW] CSS : 0x0
         -- [10:7] [RW] MPS : 0x0
         -- [13:11] [RW] AMS : 0x0
         -- [15:14] [RW] SHN : 0x0
         -- [19:16] [RW] IOSQES : 0x6
         -- [23:20] [RW] IOCQES : 0x4
         -- [24:24] [RW] CRIME : 0x0
         -- [31:25] [RO] RESERVED : 0x0
         -> SQ entry = 64 bytes, CQ entry = 16 bytes, MPS = 4096 bytes
[0x38] [CMBLOC] : 0x0001000A
         -- [2:0] [RO] BIR : 0x2
         -- [3:3] [RO] CQMMS : 0x1
         -- [4:4] [RO] CQPDS : 0x0
         -- [5:5] [RO] CDPMLS : 0x0
         -- [6:6] [RO] CDPCILS : 0x0
         -- [7:7] [RO] CDMMMS : 0x0
         -- [8:8] [RO] CQDA : 0x0
         -- [11:9] [RO] RESERVED : 0x0
         -- [31:12] [RO] OFST : 0x10
         -> BAR2 offset 0x100000
[0x3C] [CMBSZ] : 0x0001011F
         -- [0:0] [RO] SQS : 0x1
         -- [1:1] [RO] CQS : 0x1
         -- [2:2] [RO] LISTS : 0x1
         -- [3:3] [RO] RDS : 0x1
         -- [4:4] [RO] WDS : 0x1
         -- [7:5] [RO] RESERVED : 0x0
         -- [11:8] [RO] SZU : 0x1
         -- [31:12] [RO] SZ : 0x10
         -> CMB size = 1048576 bytes
[0x40] [BPINFO] : 0x82000040
         -- [14:0] [RO] BPSZ : 0x40
         -- [23:15] [RO] RESERVED : 0x0
         -- [25:24] [RO] BRS : 0x2
         -- [30:26] [RO] RESERVED : 0x0
         -- [31:31] [RO] ABPID : 0x1
         -> Boot Partition size = 8192 KiB, BRS: Boot Partition read completed successfully
[0x68] [CRTO] : 0x000A0014
         -- [15:0] [RO] CRWMT : 0x14
         -- [31:16] [RO] CRIMT : 0xA
         -> CRWMT = 10 s, CRIMT = 5 s
[0xE00] [PMRCAP] : 0x01050D98
         -- [2:0] [RO] RESERVED : 0x0
         -- [3:3] [RO] RDS : 0x1
         -- [4:4] [RO] WDS : 0x1
         -- [7:5] [RO] BIR : 0x4
         -- [9:8] [RO] PMRTU : 0x1
         -- [13:10] [RO] PMRWBM : 0x3
         -- [15:14] [RO] RESERVED : 0x0
         -- [23:16] [RO] PMRTO : 0x5
         -- [24:24] [RO] CMSS : 0x1
         -- [25:31] [RO] RESERVED : 0x0
         -> BAR4, PMRTO = 5 x minutes
...
```

`info` 對同一組範例輸入的輸出：

```
NVMe controller 0000:04:00.0
Version: 1.2.1
MQES: 512 entries max per queue
CAP.TO: 2000 ms
CRTO: CRWMT 10 s, CRIMT 5 s
Doorbell stride: 8 bytes
MPS range: 4096..4096 bytes
Features: NSSRS=0 NSSS=0 CMBS=0 PMRS=0 BPS=0
CC: EN=1 CSS=0 MPS=4096 AMS=0 SHN=0 IOSQES=6 IOCQES=4 CRIME=0
CSTS: RDY=1 CFS=0 SHST=0 (Normal operation (no shutdown in progress)) NSSRO=0
Admin queues: ASQ 64 entries @ 0x20000000, ACQ 64 entries @ 0x20010000
CMB: supported=False size=1048576 BAR2 offset=1048576
PMR: supported=False BAR4 CMSS=1
Doorbell Q0: SQ0TDBL @ 0x1000, CQ0HDBL @ 0x1008
```

`doorbell --qid 0 --count 2 --dstrd 1` 的輸出：

```
Q0: SQ0TDBL @ 0x1000, CQ0HDBL @ 0x1008 (stride 8 bytes, DSTRD=1)
Q1: SQ1TDBL @ 0x1010, CQ1HDBL @ 0x1018 (stride 8 bytes, DSTRD=1)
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
      "missing": false,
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

無差異時輸出 `No differences: all registers match.`，結束碼 `0`，可直接用在腳本判斷 reset 前後狀態是否一致。`diff --json` 輸出 `{"schema": "simpleNVMe-diff/1", "change_count": ..., "changes": [...]}`，結束碼規則相同。

### reset 範例

以下為同一組**合成資料（mock 暫存器空間）**跑 `reset --method subsystem --yes` 的實測輸出節錄（mock 會依 `CC.EN`／`NSSR` 寫入同步更新 `CSTS`，並在 reset 時清除 AQA/ASQ/ACQ 以模擬嚴格控制器，但不模擬真實硬體的時序；實機行為未驗證）：

```
Reset plan for 0000:04:00.0 (method: subsystem):
  1. Read CAP; abort without writing if CAP.NSSRS=0
  2. Capture AQA/ASQ/ACQ and validate them; abort before writing if unusable
  3. Read CC (saved for re-enable)
  4. Write NSSR = 0x4E564D65 ("NVMe") to trigger subsystem reset
  5. Poll CSTS.NSSRO until 1 (timeout applies)
  6. Write AQA/ASQ/ACQ back and verify by read-back (subsystem reset clears them)
  7. Write CC with EN set (other CC bits preserved)
  8. Poll CSTS.RDY until 1 (timeout applies); check CSTS.CFS and re-verify AQA/ASQ/ACQ
  9. Dump all registers to verify the post-reset state
  10. Note: I/O queues are gone after a subsystem reset; the host driver must recreate them before I/O resumes
WARNING: reset interrupts device operation. ...
  CAP.NSSRS=1; writing NSSR=0x4E564D65 ("NVMe")
  waiting for CSTS.NSSRO=1
  re-enabling controller (CC.EN=1)
  restoring admin queues: AQA=0x003F003F ASQ=0x0000000020000000 ACQ=0x0000000020010000
  setting CC.EN
  waiting for CSTS.RDY=1
Reset complete; CSTS=0x00000011 (RDY=1). Post-reset dump:
...
[0x1C] [CSTS] : 0x00000011
         -- [0:0] [RO] RDY : 0x1
         -- [4:4] [RO] NSSRO : 0x1
```

不加 `--yes` 時，步驟與警告印出後會出現 `Proceed with reset? [y/N]` 提示，輸入 `y`／`yes` 才寫入，否則中止且不寫入任何暫存器。`reset --json` 把步驟與日誌改印到 stderr，stdout 只輸出 JSON 結果（含 post-reset 快照）。

## 專案結構

| 檔案 | 說明 |
|---|---|
| `simpleNVMe.py` | 主程式：NVMe 2.x 欄位表（28 個暫存器）、純解碼函式、門鈴計算、暫存器收集／快照／比對／離線解碼、info 摘要、watch 輪詢、CC 欄位編輯與驗證、受護欄保護的寫入、reset／shutdown 流程（皆含 admin queue 擷取／驗證／寫回）、sysfs `resource0` mmap 存取與子命令 CLI |
| `test_simpleNVMe.py` | 單元測試（標準庫 `unittest`，無需硬體）：已知向量解碼＋假暫存器空間（`FakeMem`，模擬嚴格控制器的 reset 清除 admin queue 行為）驗證 snapshot／diff／decode／watch／reset／shutdown／寫入護欄 |
| `README.md` | 本文件 |
| `LICENSE` | MIT 授權全文 |
| `.gitignore` | Python 產物排除清單 |

## 運作原理

- 以 BDF 組出 sysfs 路徑，先讀 `/sys/bus/pci/devices/<BDF>/class` 確認 PCI class 為 `0x0108`（Mass Storage / NVM），再開啟同目錄的 `resource0` 並 `mmap` BAR0（長度對齊系統 page size，涵蓋至 `0xE18` 的 PMR 暫存器；BAR0 小於 `0xE1C` 時明確報錯）：唯讀路徑用 `O_RDONLY`＋`PROT_READ`，寫入路徑用 `O_RDWR`＋`PROT_READ|PROT_WRITE`。
- 核心是表格式欄位定義 `NVME_REGS`：每個暫存器記錄 offset、寬度（4 或 8 bytes）與欄位表 `(lo, hi, 名稱, RO/RW/WO)`，欄位 bit 範圍依 NVMe Base Specification 2.0c/2.1 的 Controller Registers 定義（CAP 的 CPS/PMRS/CMBS/NSSS/CRWMS/CRIMS 與 CMBLOC/CMBSZ 皆為 2.x 版面，與 1.4 不同）。欄位表本身有自檢函式 `validate_field_tables()` 驗證無重疊、未超寬，單元測試會跑它。
- 解碼邏輯抽成純函式 `decode_reg(val, fields)`，與 I/O 分離，因此可用已知暫存器值離線驗證，不需硬體。門鈴位址（`sq_doorbell_offset`／`cq_doorbell_offset`／`decode_doorbell_offset`）與 CC 欄位編輯（`cc_with_fields`／`validate_cc`）同樣是純函式。
- WO 暫存器（INTMC、NSSR）讀值無意義，dump／snapshot 時明確跳過；ASQ/ACQ/BPMBL 解碼出佇列／緩衝基底位址（bits 63:12）。
- 暫存器收集抽成 `collect_registers(mem)`：`dump` 格式化、`snapshot` 序列化（`build_snapshot`）、`diff` 比對（`diff_snapshots`，欄位以 `(name, lo, hi)` 配對，重複的 RESERVED 不會混淆）、`info` 摘要（`build_info`）都共用同一份收集結果。離線路徑以 `registers_from_snapshot()` 從快照 raw 值重建（以現行欄位表重解）或以 `MemoryImage` 包裝原始 BAR0 映像走同一條收集路徑。
- 快照載入 `load_snapshot()` 做結構驗證：JSON 語法錯誤（附行列位置）、schema 不符、raw 值型別／寬度錯誤、欄位記錄損壞都轉成清楚的 `ValueError` 訊息，CLI 以結束碼 2 報錯，不噴 traceback。
- 寫入護欄集中在 `write_register_checked()`：唯讀暫存器（全部欄位 RO）一律拒絕；危險暫存器需 `confirm=True`（CLI 僅在互動確認或 `--yes` 後傳入）；值先做寬度檢查；可讀暫存器寫入後以可寫欄位遮罩讀回驗證，不符報錯。`cc --set` 另在寫入前以 `validate_cc()` 對 CAP 做合法性檢查。
- reset 流程是對映射物件操作的函式（`controller_reset`／`subsystem_reset`＋`wait_for_csts` 輪詢）：先 `capture_admin_queues()`＋`validate_admin_queues()` 擷取並驗證 AQA/ASQ/ACQ（基底為 0、佇列大小超過 CAP.MQES、未依 CC.MPS 頁面對齊、ASQ=ACQ 皆為不可用），不可用時預設在任何寫入前中止；disable 後以 `restore_admin_queues()` 寫回（保留欄位遮罩後的值）並讀回驗證，才設 `EN=1`，RDY=1 後再驗證一次 admin queues 未被改動。逾時預設取 `CAP.TO`×500ms，啟用等待優先用 `CRTO`（`CC.CRIME=1` 時用 CRIMT，否則 CRWMT）。shutdown 流程同理抽成 `shutdown_controller()`／`subsystem_shutdown()`。輪詢的 sleep／時鐘可注入，單元測試以假時鐘確定性地驗證等待與逾時路徑。CLI 層的 `mem_factory` 同樣可注入，測試因此能在無硬體下跑完整子命令流程。
- `watch_registers()` 以注入的 `read_fn` 輪詢，首輪輸出 initial 事件，之後只輸出變化事件（含欄位級差異）；Ctrl-C 被捕捉後乾淨結束。watch 不處理溫度——BAR0 Controller Registers 沒有溫度欄位，溫度需走 Get Log Page（SMART/Health），不在本工具範圍。
- CLI 以 argparse subparsers 實作；`normalize_argv` 把無子命令的舊用法（`-s BDF`）補上預設 `dump`，子命令寫在參數前後皆可。

## 安全與限制

- 唯讀路徑（`dump`／`snapshot`／`info`／`watch`／`cc` 顯示）全程唯讀（`O_RDONLY` + `PROT_READ`），不會寫入裝置；`decode`／`diff`／`doorbell --dstrd`／`list` 不存取硬體。只有 `reset`／`shutdown`／`cc --set`／`write` 會以可寫映射（`O_RDWR` + `PROT_READ|PROT_WRITE`）寫入。
- 唯讀不代表可在驅動綁定下執行：Linux 下 kernel `nvme` 驅動綁定時會拒絕 sysfs `resource0` 的 mmap（EINVAL）與 read（EIO），唯讀命令執行前同樣需先解除綁定（`echo <BDF> > /sys/bus/pci/drivers/nvme/unbind`）；遇到這兩種錯誤時，程式會在錯誤訊息中附上該 unbind 指令。
- **寫入會中斷裝置運作**：`reset`／`shutdown`／改 `CC`／寫危險暫存器都可能使進行中的 I/O 失敗、掛載中的檔案系統損毀。寫入前必須確認該裝置上沒有掛載中的檔案系統、沒有進行中的 I/O，並先解除 kernel `nvme` 驅動綁定；程式在驅動綁定中預設拒絕寫入，`--force` 覆寫此保護的風險自負。
- 寫入護欄：唯讀暫存器（CAP、VS、CSTS、CMBLOC/CMBSZ、BPINFO、CMBSTS/CMBEBS/CMBSWTP、CRTO、PMRCAP、PMRSTS、PMREBS/PMRSWTP）一律拒絕寫入；危險暫存器（CC、NSSR、NSSD、INTMS/INTMC、BPRSEL、BPMBL、CMBMSC、PMRCTL、PMRMSCL/U）需互動確認或 `--yes`；所有寫入先做寬度／範圍檢查，可讀暫存器寫後讀回驗證。`cc --set` 另做 CAP 合法性驗證，不通過時拒絕（`--force-invalid` 覆寫，風險自負）。
- reset 寫入前會印出完整步驟與警告並要求確認（`--yes` 跳過確認但不跳過警告輸出）；Subsystem Reset 在 `CAP.NSSRS=0`、Subsystem Shutdown 在 `CAP.NSSS=0` 時不寫入任何暫存器直接報錯。
- **reset 的 admin queue 行為**：reset 前擷取 AQA/ASQ/ACQ 並驗證（基底為 0、佇列大小超過 CAP.MQES、未依 CC.MPS 對齊、ASQ 與 ACQ 同址皆視為不可用），不可用時預設中止且不寫入任何暫存器（`--allow-invalid-admin-queues` 改為警告後繼續，但若控制器因此無法就緒，逾時路徑會明確報錯，不會假裝成功）。reset 後在 `EN=1` 前寫回擷取到的值（保留位遮罩後）並讀回驗證，`RDY=1` 後再驗證一次。注意：本工具恢復的是 reset 前的 admin queue 設定；I/O queues 在 reset 後不存在，I/O 恢復仍需 host 驅動重新建立（通常重新綁定驅動即可）；reset 後的 dump 是驗證 `CSTS.RDY=1` 與狀態，不是 I/O 可用證明。
- reset／shutdown 逾時（`CSTS` 未在預算內達預期狀態）或 `CSTS.CFS=1` 時以非零結束碼報錯；逾時發生在重新啟用階段時，`CC.EN` 已寫入但裝置未確認就緒，不可假設裝置可用。
- shutdown 後控制器處於停用狀態，需 reset／重新啟用或重新綁定驅動才能恢復 I/O；Subsystem Shutdown 影響整個 NVM subsystem（或 domain，視 CAP.CPS），範圍比單一控制器大。
- 暫存器覆蓋：BAR0 Controller Registers `0x00`–`0x68` 與 `0xE00`–`0xE18`（NVMe 2.0c/2.1 標準清單全數）；門鈴區（`0x1000` 起）提供位址計算與值解碼，但不直接讀寫門鈴暫存器。NVMe 2.0c/2.1 標準 Controller Register 清單中沒有名為 `CMBRLS` 的暫存器（CMB 相關暫存器為 CMBLOC/CMBSZ/CMBMSC/CMBSTS/CMBEBS/CMBSWTP，皆已涵蓋）。
- 欄位表以 NVMe 2.x 為準：CAP 高位欄位（CPS、PMRS、CMBS、NSSS、CRWMS、CRIMS）與 CMBLOC/CMBSZ 版面與 NVMe 1.4 不同，1.4 裝置的這幾個暫存器解碼需自行對照 1.4 規格；其餘暫存器版面跨版本一致。
- 需 root／sudo 才能開啟 `resource0`；權限不足時程式會提示改用 sudo 並以非零結束碼退出。
- BAR0 未配置或裝置無回應時，CAP 可能讀到全 1（`0xFFFFFFFFFFFFFFFF`），程式會發出警告，欄位值在此情況下不可信。
- 離線 `decode --binary` 的映像若截斷，超出映像的暫存器標記為 missing 並警告，仍解碼可讀部分；映像小於 8 bytes（連 CAP 都不完整）時直接報錯。
- reset／shutdown／寫入的實機行為（真實 BAR0 可寫 mmap、裝置對 `CC.EN`／`NSSR`／`CC.SHN` 的反應時序、admin queue 寫回的實際效果）尚未在真實硬體驗證；邏輯層以 mock 暫存器空間測試涵蓋（見「測試」），首次實機使用請在可承受裝置中斷的環境進行。

## 測試

```bash
python3 -m unittest test_simpleNVMe -v
```

測試以標準庫 `unittest` 撰寫（目前 120 個測試），失敗時以非零結束碼報錯。**所有測試都不碰真實硬體**：解碼用手算已知向量，reset／snapshot／diff／decode／watch 用 bytearray 假暫存器空間（`FakeMem`，模擬嚴格控制器：`CC.EN` 清除時清掉 AQA/ASQ/ACQ、`EN=1` 時 admin queue 基底為 0 則 `CFS=1` 且永不就緒、`NSSR` magic 觸發 `NSSRO` 並清除 admin queues、`SHN`／`NSSD` 觸發 `SHST=2`）與假時鐘。覆蓋範圍：

- VS：`0x00010201` → 版本 `1.2.1`（MJR/MNR/TER 逐欄斷言）、`0x00020000` → `2.0.0`
- CAP：MQES/CQR/AMS/TO/DSTRD/NSSRS/CSS/BPS/CPS/MPSMIN/MPSMAX/PMRS/CMBS/NSSS/CRWMS/CRIMS 欄位位置（2.x 版面）
- CC：CSS/MPS/AMS/SHN/IOSQES/IOCQES/CRIME 欄位位置與寬度；CSTS：SHST、NSSRO、PP、ST 與 SHST 文字換算
- AQA、ASQ/ACQ 基底位址、CMBLOC（BIR/CQMMS/CQPDS/CDPMLS/CDPCILS/CDMMMS/CQDA/OFST）、CMBSZ（SQS/CQS/LISTS/RDS/WDS/SZU/SZ 與 CMB 大小換算，保留 SZU 拒絕）
- 新增暫存器逐欄向量：BPINFO、BPRSEL、BPMBL、CMBMSC、CMBSTS、CMBEBS、CMBSWTP、NSSD magic、CRTO、PMRCAP、PMRCTL、PMRSTS、PMREBS、PMRSWTP、PMRMSCL/U；欄位表自檢（無重疊、未超寬、28 個暫存器齊全與 offset 正確）；唯讀／危險分類
- 門鈴：stride 換算、SQ/CQ offset 公式、offset 反解 round-trip、SQT/CQH 值解碼、非法 qid/dstrd 拒絕
- `decode_reg` 遮罩行為、WO 暫存器標記、BDF 正規化與非法格式拒絕
- `write_reg`：寫入後讀回、超出暫存器寬度的值與越界 offset 拒絕（且不留下部分寫入）
- 寫入護欄：唯讀暫存器拒絕、危險暫存器未確認拒絕、一般 RW 寫入讀回驗證、WO 無讀回、超寬值拒絕
- CC 編輯：欄位 RMW、寬度與未知欄位拒絕、賦值字串解析、`validate_cc`（MPS 超範圍、SHN=3、IOSQES 過低）、`set_cc_fields` 拒絕不合法值且零寫入、`force` 覆寫
- Controller Reset：寫入順序（清 `EN`→等 `RDY=0`→寫回 AQA/ASQ/ACQ→設 `EN`→等 `RDY=1`，其餘 CC bits 保留）、admin queue 基底為 0 時中止且零寫入、非嚴格模式警告後逾時（不假裝成功）、寫回讀回驗證失敗報錯、`RDY` 永不就緒時的逾時路徑、reset 後 `CFS=1` 報錯、`CAP.TO`／`CRTO` 逾時換算（CRIME 切換 CRIMT）
- Subsystem Reset：寫入順序（`NSSR=0x4E564D65`→等 `NSSRO=1`→寫回 admin queues→設 `EN`→等 `RDY=1`）、`CAP.NSSRS=0` 時報錯且零寫入、magic 值位元組序
- Shutdown：normal／abrupt 的 SHN 值與寫入順序、已停用時報錯零寫入、Subsystem Shutdown magic 與 `CAP.NSSS=0` 拒絕
- snapshot：schema 欄位、JSON round-trip、WO 暫存器 `raw=null`、UTC 時間戳格式；載入驗證：截斷 JSON（附行列位置）、raw 型別錯誤、raw 超寬皆給清楚錯誤
- diff：欄位級變化（舊值→新值）、無差異、單邊缺少暫存器的報告、`--json` 輸出 schema 與結束碼
- 離線 decode：快照欄位被竄改時仍以 raw 重解、快照缺暫存器標記 missing、原始映像截斷時部分解碼＋警告、映像唯讀（寫入拒絕）
- watch：initial 事件、只輸出變化且附欄位差異、Ctrl-C 乾淨結束、WO／未知暫存器與非法間隔拒絕
- info 摘要欄位與文字格式；`list` 以暫存 sysfs 目錄驗證裝置過濾與驅動偵測
- CLI 端到端（注入假 `mem_factory`）：舊用法 `-s BDF` 等同 `dump`、`dump --json`／`--reg`／`--from-file`（含與 `-s` 衝突報錯）、snapshot→改暫存器→snapshot→diff 全流程與結束碼、snapshot 輸出到 stdout 為純 JSON、`decode` 快照與二進位映像（含截斷與檔案不存在）、`doorbell` 三種 DSTRD 來源與值解碼、`watch` 文字與 JSONL、`cc` 顯示／`--set` 成功與驗證拒絕／未確認不寫入、`write` 成功／唯讀拒絕／超寬拒絕／未確認不寫入、reset 未確認不寫入、`--yes` 寫入順序與 reset 後 dump、reset `--json` 日誌分流、admin queue 不可用時 CLI 中止、Subsystem Reset 不支援時 CLI 報錯且零寫入、shutdown CLI、壞 BDF 與 BAR 太小皆為乾淨錯誤（無 traceback）
- 驅動綁定錯誤提示：`resource0` 開啟／mmap 遇 EINVAL（22）或 EIO（5）時，`dump`／`snapshot` 錯誤訊息含 unbind 指令（實際 BDF）；其他 errno（如 EACCES 13）維持原訊息、不含 unbind 提示

## 授權

MIT License，見 [LICENSE](LICENSE)。欄位定義依 NVMe Base Specification 2.0c/2.1（NVM Express, Inc.）整理。
