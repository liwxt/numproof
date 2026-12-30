#!/usr/bin/env python3
"""数契 numproof：单据数字、金额、日期与条款校对猎手（纯 Python 标准库离线运行）。"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import zipfile
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from xml.etree import ElementTree

VERSION = "1.0.0"
CENT = Decimal("0.01")
MAX_YUAN_INT = 10**16
PBOC_URL = "https://www.pbc.gov.cn/zhifujiesuansi/128525/128527/2025120610452952780/index.html"

DIGITS_UPPER = "零壹贰叁肆伍陆柒捌玖"
SMALL_UNITS = ("", "拾", "佰", "仟")
BIG_UNITS = ("", "万", "亿", "万亿")

CHAR_TO_DIGIT = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "贰": 2, "貳": 2, "两": 2,
    "三": 3, "叁": 3, "參": 3, "四": 4, "肆": 4, "五": 5, "伍": 5,
    "六": 6, "陆": 6, "陸": 6, "七": 7, "柒": 7, "八": 8, "捌": 8,
    "九": 9, "玖": 9,
}
LOWER_CN_DIGITS = set("一二三四五六七八九两十念毛另")
TRADITIONAL_MAP = str.maketrans({
    "貳": "贰", "參": "叁", "陸": "陆", "萬": "万", "圓": "元", "圆": "元", "正": "整", "〇": "零",
})

UPPER_CHARS_RE = re.compile(r"[零壹贰叁肆伍陆柒捌玖拾佰仟万亿萬圆元角分整正貳參陸圓]{2,}")


class UserError(Exception):
    pass


def format_decimal(d: Decimal, places: int | None = None) -> str:
    if places is not None:
        q = d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    else:
        q = d
        if q == q.to_integral_value():
            return f"{int(q):,}"
        return f"{q:,f}".rstrip("0").rstrip(".")
    return f"{q:,.{places}f}"


def parse_money_text(text: str) -> Decimal:
    s = text.strip()
    s = re.sub(r"^[¥￥]\s*|^[Rr][Mm][Bb]\s*", "", s)
    s = s.replace(",", "").replace("，", "").replace(" ", "").replace("　", "")
    s = re.sub(r"(?:元|圆)$", "", s)
    if not s:
        raise ValueError(f"空金额：{text!r}")
    try:
        return Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"无法识别的金额数字：{text!r}") from exc


def _section_to_cn(sec: int) -> str:
    out: list[str] = []
    digits = [(sec // 1000) % 10, (sec // 100) % 10, (sec // 10) % 10, sec % 10]
    units = ("仟", "佰", "拾", "")
    pending_zero = False
    started = False
    for d, unit in zip(digits, units):
        if d == 0:
            if started:
                pending_zero = True
            continue
        if pending_zero:
            out.append("零")
            pending_zero = False
        out.append(DIGITS_UPPER[d] + unit)
        started = True
    return "".join(out)


def integer_to_cn(n: int) -> str:
    if n == 0:
        return "零"
    groups: list[int] = []
    rest = n
    while rest > 0:
        groups.append(rest % 10000)
        rest //= 10000
    if len(groups) > len(BIG_UNITS):
        raise ValueError(f"金额整数部分过大（上限小于 {MAX_YUAN_INT} 元）")
    parts: list[str] = []
    prev_nonzero_idx: int | None = None
    for idx in range(len(groups) - 1, -1, -1):
        g = groups[idx]
        if g == 0:
            continue
        if prev_nonzero_idx is not None and g < 1000:
            parts.append("零")
        parts.append(_section_to_cn(g) + BIG_UNITS[idx])
        prev_nonzero_idx = idx
    return "".join(parts)


def decimal_to_cn(value: Decimal, with_rmb: bool = True, round_extra: bool = False) -> str:
    d = value.quantize(CENT, rounding=ROUND_HALF_UP) if round_extra else value
    if d != d.quantize(CENT):
        raise ValueError(f"金额 {value} 小数位超过两位（分），人民币大写以分为最小单位；如确认四舍五入到分请加 --round")
    negative = d < 0
    d = abs(d)
    cents = int(d * 100)
    int_part, frac = divmod(cents, 100)
    if int_part >= MAX_YUAN_INT:
        raise ValueError(f"金额整数部分过大（上限小于 {MAX_YUAN_INT} 元）")
    int_cn = integer_to_cn(int_part)
    jiao, fen = divmod(frac, 10)
    out = (int_cn + "元") if (int_part > 0 or frac == 0) else "零元"
    if frac == 0:
        out += "整"
    elif jiao > 0 and fen == 0:
        out += DIGITS_UPPER[jiao] + "角"
    elif jiao > 0 and fen > 0:
        out += DIGITS_UPPER[jiao] + "角" + DIGITS_UPPER[fen] + "分"
    else:
        out += "零" + DIGITS_UPPER[fen] + "分"
    if negative:
        out = "负" + out
    return ("人民币" if with_rmb else "") + out


@dataclass
class CnParseResult:
    value: Decimal
    raw_normalized: str
    used_lower_digits: bool = False
    lower_chars_found: list[str] = field(default_factory=list)
    has_zheng: bool = False
    zheng_after_fen: bool = False
    ends_at_yuan: bool = False
    missing_zero_before_fen: bool = False
    jiao: int = 0
    fen: int = 0


def _parse_cn_small_integer(text: str) -> int:
    """解析纯整数段（不含万亿，含拾佰仟或万/亿由上层切分）。"""
    if not text:
        return 0
    for ch in text:
        if ch not in CHAR_TO_DIGIT and ch not in "拾佰仟":
            raise ValueError(f"非法大写整数段：{text!r}")
    section = 0
    number = 0
    prev_nonzero_digit = False
    for ch in text:
        if ch in CHAR_TO_DIGIT:
            d_val = CHAR_TO_DIGIT[ch]
            if d_val != 0 and prev_nonzero_digit:
                raise ValueError(f"相邻非零数字字无单位连写：{text!r}")
            number = d_val
            prev_nonzero_digit = (d_val != 0)
        elif ch in ("拾", "佰", "仟"):
            unit_val = {"拾": 10, "佰": 100, "仟": 1000}[ch]
            section += (number if number else 1) * unit_val
            number = 0
            prev_nonzero_digit = False
    return section + number


def _parse_group_section(text: str) -> int:
    """按从大到小的万/亿/万亿切分整数段并累加。"""
    if not text:
        return 0
    tokens = re.findall(r"万亿|亿|万", text)
    if tokens:
        prev_val = 10**20
        total = 0
        pos = 0
        for m in re.finditer(r"万亿|亿|万", text):
            u_val = {"万": 10**4, "亿": 10**8, "万亿": 10**12}[m.group(0)]
            if u_val >= prev_val:
                raise ValueError(f"大单位倒序或重复：{text!r}")
            prev_val = u_val
            seg = text[pos:m.start()]
            if not seg and m.start() == 0:
                raise ValueError(f"大单位前缺数字：{text!r}")
            seg_val = _parse_cn_small_integer(seg)
            total += seg_val * u_val
            pos = m.end()
        tail = text[pos:]
        total += _parse_cn_small_integer(tail)
        return total
    return _parse_cn_small_integer(text)


def _parse_frac_digits(text: str) -> int:
    digits = [str(CHAR_TO_DIGIT[ch]) for ch in text if ch in CHAR_TO_DIGIT]
    for ch in text:
        if ch not in CHAR_TO_DIGIT:
            raise ValueError(f"角分位含非数字字符：{text!r}")
    if not digits:
        return 0
    n = int("".join(digits).lstrip("0") or "0")
    if n > 9:
        raise ValueError(f"角/分位数值应小于 10：{text!r}")
    return n


def parse_cn_amount(raw: str, allow_lower: bool = True) -> CnParseResult:
    text = raw.strip()
    text = re.sub(r"^(?:人民币|RMB|¥|￥)\s*", "", text)
    text = re.sub(r"^(?:（大写）|\(大写\)|大写[:：]?)\s*", "", text)
    text = text.replace(" ", "").replace("　", "").strip("（）()，。,、；;")

    used_lower = False
    lower_found: list[str] = []
    mapped_chars: list[str] = []
    for ch in text:
        if ch in "一二三四五六七八九两十百千":
            if not allow_lower:
                raise ValueError(f"含非大写汉字数字：{raw!r}")
            used_lower = True
            if ch not in lower_found:
                lower_found.append(ch)
            if ch == "十":
                mapped_chars.append("拾")
            elif ch == "百":
                mapped_chars.append("佰")
            elif ch == "千":
                mapped_chars.append("仟")
            else:
                mapped_chars.append(DIGITS_UPPER[CHAR_TO_DIGIT[ch]])
        elif ch in "念毛另":
            raise ValueError(f"含票据禁用填法字「{ch}」（毛、念、另等不得代替角、零、两）：{raw!r}")
        else:
            mapped_chars.append(ch)
    text = "".join(mapped_chars)

    text = text.translate(TRADITIONAL_MAP)
    negative = False
    if text.startswith("负"):
        negative = True
        text = text[1:]

    allowed = set("零壹贰叁肆伍陆柒捌玖拾佰仟万亿元角分整")
    bad = [c for c in text if c not in allowed]
    if bad:
        raise ValueError(f"含非大写金额字符 {''.join(sorted(set(bad)))!r}：{raw!r}")
    if not text or text.count("整") > 1:
        raise ValueError(f"大写金额为空或含多个「整」：{raw!r}")
    has_zheng = text.endswith("整")
    body = text[:-1] if has_zheng else text
    if "整" in body:
        raise ValueError(f"「整」只应出现在末尾：{raw!r}")

    if "元" in body:
        if body.count("元") > 1:
            raise ValueError(f"出现多个「元」：{raw!r}")
        yuan_part, frac_part = body.split("元", 1)
        ends_at_yuan = (frac_part == "")
    else:
        if any(u in body for u in "拾佰仟万亿"):
            raise ValueError(f"含拾佰仟万等大单位但缺「元」：{raw!r}")
        yuan_part, frac_part = "", body
        ends_at_yuan = False

    yuan_val = _parse_group_section(yuan_part) if yuan_part else 0
    if "角" in frac_part and frac_part.count("角") != 1:
        raise ValueError(f"「角」出现次数异常：{raw!r}")
    if "分" in frac_part and frac_part.count("分") != 1:
        raise ValueError(f"「分」出现次数异常：{raw!r}")
    if frac_part and "角" not in frac_part and "分" not in frac_part and frac_part != "零":
        raise ValueError(f"元后非零角分片段：{frac_part!r}")

    jiao = 0
    fen = 0
    frac_digits_text = frac_part
    if "角" in frac_part:
        before_jiao, rest = frac_part.split("角", 1)
        jiao = _parse_frac_digits(before_jiao)
        if "分" in rest:
            before_fen, after_fen = rest.split("分", 1)
            if after_fen:
                raise ValueError(f"「分」后有多余字符：{raw!r}")
            fen = _parse_frac_digits(before_fen)
        else:
            after_jiao = rest
            if after_jiao:
                raise ValueError(f"「角」后无分却跟数字：{raw!r}")
    elif "分" in frac_part:
        before_fen, after_fen = frac_part.split("分", 1)
        if after_fen:
            raise ValueError(f"「分」后有多余字符：{raw!r}")
        jiao = 0
        fen = _parse_frac_digits(before_fen)

    zheng_after_fen = ("分整" in text) or bool(re.search(r"分.*整$", text))
    missing_zero_before_fen = False
    if yuan_part and "元" in body and frac_part:
        frac_prefix = frac_part.split("角", 1)[0]
        has_ling_after_yuan = "零" in frac_prefix
        if fen > 0 and jiao == 0 and not has_ling_after_yuan:
            missing_zero_before_fen = True

    value = Decimal(yuan_val) + Decimal(jiao) / Decimal(10) + Decimal(fen) / Decimal(100)
    if negative:
        value = -value
    if value == 0 and not yuan_part and not frac_part:
        raise ValueError(f"无法解析的大写金额：{raw!r}")

    return CnParseResult(
        value=value,
        raw_normalized=text,
        used_lower_digits=used_lower,
        lower_chars_found=lower_found,
        has_zheng=has_zheng,
        zheng_after_fen=zheng_after_fen,
        ends_at_yuan=ends_at_yuan,
        missing_zero_before_fen=missing_zero_before_fen,
        jiao=jiao,
        fen=fen,
    )


def check_cn_style(info: CnParseResult, canonical_without_rmb: str) -> list[str]:
    msgs: list[str] = []
    if info.used_lower_digits:
        msgs.append("使用了小写汉字数字「" + "、".join(info.lower_chars_found) + "」，附一第一条规范大写字样为壹、贰、叁、佰、仟等（并明文不得用一、二、三、十等填写）")
    if info.zheng_after_fen:
        msgs.append("有「分」但在「分」后写了「整/正」字，附一第二条规定分后面不写整（正）字")
    if info.missing_zero_before_fen:
        msgs.append("角位为 0、分位非 0 时「元」后漏写「零」字，附一第五条（四）规定元后应写零字")
    if info.ends_at_yuan and info.value == info.value.to_integral_value() and info.value != 0 and not info.has_zheng:
        msgs.append("大写金额到「元」为止未写「整」（或「正」）字，附一第二条规定应写整（正）字")
    if msgs:
        msgs.append("参考规范写法：" + canonical_without_rmb)
    return msgs


# ---------------- 票据出票日期（附一第七条） ----------------

BILL_YEAR_DIGITS = {"零": 0, "〇": 0, "壹": 1, "贰": 2, "貳": 2, "叁": 3, "肆": 4, "伍": 5, "陆": 6, "陸": 6, "柒": 7, "捌": 8, "玖": 9, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def date_to_bill_cn(d: date) -> str:
    year_cn = "".join(DIGITS_UPPER[int(ch)] for ch in f"{d.year:04d}") + "年"
    m = d.month
    if m in (1, 2):
        month_cn = "零" + DIGITS_UPPER[m] + "月"
    elif m == 10:
        month_cn = "零壹拾月"
    elif 3 <= m <= 9:
        month_cn = DIGITS_UPPER[m] + "月"
    else:
        month_cn = "壹拾" + DIGITS_UPPER[m - 10] + "月"

    day_num = d.day
    if 1 <= day_num <= 9:
        day_cn = "零" + DIGITS_UPPER[day_num] + "日"
    elif day_num == 10:
        day_cn = "零壹拾日"
    elif 11 <= day_num <= 19:
        day_cn = "壹拾" + DIGITS_UPPER[day_num - 10] + "日"
    elif day_num == 20:
        day_cn = "零贰拾日"
    elif 21 <= day_num <= 29:
        day_cn = "贰拾" + DIGITS_UPPER[day_num - 20] + "日"
    elif day_num == 30:
        day_cn = "零叁拾日"
    else:
        day_cn = "叁拾壹日"
    return year_cn + month_cn + day_cn


def _parse_bill_small_num(s: str) -> int:
    s = s.replace("貳", "贰").replace("陸", "陆").replace("拾", "十")
    s = re.sub(r"^零+", "", s)
    if not s:
        return 0
    if "十" in s:
        parts = s.split("十")
        if len(parts) != 2:
            raise ValueError(f"十 重复：{s!r}")
        left = parts[0]
        right = parts[1]
        tens = 1 if left == "" else CHAR_TO_DIGIT.get(left, -1)
        ones = 0 if right == "" else CHAR_TO_DIGIT.get(right, -1)
        if tens < 1 or ones < 0:
            raise ValueError(f"无法解析日期数字：{s!r}")
        return tens * 10 + ones
    total = 0
    for ch in s:
        if ch not in CHAR_TO_DIGIT:
            raise ValueError(f"非法数字字：{ch!r}")
        total = total * 10 + CHAR_TO_DIGIT[ch]
    return total


def parse_bill_cn_date(text: str) -> tuple[date, str | None]:
    s = text.strip().replace(" ", "").strip("（）()，。,、；;")
    m = re.fullmatch(r"([零〇壹贰貳叁肆伍陆陸柒捌玖一二两三四五六七八九]{2,4})年([零〇壹贰貳叁肆伍陆陸柒捌玖十拾]{1,4})月([零〇壹贰貳叁肆伍陆陸柒捌玖十拾]{1,5})日?", s)
    if not m:
        raise ValueError(f"不是可识别的中文大写日期（示例：贰零贰陆年零壹月壹拾伍日）：{text!r}")
    y_str, m_str, d_str = m.group(1), m.group(2), m.group(3)
    if len(y_str) == 4 and all(ch in BILL_YEAR_DIGITS for ch in y_str):
        year = int("".join(str(BILL_YEAR_DIGITS[ch]) for ch in y_str))
    else:
        year = _parse_bill_small_num(y_str)
    month = _parse_bill_small_num(m_str)
    day_num = _parse_bill_small_num(d_str)
    try:
        d = date(year, month, day_num)
    except ValueError as exc:
        raise ValueError(f"公历日期不存在：{year}年{month}月{day_num}日（{exc}）") from exc
    canonical = date_to_bill_cn(d)
    warn = None
    if s != canonical and s != canonical + "日":
        warn = f"按附一第七条规范写法应为「{canonical}」（原写法「{s}」解析日期为 {d.isoformat()}）"
    return d, warn


# ---------------- 输入读取（txt/md/csv/tsv/docx/stdin） ----------------

W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _element_text(elem: ElementTree.Element) -> str:
    parts: list[str] = []
    for node in elem.iter():
        if node.tag == W_NS + "t" and node.text:
            parts.append(node.text)
        elif node.tag == W_NS + "tab":
            parts.append("\t")
    return "".join(parts)


def extract_docx_lines(path: Path) -> list[str]:
    try:
        with zipfile.ZipFile(path) as zf:
            xml_bytes = zf.read("word/document.xml")
    except KeyError as exc:
        raise UserError(f"不是有效的 Word .docx 文档（缺少 word/document.xml）：{path}") from exc
    except zipfile.BadZipFile as exc:
        raise UserError(f".docx 文件已损坏或不是真正的 docx 格式：{path}") from exc
    root = ElementTree.fromstring(xml_bytes)
    body = root.find(W_NS + "body")
    if body is None:
        return []
    lines: list[str] = []
    for child in list(body):
        if child.tag == W_NS + "p":
            lines.append(_element_text(child))
        elif child.tag == W_NS + "tbl":
            for tr in list(child):
                if tr.tag != W_NS + "tr":
                    continue
                cells: list[str] = []
                for tc in list(tr):
                    if tc.tag != W_NS + "tc":
                        continue
                    p_texts = [_element_text(p).strip() for p in list(tc) if p.tag == W_NS + "p"]
                    cell_text = " ".join(t for t in p_texts if t)
                    cells.append(cell_text.replace("\n", " "))
                lines.append("\t".join(cells))
    return lines


def decode_bytes(raw: bytes, encoding_hint: str | None = None) -> tuple[str, str]:
    if encoding_hint:
        try:
            return raw.decode(encoding_hint), encoding_hint
        except (UnicodeDecodeError, LookupError) as exc:
            raise UserError(f"按指定编码 {encoding_hint} 解码失败：{exc}") from exc
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16"), "utf-16"
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        try:
            return raw.decode("gb18030"), "gb18030"
        except UnicodeDecodeError as exc:
            raise UserError("无法识别文件编码（已尝试 utf-8、gb18030），可用 --encoding 指定编码") from exc


def read_input_lines(args: argparse.Namespace) -> tuple[list[str], str, str]:
    sources = sum(1 for x in (args.text, args.file) if x is not None)
    if sources > 1:
        raise UserError("--text 与 --file 不能同时使用")
    if args.file:
        p = Path(args.file)
        if not p.is_file():
            raise UserError(f"文件不存在：{args.file}")
        suffix = p.suffix.lower()
        if suffix == ".docx":
            docx_lines = extract_docx_lines(p)
            if not any(ln.strip() for ln in docx_lines):
                raise UserError(f"文档中未读取到可校对的文本内容（空文档或无正文段落/表格）：{args.file}")
            return docx_lines, str(p), "docx"
        if suffix not in ("", ".txt", ".md", ".csv", ".tsv"):
            raise UserError(f"暂不支持的文件类型 {suffix}（支持 .docx/.txt/.md/.csv/.tsv，或用管道输入）")
        text, enc = decode_bytes(p.read_bytes(), args.encoding)
        if not text.strip():
            raise UserError(f"文件内容为空或全为空白：{args.file}")
        return text.splitlines(), str(p), enc
    if args.text is not None:
        if not args.text.strip():
            raise UserError("--text 文本为空或全为空白；请传入需要校对的单据内容")
        return args.text.splitlines(), "<--text>", "text"
    if not sys.stdin.isatty():
        raw = sys.stdin.buffer.read()
        if not raw.strip():
            raise UserError("标准输入为空；请用 --file、--text 或管道传入单据文本")
        text, enc = decode_bytes(raw, args.encoding)
        return text.splitlines(), "<stdin>", enc
    raise UserError("请提供 --file 路径、--text 文本，或通过标准输入管道传入单据内容")


# ---------------- 报告条目 ----------------

CHECK_LABELS = {
    "amount": "金额一致性",
    "sum": "明细加总",
    "date": "日期核对",
    "tax": "税额勾稽",
    "percent": "比例合计",
    "seq": "编号连续",
}

CHECK_ALIASES = {
    "金额": "amount", "金额一致性": "amount", "大小写": "amount", "大小写金额": "amount", "amount": "amount",
    "加总": "sum", "明细加总": "sum", "合计": "sum", "sum": "sum",
    "日期": "date", "日期核对": "date", "星期": "date", "date": "date",
    "税率": "tax", "税额": "tax", "税额勾稽": "tax", "tax": "tax",
    "比例": "percent", "占比": "percent", "比例合计": "percent", "percent": "percent",
    "编号": "seq", "条款": "seq", "页码": "seq", "编号连续": "seq", "seq": "seq",
}

SEVERITY_LABEL = {"error": "需核对矛盾", "warning": "规范与口径提示"}


@dataclass
class Finding:
    check: str
    severity: str
    title: str
    detail: str
    lines: list[int] = field(default_factory=list)
    excerpt: str = ""
    expected: str | None = None
    actual: str | None = None
    diff: str | None = None
    suggestion: str | None = None
    basis: str | None = None

    def to_dict(self) -> dict:
        return {
            "check": self.check,
            "checkLabel": CHECK_LABELS[self.check],
            "severity": self.severity,
            "severityLabel": SEVERITY_LABEL[self.severity],
            "title": self.title,
            "detail": self.detail,
            "lines": self.lines,
            "excerpt": self.excerpt,
            "expected": self.expected,
            "actual": self.actual,
            "diff": self.diff,
            "suggestion": self.suggestion,
            "basis": self.basis,
        }


@dataclass
class MoneyHit:
    value: Decimal
    raw: str
    start: int
    end: int


# ---------------- 金额提取与大小写配对 ----------------

NUM_CORE = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
SMALL_MONEY_RE = re.compile(
    r"(?<![\d.])"
    r"(?:[¥￥]\s*" + NUM_CORE + r"|[Rr][Mm][Bb]\s*" + NUM_CORE
    + r"|" + NUM_CORE + r"\s*(?:元|圆)(?!角|分))"
)
LABEL_MONEY_RE = re.compile(
    r"(?:合同金额|合同总价|总金额|总价款|含税总价|含税金额|不含税金额|价税合计|金额合计|合计金额|总金额|总金额大写|金额|总价|价款|合计|小计|实付|应付|预付款|质保金|货款)"
    r"\s*(?:[（(]小写[)）])?\s*[:：为]?\s*(?:[¥￥]\s*)?(" + NUM_CORE + r")(?![\d.]*(?:号|年|月|日|%|％))"
)
BAD_AFTER_UNIT_RE = re.compile(r"^\s*(?:号|栋|幢|层|楼|室|日|月|年|%|％|折|个|件|台|套|米|厘米|平方|㎡|页|条|次|人|天|月)")

CN_DATE_LIKE_RE = re.compile(r"^[壹贰叁肆伍陆柒捌玖零]{4}年|^[零壹贰叁肆伍陆柒捌玖拾]{1,4}月")


def is_probable_amount_decimal(val: Decimal, raw: str) -> bool:
    frac = raw.split(".")[1] if "." in raw else ""
    return len(frac.rstrip("0")) <= 2


def extract_small_amounts(line: str) -> list[MoneyHit]:
    hits: list[MoneyHit] = []
    spans: list[tuple[int, int]] = []
    for m in SMALL_MONEY_RE.finditer(line):
        after = line[m.end():]
        if BAD_AFTER_UNIT_RE.match(after):
            continue
        raw = m.group(0)
        try:
            val = parse_money_text(raw)
        except ValueError:
            continue
        if not is_probable_amount_decimal(val, raw):
            continue
        hits.append(MoneyHit(val, raw, m.start(), m.end()))
        spans.append((m.start(), m.end()))
    for m in LABEL_MONEY_RE.finditer(line):
        s, e = m.start(1), m.end(1)
        if any(s < se and e > ss for ss, se in spans):
            continue
        after = line[e:]
        if BAD_AFTER_UNIT_RE.match(after):
            continue
        raw = m.group(1)
        try:
            val = parse_money_text(raw)
        except ValueError:
            continue
        if not is_probable_amount_decimal(val, raw):
            continue
        hits.append(MoneyHit(val, raw, s, e))
        spans.append((s, e))
    hits.sort(key=lambda h: h.start)
    return hits


@dataclass
class BigHit:
    info: CnParseResult
    raw: str
    start: int
    end: int
    parse_error: str | None = None


def extract_big_amounts(line: str) -> list[BigHit]:
    spans: list[tuple[int, int]] = []
    for m in re.finditer(r"[壹贰叁肆伍陆柒捌玖零]{4}年", line):
        spans.append((m.start(), m.end()))
    hits: list[BigHit] = []
    for m in UPPER_CHARS_RE.finditer(line):
        s, e = m.start(), m.end()
        if any(s < se and e > ss for ss, se in spans):
            continue
        token = m.group(0)
        if not re.search(r"[壹贰叁肆伍陆柒捌玖]", token):
            if not token.startswith("零") or not re.search(r"[壹贰叁肆伍陆柒捌玖]", token):
                continue
        after = line[e:]
        before = line[max(0, s - 12):s]
        labelled_big = bool(re.search(r"(?:大写|人民币大写)\s*[:：（(]?\s*(?:人民币\s*)?$", before))
        try:
            info = parse_cn_amount(token, allow_lower=False)
        except ValueError as exc:
            if labelled_big and ("元" in token or "万" in token or "亿" in token):
                hits.append(BigHit(CnParseResult(Decimal(0), token), token, s, e, str(exc)))
            continue
        if "元" not in token and "圆" not in token and "角" not in token and "分" not in token:
            continue
        hits.append(BigHit(info, token, s, e))
        spans.append((s, e))

    lower_cn_re = re.compile(r"[零〇一二两三四五六七八九十百千万壹贰叁肆伍陆柒捌玖拾佰仟圆元角分整正]{2,}")
    for m in lower_cn_re.finditer(line):
        s, e = m.start(), m.end()
        if any(s < se and e > ss for ss, se in spans):
            continue
        before = line[max(0, s - 18):s]
        if not re.search(r"(?:大写|人民币大写)\s*[:：（(]?\s*(?:人民币\s*)?$", before):
            continue
        token = m.group(0)
        if not re.search(r"[一二两三四五六七八九]", token) or not re.search(r"[元圆角分]", token):
            continue
        try:
            info = parse_cn_amount(token, allow_lower=True)
            hits.append(BigHit(info, token, s, e))
        except ValueError as exc:
            hits.append(BigHit(CnParseResult(Decimal(0), token), token, s, e, str(exc)))
        spans.append((s, e))

    hits.sort(key=lambda h: h.start)
    return hits


def run_amount_check(lines: list[str], args: argparse.Namespace) -> tuple[list[Finding], dict]:
    findings: list[Finding] = []
    tol = Decimal(str(args.amount_tol))
    smalls = [extract_small_amounts(ln) for ln in lines]
    bigs = [extract_big_amounts(ln) for ln in lines]

    pairs: list[tuple[int, int, MoneyHit, BigHit]] = []
    used_s: set[tuple[int, int]] = set()
    used_b: set[tuple[int, int]] = set()

    for i in range(len(lines)):
        ss = smalls[i]
        bs = bigs[i]
        if not ss or not bs:
            continue
        candidates = []
        for si, s in enumerate(ss):
            for bi, b in enumerate(bs):
                mid_s = (s.start + s.end) / 2
                mid_b = (b.start + b.end) / 2
                candidates.append((abs(mid_s - mid_b), si, bi))
        candidates.sort()
        local_s: set[int] = set()
        local_b: set[int] = set()
        for _, si, bi in candidates:
            if si in local_s or bi in local_b:
                continue
            local_s.add(si)
            local_b.add(bi)
            used_s.add((i, si))
            used_b.add((i, bi))
            pairs.append((i, i, ss[si], bs[bi]))

    if args.window > 0:
        rem_s = [(i, si, s) for i in range(len(lines)) for si, s in enumerate(smalls[i]) if (i, si) not in used_s]
        rem_b = [(i, bi, b) for i in range(len(lines)) for bi, b in enumerate(bigs[i]) if (i, bi) not in used_b]

        def dist_key(li1: int, hit1: MoneyHit | BigHit, li2: int, hit2: MoneyHit | BigHit) -> tuple[int, int]:
            return (abs(li1 - li2), abs((hit1.start + hit1.end) - (hit2.start + hit2.end)))

        best_s_to_b: dict[tuple[int, int], list[tuple[tuple[int, int], tuple[int, int]]]] = {}
        best_b_to_s: dict[tuple[int, int], list[tuple[tuple[int, int], tuple[int, int]]]] = {}
        for li_s, si, s in rem_s:
            opts_b = []
            for li_b, bi, b in rem_b:
                dk = dist_key(li_s, s, li_b, b)
                if 1 <= dk[0] <= args.window:
                    opts_b.append((dk, (li_b, bi)))
                    best_b_to_s.setdefault((li_b, bi), []).append((dk, (li_s, si)))
            opts_b.sort(key=lambda x: x[0])
            if opts_b:
                best_s_to_b[(li_s, si)] = [(dk, target) for dk, target in opts_b if dk == opts_b[0][0]]

        for ks, b_list in best_s_to_b.items():
            if len(b_list) != 1:
                continue
            kb = b_list[0][1]
            s_list = [(dk, t) for dk, t in sorted(best_b_to_s.get(kb, []), key=lambda x: x[0])]
            s_unique = [t for dk, t in s_list if dk == s_list[0][0]] if s_list else []
            if s_unique != [ks]:
                continue
            s_obj = next(x[2] for x in rem_s if (x[0], x[1]) == ks)
            b_obj = next(x[2] for x in rem_b if (x[0], x[1]) == kb)
            used_s.add(ks)
            used_b.add(kb)
            pairs.append((ks[0], kb[0], s_obj, b_obj, (ks[0], kb[0])))  # type: ignore[arg-type]

    unpaired_small = sum(1 for i, row in enumerate(smalls) for j in range(len(row)) if (i, j) not in used_s)
    unpaired_big = sum(1 for i, row in enumerate(bigs) for j in range(len(row)) if (i, j) not in used_b)

    ok_count = 0
    style_ok_count = 0
    norm_pairs: list[tuple[int, int, MoneyHit, BigHit, tuple[int, int] | None]] = []
    for p in pairs:
        if len(p) == 5:
            l_lo, l_hi, s, b, lpair = p  # type: ignore[misc]
        else:
            l_lo, l_hi, s, b = p  # type: ignore[misc]
            lpair = (l_lo, l_hi) if l_lo != l_hi else None
        norm_pairs.append((l_lo, l_hi, s, b, lpair))

    for l_lo, l_hi, s, b, lpair in sorted(norm_pairs, key=lambda x: (x[0], x[3].start)):
        line_nos = sorted({x + 1 for x in (lpair if lpair else (l_lo, l_hi))})
        excerpt_lines = [f"第{x}行：{lines[x - 1].strip()[:140]}" for x in line_nos]
        excerpt = "\n".join(excerpt_lines)
        cross_note = f"（跨行配对：第 {lpair[0] + 1} 行与第 {lpair[1] + 1} 行）" if lpair else ""
        if b.parse_error:
            findings.append(Finding(
                check="amount", severity="warning",
                title="「大写」标签后的大写金额疑似格式有误，未能解析",
                detail=f"大写串「{b.raw}」解析失败：{b.parse_error}；对应小写金额为 {format_decimal(s.value, 2)} 元。{cross_note}",
                lines=line_nos, excerpt=excerpt,
                suggestion=decimal_to_cn(s.value, with_rmb=False, round_extra=True),
                basis="中国人民银行《支付结算办法》附一第一条（规范大写字样）",
            ))
            continue
        big_val = b.info.value
        small_val = s.value
        diff_val = abs(small_val - big_val)
        expected_cn = decimal_to_cn(small_val, with_rmb=False, round_extra=True)
        if diff_val > tol:
            findings.append(Finding(
                check="amount", severity="error",
                title=f"大小写金额不一致（差额 {format_decimal(diff_val, 2)} 元）",
                detail=(
                    f"小写 {format_decimal(small_val, 2)} 元（{s.raw.strip()}），"
                    f"大写 {format_decimal(big_val, 2)} 元（{b.raw}），相差 {format_decimal(diff_val, 2)} 元。{cross_note}"
                ),
                lines=line_nos, excerpt=excerpt,
                expected=f"{format_decimal(big_val, 2)} 元 或按小写生成大写「{expected_cn}」（请核实以哪边为准）",
                actual=f"小写 {format_decimal(small_val, 2)} 元 vs 大写 {format_decimal(big_val, 2)} 元",
                diff=f"{format_decimal(diff_val, 2)} 元",
                suggestion=f"若以小写 {format_decimal(small_val, 2)} 元为准，大写应写「人民币{expected_cn}」；若以大写为准，小写应为 {format_decimal(big_val, 2)}。请勿未核实就直接照改。",
                basis=f"中国人民银行《支付结算办法》第十三条：「二者必须一致，二者不一致的票据无效；二者不一致的结算凭证，银行不予受理。」（{PBOC_URL}）；非票据合同文本请结合合同条款核对",
            ))
        else:
            style_msgs = check_cn_style(b.info, expected_cn)
            if style_msgs:
                style_ok_count += 1
                suggestions = style_msgs[:-1]
                findings.append(Finding(
                    check="amount", severity="warning",
                    title="大小写金额数值一致，但大写写法不规范",
                    detail="；".join(suggestions) + f"。（小写与大写均为 {format_decimal(small_val, 2)} 元）{cross_note}",
                    lines=line_nos, excerpt=excerpt,
                    expected=f"人民币{expected_cn}",
                    actual=b.raw,
                    suggestion=f"规范大写参考：人民币{expected_cn}",
                    basis=f"中国人民银行《支付结算办法》附一第一、二、五条（{PBOC_URL}）",
                ))
            else:
                ok_count += 1

    stats = {
        "checkedPairsOk": ok_count,
        "styleWarningPairs": style_ok_count,
        "unpairedSmallCount": unpaired_small,
        "unpairedBigCount": unpaired_big,
    }
    return findings, stats


# ---------------- 表格识别与加总、占比、税额 ----------------

SUM_HEADER_KEYWORDS = ("金额", "价款", "总价", "合计", "小计", "费用", "货款", "含税", "不含税", "价税", "总额", "数量", "工程量")
SUM_HEADER_EXCLUDE = ("序号", "编号", "税率", "占比", "比例", "权重", "百分比", "单价", "年份", "月份", "日期")
PCT_HEADER_KEYWORDS = ("占比", "比例", "权重", "百分比", "份额")
NO_HEADER_EXCLUDE_WORDS = ("序号", "编号")


def _non_thousands_commas(s: str) -> int:
    masked = re.sub(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", "0", s)
    return masked.count(",")


def is_table_row(line: str) -> bool:
    s = line.strip()
    if not s:
        return False
    if s.startswith("|") or (s.count("|") >= 2):
        return True
    if "\t" in s:
        return True
    if _non_thousands_commas(s) >= 2:
        try:
            row = next(csv.reader([s]))
            if len(row) >= 3:
                return True
        except Exception:
            return False
    return False


def split_table_row(line: str) -> list[str]:
    s = line.strip()
    if "|" in s and (s.startswith("|") or "\t" not in s):
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|"):
            s = s[:-1]
        return [c.strip() for c in s.split("|")]
    if "\t" in s:
        return [c.strip() for c in s.split("\t")]
    if "," in s:
        return [c.strip() for c in next(csv.reader([s]))]
    return [s]


def is_md_separator_row(cells: list[str]) -> bool:
    non_empty = [c for c in cells if c]
    if not non_empty:
        return False
    return all(re.fullmatch(r":?-{2,}:?", c) for c in non_empty)


def is_summary_cell(cell: str) -> str | None:
    t = re.sub(r"\s+", "", cell)
    t = re.sub(r"[（(].*?[)）]", "", t)
    if not t or len(t) > 14:
        return None
    if re.match(r"^(?:合计|总计|共计|总金额|总计金额|合计金额|总额)", t):
        return "grand"
    if re.match(r"^小计", t):
        return "sub"
    return None


def row_summary_kind(cells: list[str]) -> str | None:
    for c in cells:
        k = is_summary_cell(c)
        if k:
            return k
    return None


def cell_number(cell: str) -> Decimal | None:
    t = cell.strip()
    if not t or t in ("—", "-", "/", "— —", "无", "N/A"):
        return None
    t = re.sub(r"^[¥￥]\s*|^[Rr][Mm][Bb]\s*", "", t)
    t = t.replace(",", "").replace("，", "").replace(" ", "")
    t = re.sub(r"(?:元|圆|个|台|件|套)$", "", t)
    if t.startswith("(") and t.endswith(")"):
        t = "-" + t[1:-1]
    if not re.fullmatch(r"-?(?:\d+(?:\.\d*)?|\.\d+)", t):
        return None
    try:
        return Decimal(t)
    except InvalidOperation:
        return None


def parse_pct_cell(cell: str) -> Decimal | None:
    t = cell.strip().replace(" ", "")
    if t.endswith("%") or t.endswith("％"):
        t = t[:-1].replace(",", "")
        try:
            return Decimal(t)
        except InvalidOperation:
            return None
    n = cell_number(t)
    if n is None:
        return None
    if 0 <= n <= 1:
        return n * Decimal(100)
    return n


def parse_rate_cell(cell: str) -> Decimal | None:
    t = cell.strip().replace(" ", "")
    if t.endswith("%") or t.endswith("％"):
        try:
            return Decimal(t[:-1].replace(",", ""))
        except InvalidOperation:
            return None
    n = cell_number(t)
    if n is None or n < 0 or n > 100:
        return None
    if 0 < n <= 1:
        return n * Decimal(100)
    return n


def run_sum_and_table_checks(lines: list[str], args: argparse.Namespace) -> tuple[list[Finding], dict]:
    findings: list[Finding] = []
    sum_ok = 0
    pct_ok = 0
    tax_rows_ok = 0
    sum_tol = Decimal(str(args.tol))
    pct_tol = Decimal(str(args.pct_tol))
    tax_tol = Decimal(str(args.tax_tol))

    i = 0
    n = len(lines)
    while i < n:
        if not is_table_row(lines[i]):
            i += 1
            continue
        start = i
        block: list[tuple[int, list[str]]] = []
        while i < n and is_table_row(lines[i]):
            cells = split_table_row(lines[i])
            if is_md_separator_row(cells):
                i += 1
                continue
            block.append((i, cells))
            i += 1
        if len(block) < 2:
            continue
        first_line_raw = lines[start].strip()
        is_comma_only_block = ("|" not in first_line_raw and "\t" not in first_line_raw)
        if is_comma_only_block:
            widths: dict[int, int] = {}
            for _, cells in block:
                widths[len(cells)] = widths.get(len(cells), 0) + 1
            max_same_width = max(widths.values()) if widths else 0
            if len(block) < 3 or max_same_width < 3:
                i = start + 1
                continue

        max_cols = max(len(c) for _, c in block)
        norm_block = [(ln, c + [""] * (max_cols - len(c))) for ln, c in block]

        header_cells = norm_block[0][1]
        header_score = sum(1 for c in header_cells if c and cell_number(c) is None)
        has_header = header_score >= max(1, (len([c for c in header_cells if c]) + 1) // 2)
        header = header_cells if has_header else [""] * max_cols
        body = norm_block[1:] if has_header else norm_block

        seq_cols: set[int] = set()
        for ci in range(max_cols):
            h = header[ci]
            if any(k in h for k in ("序号", "编号")) and "金额" not in h:
                seq_cols.add(ci)
                continue
            col_vals = [cell_number(c[ci]) for _, c in body if row_summary_kind(c) is None]
            nums = [v for v in col_vals if v is not None and v == v.to_integral_value()]
            if len(nums) >= 3 and nums == [Decimal(k) for k in range(1, len(nums) + 1)]:
                seq_cols.add(ci)

        # 1. 明细加总核对
        for idx, (ln, cells) in enumerate(body):
            kind = row_summary_kind(cells)
            if not kind:
                continue
            if kind == "grand":
                scope = [(bln, bc) for bln, bc in body[:idx] if row_summary_kind(bc) != "grand"]
                detail_rows = [(bln, bc) for bln, bc in scope if row_summary_kind(bc) != "sub"]
                skipped_sub = len(scope) - len(detail_rows)
            else:
                prev_bound = 0
                for j in range(idx - 1, -1, -1):
                    if row_summary_kind(body[j][1]) is not None:
                        prev_bound = j + 1
                        break
                detail_rows = [(bln, bc) for bln, bc in body[prev_bound:idx] if row_summary_kind(bc) is None]
                skipped_sub = 0
            scope_label = "上方全部明细行（已跳过小计行）" if kind == "grand" else "上一汇总行之后的本组明细行"
            for ci in range(max_cols):
                if ci in seq_cols:
                    continue
                stated = cell_number(cells[ci])
                if stated is None:
                    continue
                h = header[ci]
                if has_header:
                    if any(k in h for k in SUM_HEADER_EXCLUDE):
                        continue
                    if not any(k in h for k in SUM_HEADER_KEYWORDS):
                        vals_check = [cell_number(bc[ci]) for _, bc in detail_rows if cell_number(bc[ci]) is not None]
                        if len(vals_check) < 2:
                            continue
                vals_with_ln = [(bln, cell_number(bc[ci])) for bln, bc in detail_rows]
                vals_with_ln = [(bln, v) for bln, v in vals_with_ln if v is not None]
                if len(vals_with_ln) < 2:
                    continue
                actual_sum = sum((v for _, v in vals_with_ln), Decimal(0))
                diff = actual_sum - stated
                row_lines = [x[0] + 1 for x in vals_with_ln]
                ex_lines = [ln + 1]
                ex_text = [f"合计行第 {ln + 1} 行：{lines[ln].strip()[:140]}"]
                for dl in row_lines[:6]:
                    ex_text.append(f"明细第 {dl} 行：{lines[dl - 1].strip()[:110]}")
                if len(row_lines) > 6:
                    ex_text.append(f"……（其余明细行：{', '.join(str(x) for x in row_lines[6:])}）")
                h_desc = f"「{h}」列" if h else f"第 {ci + 1} 列"
                if abs(diff) > sum_tol:
                    findings.append(Finding(
                        check="sum", severity="error",
                        title=f"明细加总与标注合计不符（{h_desc}，差 {format_decimal(abs(diff), 2)}）",
                        detail=(
                            f"{h_desc}：汇总{scope_label}共 {len(vals_with_ln)} 行（第 {min(row_lines)}–{max(row_lines)} 行内），"
                            f"实加合计 {format_decimal(actual_sum, 2)}，表内标注合计 {format_decimal(stated, 2)}，"
                            f"实加 − 标注 = {format_decimal(diff, 2)}。"
                            + (f" 另跳过 {skipped_sub} 行小计未重复累加。" if skipped_sub else "")
                        ),
                        lines=ex_lines, excerpt="\n".join(ex_text),
                        expected=f"{format_decimal(actual_sum, 2)}（按明细实加）",
                        actual=f"{format_decimal(stated, 2)}（标注合计）",
                        diff=format_decimal(diff, 2),
                        suggestion="请逐行核对是否有漏项、重项、改价未同步，或合计公式区间选错。",
                    ))
                else:
                    sum_ok += 1

        # 2. 比例合计核对（核对「标注合计 vs 明细实加合计」，不武断要求必须为 100%）
        for ci in range(max_cols):
            h = header[ci]
            if not any(k in h for k in PCT_HEADER_KEYWORDS):
                continue
            detail_vals = []
            stated_pct: tuple[int, Decimal] | None = None
            for bln, bc in body:
                kind = row_summary_kind(bc)
                pv = parse_pct_cell(bc[ci])
                if kind and pv is not None and stated_pct is None:
                    stated_pct = (bln, pv)
                elif not kind and pv is not None:
                    detail_vals.append((bln, pv))
            if len(detail_vals) < 2 or stated_pct is None:
                continue
            s_pct = sum((v for _, v in detail_vals), Decimal(0))
            d_pct = s_pct - stated_pct[1]
            if abs(d_pct) > pct_tol:
                row_lines = [x[0] + 1 for x in detail_vals]
                findings.append(Finding(
                    check="percent", severity="warning",
                    title=f"占比列「{h}」明细加总与合计标注相差 {format_decimal(abs(d_pct), 2)} 个百分点",
                    detail=(
                        f"明细 {len(detail_vals)} 项（第 {min(row_lines)}–{max(row_lines)} 行）实加 {format_decimal(s_pct, 2)}%，"
                        f"合计行（第 {stated_pct[0] + 1} 行）标注 {format_decimal(stated_pct[1], 2)}%。"
                    ),
                    lines=[stated_pct[0] + 1], excerpt=f"第 {stated_pct[0] + 1} 行：{lines[stated_pct[0]]}",
                    expected=f"{format_decimal(s_pct, 2)}%", actual=f"{format_decimal(stated_pct[1], 2)}%",
                    diff=f"{format_decimal(d_pct, 2)} 个百分点",
                    suggestion="占比分项四舍五入尾差在容差内已自动放过；超出容差请核对是否漏项或混入非互斥项。",
                ))
            else:
                pct_ok += 1

        # 3. 表格税率勾稽（按表头定位列，互斥占用防跨词子串抢列）
        used_tax_cols: set[int] = set()

        def _pick_tax_col(pred) -> int | None:
            for ci, h in enumerate(header):
                if ci not in used_tax_cols and h and pred(h):
                    used_tax_cols.add(ci)
                    return ci
            return None

        col_net = _pick_tax_col(lambda h: ("不含税" in h or "未税" in h) and "税率" not in h)
        col_rate = _pick_tax_col(lambda h: "税率" in h)
        col_tax = _pick_tax_col(lambda h: ("税额" in h or "税金" in h) and "税率" not in h and "不含税" not in h and "未税" not in h)
        col_gross = _pick_tax_col(lambda h: ("价税合计" in h or "含税金额" in h or "含税总价" in h) and "不含税" not in h and "未税" not in h)
        if col_rate is not None and has_header:
            for bln, bc in body:
                if row_summary_kind(bc) is not None:
                    continue
                rate = parse_rate_cell(bc[col_rate])
                net = cell_number(bc[col_net]) if col_net is not None else None
                tax_amt = cell_number(bc[col_tax]) if col_tax is not None else None
                gross = cell_number(bc[col_gross]) if col_gross is not None else None
                row_taxes, row_hard = check_tax_equations(net, tax_amt, gross, rate, tax_tol, f"第 {bln + 1} 行")
                if row_taxes or row_hard:
                    for f in row_taxes + row_hard:
                        f.lines = [bln + 1]
                        f.excerpt = f"第 {bln + 1} 行：{lines[bln].strip()[:140]}"
                        findings.append(f)
                elif (net is not None and tax_amt is not None) or (gross is not None and (net is not None or tax_amt is not None)):
                    tax_rows_ok += 1

    # 普通文本序号明细行加总（非表格行）
    item_re = re.compile(r"^\s*(\d{1,3})\s*[\.、）)]\s*")
    i = 0
    while i < n:
        if is_table_row(lines[i]) or not item_re.match(lines[i]):
            i += 1
            continue
        items: list[tuple[int, Decimal]] = []
        j = i
        while j < n and item_re.match(lines[j]) and not is_table_row(lines[j]):
            ms = extract_small_amounts(lines[j])
            if ms:
                items.append((j, ms[-1].value))
            j += 1
        while j < n and not lines[j].strip():
            j += 1
        if j < n and not is_table_row(lines[j]):
            kind = row_summary_kind([lines[j]])
            ms = extract_small_amounts(lines[j])
            if kind and ms and len(items) >= 2:
                stated = ms[-1].value
                actual_sum = sum((v for _, v in items), Decimal(0))
                diff = actual_sum - stated
                ln_list = [x[0] + 1 for x in items]
                ex_text = [f"明细第 {ln} 行：{lines[ln - 1].strip()[:110]}" for ln in ln_list[:6]] + [f"合计第 {j + 1} 行：{lines[j].strip()[:110]}"]
                if abs(diff) > sum_tol:
                    findings.append(Finding(
                        check="sum", severity="error",
                        title=f"编号明细实加与合计不符（差 {format_decimal(abs(diff), 2)} 元）",
                        detail=f"共 {len(items)} 项编号明细（第 {min(ln_list)}–{max(ln_list)} 行）实加 {format_decimal(actual_sum, 2)} 元，第 {j + 1} 行标注合计 {format_decimal(stated, 2)} 元，差额 {format_decimal(diff, 2)} 元。",
                        lines=[j + 1], excerpt="\n".join(ex_text),
                        expected=f"{format_decimal(actual_sum, 2)} 元", actual=f"{format_decimal(stated, 2)} 元", diff=format_decimal(diff, 2),
                    ))
                else:
                    sum_ok += 1
        i = max(j, i + 1)

    # 正文带标签税额勾稽（税率：X%，不含税金额：A，税额：B，含税金额/价税合计：C）
    for idx, line in enumerate(lines):
        if is_table_row(line):
            continue
        rate = None
        m_rate = re.search(r"税率\s*(?:为|是)?\s*[:：]?\s*(\d+(?:\.\d+)?)\s*[%％]", line)
        if m_rate:
            rate = Decimal(m_rate.group(1))
        net = _labelled_amount(line, r"(?:不含税金额|未税金额|不含税价款|未税价款|不含税总额|不含税价)")
        tax_amt = _labelled_amount(line, r"(?<!含)(?<!未)(?:税额|税金)")
        gross = _labelled_amount(line, r"(?<!不)(?:价税合计|含税金额|含税总价|含税价款)")
        if net is None and tax_amt is None and gross is None:
            continue
        row_taxes, row_hard = check_tax_equations(net, tax_amt, gross, rate, tax_tol, f"第 {idx + 1} 行")
        for f in row_taxes + row_hard:
            f.lines = [idx + 1]
            f.excerpt = f"第 {idx + 1} 行：{line.strip()[:140]}"
            findings.append(f)
        if not row_taxes and not row_hard and (net is not None and tax_amt is not None):
            tax_rows_ok += 1

    return findings, {"checkedSumsOk": sum_ok, "checkedPercentsOk": pct_ok, "checkedTaxOk": tax_rows_ok}


def _labelled_amount(line: str, label_pattern: str) -> Decimal | None:
    m = re.search(label_pattern + r"\s*(?:为|是)?\s*[:：]?\s*(?:人民币\s*)?(?:[¥￥]\s*)?(" + NUM_CORE + r")\s*(?:元)?", line)
    if not m:
        return None
    try:
        return parse_money_text(m.group(1))
    except ValueError:
        return None


def check_tax_equations(net: Decimal | None, tax_amt: Decimal | None, gross: Decimal | None, rate: Decimal | None, tol: Decimal, where: str) -> tuple[list[Finding], list[Finding]]:
    tax_hints: list[Finding] = []
    hard_errs: list[Finding] = []
    if net is not None and tax_amt is not None and rate is not None:
        expected_tax = (net * rate / Decimal(100)).quantize(CENT, rounding=ROUND_HALF_UP)
        if abs(expected_tax - tax_amt) > tol:
            tax_hints.append(Finding(
                check="tax", severity="warning",
                title=f"税额与「不含税 × 税率」推算值相差 {format_decimal(abs(expected_tax - tax_amt), 2)} 元",
                detail=f"{where}：不含税 {format_decimal(net, 2)} 元 × 税率 {format_decimal(rate)}% 应为 {format_decimal(expected_tax, 2)} 元，文中税额为 {format_decimal(tax_amt, 2)} 元（容差 ±{format_decimal(tol, 2)} 元）。",
                expected=f"{format_decimal(expected_tax, 2)} 元", actual=f"{format_decimal(tax_amt, 2)} 元", diff=format_decimal(expected_tax - tax_amt, 2),
                suggestion="可能是「先汇总不含税金额再统一计税」与「逐行计税」口径差异，也可能是税率或税额笔误，请人工确认计税口径。",
            ))
    if net is not None and gross is not None:
        if tax_amt is not None:
            expected_gross = net + tax_amt
            if abs(expected_gross - gross) > tol:
                hard_errs.append(Finding(
                    check="tax", severity="error",
                    title=f"「不含税 + 税额 ≠ 价税合计」恒等式不成立（差 {format_decimal(abs(expected_gross - gross), 2)} 元）",
                    detail=f"{where}：不含税 {format_decimal(net, 2)} + 税额 {format_decimal(tax_amt, 2)} = {format_decimal(expected_gross, 2)} 元，但价税合计写为 {format_decimal(gross, 2)} 元。",
                    expected=f"{format_decimal(expected_gross, 2)} 元", actual=f"{format_decimal(gross, 2)} 元", diff=format_decimal(expected_gross - gross, 2),
                ))
        elif rate is not None:
            expected_gross = (net * (Decimal(1) + rate / Decimal(100))).quantize(CENT, rounding=ROUND_HALF_UP)
            if abs(expected_gross - gross) > tol:
                tax_hints.append(Finding(
                    check="tax", severity="warning",
                    title=f"含税金额与「不含税 × (1 + 税率)」推算值相差 {format_decimal(abs(expected_gross - gross), 2)} 元",
                    detail=f"{where}：不含税 {format_decimal(net, 2)} × (1 + {format_decimal(rate)}%) 约为 {format_decimal(expected_gross, 2)} 元，文中含税金额 {format_decimal(gross, 2)} 元。",
                    expected=f"{format_decimal(expected_gross, 2)} 元", actual=f"{format_decimal(gross, 2)} 元", diff=format_decimal(expected_gross - gross, 2),
                ))
    return tax_hints, hard_errs


# ---------------- 日期核对 ----------------

DATE_CN_RE = re.compile(r"(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?(?![\d日])|(?<!\d)(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
DATE_NUM_RE = re.compile(r"(?<![\d/-])(\d{4})([-/.])(\d{1,2})\2(\d{1,2})(?!\d)")
WEEKDAY_AFTER_RE = re.compile(r"^[\s（(\[【]*\s*(星期|周|礼拜)\s*([一二三四五六日天1234567])\s*[）)\]】]?")
WEEKDAY_NAMES = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]
WEEKDAY_MAP = {"一": 0, "1": 0, "二": 1, "2": 1, "三": 2, "3": 2, "四": 3, "4": 3, "五": 4, "5": 4, "六": 5, "6": 5, "日": 6, "天": 6, "7": 6}
DAYS_CLAIM_RE = re.compile(r"^\s*(?:止|结束|期满|到期|为止)?\s*[,，、]?\s*(?:（[^）]{0,20}）|\([^)]{0,20}\))?\s*(?:共|计|合计|为期|工期|租期|服务期|期限)?\s*(?:为|是)?\s*[:：]?\s*(\d{1,6})\s*天")
RANGE_SEP_RE = re.compile(r"^\s*(?:至|到|—|–|~|～|-)\s*$")
CN_BILL_YEAR_RE = re.compile(r"[壹贰叁肆伍陆柒捌玖零]{4}年")


def _find_dates_on_line(line: str) -> list[tuple[int, int, int, int, int, bool]]:
    """返回 (start, end, y, m, d, is_valid) 列表，位置不重叠。"""
    found: list[tuple[int, int, int, int, int]] = []
    for m in DATE_CN_RE.finditer(line):
        y = int(m.group(1) or m.group(4))
        mo = int(m.group(2) or m.group(5))
        d = int(m.group(3) or m.group(6))
        found.append((m.start(), m.end(), y, mo, d))
    for m in DATE_NUM_RE.finditer(line):
        y, mo, d = int(m.group(1)), int(m.group(3)), int(m.group(4))
        if any(m.start() < fe and m.end() > fs for fs, fe, *_ in found):
            continue
        found.append((m.start(), m.end(), y, mo, d))
    found.sort(key=lambda x: x[0])
    out = []
    for s, e, y, mo, d in found:
        try:
            date(y, mo, d)
            out.append((s, e, y, mo, d, True))
        except ValueError:
            out.append((s, e, y, mo, d, False))
    return out


def run_date_check(lines: list[str], args: argparse.Namespace) -> tuple[list[Finding], dict]:
    findings: list[Finding] = []
    ok_count = 0
    for idx, line in enumerate(lines):
        dates = _find_dates_on_line(line)
        valid_dates: list[tuple[int, int, date]] = []
        for s, e, y, mo, d, is_valid in dates:
            raw = line[s:e]
            if not is_valid:
                findings.append(Finding(
                    check="date", severity="error",
                    title=f"公历日期不存在：{y}年{mo}月{d}日",
                    detail=f"第 {idx + 1} 行写作「{raw}」，但该年月日在公历中不存在（请核对是否笔误或把平年当闰年）。",
                    lines=[idx + 1], excerpt=f"第 {idx + 1} 行：{line.strip()[:140]}",
                    actual=raw, suggestion="请核对真实业务日期。",
                    basis="公历（格里高利历）日期规则：平年 2 月 28 天，闰年 2 月 29 天（年份能被 4 整除且不能被 100 整除，或能被 400 整除为闰年）",
                ))
                continue
            dt = date(y, mo, d)
            valid_dates.append((s, e, dt))
            after = line[e:]
            m_wd = WEEKDAY_AFTER_RE.match(after)
            if m_wd:
                claimed = WEEKDAY_MAP[m_wd.group(2)]
                real = dt.weekday()
                if claimed != real:
                    findings.append(Finding(
                        check="date", severity="error",
                        title=f"日期与星期对不上：{dt.isoformat()} 实为{WEEKDAY_NAMES[real]}",
                        detail=f"第 {idx + 1} 行「{raw}」后标注「{m_wd.group(0).strip()}」，但公历 {dt.isoformat()} 实际是{WEEKDAY_NAMES[real]}。",
                        lines=[idx + 1], excerpt=f"第 {idx + 1} 行：{line.strip()[:140]}",
                        expected=WEEKDAY_NAMES[real], actual=f"{WEEKDAY_NAMES[claimed]}（{m_wd.group(0).strip()}）",
                        suggestion=f"可改为「{dt.isoformat()}（{WEEKDAY_NAMES[real]}）」或核对日期本身是否写错。",
                        basis="datetime.date 公历真值计算",
                    ))
                else:
                    ok_count += 1

        # 起止日期区间天数核对
        for a in range(len(valid_dates)):
            for b in range(a + 1, len(valid_dates)):
                s1, e1, d1 = valid_dates[a]
                s2, e2, d2 = valid_dates[b]
                between = line[e1:s2]
                if len(between) > 25 or not re.search(r"(?:至|到|—|–|~|～|[-])", between):
                    continue
                after2 = line[e2:]
                m_days = DAYS_CLAIM_RE.match(after2)
                if not m_days:
                    continue
                claimed_days = int(m_days.group(1))
                diff_days = (d2 - d1).days
                inclusive_days = diff_days + 1
                if d2 < d1:
                    findings.append(Finding(
                        check="date", severity="error",
                        title=f"结束日期早于开始日期（{d1.isoformat()} → {d2.isoformat()}）",
                        detail=f"第 {idx + 1} 行区间止日 {d2.isoformat()} 比起始日 {d1.isoformat()} 早 {-diff_days} 天。",
                        lines=[idx + 1], excerpt=f"第 {idx + 1} 行：{line.strip()[:140]}",
                        actual=f"起 {d1.isoformat()}，止 {d2.isoformat()}", diff=f"{-diff_days} 天（倒置）",
                    ))
                elif claimed_days != diff_days and claimed_days != inclusive_days:
                    findings.append(Finding(
                        check="date", severity="error",
                        title=f"起止日期天数与标注「{claimed_days} 天」不符（两种口径均对不上）",
                        detail=(
                            f"第 {idx + 1} 行：{d1.isoformat()} 至 {d2.isoformat()}，按日期差（不含起始日）为 {diff_days} 天，"
                            f"按首尾均含为 {inclusive_days} 天，文中写 {claimed_days} 天。"
                        ),
                        lines=[idx + 1], excerpt=f"第 {idx + 1} 行：{line.strip()[:140]}",
                        expected=f"{diff_days} 天（不含起日）或 {inclusive_days} 天（首尾均含）",
                        actual=f"{claimed_days} 天",
                        diff=f"相差 {min(abs(claimed_days - diff_days), abs(claimed_days - inclusive_days))} 天",
                        suggestion="请确认合同约定的工期/服务期计天口径（是否含起算日），并同步修改天数或日期。",
                    ))
                else:
                    ok_count += 1

        # 票据出票日期小写提示（仅在明确「出票日期」标签上下文触发）
        if "出票日期" in line and dates and not CN_BILL_YEAR_RE.search(line):
            for s, e, y, mo, d, is_valid in dates:
                if not is_valid:
                    continue
                dt = date(y, mo, d)
                bill_cn = date_to_bill_cn(dt)
                findings.append(Finding(
                    check="date", severity="warning",
                    title="票据「出票日期」使用了阿拉伯小写日期（银行可不予受理）",
                    detail=f"第 {idx + 1} 行出票日期写为 {y}-{mo:02d}-{d:02d}。中国人民银行《支付结算办法》附一第八条规定：「票据出票日期使用小写填写的，银行不予受理。」",
                    lines=[idx + 1], excerpt=f"第 {idx + 1} 行：{line.strip()[:140]}",
                    suggestion=f"建议填写中文大写：{bill_cn}",
                    basis=f"中国人民银行《支付结算办法》附一第七、八条（{PBOC_URL}）。注：本提示只在含「出票日期」标签时触发，普通合同签订日期不适用票据加零规则。",
                ))
    return findings, {"checkedDatesOk": ok_count}


# ---------------- 条款与页码连续性 ----------------

CLAUSE_HEAD_RE = re.compile(r"^\s*#{0,6}\s*第\s*([零〇一二三四五六七八九十百千万0-9]{1,10})\s*条(?=$|[\s　:：、。．.（(])")
PAGE_LINE_RE = re.compile(r"^\s*(?:第\s*(\d+)\s*页(?:\s*[/／]\s*共\s*(\d+)\s*页)?|[-—–]\s*(\d+)\s*[-—–]|Page\s+(\d+)(?:\s+of\s+(\d+))?)\s*$", re.I)


def parse_cn_ordinal(text: str) -> int | None:
    if text.isdigit():
        return int(text)
    total = 0
    section = 0
    number = 0
    digit_map = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    for ch in text:
        if ch in digit_map:
            number = digit_map[ch]
        elif ch == "十":
            section += (number or 1) * 10
            number = 0
        elif ch == "百":
            section += (number or 1) * 100
            number = 0
        elif ch == "千":
            section += (number or 1) * 1000
            number = 0
        else:
            return None
    return total + section + number


def run_seq_check(lines: list[str], args: argparse.Namespace) -> tuple[list[Finding], dict]:
    findings: list[Finding] = []
    clause_seq: list[tuple[int, int]] = []
    pages: list[tuple[int, int, int | None]] = []

    for idx, line in enumerate(lines):
        m = CLAUSE_HEAD_RE.match(line)
        if m:
            n = parse_cn_ordinal(m.group(1))
            if n is not None and n > 0:
                clause_seq.append((idx + 1, n))
        pm = PAGE_LINE_RE.match(line)
        if pm:
            p_num = pm.group(1) or pm.group(3) or pm.group(4)
            tot = pm.group(2) or pm.group(5)
            pages.append((idx + 1, int(p_num), int(tot) if tot else None))

    if len(clause_seq) >= 3:
        for k in range(1, len(clause_seq)):
            prev_ln, prev_n = clause_seq[k - 1]
            cur_ln, cur_n = clause_seq[k]
            if cur_n != prev_n + 1:
                if cur_n == prev_n:
                    kind = f"重号（与第 {prev_ln} 行重复）"
                    head_title = "条款序号重复"
                elif cur_n < prev_n:
                    kind = f"倒序（编号由第 {prev_n} 条回退到第 {cur_n} 条）"
                    head_title = "条款序号倒序"
                else:
                    lo, hi = prev_n + 1, cur_n - 1
                    kind = f"跳号（缺第 {lo} 条）" if lo == hi else f"跳号（缺第 {lo} 条至第 {hi} 条，共 {hi - lo + 1} 条）"
                    head_title = "条款序号跳号"
                findings.append(Finding(
                    check="seq", severity="warning",
                    title=f"{head_title}：第 {prev_n} 条后直接到第 {cur_n} 条",
                    detail=f"第 {prev_ln} 行为「第 {prev_n} 条」，下一处条款标题在第 {cur_ln} 行为「第 {cur_n} 条」，属{kind}。",
                    lines=[prev_ln, cur_ln],
                    excerpt=f"第 {prev_ln} 行：{lines[prev_ln - 1].strip()[:100]}\n第 {cur_ln} 行：{lines[cur_ln - 1].strip()[:100]}",
                    expected=f"第 {prev_n + 1} 条", actual=f"第 {cur_n} 条",
                    suggestion="若为章节重组后未重排编号、漏删标题，请修正；若文档刻意分节重新编号，可忽略本条提示。",
                ))

    if len(pages) >= 2:
        for k in range(1, len(pages)):
            pln, pn, _ = pages[k - 1]
            cln, cn, _ = pages[k]
            if cn != pn + 1:
                findings.append(Finding(
                    check="seq", severity="warning",
                    title=f"页码序列不连续：第 {pn} 页跳到第 {cn} 页",
                    detail=f"第 {pln} 行页码为 {pn}，第 {cln} 行页码为 {cn}。",
                    lines=[pln, cln],
                    excerpt=f"第 {pln} 行：{lines[pln - 1].strip()}\n第 {cln} 行：{lines[cln - 1].strip()}",
                    expected=f"第 {pn + 1} 页", actual=f"第 {cn} 页",
                ))
    totals = [t for _, _, t in pages if t is not None]
    if totals and len(set(totals)) > 1:
        findings.append(Finding(
            check="seq", severity="warning",
            title="文档中标称总页数（「共 N 页」）前后不一致",
            detail=f"出现过的总页数有：{', '.join(str(x) for x in sorted(set(totals)))}。",
            lines=[ln for ln, _, t in pages if t is not None][:6],
            suggestion="请核对文档合并或拆页后页脚总页数是否同步更新。",
        ))
    if totals and pages and len(pages) >= 2:
        last_ln, last_p, _ = pages[-1]
        if len(set(totals)) == 1 and pages[0][1] == 1 and last_p != totals[0]:
            findings.append(Finding(
                check="seq", severity="warning",
                title=f"末页页码（{last_p}）与标称总页数（共 {totals[0]} 页）不一致",
                detail=f"最后一处页码在第 {last_ln} 行为第 {last_p} 页，文中标称总页数为 {totals[0]}。",
                lines=[last_ln], excerpt=f"第 {last_ln} 行：{lines[last_ln - 1].strip()}",
                expected=f"末页为第 {totals[0]} 页", actual=f"末页标为第 {last_p} 页",
            ))
    return findings, {"clauseHeadingsFound": len(clause_seq), "pageMarkersFound": len(pages)}


# ---------------- 总调度与输出 ----------------

def parse_only(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    result: set[str] = set()
    for piece in re.split(r"[,，、\s]+", raw.strip()):
        if not piece:
            continue
        key = CHECK_ALIASES.get(piece) or CHECK_ALIASES.get(piece.lower())
        if not key:
            raise UserError(f"--only 含无法识别的检查项：{piece!r}（可选：金额、加总、日期、税率、比例、编号）")
        result.add(key)
    return result


def run_scan(args: argparse.Namespace) -> int:
    lines, source, encoding = read_input_lines(args)
    only = parse_only(args.only)
    all_checks = set(CHECK_LABELS)
    enabled = only if only is not None else all_checks

    all_findings: list[Finding] = []
    stats: dict[str, int] = {}
    runners = {
        "amount": lambda: run_amount_check(lines, args),
        "sum": lambda: run_sum_and_table_checks(lines, args),
        "date": lambda: run_date_check(lines, args),
        "tax": lambda: run_sum_and_table_checks(lines, args),
        "percent": lambda: run_sum_and_table_checks(lines, args),
        "seq": lambda: run_seq_check(lines, args),
    }

    # sum/tax/percent 共用表格扫描，合并跑一次再按 enabled 过滤，避免重复执行三遍
    table_findings: list[Finding] | None = None
    table_stats: dict[str, int] = {}

    for key in CHECK_LABELS:
        if key not in enabled:
            continue
        if key in ("sum", "tax", "percent"):
            if table_findings is None:
                table_findings, table_stats = run_sum_and_table_checks(lines, args)
            for f in table_findings:
                if f.check == key:
                    all_findings.append(f)
        else:
            f_list, st = runners[key]()
            all_findings.extend(f_list)
            stats.update(st)
    if table_findings is not None:
        if "sum" in enabled:
            stats["checkedSumsOk"] = table_stats["checkedSumsOk"]
        if "percent" in enabled:
            stats["checkedPercentsOk"] = table_stats["checkedPercentsOk"]
        if "tax" in enabled:
            stats["checkedTaxOk"] = table_stats["checkedTaxOk"]

    order = {"amount": 0, "sum": 1, "date": 2, "tax": 3, "percent": 4, "seq": 5}
    all_findings.sort(key=lambda f: (f.lines[0] if f.lines else 0, 0 if f.severity == "error" else 1, order.get(f.check, 9)))

    errors = sum(1 for f in all_findings if f.severity == "error")
    warnings = sum(1 for f in all_findings if f.severity == "warning")

    notes: list[str] = []
    notes.append(f"口径：金额加总容差 ±{args.tol} 元；大小写差额容差 ±{args.amount_tol} 元；税额勾稽容差 ±{args.tax_tol} 元；占比容差 ±{args.pct_tol} 个百分点；跨行配对窗口 {args.window} 行。")
    notes.append("金额合计只汇总非汇总标签的明细行，自动跳过小计行防重复累加；单价、序号、税率、占比列不混入金额加总。")
    notes.append("算术核对不判断业务事实与法律/税务定性：哪边金额为准、适用何种税率与计税口径、票据效力，均需经办人确认。")
    if args.strict and warnings > 0:
        ok_flag = False
    else:
        ok_flag = errors == 0

    payload = {
        "tool": "numproof",
        "version": VERSION,
        "ok": ok_flag,
        "exitCode": 1 if (errors > 0 or (args.strict and warnings > 0)) else 0,
        "source": source,
        "encoding": encoding,
        "lineCount": len(lines),
        "enabledChecks": sorted(enabled),
        "summary": {
            "errors": errors,
            "warnings": warnings,
            "totalFindings": len(all_findings),
        },
        "verifiedCounts": stats,
        "tolerances": {
            "sumTol": str(args.tol),
            "amountTol": str(args.amount_tol),
            "taxTol": str(args.tax_tol),
            "pctTol": str(args.pct_tol),
            "window": args.window,
            "strict": bool(args.strict),
        },
        "findings": [f.to_dict() for f in all_findings],
        "notes": notes,
        "references": {
            "pbcPaymentSettlementRules": PBOC_URL,
        },
    }

    if args.html:
        try:
            html_text = render_html_report(payload, args.title)
            Path(args.html).write_text(html_text, encoding="utf-8")
        except OSError as exc:
            raise UserError(f"写出 HTML 报告失败（{args.html}）：{exc}") from exc

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_terminal_report(payload, verbose=args.verbose))
    return payload["exitCode"]


def render_terminal_report(payload: dict, verbose: bool = False) -> str:
    s = payload["summary"]
    lines: list[str] = []
    lines.append("=" * 68)
    lines.append(f"数契 numproof v{VERSION} · 单据校对报告")
    lines.append(f"输入来源：{payload['source']}（编码 {payload['encoding']}，共 {payload['lineCount']} 行）")
    lines.append("检查项：" + "、".join(CHECK_LABELS[k] for k in CHECK_LABELS if k in payload["enabledChecks"]))
    lines.append("-" * 68)
    lines.append(f"结果：需核对矛盾 {s['errors']} 处 ｜ 规范与口径提示 {s['warnings']} 处 ｜ 退出码 {payload['exitCode']}")
    vc = payload["verifiedCounts"]
    verified_bits = []
    for label, key in (("大小写一致", "checkedPairsOk"), ("加总相符", "checkedSumsOk"), ("日期相符", "checkedDatesOk"), ("税额相符", "checkedTaxOk"), ("占比相符", "checkedPercentsOk")):
        if key in vc:
            verified_bits.append(f"{label} {vc[key]}")
    if verified_bits:
        lines.append("已核对无误（不逐条刷屏）：" + " ｜ ".join(verified_bits))
    if payload["findings"]:
        lines.append("-" * 68)
    for i, f in enumerate(payload["findings"], 1):
        badge = "[矛盾]" if f["severity"] == "error" else "[提示]"
        loc = "、".join(f"第{x}行" for x in f["lines"]) if f["lines"] else ""
        lines.append(f"{i}. {badge} [{f['checkLabel']}] {f['title']}（{loc}）")
        lines.append(f"   {f['detail']}")
        if f.get("suggestion"):
            lines.append(f"   参考：{f['suggestion']}")
        if verbose and f.get("excerpt"):
            for ex_ln in f["excerpt"].splitlines():
                lines.append(f"   │ {ex_ln}")
        if verbose and f.get("basis"):
            lines.append(f"   依据：{f['basis']}")
        lines.append("")
    if verbose:
        lines.append("口径说明：")
        for n in payload["notes"]:
            lines.append("  - " + n)
    lines.append("=" * 68)
    return "\n".join(lines)


def render_html_report(payload: dict, title: str | None = None) -> str:
    esc = html.escape
    heading = title or f"数契 numproof 单据校对报告 · {payload['source']}"
    rows = []
    for i, f in enumerate(payload["findings"], 1):
        cls = "err" if f["severity"] == "error" else "warn"
        badge = "需核对矛盾" if f["severity"] == "error" else "规范与口径提示"
        loc = "、".join(f"第{x}行" for x in f["lines"])
        sug = f"<div class='sug'><b>参考建议：</b>{esc(f['suggestion'])}</div>" if f.get("suggestion") else ""
        ex = f"<pre>{esc(f['excerpt'])}</pre>" if f.get("excerpt") else ""
        basis = f"<div class='basis'>依据：{esc(f['basis'])}</div>" if f.get("basis") else ""
        rows.append(
            f"<tr class='{cls}'><td>{i}</td><td><span class='tag {cls}'>{badge}</span></td>"
            f"<td>{esc(f['checkLabel'])}</td><td>{esc(loc)}</td>"
            f"<td><div class='t'>{esc(f['title'])}</div><div class='d'>{esc(f['detail'])}</div>{sug}{ex}{basis}</td></tr>"
        )
    body_rows = "\n".join(rows) if rows else "<tr><td colspan='5' class='clean'>未发现问题</td></tr>"
    s = payload["summary"]
    notes_html = "".join(f"<li>{esc(n)}</li>" for n in payload["notes"])
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{esc(heading)}</title>
<style>
body{{font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif;background:#f5f6f8;color:#1f2329;margin:0;padding:28px;line-height:1.6}}
.wrap{{max-width:1180px;margin:0 auto}}
h1{{font-size:22px;margin:0 0 6px}}
.meta{{color:#646a73;font-size:13px;margin-bottom:18px}}
.cards{{display:flex;gap:14px;margin-bottom:20px;flex-wrap:wrap}}
.card{{background:#fff;border-radius:8px;padding:14px 22px;box-shadow:0 1px 3px rgba(0,0,0,.06);min-width:150px}}
.card .num{{font-size:28px;font-weight:700}}
.card.err .num{{color:#c0392b}}.card.warn .num{{color:#b7791f}}
table{{width:100%;border-collapse:collapse;background:#fff;border-radius:8px;overflow:hidden;box-shadow:0 1px 3px rgba(0,0,0,.06)}}
th,td{{padding:11px 12px;border-bottom:1px solid #eef0f3;text-align:left;vertical-align:top;font-size:13px}}
th{{background:#fafbfc;font-weight:600;color:#4e5562}}
.tag{{display:inline-block;padding:2px 8px;border-radius:4px;font-size:12px;white-space:nowrap}}
.tag.err{{background:#fde8e8;color:#c0392b}}.tag.warn{{background:#fef3d6;color:#92580a}}
.t{{font-weight:600;margin-bottom:4px}}
.sug{{color:#1d5fa7;margin-top:5px}}
.basis{{color:#7a828e;font-size:12px;margin-top:5px}}
pre{{background:#f7f8fa;border-left:3px solid #d0d5dd;padding:8px 10px;margin:8px 0 0;white-space:pre-wrap;font-family:Consolas,monospace;font-size:12px;color:#3b4048}}
.clean{{text-align:center;color:#2e7d32;padding:28px}}
.notes{{margin-top:18px;color:#646a73;font-size:12px;background:#fff;padding:14px 20px 14px 34px;border-radius:8px}}
</style>
</head>
<body>
<div class="wrap">
<h1>{esc(heading)}</h1>
<div class="meta">工具：数契 numproof v{esc(payload['version'])} ｜ 行数：{payload['lineCount']} ｜ 编码：{esc(payload['encoding'])} ｜ 全部计算离线完成</div>
<div class="cards">
<div class="card err"><div class="num">{s['errors']}</div><div>需核对矛盾（error）</div></div>
<div class="card warn"><div class="num">{s['warnings']}</div><div>规范与口径提示（warning）</div></div>
</div>
<table>
<thead><tr><th>#</th><th>级别</th><th>检查项</th><th>位置</th><th>问题详情与参考</th></tr></thead>
<tbody>
{body_rows}
</tbody>
</table>
<ul class="notes">{notes_html}</ul>
</div>
</body>
</html>
"""


# ---------------- amount 与 billdate 子命令 ----------------


def _iter_amount_items(args: argparse.Namespace) -> list[str]:
    items: list[str] = list(args.items or [])
    if args.file:
        p = Path(args.file)
        if not p.is_file():
            raise UserError(f"文件不存在：{args.file}")
        text, _ = decode_bytes(p.read_bytes(), args.encoding)
        for ln in text.splitlines():
            ln = ln.strip()
            if ln:
                items.append(ln)
    elif not items and not sys.stdin.isatty():
        raw = sys.stdin.buffer.read()
        if raw.strip():
            text, _ = decode_bytes(raw, args.encoding)
            items.extend(ln.strip() for ln in text.splitlines() if ln.strip())
    expanded: list[str] = []
    for it in items:
        for piece in re.split(r"[；;，\n]+", it):
            piece = piece.strip()
            if piece:
                expanded.append(piece)
    return expanded


def run_amount(args: argparse.Namespace) -> int:
    items = _iter_amount_items(args)
    if not items:
        raise UserError("请提供至少一个金额（位置参数、--file 或标准输入管道）")
    results = []
    errors = 0
    for raw in items:
        has_ascii_digit = bool(re.search(r"\d", raw))
        has_upper_char = bool(re.search(r"[壹贰叁肆伍陆柒捌玖貳陸]", raw))
        if has_upper_char or (not has_ascii_digit and re.search(r"[一二三四五六七八九两]", raw) and ("元" in raw or "角" in raw or "分" in raw)):
            try:
                info = parse_cn_amount(raw, allow_lower=True)
                d = info.value
                canonical = decimal_to_cn(d, with_rmb=not args.no_rmb, round_extra=args.round)
                style = check_cn_style(info, decimal_to_cn(d, with_rmb=False, round_extra=args.round))
                results.append({
                    "input": raw, "direction": "cn-to-num", "ok": True, "decimal": str(d),
                    "convertedDecimal": str(d.quantize(CENT, rounding=ROUND_HALF_UP)) if args.round else str(d),
                    "formatted": format_decimal(d, 2), "uppercase": canonical, "warnings": style, "error": None,
                })
            except ValueError as exc:
                errors += 1
                results.append({"input": raw, "direction": "cn-to-num", "ok": False, "decimal": None, "formatted": None, "uppercase": None, "warnings": [], "error": str(exc)})
        else:
            try:
                s_clean = raw.strip()
                negative = s_clean.startswith("负")
                if negative:
                    s_clean = s_clean[1:]
                s_clean = re.sub(r"^(?:人民币|RMB)\s*", "", s_clean)
                d_val = parse_money_text(s_clean)
                if negative:
                    d_val = -d_val
                up = decimal_to_cn(d_val, with_rmb=not args.no_rmb, round_extra=args.round)
                conv = d_val.quantize(CENT, rounding=ROUND_HALF_UP) if args.round else d_val
                notes_r = [f"输入超过两位小数，已按四舍五入（ROUND_HALF_UP）到分：{conv}"] if conv != d_val else []
                results.append({
                    "input": raw, "direction": "num-to-cn", "ok": True, "decimal": str(d_val),
                    "convertedDecimal": str(conv),
                    "formatted": format_decimal(conv, 2), "uppercase": up, "warnings": notes_r, "error": None,
                })
            except ValueError as exc:
                errors += 1
                results.append({"input": raw, "direction": "num-to-cn", "ok": False, "decimal": None, "formatted": None, "uppercase": None, "warnings": [], "error": str(exc)})

    if args.json:
        print(json.dumps({"tool": "numproof", "version": VERSION, "command": "amount", "ok": errors == 0, "results": results}, ensure_ascii=False, indent=2))
    else:
        for r in results:
            if r["ok"]:
                if r["direction"] == "num-to-cn":
                    print(f"{r['input']}  →  {r['uppercase']}")
                    for w in r["warnings"]:
                        print(f"    [换算提示] {w}")
                else:
                    print(f"{r['input']}  →  数值 {r['formatted']} 元 ｜ 规范大写：{r['uppercase']}")
                    for w in r["warnings"]:
                        print(f"    [写法提示] {w}")
            else:
                print(f"{r['input']}  →  转换失败：{r['error']}", file=sys.stderr)
    return 1 if errors else 0


def run_billdate(args: argparse.Namespace) -> int:
    items = _iter_amount_items(args)
    if not items:
        raise UserError("请提供至少一个日期（如 2026-10-20 或 贰零贰陆年零壹拾月零贰拾日）")
    results = []
    errors = 0
    for raw in items:
        m = re.fullmatch(r"\s*(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})日?\s*", raw)
        if m:
            y, mo, d_num = int(m.group(1)), int(m.group(2)), int(m.group(3))
            try:
                dt = date(y, mo, d_num)
            except ValueError as exc:
                errors += 1
                results.append({"input": raw, "ok": False, "direction": "num-to-billdate", "date": None, "billDateCn": None, "warning": None, "error": f"公历日期不存在：{exc}"})
                continue
            cn = date_to_bill_cn(dt)
            results.append({"input": raw, "ok": True, "direction": "num-to-billdate", "date": dt.isoformat(), "billDateCn": cn, "warning": None, "error": None})
        else:
            try:
                dt, warn = parse_bill_cn_date(raw)
                cn = date_to_bill_cn(dt)
                results.append({"input": raw, "ok": True, "direction": "billdate-to-num", "date": dt.isoformat(), "billDateCn": cn, "warning": warn, "error": None})
            except ValueError as exc:
                errors += 1
                results.append({"input": raw, "ok": False, "direction": "billdate-to-num", "date": None, "billDateCn": None, "warning": None, "error": str(exc)})

    if args.json:
        print(json.dumps({"tool": "numproof", "version": VERSION, "command": "billdate", "ok": errors == 0, "results": results}, ensure_ascii=False, indent=2))
    else:
        for r in results:
            if r["ok"]:
                if r["direction"] == "num-to-billdate":
                    print(f"{r['input']}  →  {r['billDateCn']}")
                else:
                    print(f"{r['input']}  →  日期 {r['date']}")
                    if r["warning"]:
                        print(f"    [规范提示] {r['warning']}")
            else:
                print(f"{r['input']}  →  转换失败：{r['error']}", file=sys.stderr)
    return 1 if errors else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="numproof.py",
        description="数契 numproof：合同、报价单、结算单、票据的单据数字与日期校对猎手（纯标准库、离线运行）",
    )
    p.add_argument("--version", action="version", version=f"numproof {VERSION}")
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("scan", help="扫描单据文本/.docx/表格，检出数字与日期矛盾")
    src = s.add_mutually_exclusive_group()
    src.add_argument("--file", help="输入文件路径（支持 .docx/.txt/.md/.csv/.tsv，txt/md 自动识别 UTF-8/UTF-16/GB18030）")
    src.add_argument("--text", help="直接传入单据文本")
    s.add_argument("--encoding", help="显式指定文本文件编码（如 utf-8、gb18030）")
    s.add_argument("--tol", default="0.01", help="明细加总容差（元），默认 0.01")
    s.add_argument("--amount-tol", default="0", help="大小写金额差额容差（元），默认 0（法规要求二者必须一致）")
    s.add_argument("--tax-tol", default="0.05", help="税额勾稽容差（元），默认 0.05")
    s.add_argument("--pct-tol", default="0.5", help="占比合计容差（百分点），默认 0.5")
    s.add_argument("--window", type=int, default=1, help="大小写跨行配对窗口（行数），默认 1，0 表示只同行配对")
    s.add_argument("--only", help="只运行指定检查项，中文或英文键逗号分隔：金额,加总,日期,税率,比例,编号")
    s.add_argument("--strict", action="store_true", help="发现 warning 也返回非零退出码（默认只有 error 才返回 1）")
    s.add_argument("--json", action="store_true", help="stdout 输出机器可读 JSON（发现问题时退出码仍为 1，JSON 照常完整输出）")
    s.add_argument("--html", help="额外输出一份独立可离线打开的 HTML 报告到指定路径")
    s.add_argument("--title", help="HTML 报告的标题")
    s.add_argument("--verbose", action="store_true", help="终端报告中显示原文摘录、法规依据与口径说明")
    s.set_defaults(func=run_scan)

    a = sub.add_parser("amount", help="人民币大小写金额互转（支持批量、文件、stdin、--json）")
    a.add_argument("items", nargs="*", help="金额列表（如 12800.05、¥12,800.05 或 壹万贰仟捌佰元整；全角逗号可分隔多个）")
    a.add_argument("--file", help="按行批量转换的文件")
    a.add_argument("--encoding", help="文件编码")
    a.add_argument("--no-rmb", action="store_true", help="正向转换结果不带「人民币」前缀")
    a.add_argument("--round", action="store_true", help="输入超过两位小数时四舍五入到分（默认拒绝并提示，不悄悄改数）")
    a.add_argument("--json", action="store_true", help="输出 JSON")
    a.set_defaults(func=run_amount)

    b = sub.add_parser("billdate", help="票据出票日期中文大写生成与反向解析（按附一第七条加零规则）")
    b.add_argument("items", nargs="*", help="日期列表（如 2026-10-20 或 贰零贰陆年零壹月壹拾伍日）")
    b.add_argument("--file", help="按行批量转换的文件")
    b.add_argument("--encoding", help="文件编码")
    b.add_argument("--json", action="store_true", help="输出 JSON")
    b.set_defaults(func=run_billdate)
    return p


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "window", 1) < 0:
        print("错误：--window 不能小于 0", file=sys.stderr)
        return 2
    for attr in ("tol", "amount_tol", "tax_tol", "pct_tol"):
        if hasattr(args, attr):
            try:
                val = Decimal(str(getattr(args, attr)))
            except InvalidOperation:
                print(f"错误：--{attr.replace('_', '-')} 不是合法数字：{getattr(args, attr)!r}", file=sys.stderr)
                return 2
            if val < 0:
                print(f"错误：--{attr.replace('_', '-')} 不能为负数", file=sys.stderr)
                return 2
    try:
        return int(args.func(args))
    except UserError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
