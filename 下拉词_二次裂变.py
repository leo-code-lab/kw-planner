import csv
import os
import random
import re
import string
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

# ================= 基础配置（按需修改这里即可） =================
# 输入的模板 TXT 文件名（放在和本脚本同一个文件夹下）
TEMPLATE_FILE = "420格式.txt"

# 代理设置：
# - 本机开了系统代理/TUN模式，或在海外VPS运行：填 None
# - 固定端口代理：填 "http://127.0.0.1:7890"
# - 动态住宅代理（按流量计费）：填 "http://用户名:密码@代理域名:端口"
PROXY = None

# 二次裂变模式选择：
# "recursive"     -> 推荐！一级跑 a~z 挖出具体产品词，二级用 "产品词 + a~z" 放回模板做深度裂变
# "double_letter" -> 一级跑 a~z，对有结果的字母展开 "aa~zz" 双字母二次裂变
FISSION_MODE = "recursive"

# 是否跳过包含多个 {产品} 的模板（420格式.txt 中有 137 条含多个 {产品}，建议 True 跳过以防出废词）
SKIP_MULTI_PLACEHOLDER = True

# 仅在 recursive 模式下生效：每个模板最多取多少个一级提取的产品词做二次裂变（防止请求量爆炸，设 0 表示不限制）
MAX_L2_PRODUCTS_PER_TEMPLATE = 20

# 并发线程数：
# - 单 IP 稳妥防风控：填 1
# - 挂了动态住宅代理想提速：可填 5 ~ 10
MAX_WORKERS = 1

# 请求节奏配置（秒，单线程建议 1.0~2.5；挂动态住宅代理可改为 0.1~0.3）
MIN_DELAY = 1.5
MAX_DELAY = 3.5
LONG_BREAK_EVERY = 50      # 每请求多少次长休息一次（仅单线程生效）
LONG_BREAK_MIN = 10.0
LONG_BREAK_MAX = 20.0

# 地区和语言
GL = "us"                  # 美国
HL = "en"                  # 英语

# 输出与断点续传文件名
RAW_CSV = "google_us_autocomplete_明细.csv"
UNIQUE_CSV = "google_us_autocomplete_去重.csv"
PRODUCTS_CSV = "google_us_提取产品词_去重.csv"
PROGRESS_FILE = "progress_done.txt"
# ============================================================

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Edg/129.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
]

write_lock = threading.Lock()
progress_lock = threading.Lock()


def load_templates(filepath):
    """读取 TXT 模板文件，去重并根据配置过滤多占位符行"""
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"找不到模板文件：{filepath}，请确认它和脚本在同一个文件夹下。")

    templates = []
    seen = set()
    skipped_multi = 0

    with open(filepath, "r", encoding="utf-8-sig") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or "{产品}" not in line:
                continue

            count_ph = line.count("{产品}")
            if count_ph > 1:
                if SKIP_MULTI_PLACEHOLDER:
                    skipped_multi += 1
                    continue
                else:
                    # 仅保留第一个 {产品}，移除后续重复占位符并清理多余空格
                    first_idx = line.find("{产品}")
                    prefix = line[: first_idx + len("{产品}")]
                    suffix = line[first_idx + len("{产品}") :].replace("{产品}", "")
                    line = re.sub(r"\s+", " ", (prefix + suffix)).strip()

            if line not in seen:
                seen.add(line)
                templates.append(line)

    print(f"已加载模板：{len(templates)} 条（跳过多占位符模板：{skipped_multi} 条）")
    return templates


def load_done_keys(filepath):
    """加载断点续传记录"""
    done = set()
    if os.path.exists(filepath):
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                key = line.strip()
                if key:
                    done.add(key)
    return done


def mark_done(filepath, key):
    """实时记录已完成的查询键"""
    with progress_lock:
        with open(filepath, "a", encoding="utf-8") as f:
            f.write(key + "\n")


def extract_product_from_suggestion(template, suggestion):
    """
    根据模板结构，从下拉词结果中精确抠出 {产品} 对应的英文词。
    例如：
      template   = "{产品} manufacturers in china"
      suggestion = "clothing manufacturers in china"
      返回       = "clothing"
    """
    parts = template.split("{产品}")
    if len(parts) != 2:
        return ""
    left, right = parts[0].strip(), parts[1].strip()

    pattern_parts = ["^"]
    if left:
        pattern_parts.append(re.escape(left) + r"\s+")
    pattern_parts.append(r"(.+?)")
    if right:
        pattern_parts.append(r"\s+" + re.escape(right))
    pattern_parts.append("$")

    pattern = "".join(pattern_parts)
    match = re.match(pattern, suggestion.strip(), flags=re.IGNORECASE)
    if match:
        product = match.group(1).strip()
        # 过滤掉纯单字母或过长的异常匹配
        if len(product) >= 2 and len(product.split()) <= 5:
            return product.lower()
    return ""


def get_suggestions(query, cursor_pos, proxies):
    """请求谷歌下拉词接口（支持光标定位 cp）"""
    url = "https://suggestqueries.google.com/complete/search"
    params = {
        "client": "chrome",
        "hl": HL,
        "gl": GL,
        "q": query,
        "cp": cursor_pos,
    }
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept-Language": "en-US,en;q=0.9",
    }

    for attempt in range(3):
        try:
            resp = requests.get(
                url, params=params, headers=headers, proxies=proxies, timeout=15
            )
            if resp.status_code == 200:
                data = resp.json()
                return data[1] if len(data) > 1 and isinstance(data[1], list) else []
            elif resp.status_code in (429, 403):
                wait = random.uniform(25, 50) * (attempt + 1)
                print(f"[警告] 触发风控 ({resp.status_code})，暂停 {wait:.1f} 秒后重试...")
                time.sleep(wait)
            else:
                print(f"[警告] 状态码异常 {resp.status_code} | 查询词: {query}")
                time.sleep(3)
        except Exception as e:
            print(f"[错误] 第 {attempt + 1} 次请求失败 ({query}): {e}")
            time.sleep(3)
    return []


def init_raw_csv(filepath):
    """初始化明细 CSV（若不存在则写入表头，存在则追加以支持断点续传）"""
    if not os.path.exists(filepath):
        with open(filepath, mode="w", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerow(
                ["裂变层级", "模板", "一级产品词", "替换字符", "实际查询词", "下拉词结果"]
            )


def append_rows_to_csv(filepath, rows):
    if not rows:
        return
    with write_lock:
        with open(filepath, mode="a", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f)
            writer.writerows(rows)


def export_summary_csvs(raw_csv, unique_csv, products_csv):
    """从明细 CSV 汇总生成去重下拉词表 & 去重产品词表"""
    unique_kws = set()
    unique_products = set()

    if os.path.exists(raw_csv):
        with open(raw_csv, mode="r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            for row in reader:
                kw = (row.get("下拉词结果") or "").strip()
                prod = (row.get("一级产品词") or "").strip()
                tpl = (row.get("模板") or "").strip()
                if kw:
                    unique_kws.add(kw)
                    # 同时尝试从所有结果里抠一遍产品词
                    extracted = extract_product_from_suggestion(tpl, kw)
                    if extracted:
                        unique_products.add(extracted)
                if prod:
                    unique_products.add(prod)

    with open(unique_csv, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["去重后的下拉词"])
        for kw in sorted(unique_kws):
            writer.writerow([kw])

    with open(products_csv, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["提取出的产品词"])
        for p in sorted(unique_products):
            writer.writerow([p])

    print(f"\n汇总完成！")
    print(f"1. 明细文件：{raw_csv}")
    print(f"2. 去重下拉词：{unique_csv}（共 {len(unique_kws)} 个）")
    print(f"3. 提取产品词：{products_csv}（共 {len(unique_products)} 个）")


def run_batch(tasks, stage_name, proxies, done_keys):
    """
    通用批量执行器（支持单线程慢速防风控 & 多线程并发）
    tasks 每项格式: (task_key, level_label, template, base_product, token, query, cursor_pos)
    返回 dict: {task_key: [suggestions...]}
    """
    pending = [t for t in tasks if t[0] not in done_keys]
    skipped = len(tasks) - len(pending)
    print(f"\n========== 开始执行：{stage_name} ==========")
    print(f"总任务：{len(tasks)} | 已完成跳过：{skipped} | 本次待跑：{len(pending)}")

    if not pending:
        return {}

    results_map = {}

    def worker(task, idx, total):
        task_key, level_label, tpl, base_prod, token, query, cursor_pos = task
        suggestions = get_suggestions(query, cursor_pos, proxies)
        print(f"[{stage_name} {idx}/{total}] {query}  -->  {len(suggestions)} 个词")

        rows = []
        for kw in suggestions:
            extracted = base_prod or extract_product_from_suggestion(tpl, kw)
            rows.append([level_label, tpl, extracted, token, query, kw])
        append_rows_to_csv(RAW_CSV, rows)
        mark_done(PROGRESS_FILE, task_key)

        # 延时控制
        if MAX_WORKERS == 1:
            if idx < total:
                if idx % LONG_BREAK_EVERY == 0:
                    sleep_s = random.uniform(LONG_BREAK_MIN, LONG_BREAK_MAX)
                    print(f"--- 已完成 {idx} 次，长休息 {sleep_s:.1f} 秒防风控 ---")
                else:
                    sleep_s = random.uniform(MIN_DELAY, MAX_DELAY)
                time.sleep(sleep_s)
        else:
            time.sleep(random.uniform(MIN_DELAY, MAX_DELAY))

        return task_key, suggestions

    if MAX_WORKERS <= 1:
        for i, task in enumerate(pending, start=1):
            k, suggs = worker(task, i, len(pending))
            results_map[k] = suggs
    else:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = {
                executor.submit(worker, task, i, len(pending)): task
                for i, task in enumerate(pending, start=1)
            }
            for fut in as_completed(futures):
                k, suggs = fut.result()
                results_map[k] = suggs

    return results_map


def build_query(template, fill_text):
    """把模板里的 {产品} 替换成 fill_text，并返回 (query, cursor_pos)"""
    idx = template.find("{产品}")
    query = template.replace("{产品}", fill_text, 1)
    cursor_pos = idx + len(fill_text)
    return query, cursor_pos


def collect_l1_from_csv(raw_csv):
    """
    断点续传时，从已保存的明细 CSV 中恢复一级结果，
    保证即使一级是上次跑完的，本次也能正常生成二级裂变任务。
    """
    l1_products_by_tpl = {}
    l1_hit_letters_by_tpl = {}

    if not os.path.exists(raw_csv):
        return l1_products_by_tpl, l1_hit_letters_by_tpl

    with open(raw_csv, mode="r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row.get("裂变层级") != "一级":
                continue
            tpl = (row.get("模板") or "").strip()
            token = (row.get("替换字符") or "").strip()
            prod = (row.get("一级产品词") or "").strip()
            if not tpl:
                continue
            if token:
                l1_hit_letters_by_tpl.setdefault(tpl, set()).add(token)
            if prod:
                l1_products_by_tpl.setdefault(tpl, set()).add(prod)

    return l1_products_by_tpl, l1_hit_letters_by_tpl


def main():
    proxies = {"http": PROXY, "https": PROXY} if PROXY else None
    letters = list(string.ascii_lowercase)

    templates = load_templates(TEMPLATE_FILE)
    init_raw_csv(RAW_CSV)
    done_keys = load_done_keys(PROGRESS_FILE)

    print(f"目标地区：{GL} | 语言：{HL} | 模式：{FISSION_MODE} | 并发线程：{MAX_WORKERS}")

    # ---------------- 第一阶段：一级裂变 (a~z) ----------------
    l1_tasks = []
    for tpl in templates:
        for ch in letters:
            query, cp = build_query(tpl, ch)
            task_key = f"L1|{tpl}|{ch}"
            l1_tasks.append((task_key, "一级", tpl, "", ch, query, cp))

    run_batch(l1_tasks, "一级裂变 (a~z)", proxies, done_keys)

    # 重新加载进度与一级结果（兼容断点续传）
    done_keys = load_done_keys(PROGRESS_FILE)
    l1_products_by_tpl, l1_hit_letters_by_tpl = collect_l1_from_csv(RAW_CSV)

    # ---------------- 第二阶段：二次裂变 ----------------
    l2_tasks = []

    if FISSION_MODE == "recursive":
        # 模式 1：把一级提取出来的产品词，变成 "产品词 + a~z" 放回原模板做二次裂变
        for tpl in templates:
            products = sorted(l1_products_by_tpl.get(tpl, set()))
            if MAX_L2_PRODUCTS_PER_TEMPLATE > 0:
                products = products[:MAX_L2_PRODUCTS_PER_TEMPLATE]
            for prod in products:
                for ch in letters:
                    fill_text = f"{prod} {ch}"
                    query, cp = build_query(tpl, fill_text)
                    task_key = f"L2_REC|{tpl}|{prod}|{ch}"
                    l2_tasks.append((task_key, "二级", tpl, prod, ch, query, cp))

        run_batch(l2_tasks, "二级裂变 (产品词 + a~z)", proxies, done_keys)

    elif FISSION_MODE == "double_letter":
        # 模式 2：对一级有结果的字母，展开双字母 aa~zz 二次裂变
        for tpl in templates:
            hit_letters = sorted(l1_hit_letters_by_tpl.get(tpl, set()))
            for ch1 in hit_letters:
                for ch2 in letters:
                    pair = ch1 + ch2
                    query, cp = build_query(tpl, pair)
                    task_key = f"L2_DBL|{tpl}|{pair}"
                    l2_tasks.append((task_key, "二级", tpl, "", pair, query, cp))

        run_batch(l2_tasks, "二级裂变 (双字母 aa~zz)", proxies, done_keys)

    else:
        print(f"[错误] 未知的 FISSION_MODE: {FISSION_MODE}，请填 'recursive' 或 'double_letter'")
        return

    # ---------------- 第三阶段：汇总去重导出 ----------------
    export_summary_csvs(RAW_CSV, UNIQUE_CSV, PRODUCTS_CSV)


if __name__ == "__main__":
    main()
