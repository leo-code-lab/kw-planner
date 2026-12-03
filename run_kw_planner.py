import os
import re
import time
from pathlib import Path
from datetime import datetime
import pandas as pd
from playwright.sync_api import sync_playwright, Page

# ================= 配置区（可根据网络与机器速度微调） =================
KEYWORDS_FILE = "keywords.txt"
BATCH_SIZE = 10  # Google Ads 每次最多支持 10 个种子关键词
CDP_URL = "http://127.0.0.1:9222"
KEYWORD_PLANNER_URL = "https://ads.google.com/aw/keywordplanner/home"

BASE_OUTPUT_DIR = Path("./output")

# 手动调整开关：
# True = 仅第 1 批提交查询后暂停一次，等你调好地区/语言/时间/每页行数，按 Enter 后全自动跑完所有批次
# False = 第 1 批也不暂停，全程全自动跑
PAUSE_AFTER_SUBMIT = True

# 翻页设置
ENABLE_PAGINATION = True     # True = 启用翻页循环；False = 只抓当前第一页
MAX_PAGES_PER_BATCH = 50     # 每批最多翻多少页，防止异常情况死循环

# 节奏与等待时间（秒）
STEP_PAUSE = 1.0             # 每次点击/输入后的常规缓冲时间
WAIT_AFTER_SEARCH = 10       # 点击“获取结果”后基础等待时间
WAIT_NEXT_PAGE = 18          # 点击下一页后等待渲染
# ====================================================================

EXTRACT_JS = """
async () => {
    const sleep = (ms) => new Promise(r => setTimeout(r, ms));

    const scrollContainers = [
        document.scrollingElement,
        ...Array.from(document.querySelectorAll('div')).filter(el => el.scrollHeight > el.clientHeight + 200)
    ];
    for (const box of scrollContainers.slice(0, 6)) {
        if (!box) continue;
        try {
            const maxH = box.scrollHeight;
            for (let y = 0; y <= maxH; y += 500) {
                box.scrollTo(0, y);
                await sleep(250);
            }
            box.scrollTo(0, maxH);
            await sleep(900);
            box.scrollTo(0, 0);
        } catch (e) {}
    }
    await sleep(600);

    const rowSelectors = ['ess-table-row', '.ess-table-row', 'div[role="row"]', 'tr'];
    let bestRows = [];
    for (const sel of rowSelectors) {
        const candidates = Array.from(document.querySelectorAll(sel)).filter(el => {
            const txt = (el.innerText || '').trim();
            const cellCount = el.querySelectorAll('[role="gridcell"], [role="cell"], td, .ess-cell, .particle-table-cell').length;
            return txt.length > 0
                && !txt.includes('平均每月搜索量')
                && !txt.includes('Avg. monthly searches')
                && cellCount >= 2;
        });
        if (candidates.length > bestRows.length) {
            bestRows = candidates;
        }
    }

    const seen = new Set();
    const results = [];

    for (const row of bestRows) {
        let cells = Array.from(row.querySelectorAll('[role="gridcell"], [role="cell"], td, .ess-cell, .particle-table-cell'))
            .map(c => (c.innerText || '').replace(/\\s+/g, ' ').trim());

        while (cells.length > 0 && cells[0] === '') {
            cells.shift();
        }
        if (cells.length < 2) {
            cells = (row.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
        }
        if (cells.length < 2) continue;

        const kw = cells[0];
        if (!kw || ['关键字', '关键字提示', 'Keyword', 'Keyword ideas'].includes(kw)) continue;

        const sig = cells.join('||');
        if (seen.has(sig)) continue;
        seen.add(sig);

        results.push(cells);
    }
    return results;
}
"""


def load_batches(filepath: str, batch_size: int) -> list[list[str]]:
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"找不到 {filepath}，请先创建并每行填入一个关键词。")
    with open(filepath, "r", encoding="utf-8") as f:
        words = [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]
    unique_words = list(dict.fromkeys(words))
    return [unique_words[i:i + batch_size] for i in range(0, len(unique_words), batch_size)]


def safe_goto(page: Page, url: str):
    """安全跳转，避免因部分子资源未加载完而抛导航异常"""
    try:
        page.goto(url, wait_until="commit", timeout=60000)
    except Exception as e:
        print(f"  [提示] 页面跳转状态提示: {e}")
    time.sleep(6)


def attach_existing_page(p) -> Page:
    """接管已开启 --remote-debugging-port=9222 的当前浏览器"""
    browser = p.chromium.connect_over_cdp(CDP_URL)
    if not browser.contexts:
        raise RuntimeError("未检测到浏览器上下文，请确认浏览器已带 --remote-debugging-port=9222 启动。")
    context = browser.contexts[0]

    target_page = None
    for pg in context.pages:
        try:
            if "ads.google.com" in (pg.url or ""):
                target_page = pg
                break
        except Exception:
            continue

    if target_page is None:
        target_page = context.pages[0] if context.pages else context.new_page()
        if "ads.google.com" not in (target_page.url or ""):
            safe_goto(target_page, KEYWORD_PLANNER_URL)

    target_page.bring_to_front()
    target_page.set_default_timeout(30000)
    return target_page


def find_visible_keyword_input(page: Page):
    """查找已展开且可见的关键词输入框（排除网站网址框与顶部全局搜索框）"""
    selectors = [
        'input[placeholder*="再添加一个关键字"]',
        'input[aria-label*="输入的搜索内容"]',
        'input[placeholder*="Add another keyword"]',
        'input[aria-label*="关键字"]',
        'input[aria-label*="关键词"]',
        'input[aria-label*="Keyword" i]',
        'textarea[aria-label*="关键字"]',
        'textarea[aria-label*="关键词"]',
        'textarea[aria-label*="Keyword" i]',
        'textarea:visible',
        'input[type="text"]:visible',
        '[contenteditable="true"]:visible',
    ]
    for sel in selectors:
        loc = page.locator(sel)
        try:
            count = loc.count()
            for i in range(count):
                item = loc.nth(i)
                if not item.is_visible(timeout=500) or not item.is_enabled(timeout=500):
                    continue
                box = item.bounding_box()
                if not box or box["y"] < 80:
                    continue
                aria = (item.get_attribute("aria-label") or "") + " " + (item.get_attribute("placeholder") or "")
                if any(k in aria for k in ["网站网址", "网址", "Website", "URL", "搜索广告系列"]):
                    continue
                return item
        except Exception:
            continue
    return None


def click_discover_entry_if_needed(page: Page):
    """若处于关键字规划工具主页，点击“发现新关键字”进入输入视图"""
    if find_visible_keyword_input(page) is not None:
        return

    entry_patterns = [
        re.compile(r"发现新关键字|发现新关键词|Discover new keywords", re.I),
    ]
    for pat in entry_patterns:
        loc = page.get_by_text(pat, exact=False)
        try:
            cnt = loc.count()
            for i in range(cnt):
                el = loc.nth(i)
                if not el.is_visible(timeout=600):
                    continue
                box = el.bounding_box()
                if not box or box["y"] < 80:
                    continue
                el.scroll_into_view_if_needed(timeout=2000)
                el.click(timeout=3000)
                time.sleep(STEP_PAUSE)
                if find_visible_keyword_input(page) is not None:
                    return
        except Exception:
            continue


def open_keyword_editor(page: Page):
    """点击结果页/输入页中的关键词框容器，把隐藏的 input 展开出来"""
    click_discover_entry_if_needed(page)

    try:
        page.evaluate("window.scrollTo(0, 0)")
    except Exception:
        pass
    time.sleep(0.4)

    if find_visible_keyword_input(page) is not None:
        return

    box = page.evaluate("""
    () => {
        const candidates = Array.from(document.querySelectorAll('div, span, button'));
        let best = null;
        for (const el of candidates) {
            const r = el.getBoundingClientRect();
            const st = window.getComputedStyle(el);
            if (r.width < 150 || r.height < 26 || r.height > 220 || r.x < 180 || r.y < 80 || r.y > 460) continue;
            if (st.visibility === 'hidden' || st.display === 'none') continue;
            const cls = String(el.className || '');
            const txt = (el.innerText || '').trim();
            const isQueryBox = cls.includes('query')
                || txt.includes('再添加一个关键字')
                || txt.includes('输入与您的业务最相关的产品或服务')
                || txt.includes('Add another keyword');
            if (!isQueryBox) continue;
            const area = r.width * r.height;
            if (!best || area < best.area) {
                best = { area, cx: r.x + r.width / 2, cy: r.y + r.height / 2 };
            }
        }
        return best;
    }
    """)
    if box:
        page.mouse.click(box["cx"], box["cy"])
        time.sleep(0.8)


def clear_all_chips_and_input(page: Page):
    """通过点击每个关键词标签的删除按钮并清空输入框，清理上一批词"""
    open_keyword_editor(page)

    for _ in range(30):
        del_loc = page.locator('.delete-button, [aria-label="删除"], [aria-label*="移除"], [aria-label*="Remove"]')
        clicked_one = False
        try:
            cnt = del_loc.count()
            for i in range(cnt):
                btn = del_loc.nth(i)
                if not btn.is_visible(timeout=300):
                    continue
                b = btn.bounding_box()
                if b and b["y"] >= 80 and b["y"] <= 500:
                    btn.click(timeout=1500)
                    time.sleep(0.15)
                    clicked_one = True
                    break
        except Exception:
            pass

        if not clicked_one:
            break

    kw_input = find_visible_keyword_input(page)
    if kw_input is not None:
        try:
            kw_input.click(timeout=2000)
            time.sleep(0.15)
            page.keyboard.press("Control+A")
            time.sleep(0.1)
            page.keyboard.press("Backspace")
            time.sleep(0.2)
        except Exception:
            pass


def fill_batch_keywords_one_by_one(page: Page, keywords: list[str], is_first_batch: bool):
    """展开输入框，第二批起先清空上一批标签，再逐个输入关键词并按 Enter"""
    if not is_first_batch:
        clear_all_chips_and_input(page)
    else:
        open_keyword_editor(page)

    for kw in keywords:
        kw_input = find_visible_keyword_input(page)
        if kw_input is None:
            open_keyword_editor(page)
            kw_input = find_visible_keyword_input(page)

        if kw_input is not None:
            try:
                kw_input.scroll_into_view_if_needed(timeout=2500)
            except Exception:
                pass
            try:
                kw_input.click(timeout=2500)
                time.sleep(0.15)
                kw_input.fill(kw, timeout=2500)
                time.sleep(0.2)
                kw_input.press("Enter", timeout=2500)
                time.sleep(0.45)
                continue
            except Exception:
                pass

        page.keyboard.type(kw, delay=20)
        page.keyboard.press("Enter")
        time.sleep(0.45)

    time.sleep(STEP_PAUSE)


def submit_keyword_search(page: Page):
    """点击页面内“获取结果”按钮"""
    btn_candidates = [
        page.get_by_role("button", name=re.compile(r"获取结果|查看结果|Get results", re.I)),
        page.locator(
            'button:has-text("获取结果"), button:has-text("查看结果"), button:has-text("Get results"), '
            '[role="button"]:has-text("获取结果"), [role="button"]:has-text("查看结果"), [role="button"]:has-text("Get results")'
        ),
    ]

    for loc in btn_candidates:
        try:
            cnt = loc.count()
            for i in range(cnt):
                btn = loc.nth(i)
                if btn.is_visible(timeout=800) and btn.is_enabled(timeout=800):
                    box = btn.bounding_box()
                    if box and box["y"] < 80:
                        continue
                    btn.scroll_into_view_if_needed(timeout=2500)
                    time.sleep(0.3)
                    btn.click(timeout=5000)
                    return
        except Exception:
            continue

    print("  [提示] 未找到页面内“获取结果”按钮，可在浏览器手动点击后按 Enter 继续。")


def get_first_row_snapshot(page: Page) -> str:
    try:
        return page.evaluate("""
        () => {
            const row = document.querySelector('ess-table-row, .ess-table-row, div[role="row"], tr');
            return row ? (row.innerText || '').replace(/\\s+/g, ' ').trim() : '';
        }
        """) or ""
    except Exception:
        return ""


def scroll_to_bottom_for_pagination(page: Page):
    """滚到底部，确保页面级和表格级分页控件露出来"""
    try:
        page.evaluate("""
        () => {
            window.scrollTo(0, document.body.scrollHeight);
            for (const el of document.querySelectorAll('div')) {
                if (el.scrollHeight > el.clientHeight + 200) {
                    el.scrollTop = el.scrollHeight;
                }
            }
        }
        """)
    except Exception:
        pass
    time.sleep(1.5)


def click_next_page(page: Page) -> bool:
    """点击下一页，成功翻页返回 True，最后一页或无变化返回 False"""
    if not ENABLE_PAGINATION:
        return False

    before_snap = get_first_row_snapshot(page)
    try:
        scroll_to_bottom_for_pagination(page)

        next_candidates = [
            page.locator(
                'button[aria-label*="下一页"], button[aria-label*="Next page"], '
                '[role="button"][aria-label*="下一页"], [role="button"][aria-label*="Next page"], '
                '[aria-label*="下一页"], [aria-label*="Next page"]'
            ),
            page.get_by_role("button", name=re.compile(r"下一页|Next page", re.I)),
        ]
        for loc in next_candidates:
            cnt = loc.count()
            for i in range(cnt):
                btn = loc.nth(i)
                if not btn.is_visible(timeout=1000):
                    continue
                disabled = btn.get_attribute("disabled")
                aria_disabled = btn.get_attribute("aria-disabled")
                if disabled is not None or aria_disabled == "true":
                    continue
                btn.scroll_into_view_if_needed(timeout=2000)
                btn.click(timeout=3000)
                print(f"  [NEXT] 已点击下一页，等待 {WAIT_NEXT_PAGE} 秒加载...")
                time.sleep(WAIT_NEXT_PAGE)
                after_snap = get_first_row_snapshot(page)
                if after_snap and after_snap != before_snap:
                    return True
    except Exception:
        pass
    return False


def scrape_one_batch(page: Page, batch_idx: int, keywords: list[str]) -> list[dict]:
    print(f"\n================ 开始处理第 {batch_idx} 批 ({len(keywords)} 个词) ================")
    print("种子词:", keywords)

    if "keywordplanner" not in (page.url or ""):
        safe_goto(page, KEYWORD_PLANNER_URL)

    fill_batch_keywords_one_by_one(page, keywords, is_first_batch=(batch_idx == 1))

    submit_keyword_search(page)
    print(f"  [WAIT] 已提交/准备查询，等待 {WAIT_AFTER_SEARCH} 秒...")
    time.sleep(WAIT_AFTER_SEARCH)

    if PAUSE_AFTER_SUBMIT and batch_idx == 1:
        page.bring_to_front()
        input("  [暂停] 请确认/调好关键词、地区、语言、时间、每页行数（等加载完），调好后回到这里按 Enter 继续抓取...")
        page.bring_to_front()
        time.sleep(1.0)

    all_raw_rows = []
    seen_row_sigs = set()
    page_num = 1
    while True:
        print(f"  [抓取] 正在抓取第 {page_num} 页数据（含滚动加载等待）...")
        rows = page.evaluate(EXTRACT_JS)
        new_rows = []
        for r in rows:
            sig = "||".join(r)
            if sig not in seen_row_sigs:
                seen_row_sigs.add(sig)
                new_rows.append(r)
        print(f"         本页提取 {len(rows)} 条，新增 {len(new_rows)} 条记录")
        all_raw_rows.extend(new_rows)

        if not ENABLE_PAGINATION:
            print("  [完成] 已关闭翻页（ENABLE_PAGINATION=False），仅抓取当前页。")
            break

        if page_num >= MAX_PAGES_PER_BATCH:
            print(f"  [完成] 已达到单批最大翻页上限 ({MAX_PAGES_PER_BATCH} 页)，结束本批。")
            break

        if not click_next_page(page):
            print("  [完成] 已到达最后一页或未检测到翻页变化，本批次翻页结束。")
            break
        page_num += 1

    base_cols = [
        "关键字", "平均每月搜索量", "三个月变化", "年同比变化",
        "竞争程度", "广告展示次数份额", "页首出价(低位)", "页首出价(高位)", "账号状态"
    ]
    records = []
    seed_label = " | ".join(keywords)
    for r in all_raw_rows:
        item = {"批次": batch_idx, "种子词组": seed_label}
        for i, val in enumerate(r):
            col_name = base_cols[i] if i < len(base_cols) else f"扩展列_{i + 1}"
            item[col_name] = val
        for col_name in base_cols:
            item.setdefault(col_name, "")
        records.append(item)

    return records


def parse_search_volume(val: str) -> int:
    if not val or not isinstance(val, str):
        return 0
    s = val.replace(",", "").replace(" ", "").strip()
    try:
        if "万" in s:
            return int(float(s.replace("万", "")) * 10000)
        return int(float(s))
    except ValueError:
        return 0


def merge_run_batches(batch_dir: Path, run_dir: Path, run_tag: str):
    csv_files = sorted(batch_dir.glob("batch_*.csv"))
    if not csv_files:
        print("[警告] 本次运行没有生成任何批次 CSV 文件，跳过合并。")
        return

    df_list = []
    for f in csv_files:
        try:
            df = pd.read_csv(f, dtype=str)
            if not df.empty:
                df_list.append(df)
        except Exception as e:
            print(f"[警告] 读取 {f.name} 失败: {e}")

    if not df_list:
        print("[警告] 各批次 CSV 均无有效数据，跳过合并。")
        return

    merged = pd.concat(df_list, ignore_index=True)

    dedup_col = "关键字" if "关键字" in merged.columns else merged.columns[0]
    before_count = len(merged)
    merged = merged[merged[dedup_col].notna() & (merged[dedup_col].str.strip() != "")]
    merged.drop_duplicates(subset=[dedup_col], keep="first", inplace=True)
    after_count = len(merged)

    vol_col = "平均每月搜索量" if "平均每月搜索量" in merged.columns else None
    if vol_col:
        merged["_搜索量数值"] = merged[vol_col].apply(parse_search_volume)
        merged.sort_values(by="_搜索量数值", ascending=False, inplace=True)
        merged.drop(columns=["_搜索量数值"], inplace=True)

    out_csv = run_dir / f"All_Keywords_Merged_{run_tag}.csv"
    out_xlsx = run_dir / f"All_Keywords_Merged_{run_tag}.xlsx"

    merged.to_csv(out_csv, index=False, encoding="utf-8-sig")
    merged.to_excel(out_xlsx, index=False, engine="openpyxl")

    print("\n========================================================")
    print(f"[成功] 本次全量抓取与合并完成！合并前 {before_count} 条 -> 去重后 {after_count} 条")
    print(f"[运行目录] {run_dir.resolve()}")
    print(f"[CSV总表]  {out_csv.resolve()}")
    print(f"[XLSX总表] {out_xlsx.resolve()}")
    print("========================================================")


def main():
    run_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = BASE_OUTPUT_DIR / f"run_{run_tag}"
    batch_dir = run_dir / "batches"

    run_dir.mkdir(parents=True, exist_ok=True)
    batch_dir.mkdir(parents=True, exist_ok=True)

    batches = load_batches(KEYWORDS_FILE, BATCH_SIZE)
    print(f"本次新建储存目录: {run_dir.resolve()}")
    print(f"共加载 {len(batches)} 批关键词（每批最多 {BATCH_SIZE} 个词），将全量重新抓取。")

    with sync_playwright() as p:
        page = attach_existing_page(p)
        print("[OK] 已接管当前打开的浏览器，开始执行...")

        for idx, batch_words in enumerate(batches, start=1):
            batch_file = batch_dir / f"batch_{idx:03d}.csv"

            records = scrape_one_batch(page, idx, batch_words)
            if records:
                df_batch = pd.DataFrame(records)
                df_batch.to_csv(batch_file, index=False, encoding="utf-8-sig")
                print(f"  [保存] 第 {idx} 批已保存：{batch_file}（共 {len(df_batch)} 条）")
            else:
                print(f"  [警告] 第 {idx} 批未提取到有效数据，请检查当前页面状态。")

            time.sleep(2.5)

    merge_run_batches(batch_dir, run_dir, run_tag)


if __name__ == "__main__":
    main()
