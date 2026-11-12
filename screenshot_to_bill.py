#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把「校园卡交易记录查询」截图批量转成「一羽记账」可导入的 template3.csv。

用法：
    python3 screenshot_to_bill.py 截图1.jpg 截图2.jpg ...     # 传多个文件（分页截图）
    python3 screenshot_to_bill.py --dir ./截图目录              # 传整个目录(按文件名排序)
    python3 screenshot_to_bill.py --out 账单.csv 截图1.jpg     # 已存在时只补充新记录
    python3 screenshot_to_bill.py --existing 旧账单.csv --out 新账单.csv 截图1.jpg
    python3 screenshot_to_bill.py --report 核对说明.txt 截图1.jpg

依赖（一次性）：
    pip install rapidocr_onnxruntime opencv-python pillow

原理：
    1. 分段 OCR，保留长截图清晰度，拿到每个文字块的 (y, x, 文本)。
    2. 按 x 位置划分列：交易地点 / 交易金额 / 交易时间 / 余额。
    3. 按 y 位置聚类成行，拼成一条条交易记录。
    4. 按秒数、金额、地点和余额去重，核对余额，保留已有记录及人工标签。
    5. 应用下方 CONFIG 里的规则，写出 13 列模板 CSV，并报告无法确定的情况。

规则都在 CONFIG 里，改配置即可，不用动代码。
"""

import argparse
import csv
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

# ------------------------------------------------------------------
# 规则配置：按需修改
# ------------------------------------------------------------------
CONFIG = {
    # 交易地点 -> 账单分类
    "location_category": {
        "国铁科林BOT": "喝水",
        "紫荆园": "食堂",
        "观畴园": "食堂",
        "清芬园": "食堂",
        "桃李园": "食堂",
        "丁香园": "食堂",
        "荷园": "食堂",
        "寓园": "食堂",
        "清青快餐": "食堂",
        "南区18号楼": "洗澡",
        # 新地点在此追加，例如  "玉树园": "食堂",
    },
    # 未匹配到上面映射的地点，落到这个默认分类
    "default_category": "食堂",
    # 仅修正明确的 OCR 别名，不用模糊匹配猜测陌生地点
    "location_aliases": {"国铁科林B0T": "国铁科林BOT"},

    # 只有这些分类才按时间打「早/午/晚餐」标签
    "meal_categories": ["食堂"],
    # 餐别标签规则：(标签, 起始小时[含], 结束小时[不含])
    "meal_ranges": [("早餐", 5, 10), ("午餐", 10, 15), ("晚餐", 15, 23)],

    # 这些地点识别为「转账」（如校园卡充值），不使用分类
    "transfer_locations": ["在线充值"],
    "transfer_source": "中国银行一类",   # 转账：转出账户
    "transfer_target": "校园卡",         # 转账：转入账户

    # 支出记录统一绑定的账户（需与 APP 内账户同名）
    "expense_account": "校园卡",

    # 分段尺寸随截图宽度缩放；重叠区用于避免切断文字行
    "ocr_tile_height_ratio": 1200 / 1080,
    "ocr_tile_padding_ratio": 80 / 1080,

    # 输出文件名
    "out": "template3.csv",
}

# 一羽记账 template3.csv 表头（13 列，勿改）
HEADER = ["日期", "类型", "分类", "金额", "账户", "账户2", "备注",
          "账单图片", "标签", "手续费", "优惠", "不计预算", "不计收支"]

# 表格表头文字（用于判断跳过表头行）
_HEADER_TEXTS = {"交易地点", "交易金额", "交易时间", "余额"}

# ------------------------------------------------------------------
# OCR
# ------------------------------------------------------------------
_OCR_ENGINE = None


def get_ocr_engine():
    """惰性加载 OCR 引擎。"""
    global _OCR_ENGINE
    if _OCR_ENGINE is not None:
        return _OCR_ENGINE
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        sys.exit("缺少 OCR 依赖，请先运行：pip install rapidocr_onnxruntime")
    _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def ocr_image(path):
    """分段识别；每个文字块只归属于一个分段，坐标还原为原图坐标。"""
    from PIL import Image
    import numpy as np

    eng = get_ocr_engine()
    blocks = []
    with Image.open(path) as source:
        image = source.convert("RGB")
        width, height = image.size
        tile_height = max(256, round(width * CONFIG["ocr_tile_height_ratio"]))
        padding = max(16, round(width * CONFIG["ocr_tile_padding_ratio"]))
        for start in range(0, height, tile_height):
            end = min(start + tile_height, height)
            top, bottom = max(0, start - padding), min(height, end + padding)
            # RapidOCR 的 ndarray 输入采用 BGR；复制以确保数组连续。
            tile = np.asarray(image.crop((0, top, width, bottom)))[:, :, ::-1].copy()
            result, _ = eng(tile)
            for box, text, _score in (result or []):
                y = sum(p[1] for p in box) / 4.0 + top
                x = sum(p[0] for p in box) / 4.0
                if start <= y < end:
                    blocks.append((y, x, text))
    return blocks


# ------------------------------------------------------------------
# 切分与解析
# ------------------------------------------------------------------
def col_of(x, width):
    """按 x 比例判断属于哪一列，返回列名。"""
    f = x / max(width, 1)
    if f < 0.25:
        return "location"     # 交易地点
    if f < 0.48:
        return "amount"       # 交易金额
    if f < 0.82:
        return "time"         # 交易时间
    return "balance"          # 余额


def cluster_rows(blocks, height, width=None):
    """把文字块按 y 聚成行。"""
    # 行容差取决于文字缩放，而不是长截图的总高度。
    width = width or max((x for _y, x, _t in blocks), default=960) / 0.9
    tol = max(3, width * 0.012)
    blocks = sorted(blocks)
    rows = []
    cur = []
    for y, x, text in blocks:
        if cur and y - sum(b[0] for b in cur) / len(cur) > tol:
            rows.append(cur)
            cur = []
        cur.append((y, x, text))
    if cur:
        rows.append(cur)
    return rows


def row_to_record(row, width):
    """把一个聚类行的文字块按列归并成 dict。"""
    rec = {"location": "", "amount": "", "time": "", "balance": ""}
    for y, x, text in sorted(row, key=lambda b: b[1]):
        col = col_of(x, width)
        # 若同一列出现多个块，则拼接（防御性）
        if rec[col]:
            rec[col] += text
        else:
            rec[col] = text
    return rec


def normalized_text(text):
    return unicodedata.normalize("NFKC", text or "").strip()


def normalize_location(text):
    loc = re.sub(r"\s+", "", normalized_text(text))
    return CONFIG["location_aliases"].get(loc, loc)


def date_match(text):
    text = re.sub(r"\s*([:/-])\s*", r"\1", normalized_text(text))
    return re.fullmatch(
        r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})"
        r"(?:\s*(\d{1,2}):(\d{2})(?::(\d{2}))?)?", text)


def parse_date(text):
    """保留秒数；非法时间不再降级为当天零点。"""
    m = date_match(text)
    if not m:
        return None
    try:
        return datetime(*(int(v) if v is not None else 0 for v in m.groups()))
    except ValueError:
        return None


def format_money(text):
    """精确到分；不删除负号，也不从含乱码的金额中拼凑数字。"""
    s = normalized_text(text)
    s = re.sub(r"^[¥￥]\s*", "", s)
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d{1,2})?|\.\d{1,2}|\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?)", s):
        return ""
    try:
        return f"{Decimal(s.replace(',', '')):.2f}"
    except InvalidOperation:
        return ""


def format_date(text):
    dt, match = parse_date(text), date_match(text)
    if dt is None:
        return ""
    pattern = "%Y-%m-%d"
    if match.group(4) is not None:
        pattern += " %H:%M:%S" if match.group(6) is not None else " %H:%M"
    return dt.strftime(pattern)


def meal_tag_for(dt, category):
    """返回餐别标签；非餐点或非食堂分类返回空串。"""
    if category not in CONFIG["meal_categories"]:
        return ""
    for label, start, end in CONFIG["meal_ranges"]:
        if start <= dt.hour < end:
            return label
    return ""


# ------------------------------------------------------------------
# 生成账单记录
# ------------------------------------------------------------------
def build_record(rec):
    """把解析出的一行转成模板 CSV 的 13 列列表。"""
    loc = normalize_location(rec.get("location"))
    amount = format_money(rec.get("amount"))
    dt = parse_date(rec.get("time"))
    if not loc or not amount or dt is None:
        return None  # 缺关键字段，跳过
    if Decimal(amount) < 0:
        return None  # 退款/冲正不能直接当作支出，留给人工核对

    if loc in CONFIG["transfer_locations"]:
        # 转账：账户=转出，账户2=转入，分类留空
        return [format_date(rec["time"]), "转账", "", amount,
                CONFIG["transfer_source"], CONFIG["transfer_target"],
                loc, "", "", "", "", "", ""]

    category = CONFIG["location_category"].get(loc, CONFIG["default_category"])
    tag = meal_tag_for(dt, category) if date_match(rec["time"]).group(4) else ""
    return [format_date(rec["time"]), "支出", category, amount,
            CONFIG["expense_account"], "", loc, "", tag, "", "", "", ""]


@dataclass
class Transaction:
    row: list
    balance: Optional[Decimal] = None  # 截图余额不是导入模板的字段
    source: str = ""


def validate_balances(transactions):
    """按截图中的记账顺序核对，不按可能延迟上报的秒数重排。"""
    warnings = []
    records = list(transactions)
    if len(records) > 1 and parse_date(records[0].row[0]) < parse_date(records[-1].row[0]):
        records.reverse()
    for newer, older in zip(records, records[1:]):
        if newer.balance is None or older.balance is None:
            continue
        amount = Decimal(newer.row[3])
        expected = older.balance + (amount if newer.row[1] == "转账" else -amount)
        if newer.balance != expected:
            warnings.append(
                f"{newer.source}: {newer.row[0]} {newer.row[6]} 余额不连续："
                f"应为 {expected:.2f}，截图为 {newer.balance:.2f}；可能漏行或 OCR 错误，请核对。")
    return warnings


def image_transactions(path):
    """解析截图并保留用于去重、核对的余额。"""
    from PIL import Image
    with Image.open(path) as im:
        width, height = im.size
    blocks = ocr_image(path)
    warnings = []
    records = []

    header_y = max((y for y, _x, t in blocks if normalized_text(t) in _HEADER_TEXTS), default=-1)
    for row in cluster_rows(blocks, height, width):
        if sum(b[0] for b in row) / len(row) <= header_y:
            continue
        rec = row_to_record(row, width)
        # 跳过表头行（含「交易地点」等表头文字）
        if rec["location"] in _HEADER_TEXTS or rec["time"].strip() in _HEADER_TEXTS:
            continue
        # 数据行缺列应报告；仅跳过明显不属于表格的单个导航文字。
        if header_y < 0 and sum(bool(rec[k].strip()) for k in ("location", "amount", "time", "balance")) < 2:
            continue
        r = build_record(rec)
        if r is None:
            warnings.append(f"{path}: 无法解析该行（含缺列、负金额或非法日期），已跳过：{rec}")
        else:
            balance = format_money(rec["balance"])
            if not balance:
                warnings.append(f"{path}: {r[0]} 余额无法识别，无法核对该行：{rec['balance']!r}")
            if date_match(rec["time"]).group(6) is None:
                warnings.append(f"{path}: {r[0]} 缺少秒数，可能无法区分同分钟的相同交易，未补造秒数。")
            if r[6] not in CONFIG["location_category"] and r[6] not in CONFIG["transfer_locations"]:
                warnings.append(f"未知地点 {r[6]!r}：暂用默认分类 {CONFIG['default_category']!r}，请确认配置。")
            records.append(Transaction(r, Decimal(balance) if balance else None, str(path)))
    if not records:
        warnings.append(f"{path}: 未识别到有效交易，请检查截图是否完整、清晰。")
    warnings.extend(validate_balances(records))
    return records, warnings


def process_image(path):
    """保留原有调用接口：返回 13 列记录和提示。"""
    records, warnings = image_transactions(path)
    return [t.row for t in records], warnings


def record_key(row, minute=False):
    dt, money = parse_date(row[0]), format_money(row[3])
    if dt is None or not money:
        return None
    if minute:
        dt = dt.replace(second=0)
    return dt, row[1], Decimal(money), normalize_location(row[6])


def deduplicate(transactions):
    """仅相同秒数/金额/地点/余额才直接判重；不同余额的记录保留。"""
    result, seen, warnings = [], set(), []
    minute_groups = defaultdict(list)
    for transaction in transactions:
        key = record_key(transaction.row)
        full_key = key, transaction.balance
        if transaction.balance is not None and full_key in seen:
            continue
        if transaction.balance is None and full_key in seen:
            warnings.append(f"{transaction.row[0]} {transaction.row[6]} 疑似重复但缺少余额，已保留，请人工核对。")
        seen.add(full_key)
        result.append(transaction)
        minute_groups[record_key(transaction.row, minute=True)].append(transaction)
    for group in minute_groups.values():
        if len(group) > 1:
            details = "; ".join(f"{t.row[0]} / 余额 {t.balance}" for t in group)
            warnings.append(f"同分钟同地点同金额的多笔交易已分别保留：{details}")
    return result, warnings


def read_existing(path):
    """不改动既有分类、账户、备注、标签等任何字段。"""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.reader(f))
    if not rows or rows[0] != HEADER:
        raise ValueError(f"{path}: 必须是包含模板 13 列表头的 UTF-8 CSV；不支持直接读取 Excel 文件。")
    records = []
    for line, row in enumerate(rows[1:], 2):
        if not any(row):
            continue
        if len(row) != len(HEADER):
            raise ValueError(f"{path}: 第 {line} 行不是 13 列，已停止以保护原文件。")
        records.append(row)
    return records


def merge_existing(existing, transactions):
    """旧行优先；旧版分钟时间出现歧义时只报告，不猜测对应关系。"""
    rows, warnings = list(existing), []
    exact = {record_key(r) for r in existing if record_key(r) is not None}
    legacy = {record_key(r, minute=True) for r in existing
              if record_key(r) is not None and date_match(r[0]).group(6) is None}
    new_groups = defaultdict(list)
    for t in transactions:
        new_groups[record_key(t.row, minute=True)].append(t)
    for t in transactions:
        minute_key = record_key(t.row, minute=True)
        if minute_key in legacy:
            if len(new_groups[minute_key]) > 1:
                warnings.append(f"旧账单只精确到分钟，{t.row[0][:16]} {t.row[6]} 有多笔候选；保留旧行及标签，未追加该组，请人工核对。")
            continue
        if record_key(t.row) not in exact:
            rows.append(t.row)
    for row in existing:
        if record_key(row) is None:
            warnings.append(f"旧账单有无法解析的行，已原样保留：{row}")
    rows.sort(key=lambda r: (parse_date(r[0]) or datetime.max, r[6], format_money(r[3])))
    return rows, list(dict.fromkeys(warnings))


def write_csv(path, rows):
    """先写临时文件再替换；已有文件变更时自动留一份备份。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", newline="",
                                         dir=path.parent, delete=False) as f:
            temporary = Path(f.name)
            writer = csv.writer(f)
            writer.writerow(HEADER)
            writer.writerows(rows)
        if path.exists():
            if path.read_bytes() == temporary.read_bytes():
                return None
            backup = path.with_name(f"{path.name}.bak.{datetime.now():%Y%m%d-%H%M%S-%f}")
            shutil.copy2(path, backup)
        else:
            backup = None
        os.replace(temporary, path)
        return backup
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


# ------------------------------------------------------------------
# 主流程
# ------------------------------------------------------------------
def collect_images(args):
    """收集待处理图片路径。"""
    paths = []
    if args.dir:
        paths.extend(sorted(str(p) for p in Path(args.dir).iterdir()
                            if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".bmp")))
    paths.extend(args.images)
    # 去重保序
    seen, uniq = set(), []
    for p in paths:
        canonical = os.path.realpath(p)
        if os.path.isfile(p) and canonical not in seen and os.path.splitext(p)[1].lower() in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
            seen.add(canonical)
            uniq.append(canonical)
    return uniq


def validate_boundaries(pages):
    """只核对不重叠页面之间的余额，重叠页面交给交易去重处理。"""
    pages = sorted((p for p in pages if p), key=lambda p: max(parse_date(t.row[0]) for t in p), reverse=True)
    warnings = []
    for newer, older in zip(pages, pages[1:]):
        if min(parse_date(t.row[0]) for t in newer) > max(parse_date(t.row[0]) for t in older):
            new_order = newer if parse_date(newer[0].row[0]) >= parse_date(newer[-1].row[0]) else list(reversed(newer))
            old_order = older if parse_date(older[0].row[0]) >= parse_date(older[-1].row[0]) else list(reversed(older))
            warnings.extend(validate_balances([new_order[-1], old_order[0]]))
    return warnings


def main():
    ap = argparse.ArgumentParser(description="校园卡交易截图 -> 一羽记账导入 CSV")
    ap.add_argument("images", nargs="*", help="截图文件路径，可多个")
    ap.add_argument("--dir", help="截图所在目录，按文件名顺序处理")
    ap.add_argument("--out", help="输出 CSV 路径（默认取 CONFIG['out']）")
    ap.add_argument("--existing", help="合并已有模板 CSV，保留其全部字段；默认读取已存在的输出文件")
    ap.add_argument("--report", help="将本次识别情况、警告保存为文本文件")
    args = ap.parse_args()

    if not args.images and not args.dir:
        ap.print_help()
        sys.exit("请传入截图文件或 --dir 目录")

    out = Path(args.out or CONFIG["out"])
    if out.suffix.lower() != ".csv":
        ap.error("程序输出为 CSV，请使用 .csv 扩展名；可用 Excel 打开。")
    existing_path = Path(args.existing) if args.existing else out if out.exists() else None
    if args.existing and out.exists() and out.resolve() != existing_path.resolve():
        ap.error("输出文件已经存在，请直接合并该文件，或指定新的输出路径，避免覆盖其中的人工修改。")
    if args.report and Path(args.report).resolve() in {out.resolve(), existing_path.resolve() if existing_path else None}:
        ap.error("核对说明不能与账单使用同一路径。")
    try:
        existing = read_existing(existing_path) if existing_path else []
        paths = collect_images(args)
    except (OSError, UnicodeError, ValueError) as e:
        ap.error(str(e))
    if not paths:
        sys.exit("没有找到可处理的截图文件")
    if args.report and Path(args.report).resolve() in {Path(__file__).resolve(), *(Path(p).resolve() for p in paths)}:
        ap.error("核对说明不能覆盖输入截图或程序文件。")

    all_records, all_warnings, pages = [], [], []
    for p in args.images:
        if not os.path.isfile(p):
            all_warnings.append(f"输入文件不存在，已跳过：{p}")
    for p in paths:
        print(f"处理: {p}")
        try:
            recs, warns = image_transactions(p)
        except Exception as e:
            all_warnings.append(f"{p}: 识别失败，已跳过该图：{type(e).__name__}: {e}")
            continue
        all_records.extend(recs)
        pages.append(recs)
        all_warnings.extend(warns)
        print(f"  本张识别 {len(recs)} 条")

    all_warnings.extend(validate_boundaries(pages))
    transactions, warns = deduplicate(all_records)
    all_warnings.extend(warns)
    rows, warns = merge_existing(existing, transactions)
    all_warnings.extend(warns)
    all_warnings = list(dict.fromkeys(all_warnings))
    if not transactions:
        for warning in all_warnings:
            print(warning, file=sys.stderr)
        print("没有有效的新识别结果，未写入或修改账单。", file=sys.stderr)
        return 2
    try:
        # 无新增时不重排或重写旧账单，也不制造无意义的备份。
        backup = write_csv(out, rows) if len(rows) > len(existing) or out != existing_path else None
    except OSError as e:
        print(f"写入失败，原账单未被替换：{e}", file=sys.stderr)
        return 2
    print(f"\n截图 {len(all_records)} 条，去除重叠 {len(all_records) - len(transactions)} 条；"
          f"新增 {len(rows) - len(existing)} 条，共 {len(rows)} 条记录 -> {out}")
    for kind in ("支出", "转账"):
        amounts = [Decimal(format_money(r[3])) for r in rows if r[1] == kind and format_money(r[3])]
        print(f"  {kind}: {len(amounts)} 笔，{sum(amounts, Decimal('0')):.2f} 元")
    if backup:
        print(f"  原文件备份: {backup}")
    if all_warnings:
        print("处理说明 / 需人工核对：")
        for w in all_warnings:
            print(w)
    if args.report:
        report = Path(args.report)
        try:
            report.parent.mkdir(parents=True, exist_ok=True)
            report.write_text(
                f"共 {len(rows)} 条，新增 {len(rows) - len(existing)} 条。\n"
                + "\n".join(all_warnings or ["未发现需人工核对的问题。"]), encoding="utf-8")
        except OSError as e:
            print(f"账单已保存，但核对说明保存失败：{e}", file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
