import csv
import os
import re
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
from playwright.sync_api import Page, sync_playwright


BASE_DIR = Path(__file__).resolve().parent
KEYWORDS_FILE = BASE_DIR / "keywords.txt"
PROFILE_DIR = BASE_DIR / "chrome_profile"
OUTPUT_ROOT = BASE_DIR / "output"

BATCH_SIZE = 10
WAIT_AFTER_SUBMIT_SEC = 12
WAIT_BETWEEN_PAGES_SEC = 2.0
MAX_PAGES_PER_BATCH = 50

CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
]


def load_keywords(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"未找到关键词文件: {path}")
    items: list[str] = []
    seen: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        for part in line.split(","):
            kw = part.strip()
            if kw and kw.lower() not in seen:
                seen.add(kw.lower())
                items.append(kw)
    return items


def chunk_list(items: list[str], size: int) -> list[list[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def get_target_page(playwright_instance) -> Page:
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    context = playwright_instance.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        headless=False,
        args=CHROMIUM_ARGS,
        viewport={"width": 1366, "height": 860},
    )
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
    )
    page = context.pages[0] if context.pages else context.new_page()
    page.set_default_timeout(20000)
    page.goto("https://ads.google.com/aw/keywordplanner/home", wait_until="domcontentloaded")
    return page


def find_visible_keyword_input(page: Page):
    candidates = [
        page.locator("textarea[aria-label*='关键字'], textarea[aria-label*='关键词'], textarea[aria-label*='keyword' i]"),
        page.locator("input[aria-label*='关键字'], input[aria-label*='关键词'], input[aria-label*='keyword' i]"),
        page.locator("[contenteditable='true']"),
        page.locator("textarea"),
        page.locator("input[type='text']"),
        page.locator("input:not([type='hidden']):not([type='checkbox']):not([type='radio'])"),
    ]
    for loc in candidates:
        count = loc.count()
        for i in range(count):
            el = loc.nth(i)
            try:
                if el.is_visible() and el.is_enabled():
                    return el
            except Exception:
                continue
    return None


def click_discover_new_keywords(page: Page) -> None:
    if find_visible_keyword_input(page) is not None:
        return
    targets = [
        page.get_by_text(re.compile(r"发现新关键字|发现新关键词|Discover new keywords", re.I)),
        page.get_by_role("button", name=re.compile(r"发现新关键字|发现新关键词|Discover new keywords|获取关键字提示|Get keyword ideas", re.I)),
    ]
    for loc in targets:
        count = loc.count()
        for i in range(count):
            el = loc.nth(i)
            try:
                if el.is_visible():
                    el.scroll_into_view_if_needed()
                    el.click(force=True)
                    page.wait_for_timeout(1500)
                    if find_visible_keyword_input(page) is not None:
                        return
            except Exception:
                continue


def submit_seed_keywords(page: Page, batch_keywords: list[str]) -> None:
    page.wait_for_timeout(2000)
    click_discover_new_keywords(page)
    inp = find_visible_keyword_input(page)
    if inp is None:
        raise RuntimeError("未找到可用的种子关键词输入框，请确认当前位于关键字规划师输入页。")

    inp.click()
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")

    text_to_fill = "\n".join(batch_keywords)
    try:
        inp.fill(text_to_fill)
    except Exception:
        page.keyboard.type(text_to_fill, delay=20)

    submit_patterns = [
        "获取结果",
        "查看结果",
        "Get results",
        "搜索",
    ]
    clicked = False
    for text in submit_patterns:
        btn = page.get_by_role("button", name=re.compile(re.escape(text), re.I))
        for i in range(btn.count()):
            el = btn.nth(i)
            try:
                if el.is_visible() and el.is_enabled():
                    el.click()
                    clicked = True
                    break
            except Exception:
                continue
        if clicked:
            break

    if not clicked:
        page.keyboard.press("Enter")

    print(f"[WAIT] 已提交本批关键词，等待 {WAIT_AFTER_SUBMIT_SEC} 秒加载结果...")
    time.sleep(WAIT_AFTER_SUBMIT_SEC)


def extract_current_page_rows(page: Page, batch_idx: int, page_num: int, seed_keywords: list[str]) -> list[dict]:
    data = page.evaluate(
        """() => {
            const headers = [];
            const headerCells = document.querySelectorAll('table thead th, [role="columnheader"]');
            headerCells.forEach((th, idx) => {
                const txt = (th.innerText || th.textContent || '').replace(/\\s+/g, ' ').trim();
                headers.push(txt || `col_${idx}`);
            });

            const rows = [];
            const bodyRows = document.querySelectorAll('table tbody tr, [role="row"]');
            bodyRows.forEach((tr) => {
                if (tr.querySelector('th, [role="columnheader"]')) return;
                const cells = tr.querySelectorAll('td, [role="gridcell"]');
                if (!cells.length) return;
                const values = [];
                cells.forEach((td) => {
                    values.push((td.innerText || td.textContent || '').replace(/\\s+/g, ' ').trim());
                });
                if (values.some((v) => v.length > 0)) {
                    rows.push(values);
                }
            });
            return { headers, rows };
        }"""
    )

    headers = data.get("headers") or []
    raw_rows = data.get("rows") or []
    seed_str = ", ".join(seed_keywords)
    parsed: list[dict] = []

    for r_idx, vals in enumerate(raw_rows, start=1):
        row_obj = {
            "batch": batch_idx,
            "page": page_num,
            "row_in_page": r_idx,
            "seed_keywords": seed_str,
        }
        for c_idx, val in enumerate(vals):
            col_name = headers[c_idx] if c_idx < len(headers) and headers[c_idx] else f"col_{c_idx + 1}"
            if col_name in row_obj:
                col_name = f"{col_name}_{c_idx + 1}"
            row_obj[col_name] = val
        parsed.append(row_obj)

    return parsed


def click_next_page(page: Page) -> bool:
    before_snapshot = page.evaluate(
        """() => {
            const firstRow = document.querySelector('table tbody tr, [role="row"]');
            return firstRow ? (firstRow.innerText || '').trim() : '';
        }"""
    )

    next_patterns = [
        "下一页",
        "Next page",
        "Next",
    ]
    for text in next_patterns:
        btn = page.get_by_role("button", name=re.compile(re.escape(text), re.I))
        for i in range(btn.count()):
            el = btn.nth(i)
            try:
                if not el.is_visible():
                    continue
                disabled_attr = el.get_attribute("disabled")
                aria_disabled = el.get_attribute("aria-disabled")
                if disabled_attr is not None or aria_disabled == "true":
                    continue
                el.click()
                time.sleep(WAIT_BETWEEN_PAGES_SEC)
                after_snapshot = page.evaluate(
                    """() => {
                        const firstRow = document.querySelector('table tbody tr, [role="row"]');
                        return firstRow ? (firstRow.innerText || '').trim() : '';
                    }"""
                )
                if after_snapshot and after_snapshot != before_snapshot:
                    return True
            except Exception:
                continue

    return False


def save_batch_csv(rows: list[dict], batch_csv_path: Path) -> None:
    if not rows:
        batch_csv_path.write_text("", encoding="utf-8-sig")
        return

    fieldnames: list[str] = []
    seen_fields: set[str] = set()
    for r in rows:
        for k in r.keys():
            if k not in seen_fields:
                seen_fields.add(k)
                fieldnames.append(k)

    with batch_csv_path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def merge_outputs(output_dir: Path, timestamp: str) -> None:
    csv_files = sorted(output_dir.glob("batch_*.csv"))
    frames = []
    for fp in csv_files:
        if fp.stat().st_size == 0:
            continue
        try:
            df = pd.read_csv(fp, encoding="utf-8-sig")
            if not df.empty:
                frames.append(df)
        except Exception as e:
            print(f"[WARN] 读取 {fp.name} 失败: {e}")

    if not frames:
        print("[WARN] 没有可合并的有效抓取数据。")
        return

    merged = pd.concat(frames, ignore_index=True)
    first_col = merged.columns[4] if len(merged.columns) > 4 else merged.columns[-1]
    before_dedup = len(merged)
    merged = merged.drop_duplicates(subset=[first_col], keep="first").reset_index(drop=True)
    print(f"[MERGE] 原始行数: {before_dedup}，按首列 [{first_col}] 去重后: {len(merged)}")

    merged_csv = output_dir / f"All_Keywords_Merged_{timestamp}.csv"
    merged_xlsx = output_dir / f"All_Keywords_Merged_{timestamp}.xlsx"

    merged.to_csv(merged_csv, index=False, encoding="utf-8-sig")
    merged.to_excel(merged_xlsx, index=False)

    print(f"[DONE] 已生成 CSV: {merged_csv}")
    print(f"[DONE] 已生成 XLSX: {merged_xlsx}")


def main() -> None:
    keywords = load_keywords(KEYWORDS_FILE)
    batches = chunk_list(keywords, BATCH_SIZE)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = OUTPUT_ROOT / f"run_{timestamp}"
    run_dir.mkdir(parents=True, exist_ok=True)

    print(f"[INIT] 输出目录: {run_dir}")
    print(f"[INIT] 共 {len(keywords)} 个关键词，分为 {len(batches)} 批 (每批 {BATCH_SIZE} 个)")
    print(f"[INIT] DISPLAY={os.environ.get('DISPLAY', '')}")

    with sync_playwright() as p:
        page = get_target_page(p)
        print("[OK] 浏览器已启动，正在打开 Google 关键字规划师...")

        for idx, batch in enumerate(batches, start=1):
            print(f"\n================ 批次 {idx} / {len(batches)} ================")
            print(f"[BATCH] 种子词: {batch}")

            submit_seed_keywords(page, batch)

            input(
                "[暂停] 请在桌面浏览器确认登录/地区/语言/时间/每页行数，准备好后按 Enter 继续抓取..."
            )

            batch_rows: list[dict] = []
            page_num = 1
            while page_num <= MAX_PAGES_PER_BATCH:
                page_rows = extract_current_page_rows(page, idx, page_num, batch)
                print(f"[PAGE {page_num}] 提取到 {len(page_rows)} 行")
                batch_rows.extend(page_rows)

                has_next = click_next_page(page)
                if not has_next:
                    print(f"[BATCH {idx}] 已到达最后一页或未检测到翻页变化，停止翻页。")
                    break
                page_num += 1

            batch_file = run_dir / f"batch_{idx:02d}.csv"
            save_batch_csv(batch_rows, batch_file)
            print(f"[SAVE] 已保存批次文件: {batch_file} (共 {len(batch_rows)} 行)")

    merge_outputs(run_dir, timestamp)


if __name__ == "__main__":
    main()
