import csv
import random
import string
import time
import requests

# ================= 基础配置 =================
# 本地代理地址（如果是在海外 VPS 上运行，请改为 None）
PROXY = None

# 输出文件名
RAW_CSV = "google_us_autocomplete_明细.csv"
UNIQUE_CSV = "google_us_autocomplete_去重.csv"

# 12 个词根模板
TEMPLATES = [
    "{产品} manufacturers in china",
    "chinese {产品} manufacturers",
    "china {产品} manufacturer",
    "{产品} manufacturer china",
    "{产品} suppliers in china",
    "chinese {产品} suppliers",
    "china {产品} supplier",
    "china {产品} factory",
    "{产品} factory in china",
    "china {产品} wholesale",
    "wholesale {产品} china",
    "wholesale {产品} from china",
]

# 请求节奏配置（秒）
MIN_DELAY = 3.0
MAX_DELAY = 6.0
LONG_BREAK_EVERY = 30      # 每请求 30 次长休息一次
LONG_BREAK_MIN = 15.0
LONG_BREAK_MAX = 25.0
# ===========================================

def get_suggestions(session, query, cursor_pos, proxies):
    url = "https://suggestqueries.google.com/complete/search"
    params = {
        "client": "chrome",  # chrome 接口支持 cp 光标定位，适合前缀/中缀穷举
        "hl": "en",          # 语言：英语
        "gl": "us",          # 地区：美国
        "q": query,
        "cp": cursor_pos,    # 光标停在替换字母的后面
    }
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/128.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9",
    }

    for attempt in range(3):
        try:
            resp = session.get(url, params=params, headers=headers, proxies=proxies, timeout=15)
            if resp.status_code == 200:
                data = resp.json()
                # 返回结构通常为 [query, [suggestion1, suggestion2, ...], ...]
                return data[1] if len(data) > 1 and isinstance(data[1], list) else []
            elif resp.status_code in (429, 403):
                wait = random.uniform(30, 60)
                print(f"[警告] 触发风控 ({resp.status_code})，暂停 {wait:.1f} 秒后重试...")
                time.sleep(wait)
            else:
                print(f"[警告] 状态码异常: {resp.status_code}，查询词: {query}")
                time.sleep(5)
        except Exception as e:
            print(f"[错误] 第 {attempt + 1} 次请求失败 ({query}): {e}")
            time.sleep(5)
    return []

def main():
    proxies = {"http": PROXY, "https": PROXY} if PROXY else None
    session = requests.Session()
    letters = list(string.ascii_lowercase)  # a~z

    total_tasks = len(TEMPLATES) * len(letters)
    count = 0
    unique_keywords = set()

    print(f"开始任务：共 {len(TEMPLATES)} 个模板 × 26 个字母 = {total_tasks} 次请求")
    print(f"目标地区：美国 (gl=us) | 语言：英语 (hl=en)\n")

    with open(RAW_CSV, mode="w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(["模板", "替换字母", "实际查询词", "下拉词结果"])

        for tpl in TEMPLATES:
            for letter in letters:
                count += 1
                # 计算光标位置：停在替换字母的紧后方
                placeholder_idx = tpl.find("{产品}")
                query = tpl.replace("{产品}", letter)
                cursor_pos = placeholder_idx + len(letter)

                suggestions = get_suggestions(session, query, cursor_pos, proxies)
                print(f"[{count}/{total_tasks}] {query}  -->  获取到 {len(suggestions)} 个词")

                for kw in suggestions:
                    writer.writerow([tpl, letter, query, kw])
                    unique_keywords.add(kw)
                f.flush()  # 实时写入磁盘，防止中途意外丢失

                # 控制请求节奏
                if count < total_tasks:
                    if count % LONG_BREAK_EVERY == 0:
                        sleep_time = random.uniform(LONG_BREAK_MIN, LONG_BREAK_MAX)
                        print(f"--- 已完成 {count} 次，长休息 {sleep_time:.1f} 秒防风控 ---")
                    else:
                        sleep_time = random.uniform(MIN_DELAY, MAX_DELAY)
                    time.sleep(sleep_time)

    # 导出纯去重词表
    with open(UNIQUE_CSV, mode="w", newline="", encoding="utf-8-sig") as f_uniq:
        writer = csv.writer(f_uniq)
        writer.writerow(["去重后的下拉词"])
        for kw in sorted(unique_keywords):
            writer.writerow([kw])

    print(f"\n全部完成！共获取去重后下拉词 {len(unique_keywords)} 个。")
    print(f"明细文件：{RAW_CSV}")
    print(f"去重文件：{UNIQUE_CSV}")

if __name__ == "__main__":
    main()