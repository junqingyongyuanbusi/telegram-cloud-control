"""Telegram 讨论组精准检索的规则层。

这里不放网络请求，只做三件事，方便单测和复用：

1. 文本归一化 + 语言/地区判断；
2. 讨论组实体与发言权限的硬校验；
3. 主题/地区/讨论意图/语言的相关性评分（满分 100）。

设计原则：先用硬规则排除「频道、只读群、私有群、机器人」，
再用评分决定排序；高分不能救回一个类型不合格的实体。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Sequence

from app.services.group_sources import compute_source_trust
# ---------------------------------------------------------------- 词典

#: 主题词：英文 / 泰文 / 中文 / 马来印尼 / 越语 / 阿语 / 俄语 / 西葡语 / 行业高频词。键是内部规范主题。
TOPIC_TERMS: dict[str, tuple[str, ...]] = {
    "forex": (
        "forex",
        "fx",
        "foreign exchange",
        "currency trading",
        "pips",
        "eurusd",
        "gbpusd",
        "usdjpy",
        "gbpjpy",
        "us30",
        "nas100",
        "mt4",
        "mt5",
        "metatrader",
        "mql4",
        "mql5",
        "smc",
        "ict",
        "price action",
        "scalping",
        "swing trading",
        "prop firm",
        "propfirm",
        "ftmo",
        "funded trader",
        "funded account",
        "copy trading",
        "copytrade",
        "broker",
        "exness",
        "xm",
        "icmarkets",
        "ic markets",
        "pepperstone",
        "fbs",
        "hfm",
        "octafx",
        "vantage",
        "tickmill",
        "ฟอเร็กซ์",
        "ฟอเรกซ์",
        "แลกเปลี่ยนเงิน",
        "ค่าเงิน",
        "เงินตรา",
        "外汇",
        "外匯",
        "汇率",
        "炒汇",
        "喊单",
        "实盘",
        "返佣",
        "فوركس",
        "توصيات فوركس",
        "تداول العملات",
        "форекс",
        "форекс сигналы",
        "валютный рынок",
        "divisas",
        "señales forex",
        "senales forex",
        "tín hiệu forex",
        "tin hieu forex",
        "sàn forex",
        "analisa forex",
        "sinyal forex",
    ),
    "gold": (
        "gold",
        "xauusd",
        "xau",
        "xau/usd",
        "emas",
        "ทองคำ",
        "ทอง",
        "เทรดทอง",
        "ซิกแนลทอง",
        "黄金",
        "黃金",
        "现货黄金",
        "伦敦金",
        "炒金",
        "ذهب",
        "توصيات ذهب",
        "الذهب",
        "золото",
        "oro",
        "trading oro",
        "ouro",
        "vàng",
        "giao dịch vàng",
        "signal emas",
        "analisa emas",
    ),
    "stock": (
        "stock",
        "stocks",
        "equity",
        "equities",
        "saham",
        "bursa",
        "klse",
        "ihsg",
        "set50",
        "tfex",
        "หุ้น",
        "ตลาดหุ้น",
        "股票",
        "股市",
        "马股",
        "美股",
        "港股",
        "chứng khoán",
        "cổ phiếu",
        "nifty",
        "sensex",
        "banknifty",
        "أسهم",
        "الاسهم",
        "акции",
        "acciones",
        "ações",
        "bovespa",
    ),
    "crypto": (
        "crypto",
        "cryptocurrency",
        "bitcoin",
        "btc",
        "eth",
        "ethereum",
        "usdt",
        "web3",
        "defi",
        "binance",
        "คริปโต",
        "บิทคอยน์",
        "加密货币",
        "加密貨幣",
        "币圈",
        "虚拟币",
        "区块链",
        "kripto",
        "крипта",
        "криптовалюта",
        "كريبتو",
        "بيتكوين",
    ),
    "trading": (
        "trading",
        "trade",
        "trader",
        "traders",
        "tradingview",
        "signals",
        "signal",
        "ea",
        "expert advisor",
        "เทรด",
        "นักเทรด",
        "เทรดเดอร์",
        "สอนเทรด",
        "交易",
        "交易员",
        "投资",
        "投資",
        "量化",
        "pelaburan",
        "تداول",
        "توصيات",
        "трейдинг",
        "трейдер",
        "giao dịch",
        "đầu tư",
        "analisa",
    ),
    "property": (
        "property",
        "real estate",
        "hartanah",
        "properti",
        "อสังหา",
        "อสังหาริมทรัพย์",
        "房产",
        "房產",
        "楼市",
    ),
    "jobs": (
        "jobs",
        "job",
        "career",
        "hiring",
        "recruitment",
        "kerja kosong",
        "loker",
        "lowongan",
        "รับสมัครงาน",
        "หางาน",
        "招聘",
        "求职",
    ),
}

#: 主题别名（用户输入的主题词 → 规范主题）。
TOPIC_ALIASES: dict[str, str] = {
    "forex": "forex",
    "fx": "forex",
    "eurusd": "forex",
    "gbpusd": "forex",
    "usdjpy": "forex",
    "us30": "forex",
    "nas100": "forex",
    "mt4": "forex",
    "mt5": "forex",
    "metatrader": "forex",
    "smc": "forex",
    "ict": "forex",
    "price action": "forex",
    "prop firm": "forex",
    "ftmo": "forex",
    "funded": "forex",
    "scalping": "forex",
    "copy trading": "forex",
    "exness": "forex",
    "xm": "forex",
    "icmarkets": "forex",
    "pepperstone": "forex",
    "fbs": "forex",
    "octafx": "forex",
    "vantage": "forex",
    "外汇": "forex",
    "外匯": "forex",
    "喊单": "forex",
    "实盘": "forex",
    "返佣": "forex",
    "ฟอเร็กซ์": "forex",
    "ฟอเรกซ์": "forex",
    "فوركس": "forex",
    "توصيات فوركس": "forex",
    "форекс": "forex",
    "divisas": "forex",
    "gold": "gold",
    "xauusd": "gold",
    "xau": "gold",
    "emas": "gold",
    "ทองคำ": "gold",
    "เทรดทอง": "gold",
    "黄金": "gold",
    "黃金": "gold",
    "现货黄金": "gold",
    "伦敦金": "gold",
    "ذهب": "gold",
    "توصيات ذهب": "gold",
    "золото": "gold",
    "oro": "gold",
    "ouro": "gold",
    "vàng": "gold",
    "stock": "stock",
    "stocks": "stock",
    "saham": "stock",
    "bursa": "stock",
    "klse": "stock",
    "tfex": "stock",
    "หุ้น": "stock",
    "股票": "stock",
    "chứng khoán": "stock",
    "nifty": "stock",
    "crypto": "crypto",
    "bitcoin": "crypto",
    "btc": "crypto",
    "eth": "crypto",
    "web3": "crypto",
    "คริปโต": "crypto",
    "加密货币": "crypto",
    "币圈": "crypto",
    "kripto": "crypto",
    "крипта": "crypto",
    "trading": "trading",
    "trade": "trading",
    "trader": "trading",
    "traders": "trading",
    "tradingview": "trading",
    "เทรด": "trading",
    "交易": "trading",
    "تداول": "trading",
    "трейдинг": "trading",
    "property": "property",
    "real estate": "property",
    "hartanah": "property",
    "อสังหา": "property",
    "房产": "property",
    "jobs": "jobs",
    "kerja kosong": "jobs",
    "loker": "jobs",
    "รับสมัครงาน": "jobs",
    "招聘": "jobs",
}

#: 地区词：用于判断「这个群是否属于目标国家」的文本证据（含城市、货币、本地银行/支付方式、监管机构等地域指纹）。
REGION_TERMS: dict[str, tuple[str, ...]] = {
    "MY": (
        "malaysia",
        "malaysian",
        "马来西亚",
        "馬來西亞",
        "大马",
        "kuala lumpur",
        "selangor",
        "johor",
        "penang",
        "sabah",
        "sarawak",
        "kuching",
        "kota kinabalu",
        "ipoh",
        "melaka",
        "myr",
        "ringgit",
        "bursa malaysia",
        "klse",
        "maybank",
        "cimb",
        "touch n go",
        "tng",
        "duitnow",
        "马股",
        "令吉",
    ),
    "SG": ("singapore", "singaporean", "新加坡", "獅城", "jurong", "woodlands", "sgd", "sgx", "paynow", "dbs", "ocbc", "mas"),
    "ID": (
        "indonesia",
        "indonesian",
        "印度尼西亚",
        "印尼",
        "jakarta",
        "surabaya",
        "bandung",
        "medan",
        "bali",
        "idr",
        "rupiah",
        "ihsg",
        "bappebti",
        "ojk",
        "bca",
        "bri",
        "mandiri",
        "dana",
        "ovo",
        "gopay",
        "qris",
    ),
    "TH": (
        "thailand",
        "thai",
        "ไทย",
        "ประเทศไทย",
        "ไทยแลนด์",
        "กรุงเทพ",
        "เชียงใหม่",
        "ภูเก็ต",
        "bangkok",
        "chiang mai",
        "phuket",
        "pattaya",
        "thb",
        "baht",
        "บาท",
        "หุ้นไทย",
        "tfex",
        "promptpay",
        "kasikorn",
        "kbank",
        "scb",
        "bitkub",
        "泰国",
        "泰國",
    ),
    "VN": (
        "vietnam",
        "vietnamese",
        "việt nam",
        "hanoi",
        "hà nội",
        "hồ chí minh",
        "ho chi minh",
        "saigon",
        "sài gòn",
        "da nang",
        "vnd",
        "vietcombank",
        "techcombank",
        "momo",
        "zalopay",
        "越南",
    ),
    "PH": (
        "philippines",
        "philippine",
        "filipino",
        "pinoy",
        "manila",
        "cebu",
        "davao",
        "makati",
        "php",
        "peso",
        "gcash",
        "maya",
        "paymaya",
        "bdo",
        "bpi",
        "菲律宾",
        "菲律賓",
    ),
    "TW": ("taiwan", "taipei", "kaohsiung", "taichung", "twd", "台股", "台湾", "台灣", "台幣", "新台幣"),
    "HK": ("hong kong", "hongkong", "hkd", "港股", "香港", "sfc", "fps", "轉數快"),
    "CN": ("中国", "中國", "大陆", "大陸", "国内", "國內", "人民币", "人民幣", "支付宝", "支付寶", "微信", "wechat"),
    "JP": ("japan", "japanese", "tokyo", "osaka", "jpy", "nikkei", "日本", "日股", "日経"),
    "KR": ("korea", "korean", "seoul", "krw", "kospi", "韩国", "韓國", "한국", "서울"),
    "IN": (
        "india",
        "indian",
        "mumbai",
        "delhi",
        "bangalore",
        "hyderabad",
        "kolkata",
        "pune",
        "inr",
        "rupee",
        "nifty",
        "banknifty",
        "sensex",
        "sebi",
        "upi",
        "phonepe",
        "paytm",
        "印度",
    ),
    "AE": ("dubai", "uae", "abu dhabi", "emirates", "sharjah", "aed", "dfsa", "sca", "الإمارات", "دبي", "أبوظبي", "迪拜", "阿联酋"),
    "SA": ("saudi", "saudi arabia", "riyadh", "jeddah", "sar", "tasi", "tadawul", "السعودية", "الرياض", "جدة", "تداول السعودي", "沙特"),
    "EG": ("egypt", "egyptian", "cairo", "alexandria", "egp", "egx", "instapay", "vodafone cash", "مصر", "القاهرة", "فودافون كاش", "埃及"),
    "NG": (
        "nigeria",
        "nigerian",
        "lagos",
        "abuja",
        "port harcourt",
        "ngn",
        "naira",
        "opay",
        "palmpay",
        "gtbank",
        "kuda",
        "尼日利亚",
    ),
    "ZA": (
        "south africa",
        "south african",
        "johannesburg",
        "cape town",
        "pretoria",
        "durban",
        "zar",
        "rand",
        "fsca",
        "jse",
        "capitec",
        "fnb",
        "南非",
    ),
    "KE": ("kenya", "kenyan", "nairobi", "mombasa", "kes", "mpesa", "m-pesa", "cma kenya", "肯尼亚"),
    "AU": ("australia", "australian", "sydney", "melbourne", "brisbane", "aud", "asx", "asic", "payid", "澳洲", "澳大利亚"),
    "US": ("united states", "usa", "america", "new york", "chicago", "miami", "nasdaq", "nyse", "wall street", "cftc", "nfa", "zelle", "美国", "美國", "美股"),
    "GB": ("united kingdom", "uk", "britain", "england", "london", "manchester", "gbp", "ftse", "fca", "英国", "英國"),
    "DE": ("germany", "german", "deutschland", "berlin", "frankfurt", "munich", "dax", "bafin", "德国", "德國"),
    "FR": ("france", "french", "paris", "lyon", "cac40", "amf", "法国", "法國"),
    "MX": ("mexico", "méxico", "mexican", "cdmx", "monterrey", "guadalajara", "mxn", "spei", "oxxo", "墨西哥"),
    "CO": ("colombia", "colombian", "bogota", "bogotá", "medellin", "medellín", "cop", "nequi", "bancolombia", "哥伦比亚"),
    "BR": ("brazil", "brazilian", "brasil", "sao paulo", "são paulo", "rio de janeiro", "brl", "bovespa", "pix", "nubank", "cvm", "巴西"),
    "RU": ("russia", "russian", "moscow", "москва", "россия", "рф", "спб", "rub", "рубль", "сбер", "тинькофф", "цб рф", "俄罗斯", "俄羅斯"),
}

#: 跨国冲突强证据：目标国未命中但明确命中其他国家独有特征时扣分，防止马来语/英文/阿语/西语把其他国家群混进来。
REGION_CONFLICT_ANCHORS: dict[str, tuple[str, ...]] = {
    "MY": ("malaysia", "malaysian", "kuala lumpur", "selangor", "johor", "penang", "ringgit", "klse", "maybank", "duitnow", "马来西亚", "馬來西亞"),
    "SG": ("singapore", "singaporean", "paynow", "新加坡"),
    "ID": ("indonesia", "indonesian", "jakarta", "surabaya", "bandung", "rupiah", "ihsg", "bappebti", "ojk", "印尼", "印度尼西亚"),
    "TH": ("thailand", "thai", "bangkok", "ประเทศไทย", "กรุงเทพ", "ไทยแลนด์", "promptpay", "泰国", "泰國"),
    "VN": ("vietnam", "vietnamese", "việt nam", "hanoi", "saigon", "vietcombank", "越南"),
    "PH": ("philippines", "filipino", "pinoy", "manila", "gcash", "菲律宾"),
    "IN": ("india", "indian", "mumbai", "delhi", "nifty", "banknifty", "sensex", "sebi", "upi", "印度"),
    "US": ("united states", "usa", "america", "nasdaq", "nyse", "cftc", "美国", "美國"),
    "GB": ("united kingdom", "britain", "england", "london", "英国", "英國"),
    "AU": ("australia", "australian", "sydney", "melbourne", "asx", "澳洲", "澳大利亚"),
    "AE": ("dubai", "uae", "abu dhabi", "الإمارات", "دبي", "迪拜", "阿联酋"),
    "SA": ("saudi", "saudi arabia", "riyadh", "jeddah", "السعودية", "الرياض", "沙特"),
    "EG": ("egypt", "egyptian", "cairo", "vodafone cash", "مصر", "القاهرة", "埃及"),
    "NG": ("nigeria", "nigerian", "lagos", "abuja", "naira", "opay", "尼日利亚"),
    "ZA": ("south africa", "south african", "johannesburg", "cape town", "fsca", "capitec", "南非"),
    "KE": ("kenya", "kenyan", "nairobi", "m-pesa", "mpesa", "肯尼亚"),
    "MX": ("mexico", "méxico", "cdmx", "spei", "墨西哥"),
    "CO": ("colombia", "bogota", "bogotá", "nequi", "哥伦比亚"),
    "BR": ("brazil", "brasil", "sao paulo", "são paulo", "bovespa", "nubank", "巴西"),
    "RU": ("russia", "moscow", "москва", "россия", "сбер", "俄罗斯", "俄羅斯"),
}

#: 讨论意图词：群名/简介里出现这些词，才更像「讨论组」而不是频道。
INTENT_TERMS: tuple[str, ...] = (
    "group",
    "chat",
    "community",
    "discussion",
    "discuss",
    "talk",
    "forum",
    "club",
    "hub",
    "lounge",
    "กลุ่ม",
    "พูดคุย",
    "แชท",
    "คอมมูนิตี้",
    "สังคม",
    "ห้องคุย",
    "ห้องเทรด",
    "群",
    "交流",
    "讨论",
    "討論",
    "聊天",
    "社群",
    "kumpulan",
    "grup",
    "komunitas",
    "sembang",
    "diskusi",
    "nhóm",
    "cộng đồng",
    "thảo luận",
    "чат",
    "сообщество",
    "обсуждение",
    "группа",
    "قروب",
    "مجموعة",
    "نقاش",
    "مجتمع",
    "دردشة",
    "grupo",
    "comunidad",
    "comunidade",
    "foro",
)

#: 明显垃圾/违规/纯广告频道化负向信号（用户自己搜索词里显式包含时除外）。
SPAM_NEGATIVE_TERMS: tuple[str, ...] = (
    "porn",
    "nsfw",
    "onlyfans",
    "18+",
    "casino",
    "slot gacor",
    "judi online",
    "togel",
    "carding",
    "guaranteed profit",
    "100% profit",
    "double your money",
    "airdrop bot",
    "channel backup",
    "mirror channel",
    "no chat",
    "admin only",
    "跑分",
    "接码",
    "买卖号",
    "兼职刷单",
    "色情",
    "网赌",
    "菠菜",
    "博彩",
    "广告招租",
    "互推频道",
)

#: 语言判断用的停用词/特征词。
SHARED_MS_ID_STOPWORDS = frozenset(
    "dan yang untuk dengan ini itu kami kita anda ada dari pada akan di ke "
    "saham emas modal belajar bersama berminat".split()
)
MALAY_LEXICAL = frozenset(
    "kumpulan pelaburan boleh tak saya awak korang sembang kelas ringgit myr bursa klse".split()
)
MALAY_GEO = frozenset("malaysia malaysian selangor johor penang sabah sarawak".split())
MALAY_MARKERS = MALAY_LEXICAL | MALAY_GEO
INDONESIAN_LEXICAL = frozenset(
    "komunitas grup cuan bisa tidak rupiah idr ihsg gratis aja banget buat gabung yuk "
    "diskusi investasi harian pemula".split()
)
INDONESIAN_GEO = frozenset("indonesia indonesian jakarta surabaya bandung".split())
INDONESIAN_MARKERS = INDONESIAN_LEXICAL | INDONESIAN_GEO
MALAY_STOPWORDS = SHARED_MS_ID_STOPWORDS | MALAY_MARKERS
EN_STOPWORDS = frozenset("the and for with this that you your our from have will about are all".split())
EN_COMMON_WORDS = frozenset(
    "group chat community discussion discuss talk forum club hub channel official "
    "trading trade trader traders forex gold signal signals market markets daily "
    "news vip free share learn investment investing crypto stocks analysis price "
    "live global world pro team zone network".split()
)
ES_MARKERS = frozenset(
    "señales senales divisas oro comunidad grupo foro inversion inversión mercado mercados "
    "analisis análisis gratis bolsa futuros binarias latinoamerica latam "
    "los las del ayuda estafas prevención prevencion información informacion "
    "bienvenidos español espanol educación educacion".split()
)
PT_MARKERS = frozenset(
    "sinais comunidade ouro mercado mercados analise análise investimentos investimento "
    "gratuito cripto acoes ações dolar dólar brasileiro brasil".split()
)
UZ_MARKERS = frozenset(
    "assalomu alaykum aleykum daromad kanali signallar ustoz darslik darsliklar "
    "boshqalar bilan uchun sohada yerda uzbek ozbek oʻzbekiston oʻzbekistonliklar "
    "qilish valyuta birjasi treding bilimlarini buyicha".split()
)
SO_MARKERS = frozenset("waxaa mamnuuc aflagaado loogu xayeesiimo soomaali somali".split())
VI_ACCENTED_WORDS = frozenset(
    "nhóm vàng sàn việt đồng tín hiệu giao dịch chứng khoán thảo luận miễn phí người đầu tư cộng "
    "không công thân báo chém gió làm giàu khó ngày hàng làng chát tài chính quán".split()
)
VI_PHRASES: tuple[str, ...] = (
    "cong dong",
    "giao dich",
    "tin hieu",
    "thao luan",
    "chung khoan",
    "dau tu",
    "chia se",
    "mien phi",
    "nguoi viet",
    "thi truong",
    "co phieu",
    "tai chinh",
    "kiem tien",
)

_URL_OR_HANDLE_RE = re.compile(
    r"https?://\S+|\bt\.me/\S+|\bwww\.\S+|@[a-z0-9_]+|"
    r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|net|org|io|co|pro|vn|th|id|my|sg|xyz|app|me)\b(?:/\S*)?",
    re.I,
)

_THAI_RE = re.compile(r"[\u0e00-\u0e7f]")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_JP_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_KR_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff]")
_CYRILLIC_RE = re.compile(r"[\u0400-\u04ff]")
_ARABIC_RE = re.compile(r"[\u0600-\u06ff]")
_KHMER_RE = re.compile(r"[ក-៿]")
_SINHALA_RE = re.compile(r"[඀-෿]")
_TELUGU_RE = re.compile(r"[ఀ-౿]")
_DEVANAGARI_RE = re.compile(r"[ऀ-ॿ]")
_MYANMAR_RE = re.compile(r"[က-႟]")
# (lang, pattern, min_chars_for_ratio, ratio_multiplier, min_chars_unconditional)
_NON_LATIN_SCRIPTS: tuple[tuple[str, re.Pattern[str], int, int, int], ...] = (
    ("th", _THAI_RE, 3, 5, 5),
    ("ko", _KR_HANGUL_RE, 2, 5, 4),
    ("zh", _CJK_RE, 2, 5, 4),
    ("ru", _CYRILLIC_RE, 3, 5, 5),
    ("ar", _ARABIC_RE, 3, 5, 5),
    ("km", _KHMER_RE, 3, 5, 5),
    ("si", _SINHALA_RE, 3, 5, 5),
    ("te", _TELUGU_RE, 3, 5, 5),
    ("hi", _DEVANAGARI_RE, 3, 5, 5),
    ("my", _MYANMAR_RE, 3, 5, 5),
)
_VI_UNIQUE_RE = re.compile(
    r"[ăđơưảạằắẳẵặầấẩẫậẻẽẹềếểễệỉĩịỏọồốổỗộờớởỡợủũụừứửữựỳỷỹỵ]",
    re.I,
)
_ES_CHAR_RE = re.compile(r"[ñ¿¡]", re.I)
_PT_CHAR_RE = re.compile(r"[ãõç]", re.I)
_UZ_CHAR_RE = re.compile(r"[og][ʻʼ]", re.I)
_WORD_RE = re.compile(r"[a-z0-9]+")
_UNICODE_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


# ---------------------------------------------------------------- 文本


def normalize_text(text: str) -> str:
    """NFKC + 去零宽字符 + 折叠空白；泰文/中文不做分词，保留原串做子串匹配。"""

    value = unicodedata.normalize("NFKC", str(text or ""))
    value = value.replace("\u200b", "").replace("\u200c", "").replace("\u200d", "").replace("\ufeff", "")
    return " ".join(value.split()).strip()


def _lower(text: str) -> str:
    return normalize_text(text).casefold()


def _username_tokens_text(username: Optional[str]) -> str:
    """把 @forex_malaysia_vip2 拆成空白分隔词，同时拆分驼峰。"""

    raw = str(username or "").strip().lstrip("@")
    if not raw:
        return ""
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", raw)
    spaced = re.sub(r"[_\d]+", " ", spaced)
    return normalize_text(spaced)


def detect_language(text: str) -> str:
    """轻量语言判断：先去外链/@句柄，再判非拉丁字符集与越南语，最后区分印尼/马来/西葡/乌兹/索马里/英语。"""

    value = normalize_text(text)
    if not value:
        return "unknown"
    clean = normalize_text(_URL_OR_HANDLE_RE.sub(" ", value))
    if not clean:
        return "unknown"

    letters = max(sum(1 for char in clean if char.isalpha()), 1)
    non_latin: list[tuple[str, int]] = []
    kana = len(_JP_KANA_RE.findall(clean))
    cjk = len(_CJK_RE.findall(clean))
    if kana:
        ja_count = kana + cjk
        if ja_count * 2 >= letters or (ja_count >= 2 and ja_count * 5 >= letters) or ja_count >= 4:
            non_latin.append(("ja", ja_count))
    for lang, pattern, min_ratio, ratio_mult, min_uncond in _NON_LATIN_SCRIPTS:
        count = cjk if lang == "zh" else len(pattern.findall(clean))
        if count and (count * 2 >= letters or (count >= min_ratio and count * ratio_mult >= letters) or count >= min_uncond):
            non_latin.append((lang, count))
    if non_latin:
        return max(non_latin, key=lambda item: item[1])[0]

    if _VI_UNIQUE_RE.search(clean):
        return "vi"

    words = set(_WORD_RE.findall(clean.casefold()))
    u_words = set(_UNICODE_WORD_RE.findall(clean.casefold()))
    if not words and not u_words:
        return "unknown"
    if (u_words & VI_ACCENTED_WORDS) or any(_contains(clean, phrase) for phrase in VI_PHRASES):
        return "vi"

    id_lex = len(words & INDONESIAN_LEXICAL)
    ms_lex = len(words & MALAY_LEXICAL)
    id_hits = len(words & INDONESIAN_MARKERS)
    ms_hits = len(words & MALAY_MARKERS)
    shared_hits = len(words & SHARED_MS_ID_STOPWORDS)
    en_stop_hits = len(words & EN_STOPWORDS)
    es_hits = len(u_words & ES_MARKERS)
    pt_hits = len(u_words & PT_MARKERS)
    uz_hits = len(u_words & UZ_MARKERS)
    so_hits = len(u_words & SO_MARKERS)

    if id_lex >= 1 and ms_lex == 0 and en_stop_hits == 0:
        return "id"
    if ms_lex >= 1 and id_lex == 0 and en_stop_hits == 0:
        return "ms"
    if id_hits > ms_hits and (id_hits + shared_hits) >= 2 and (id_lex >= 1 or shared_hits >= 1):
        return "id"
    if (ms_hits + shared_hits) >= 2 and (ms_lex >= 1 or shared_hits >= 1):
        return "ms"
    if uz_hits >= 2 or (uz_hits >= 1 and _UZ_CHAR_RE.search(clean)):
        return "uz"
    if so_hits >= 2:
        return "so"
    if (_PT_CHAR_RE.search(clean) and pt_hits >= 1) or (pt_hits >= 2 and pt_hits > es_hits):
        return "pt"
    if (_ES_CHAR_RE.search(clean) and es_hits >= 1) or (es_hits >= 2 and es_hits >= pt_hits):
        return "es"
    if words & EN_STOPWORDS or words & EN_COMMON_WORDS:
        return "en"
    return "unknown"


_TELEGRAM_PREVIEW_ABOUT_RE = re.compile(r"you can view and join .+ right away[.!]?", re.I)


def group_language_about(about: str) -> str:
    """取得简介正文，排除 Telegram 预览页默认文案、链接和账号句柄。"""
    value = normalize_text(about)
    if _TELEGRAM_PREVIEW_ABOUT_RE.fullmatch(value):
        return ""
    return normalize_text(_URL_OR_HANDLE_RE.sub(" ", value))


def detect_group_language(title: str = "", about: str = "") -> str:
    """只看群名和真实简介。非英文群名优先，英文或未识别的群名再看简介。"""
    title_lang = detect_language(title)
    if title_lang not in ("unknown", "en"):
        return title_lang
    about = group_language_about(about)
    about_lang = detect_language(about)
    if about_lang != "unknown":
        return about_lang
    if title_lang != "unknown":
        return title_lang
    return detect_language(f"{title or ''}\n{about}")


#: 语言到「最可能的归属国家/地区」的先验；只用于文本没有任何地理词时兜底。
LANGUAGE_COUNTRY_PRIOR: dict[str, str] = {
    "vi": "VN",
    "th": "TH",
    "ms": "MY",
    "id": "ID",
    "tl": "PH",
    "zh": "CN",
    "ru": "RU",
    "ja": "JP",
    "ko": "KR",
    "pt": "BR",
    "km": "KH",
    "si": "LK",
    "uz": "UZ",
    "so": "SO",
    "te": "IN",
    "hi": "IN",
    "my": "MM",
}

#: 强地理词：国家名、国民、本地语言自称、本地银行/支付方式/监管/交易所/城市。命中一次就足以定归属。
COUNTRY_STRONG_TERMS: dict[str, tuple[str, ...]] = {
    "VN": (
        "viet nam", "việt nam", "vietnam", "vietnamese", "người việt",
        "hà nội", "ha noi", "hồ chí minh", "ho chi minh", "sài gòn", "saigon",
        "vietcombank", "techcombank", "zalopay",
        "越南", "chứng khoán", "thị trường việt",
    ),
    "TH": (
        "thailand", "thai", "ไทย", "ประเทศไทย", "ไทยแลนด์",
        "bangkok", "กรุงเทพ", "chiang mai", "เชียงใหม่", "phuket", "ภูเก็ต",
        "promptpay", "kasikorn", "kbank", "bitkub",
        "泰国", "泰國", "ตลาดไทย", "หุ้นไทย",
    ),
    "MY": (
        "malaysia", "malaysian", "马来西亚", "馬來西亞", "大马",
        "kuala lumpur", "selangor", "johor", "penang", "sabah", "sarawak",
        "bursa malaysia", "klse", "maybank", "touch n go", "duitnow",
    ),
    "ID": (
        "indonesia", "indonesian", "印尼", "印度尼西亚",
        "jakarta", "surabaya", "bandung", "ihsg", "bappebti", "ojk", "bca", "mandiri", "gopay", "qris",
    ),
    "PH": ("philippines", "filipino", "pinoy", "manila", "gcash", "paymaya", "菲律宾", "菲律賓"),
    "SG": ("singapore", "singaporean", "paynow", "新加坡", "獅城"),
    "IN": ("india", "indian", "mumbai", "delhi", "bangalore", "nifty", "banknifty", "sensex", "sebi", "upi", "phonepe", "paytm", "印度"),
    "AE": ("dubai", "uae", "abu dhabi", "emirates", "dfsa", "الإمارات", "دبي", "أبوظبي", "迪拜", "阿联酋"),
    "SA": ("saudi", "saudi arabia", "riyadh", "jeddah", "tadawul", "السعودية", "الرياض", "جدة", "沙特"),
    "EG": ("egypt", "egyptian", "cairo", "instapay", "vodafone cash", "مصر", "القاهرة", "فودافون كاش", "埃及"),
    "NG": ("nigeria", "nigerian", "lagos", "abuja", "naira", "opay", "palmpay", "gtbank", "kuda", "尼日利亚"),
    "ZA": ("south africa", "south african", "johannesburg", "cape town", "pretoria", "fsca", "capitec", "南非"),
    "KE": ("kenya", "kenyan", "nairobi", "m-pesa", "mpesa", "cma kenya", "肯尼亚"),
    "MX": ("mexico", "méxico", "mexican", "cdmx", "monterrey", "spei", "oxxo", "墨西哥"),
    "CO": ("colombia", "colombian", "bogota", "bogotá", "medellin", "medellín", "nequi", "bancolombia", "哥伦比亚"),
    "BR": ("brazil", "brazilian", "brasil", "sao paulo", "são paulo", "bovespa", "nubank", "cvm", "巴西"),
    "RU": ("russia", "russian", "moscow", "москва", "россия", "сбер", "тинькофф", "цб рф", "俄罗斯", "俄羅斯"),
    "US": ("united states", "usa", "wall street", "cftc", "nfa", "zelle", "美国", "美國"),
    "GB": ("united kingdom", "britain", "england", "london", "英国", "英國"),
    "AU": ("australia", "australian", "sydney", "melbourne", "asx", "payid", "澳洲", "澳大利亚"),
    "HK": ("hong kong", "hongkong", "港股", "香港", "轉數快"),
    "TW": ("taiwan", "taipei", "kaohsiung", "台股", "台湾", "台灣"),
}

#: 弱地理词：货币、交易所代码、国家顶级域名、国际常见监管简称（如 FCA/ASIC 常被离岸券商提及）。
#: 单独命中不足以把群判成某个国家，只做加权。
COUNTRY_WEAK_TERMS: dict[str, tuple[str, ...]] = {
    "VN": ("vnd", "hnx", "hose", ".vn"),
    "TH": ("thb", "baht", "บาท", "tfex", ".th"),
    "MY": ("myr", "ringgit", "klse", "tng", "cimb", ".my"),
    "ID": ("idr", "rupiah", "bri", "dana", "ovo", ".id"),
    "PH": ("php", "peso", "maya", "bdo", "bpi", ".ph"),
    "SG": ("sgd", "sgx", "dbs", "ocbc", "mas", ".sg"),
    "IN": ("inr", "rupee", ".in"),
    "AE": ("aed", "sca", ".ae"),
    "SA": ("sar", "tasi", ".sa"),
    "EG": ("egp", "egx", ".eg"),
    "NG": ("ngn", ".ng"),
    "ZA": ("zar", "rand", "jse", "fnb", ".za"),
    "KE": ("kes", ".ke"),
    "MX": ("mxn", ".mx"),
    "CO": ("cop", ".co"),
    "BR": ("brl", "pix", ".br"),
    "RU": ("rub", "рубль", "рф", ".ru"),
    "GB": ("gbp", "ftse", "fca", ".uk"),
    "AU": ("aud", "asic", ".au"),
    "US": ("nasdaq", "nyse"),
    "HK": ("hkd", "sfc", "fps", ".hk"),
    "TW": ("twd", ".tw"),
}

#: 常见电话区号指纹（管理员联系方式 / WhatsApp 号码暴露国家）。
PHONE_PREFIX_COUNTRIES: tuple[tuple[str, str], ...] = (
    ("+60", "MY"),
    ("+65", "SG"),
    ("+62", "ID"),
    ("+66", "TH"),
    ("+84", "VN"),
    ("+63", "PH"),
    ("+91", "IN"),
    ("+971", "AE"),
    ("+966", "SA"),
    ("+20", "EG"),
    ("+234", "NG"),
    ("+27", "ZA"),
    ("+254", "KE"),
    ("+52", "MX"),
    ("+57", "CO"),
    ("+55", "BR"),
    ("+852", "HK"),
    ("+886", "TW"),
    ("+44", "GB"),
    ("+61", "AU"),
)
_PHONE_PREFIX_RE = re.compile(
    r"(?:wa\.me/|whatsapp[^\d+]{0,8}|(?<!\d)\+)(\d{2,3})[\s\-]?\d{6,11}",
    re.I,
)
_PHONE_CODE_TO_COUNTRY: dict[str, str] = {prefix.lstrip("+"): code for prefix, code in PHONE_PREFIX_COUNTRIES}


@dataclass(frozen=True)
class GeoResult:
    """地区判断结果：country 为空表示「没有足够证据」，不要强行猜。"""

    country: Optional[str]
    score: int
    evidence: list[str]


def detect_country(
    text: str, *, username: Optional[str] = None, language: Optional[str] = None
) -> GeoResult:
    """按「强地理词/支付与监管指纹 + 电话区号 + 语言先验 + 弱地理词」判断群面向哪个国家/地区。

    规则刻意保守：货币对、交易所代码这类跨国词只加 1 分，不足以单独定归属；
    泰国/越南文/俄文等标题即使没有地名，也能靠语言先验落到对应国家。
    """

    value = normalize_text(text)
    user = str(username or "")
    scores: dict[str, int] = {}
    evidence: dict[str, list[str]] = {}

    def hit(code: str, term: str, weight: int) -> None:
        if _contains(value, term) or _contains_username(user, term):
            scores[code] = scores.get(code, 0) + weight
            evidence.setdefault(code, []).append(term)

    for code, terms in REGION_TERMS.items():
        for term in terms:
            weight = 1 if term in COUNTRY_WEAK_TERMS.get(code, ()) else 2
            if term in COUNTRY_STRONG_TERMS.get(code, ()):
                weight = 3
            hit(code, term, weight)
    for code, terms in COUNTRY_WEAK_TERMS.items():
        for term in terms:
            if term not in REGION_TERMS.get(code, ()):
                hit(code, term, 1)
    for match in _PHONE_PREFIX_RE.finditer(value):
        digits = match.group(1)
        matched_code = _PHONE_CODE_TO_COUNTRY.get(digits) or _PHONE_CODE_TO_COUNTRY.get(digits[:2])
        if matched_code:
            scores[matched_code] = scores.get(matched_code, 0) + 3
            evidence.setdefault(matched_code, []).append(f"tel:+{digits}")
    prior = LANGUAGE_COUNTRY_PRIOR.get(str(language or "").casefold())
    if prior:
        scores[prior] = scores.get(prior, 0) + 2
        evidence.setdefault(prior, []).append(f"lang:{language}")

    if not scores:
        return GeoResult(country=None, score=0, evidence=[])
    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)
    top_code, top_score = ranked[0]
    second_score = ranked[1][1] if len(ranked) > 1 else 0
    if top_score < 2 or top_score <= second_score:
        return GeoResult(country=None, score=top_score, evidence=evidence.get(top_code, []))
    return GeoResult(
        country=top_code,
        score=top_score,
        evidence=list(dict.fromkeys(evidence.get(top_code, [])))[:6],
    )


def canonical_topics(keywords: Iterable[str]) -> list[str]:
    """把用户输入映射成规范主题；未识别的词保留为自定义主题。"""

    topics: list[str] = []
    for keyword in keywords:
        lowered = _lower(keyword)
        topic = TOPIC_ALIASES.get(lowered)
        if topic and topic not in topics:
            topics.append(topic)
            continue
        # 输入可能是「กลุ่มเทรด Forex ไทย」这种多词短语：只要短语里出现主题词就算，
        # 不要求整个短语与词典完全相等。
        for canonical, terms in TOPIC_TERMS.items():
            if canonical not in topics and any(_contains(lowered, term) for term in terms):
                topics.append(canonical)
    return topics


def _contains(text: str, term: str) -> bool:
    """英文按词边界，泰文/中文/日韩按子串；避免 "gold" 命中 "goldfish" 这类误伤。"""

    lowered = _lower(text)
    needle = _lower(term)
    if not needle:
        return False
    if (
        _THAI_RE.search(needle)
        or _CJK_RE.search(needle)
        or _JP_KANA_RE.search(needle)
        or _KR_HANGUL_RE.search(needle)
    ):
        return needle in lowered
    if " " in needle:
        return needle in lowered
    return re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", lowered) is not None


def _contains_username(username: Optional[str], term: str) -> bool:
    """在用户名里查词：优先按 _/数字/驼峰切词匹配；长度 >= 5 的长词容许无下划线粘连（如 forexmalaysia）。"""

    spaced = _username_tokens_text(username)
    if not spaced:
        return False
    if _contains(spaced, term):
        return True
    needle = re.sub(r"[^a-z0-9]", "", _lower(term))
    raw_user = re.sub(r"[^a-z0-9]", "", _lower(str(username or "").lstrip("@")))
    return len(needle) >= 5 and needle in raw_user


_REGION_STOP_TERMS: frozenset[str] = frozenset(
    word
    for terms in (*REGION_TERMS.values(), *REGION_CONFLICT_ANCHORS.values())
    for term in terms
    for word in (term.casefold(), *term.casefold().split())
)


def _keyword_tokens(raw_keywords: Sequence[str], *, country: Optional[str] = None) -> list[str]:
    """把多词关键词拆出纯主题子词，排除地区词和意图词，避免把国家名当主题重复加分。"""

    stop = EN_STOPWORDS | _REGION_STOP_TERMS | set(INTENT_TERMS) | {"channel", "telegram", "tg"}
    country_norm = _lower(country or "")
    if country_norm:
        stop = stop | {country_norm, *country_norm.split()}
    tokens: list[str] = []
    seen: set[str] = set()
    for kw in raw_keywords:
        lowered = _lower(kw)
        if not lowered:
            continue
        for part in lowered.split():
            if part in stop:
                continue
            min_len = 2 if (_CJK_RE.search(part) or _THAI_RE.search(part)) else 3
            if len(part) >= min_len and part not in seen:
                seen.add(part)
                tokens.append(part)
    return tokens


def region_evidence(
    text: str, country: Optional[str], *, username: Optional[str] = None
) -> tuple[bool, list[str]]:
    """目标国家的文本证据；返回 (是否命中, 命中的词)。"""

    code = str(country or "").strip().upper()
    if not code:
        return False, []
    terms = REGION_TERMS.get(code, (code.casefold(),))
    hits = [term for term in terms if _contains(text, term) or _contains_username(username, term)]
    return bool(hits), list(dict.fromkeys(hits))


def conflict_region_evidence(
    text: str, country: Optional[str], *, username: Optional[str] = None
) -> list[str]:
    """检测是否明确命中了「非目标国家」的强地理锚点。"""

    code = str(country or "").strip().upper()
    if not code:
        return []
    hits: list[str] = []
    for other_code, anchors in REGION_CONFLICT_ANCHORS.items():
        if other_code == code:
            continue
        for term in anchors:
            if _contains(text, term) or _contains_username(username, term):
                hits.append(term)
                break
    return list(dict.fromkeys(hits))


def spam_evidence(text: str, raw_keywords: Sequence[str]) -> list[str]:
    """命中明显广告/博彩/色情/死群提示词（用户显式搜索的词除外）。"""

    user_blob = " ".join(_lower(k) for k in raw_keywords)
    hits: list[str] = []
    for term in SPAM_NEGATIVE_TERMS:
        if term in user_blob:
            continue
        if _contains(text, term):
            hits.append(term)
    return list(dict.fromkeys(hits))


def topic_evidence(
    text: str, topics: Sequence[str], *, username: Optional[str] = None
) -> tuple[bool, list[str]]:
    hits: list[str] = []
    for topic in topics:
        for term in TOPIC_TERMS.get(topic, (topic,)):
            if _contains(text, term) or _contains_username(username, term):
                hits.append(term)
    return bool(hits), list(dict.fromkeys(hits))


def intent_evidence(text: str, *, username: Optional[str] = None) -> tuple[bool, list[str]]:
    hits = [term for term in INTENT_TERMS if _contains(text, term) or _contains_username(username, term)]
    return bool(hits), list(dict.fromkeys(hits))

# ---------------------------------------------------------------- 实体校验


def discussion_verdict(chat: Any) -> tuple[bool, str]:
    """严格判断是否为公开讨论组（超级群）。

    Telegram 的频道和超级群共用 `Channel` 构造器，必须靠属性区分：
    只有 `megagroup=True` 且不是 `broadcast/gigagroup/monoforum` 才算讨论组。
    """

    name = type(chat).__name__
    if "ChannelForbidden" in name:
        return False, "forbidden"
    if not hasattr(chat, "megagroup"):
        return False, "not_channel"
    if not bool(getattr(chat, "megagroup", False)):
        return False, "not_megagroup"
    if bool(getattr(chat, "broadcast", False)):
        return False, "broadcast"
    if bool(getattr(chat, "gigagroup", False)):
        return False, "gigagroup"
    if bool(getattr(chat, "monoforum", False)):
        return False, "monoforum"
    return True, "ok"


def permission_verdict(chat: Any) -> tuple[str, bool]:
    """返回 (send_permission, readonly)。

    `default_banned_rights.send_messages/send_plain=True` 表示普通成员不能发文字，
    也就是只读群；`join_to_send` 只是要求先加入，不算只读。
    """

    rights = getattr(chat, "default_banned_rights", None)
    if rights is None:
        return "unknown", False
    send_messages = bool(getattr(rights, "send_messages", False))
    send_plain = bool(getattr(rights, "send_plain", False))
    if send_messages or send_plain:
        return "restricted", True
    return "open", False


def can_send_verdict(chat: Any, participant: Any = None) -> bool:
    """当前账号能否在 chat 里发言。

    `participant` 是 `channels.GetParticipant(participant='me')` 返回的成员信息（可为空）：

    - 群主 / 管理员：不受默认禁言限制，能发；
    - 被单独禁言（`banned_rights.send_messages/send_plain`）：不能发；
    - 频道（`broadcast=True`）：非管理员不能发；
    - 群默认禁言（`default_banned_rights`）：不能发。

    只看 `default_banned_rights` 会漏掉「这个号被单独禁言」和「频道只有管理员能发」，
    所以调用方应尽量把 participant 一起传进来。
    """

    if participant is not None:
        name = type(participant).__name__
        if name in ("ChannelParticipantCreator", "ChannelParticipantAdmin"):
            return True
        banned = getattr(participant, "banned_rights", None)
        if banned is not None and (
            bool(getattr(banned, "send_messages", False))
            or bool(getattr(banned, "send_plain", False))
        ):
            return False
    if bool(getattr(chat, "broadcast", False)):
        return False
    rights = getattr(chat, "default_banned_rights", None)
    if rights is not None and (
        bool(getattr(rights, "send_messages", False)) or bool(getattr(rights, "send_plain", False))
    ):
        return False
    return True


def is_public_entity(chat: Any) -> bool:
    return bool(str(getattr(chat, "username", "") or "").strip())


def verification_flags(chat: Any, full: Any = None) -> dict[str, Any]:
    """汇总落库用的校验字段。full 为空表示只做了实体级校验。"""

    send_permission, readonly = permission_verdict(chat)
    full_chat = getattr(full, "full_chat", None) if full is not None else None
    linked_id = getattr(full_chat, "linked_chat_id", None) if full_chat is not None else None
    return {
        "send_permission": send_permission,
        "readonly": readonly,
        "join_request": bool(getattr(chat, "join_request", False)),
        "join_to_send": bool(getattr(chat, "join_to_send", False)),
        "linked_channel_id": int(linked_id) if linked_id else None,
        "is_public": is_public_entity(chat),
        "verification_status": "full" if full_chat is not None else "entity_only",
    }


# ---------------------------------------------------------------- 评分


@dataclass(frozen=True)
class ScoreResult:
    score: int
    breakdown: dict[str, int]
    matched_keywords: list[str]
    language: str
    country: Optional[str]
    topic: Optional[str]
    reasons: list[str]
    country_source: Optional[str] = None
    country_evidence: list[str] = field(default_factory=list)


def score_group(
    *,
    title: str,
    about: str = "",
    username: Optional[str] = None,
    keywords: Sequence[str],
    country: Optional[str] = None,
    languages: Sequence[str] = (),
    detected_language: Optional[str] = None,
    member_count: Optional[int] = None,
    message_hits: int = 0,
    activity: Optional[dict[str, Any]] = None,
    sources: Sequence[str] = (),
    source_counts: Optional[Mapping[str, int]] = None,
    joined: bool = False,
) -> ScoreResult:
    """按方案权重打分：名称/用户名 30 / 简介 25 / 地区 20 / 讨论意图 15 / 语言 10 + 质量/活跃度修正。"""

    title_text = normalize_text(title)
    about_text = normalize_text(about)
    combined = f"{title_text}\n{about_text}"
    topics = canonical_topics(keywords)
    raw_keywords = [normalize_text(item) for item in keywords if normalize_text(item)]
    raw_tokens = _keyword_tokens(raw_keywords, country=country)

    title_topic, title_hits = topic_evidence(title_text, topics)
    user_topic, user_hits = topic_evidence("", topics, username=username)
    about_topic, about_hits = topic_evidence(about_text, topics)
    region_hit, region_hits = region_evidence(combined, country, username=username)
    conflict_hits = conflict_region_evidence(combined, country, username=username) if not region_hit else []
    intent_hit, intent_hits = intent_evidence(combined, username=username)

    language = detected_language or detect_group_language(title_text, about_text)
    target_languages = {str(item).casefold() for item in languages if str(item).strip()}

    # 名称（含用户名补充）：直接命中主题/用户词给 30，拆词命中给 24，仅用户名命中给 26/22。
    direct_title = any(_contains(title_text, kw) for kw in raw_keywords)
    token_title = any(_contains(title_text, tok) for tok in raw_tokens)
    direct_user = any(_contains_username(username, kw) for kw in raw_keywords)
    token_user = any(_contains_username(username, tok) for tok in raw_tokens)

    if title_topic or direct_title:
        name_score = 30
    elif token_title:
        name_score = 24
    elif user_topic or direct_user:
        name_score = 26
    elif token_user:
        name_score = 22
    else:
        name_score = 0

    direct_about = any(_contains(about_text, kw) for kw in raw_keywords)
    token_about = any(_contains(about_text, tok) for tok in raw_tokens)
    if about_topic or direct_about:
        about_score = 25
    elif token_about:
        about_score = 18
    else:
        about_score = 0

    if region_hit:
        region_score = 20
    elif conflict_hits:
        region_score = -20
    elif target_languages and language in target_languages:
        region_score = 8
    else:
        region_score = 0

    intent_score = 15 if intent_hit else 0
    if language in target_languages:
        language_score = 10
    elif language == "unknown":
        language_score = 4
    else:
        language_score = 0

    activity_info = activity if isinstance(activity, dict) else {}
    msg_kw_hits = int(activity_info.get("keyword_hits") or 0)
    total_msg_hits = max(0, int(message_hits or 0)) + max(0, msg_kw_hits)
    message_score = 0
    if total_msg_hits > 0:
        message_score = 20 if (name_score == 0 and about_score == 0) else 5

    # 质量/噪声修正：负向垃圾词 + 成员规模 + 真人活跃度
    spam_hits = spam_evidence(combined, raw_keywords)
    quality_score = -min(45, 25 * len(spam_hits)) if spam_hits else 0

    if member_count is not None and member_count > 0:
        if member_count < 15:
            quality_score -= 15
        elif member_count < 50:
            quality_score -= 5
        elif member_count >= 500:
            quality_score += 5

    recent_7d = int(activity_info.get("recent_7d") or 0)
    unique_senders = int(activity_info.get("unique_senders") or 0)
    ad_ratio = float(activity_info.get("ad_ratio") or 0.0)
    activity_checked = bool(activity_info.get("checked"))
    if activity_checked:
        if recent_7d == 0:
            quality_score -= 20
        elif recent_7d >= 5 and unique_senders >= 3 and ad_ratio < 0.6:
            quality_score += 8
        if recent_7d >= 4 and ad_ratio >= 0.75:
            quality_score -= 20

    # 名称/简介/用户名里出现用户原始关键词（包括本地语）时，补进命中词。
    matched = list(dict.fromkeys([*title_hits, *user_hits, *about_hits, *region_hits, *intent_hits]))
    for keyword in raw_keywords:
        if (_contains(combined, keyword) or _contains_username(username, keyword)) and keyword not in matched:
            matched.append(keyword)

    breakdown: dict[str, int] = {
        "name": name_score,
        "about": about_score,
        "region": region_score,
        "intent": intent_score,
        "language": language_score,
    }
    if message_score:
        breakdown["message"] = message_score
    if quality_score:
        breakdown["quality"] = quality_score

    trust_bonus, _tier, trust_reasons = compute_source_trust(
        sources,
        source_counts=source_counts,
        joined=joined,
    )
    if trust_bonus:
        breakdown["trust"] = trust_bonus

    score = max(0, min(100, sum(breakdown.values())))
    reasons: list[str] = []
    if title_topic or direct_title or token_title:
        reasons.append("名称命中主题词")
    elif user_topic or direct_user or token_user:
        reasons.append("用户名命中主题词")
    if about_topic or direct_about or token_about:
        reasons.append("简介命中主题词")
    if message_score:
        reasons.append("群内消息命中关键词")
    if region_hit:
        reasons.append(f"地区命中：{'/'.join(region_hits[:3])}")
    elif conflict_hits:
        reasons.append(f"地区冲突：命中非目标地区({'/'.join(conflict_hits[:2])})")
    elif region_score > 0:
        reasons.append("语言与目标地区一致")
    if intent_hit:
        reasons.append(f"讨论意图：{'/'.join(intent_hits[:3])}")
    if language_score == 0 and target_languages:
        reasons.append(f"语言不匹配：{language}")
    if spam_hits:
        reasons.append(f"命中噪声词：{'/'.join(spam_hits[:2])}")
    if member_count is not None and 0 < member_count < 15:
        reasons.append("成员数过少(<15)")
    elif member_count is not None and member_count >= 500:
        reasons.append(f"规模成熟({member_count}人)")
    if activity_checked:
        if recent_7d == 0:
            reasons.append("近7天无消息（疑似沉寂）")
        elif recent_7d >= 5 and unique_senders >= 3 and ad_ratio < 0.6:
            reasons.append(f"近期活跃（7天{recent_7d}条/{unique_senders}人）")
        if recent_7d >= 4 and ad_ratio >= 0.75:
            reasons.append(f"广告外链占比过高({int(ad_ratio * 100)}%)")
    reasons.extend(trust_reasons)

    topic = topics[0] if topics else None
    # 国家：优先用检索时指定的目标国（且文本命中地区词），否则按群自身文本独立判断。
    # 这样即使不填目标国家，也能把「越南语/泰语 + 本地词」的群归类；判断不出来就留空。
    geo = detect_country(combined, username=username, language=language)
    if region_hit:
        # 只有文本真的命中目标国地区词，才把目标国写进 country；
        # 仅「语言与目标语言一致」不够——英文群在哪个国家都可能是英文。
        final_country, country_source = country, "target"
        country_evidence = list(region_hits)
    elif geo.country:
        final_country, country_source = geo.country, "inferred"
        country_evidence = geo.evidence
    else:
        final_country, country_source = None, None
        country_evidence = []
    return ScoreResult(
        score=score,
        breakdown=breakdown,
        matched_keywords=matched,
        language=language,
        country=final_country,
        topic=topic,
        reasons=reasons,
        country_source=country_source,
        country_evidence=country_evidence,
    )


def classify(score: int, *, min_score: int = 60) -> str:
    """把分数映射成状态；min_score 是「保留」门槛（40..100），低于它但 ≥40 的进待确认。"""

    threshold = max(40, min(100, int(min_score)))
    if score >= threshold:
        return "accepted"
    if score >= 40:
        return "needs_review"
    return "rejected"
