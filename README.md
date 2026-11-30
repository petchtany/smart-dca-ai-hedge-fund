# Smart DCA & AI CIO Dashboard (built on AI Hedge Fund)

ระบบช่วยวางแผนออมหุ้นอัจฉริยะ (**Smart DCA & Buy-the-Dip**) พร้อมบทวิเคราะห์ภาษาไทยจาก **AI Chief Investment Officer (CIO)**, กราฟ TradingView Lightweight Charts, เครื่องคิดเลขแบ่งเงินออมหลายสกุลเงิน, Macro Radar และระบบทดสอบย้อนหลัง (**3-Tier Limit Ladder Backtester**) พัฒนาต่อยอดบนฐานของ [`virattt/ai-hedge-fund`](https://github.com/virattt/ai-hedge-fund)

> **Disclaimer:** โปรเจกต์นี้จัดทำขึ้นเพื่อ **การศึกษาและวิจัยเท่านั้น** ไม่ใช่คำแนะนำการลงทุน ไม่มีการส่งคำสั่งซื้อขายจริง และผลการดำเนินงานในอดีตไม่ได้เป็นสิ่งยืนยันถึงผลตอบแทนในอนาคต

---

## ความสามารถหลัก (Smart DCA)

- **Dip Score & 3-Tier Limit Ladder:** คำนวณคะแนนความน่าช้อนจากเทคนิค (Wilder RSI, EMA 50/100/200, 52W Drawdown, Volume Profile, Fibonacci) ผสานพื้นฐาน (Forward P/E, PEG, Earnings Growth, ROE, FCF, Wall Street Consensus) และความเห็นทีม AI Hedge Fund
- **AI CIO ภาษาไทย (Smart TTL):** สรุปกลยุทธ์แยกเป็น Dip vs Trap, Valuation, Playbook แบ่งไม้ และความเสี่ยง พร้อมแคชอัตโนมัติ 7 วันหรือรีเฟรชเมื่อราคาขยับ ≥ 8%
- **เครื่องคิดเลขแบ่งเงินออมหลายสกุลเงิน:** รองรับงบ `USD` / `THB` และแปลงอัตราแลกเปลี่ยนสดสำหรับหุ้นหลายตลาด (`.BK`, `.T`, `.HK`, `.DE`, `.L` ฯลฯ)
- **Backtest ย้อนหลัง:** จำลอง Smart DCA บันได 3 ไม้ เทียบ Fixed DCA และ Benchmark **S&P 500 (`^GSPC`)** พร้อมคำนวณ **XIRR**, **Time-Weighted Max Drawdown (TWRR)**, ค่าธรรมเนียม (`0.10%`) และดอกเบี้ยเงินสดพัก (`3.0%/ปี`)
- **Cloud Sync & Hardened Server:** แคชด้วย SQLite + ซิงก์ขึ้น Supabase อัตโนมัติ, รองรับ Gzip compression, rate limiting, Admin Token modal และ background refresh เพื่อไม่ให้ timeout บน Render

---

## การติดตั้งและรันบนเครื่อง (Local)

```bash
git clone https://github.com/petchtany/smart-dca-ai-hedge-fund.git
cd smart-dca-ai-hedge-fund
python -m venv .venv

# Windows (PowerShell)
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# macOS / Linux
source .venv/bin/activate && pip install -r requirements.txt
```

คัดลอก [.env.example](.env.example) เป็น `.env` แล้วใส่คีย์อย่างน้อย 1 LLM provider (เช่น `GOOGLE_API_KEY`):

```bash
cp .env.example .env
```

### คำสั่งใช้งานหลัก

```bash
# ดึงราคาล่าสุด สร้างหน้า Dashboard และเปิดเซิร์ฟเวอร์ที่ http://127.0.0.1:8765
python trade_plan.py --refresh --serve

# รันเฉพาะ Web Server (เหมาะสำหรับ Render / Background)
python trade_plan.py --serve-only

# รัน Backtest ย้อนหลัง 3 ปีใน Terminal (รองรับ 1y, 2y, 3y, 5y)
python trade_plan.py --backtest 3y

# เพิ่ม / ลบหุ้นผ่าน CLI
python trade_plan.py --add AAPL PTT.BK
python trade_plan.py --remove TSLA
```

---

## การ Deploy บน Render + Supabase

1. สร้างโปรเจกต์บน Supabase และสร้างตารางสำหรับซิงก์แคชทั้ง 3 ตาราง:

```sql
create table if not exists smart_dca_watchlist (
  ticker text primary key,
  status text not null check (status in ('added', 'removed')),
  updated_at timestamptz not null default now()
);

create table if not exists smart_dca_fundamentals_cache (
  ticker text primary key,
  payload jsonb not null,
  updated_at timestamptz not null default now()
);

create table if not exists smart_dca_cio_cache (
  ticker text primary key,
  payload jsonb not null,
  price_at_analysis double precision,
  updated_at timestamptz not null default now()
);

create table if not exists smart_dca_holdings (
  ticker text primary key,
  shares double precision not null default 0,
  avg_cost double precision not null default 0,
  target_weight_pct double precision not null default 0,
  updated_at timestamptz not null default now()
);
```

2. Deploy ด้วย [render.yaml](render.yaml) และตั้ง Environment Variables บน Render:
   - `GOOGLE_API_KEY` (หรือ LLM provider อื่น)
   - `SUPABASE_URL` และ `SUPABASE_SERVICE_ROLE_KEY`
   - `SMART_DCA_ADMIN_TOKEN` (Render สร้างให้อัตโนมัติ)
   - `SMART_DCA_PROTECT_READ=1` (ค่าเริ่มต้นใน `render.yaml` เพื่อไม่ให้พอร์ตเปิดสาธารณะ)
3. ตั้ง GitHub Actions Secrets (`SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY`, `GOOGLE_API_KEY`) เพื่อให้ workflow [daily-cloud-sync.yml](.github/workflows/daily-cloud-sync.yml) และ [keep-supabase-alive.yml](.github/workflows/keep-supabase-alive.yml) ทำงานอัตโนมัติ

---

## การรัน AI Hedge Fund TUI (Upstream)

โปรเจกต์ยังคงความสามารถเดิมของ `aihf` (Paper trading & Backtesting terminal app) ครบถ้วน:

```bash
poetry install
poetry run aihf
```

## การทดสอบ (Testing)

```bash
pytest -v smart_dca/
# หรือรันทั้งโปรเจกต์เมื่อติดตั้ง dev dependencies แล้ว
pytest -v hedge_fund/ smart_dca/
```

## License

MIT License — ดูรายละเอียดใน [LICENSE](LICENSE)
