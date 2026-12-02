"""group_precision 的离线规则检查（不联网）。"""

from types import SimpleNamespace

from app.services.group_precision import (
    canonical_topics,
    classify,
    detect_country,
    detect_group_language,
    detect_language,
    discussion_verdict,
    permission_verdict,
    score_group,
)


def _channel(**kwargs):
    base = {
        "id": 1,
        "title": "",
        "username": None,
        "megagroup": True,
        "broadcast": False,
        "gigagroup": False,
        "monoforum": False,
        "default_banned_rights": None,
        "join_request": False,
        "join_to_send": False,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def main() -> None:
    group = _channel()
    assert discussion_verdict(group) == (True, "ok")
    assert discussion_verdict(_channel(megagroup=False, broadcast=True)) == (False, "not_megagroup")
    assert discussion_verdict(_channel(gigagroup=True)) == (False, "gigagroup")
    assert discussion_verdict(_channel(monoforum=True)) == (False, "monoforum")

    assert permission_verdict(_channel(default_banned_rights=SimpleNamespace(send_messages=True))) == ("restricted", True)
    assert permission_verdict(_channel(default_banned_rights=SimpleNamespace(send_messages=False, send_plain=False))) == ("open", False)
    assert permission_verdict(_channel()) == ("unknown", False)

    assert detect_language("กลุ่มเทรด Forex ไทย") == "th"
    assert detect_language("马来西亚 外汇 交流群") == "zh"
    assert detect_language("kumpulan forex malaysia untuk belajar") == "ms"

    thai = score_group(
        title="กลุ่มเทรด Forex ไทย",
        about="พูดคุย วิเคราะห์กราฟ ทองคำ และค่าเงิน",
        keywords=["Forex Thailand", "กลุ่มเทรด Forex"],
        country="TH",
        languages=["th", "en"],
    )
    assert thai.score >= 85, thai
    assert "region" in thai.breakdown and thai.breakdown["region"] == 20
    assert thai.language == "th"

    channel = score_group(
        title="Thai Forex Signal",
        about="Daily signals",
        keywords=["Forex Thailand"],
        country="TH",
        languages=["th", "en"],
    )
    # 名称/地区分再高，也不会把广播频道变成讨论组；类型是独立硬条件。
    assert discussion_verdict(_channel(broadcast=True, megagroup=False))[0] is False

    low = score_group(
        title="Thailand Travel Group",
        about="Travel tips",
        keywords=["Forex Thailand"],
        country="TH",
        languages=["th", "en"],
    )
    assert low.score < 60, low
    assert classify(low.score) in {"needs_review", "rejected"}

    unrelated = score_group(
        title="Travel Group",
        about="Travel tips",
        keywords=["Forex Thailand"],
        country="TH",
        languages=["th", "en"],
    )
    assert unrelated.score < 40, unrelated
    assert classify(unrelated.score) == "rejected"

    assert canonical_topics(["Forex Gold"]) == ["forex", "gold"]
    assert detect_language("Kumpulan Forex") == "ms"
    assert detect_language("Grup Forex") == "id"
    assert detect_language("Diskusi Saham Harian") == "id"
    assert detect_language("Forex Malaysia") == "en"
    assert detect_language("Cộng đồng Forex Việt Nam") == "vi"
    assert detect_language("Форекс чат") == "ru"
    assert detect_language("Alpha Beta Gamma") == "unknown"

    # 国家判定：强地理词/语言先验能独立定归属；货币对这类跨国词只加权，证据不足就留空。
    assert detect_country("กลุ่มเทรด Forex ไทย").country == "TH"
    assert detect_country("FX MALAYSIA VIP").country == "MY"
    assert detect_country("Cộng đồng Forex Việt Nam").country == "VN"
    assert detect_country("Forex Trading Group").country is None
    assert detect_country("USD/THB currency pair").country is None
    assert detect_country("Forex", language="th").country == "TH"

    # 来源：文本命中检索目标国 → target；没给目标国时按文本推断 → inferred。
    assert (
        score_group(title="กลุ่มเทรด Forex ไทย", about="พูดคุย ทองคำ", keywords=["Forex"], country="TH").country_source
        == "target"
    )
    inferred_geo = score_group(title="กลุ่มเทรด Forex ไทย", keywords=["Forex"])
    assert inferred_geo.country == "TH" and inferred_geo.country_source == "inferred"
    no_geo = score_group(title="Forex Trading Group", about="Market talk", keywords=["Forex"])
    assert no_geo.country is None and no_geo.country_source is None

    by_user = score_group(
        title="Trading Hub",
        username="thai_forex_chat",
        about="Market talk",
        keywords=["Forex Thailand"],
        country="TH",
        languages=["th", "en"],
    )
    assert by_user.breakdown.get("name", 0) >= 22, by_user
    assert by_user.breakdown.get("region") == 20, by_user
    assert by_user.breakdown.get("intent") == 15, by_user

    conflict = score_group(
        title="Dubai Gold Discussion",
        about="UAE traders",
        keywords=["Gold Thailand"],
        country="TH",
        languages=["en"],
    )
    assert conflict.breakdown.get("region") == -20, conflict

    spam = score_group(
        title="Free Signal VIP Forex Thailand",
        about="Guaranteed profit 100%",
        keywords=["Forex Thailand"],
        country="TH",
        languages=["th", "en"],
    )
    assert spam.breakdown.get("quality", 0) < 0, spam

    unknown_members = score_group(
        title="Forex Thailand Chat",
        keywords=["Forex Thailand"],
        country="TH",
        member_count=0,
    )
    tiny_group = score_group(
        title="Forex Thailand Chat",
        keywords=["Forex Thailand"],
        country="TH",
        member_count=8,
    )
    assert unknown_members.breakdown.get("quality", 0) == 0, unknown_members
    assert tiny_group.breakdown.get("quality", 0) <= -15, tiny_group

    msg_only = score_group(
        title="Traders Lounge",
        about="",
        keywords=["Forex"],
        message_hits=2,
    )
    assert msg_only.breakdown.get("message") == 20, msg_only

    active = score_group(
        title="Forex Thailand Chat",
        about="Discuss",
        keywords=["Forex"],
        country="TH",
        languages=["en"],
        member_count=800,
        activity={
            "checked": True,
            "recent_7d": 12,
            "unique_senders": 6,
            "ad_ratio": 0.1,
            "keyword_hits": 2,
        },
    )
    assert active.breakdown.get("quality", 0) >= 13, active
    assert classify(52, min_score=50) == "accepted"
    assert classify(45, min_score=50) == "needs_review"

    from app.services.group_sources import compute_source_trust, normalize_source_list

    assert normalize_source_list(["contacts", "contacts_search", "message_search"]) == [
        "contacts_search",
        "global_message_search",
    ]
    t_ext, tier_ext, _ = compute_source_trust(["external_web"])
    assert t_ext == 0 and tier_ext == "external_verified"
    t_same_endpoint, tier_same_endpoint, _ = compute_source_trust(["contacts_search", "short_query"])
    assert t_same_endpoint == 0 and tier_same_endpoint == "tg_verified"
    t_multi, tier_multi, _ = compute_source_trust(
        ["contacts_search", "global_message_search", "linked_chat", "external_web"],
        source_counts={"global_message_search": 4},
        joined=True,
    )
    assert t_multi == 8 and tier_multi == "tg_verified"

    cross_group = score_group(
        title="Forex Thailand Chat",
        about="Discuss trading",
        keywords=["Forex Thailand"],
        country="TH",
        languages=["th", "en"],
        sources=["contacts_search", "global_message_search", "linked_chat", "external_web"],
        source_counts={"global_message_search": 4},
        joined=True,
    )
    assert cross_group.breakdown.get("trust") == 8, cross_group

    # detect_language 回归：西/葡不误判成越语；越语带调/无调/简称识别；长英文末尾短 CJK 注脚仍判 en。
    assert detect_language("Señales de inversión y análisis") == "es"
    assert detect_language("Análise de ações e dólar") == "pt"
    assert detect_language("Forex Vietnam") == "en"
    assert detect_language("Forex Việt Nam") == "vi"
    assert detect_language("Nhóm Forex") == "vi"
    assert detect_language("Cong dong giao dich Forex Viet Nam") == "vi"
    assert detect_language("XAUUSD 外汇交流") == "zh"
    assert (
        detect_language(
            "Daily forex signals and live market analysis for global traders who share "
            "price action updates every morning 交流群"
        )
        == "en"
    )

    # 非英文群名优先；英文或未识别的群名再看真实简介。
    assert detect_group_language("Forex Traders Club", "Cộng đồng chia sẻ tín hiệu vàng miễn phí") == "vi"
    assert detect_group_language("Forex Traders Club", "Cong dong giao dich Forex Viet Nam") == "vi"
    assert (
        detect_group_language(
            "Forex Traders Club",
            "Nhóm chia sẻ kèo vàng https://t.me/forex_free_signals @the_admin",
        )
        == "vi"
    )
    assert detect_group_language("Cộng đồng Forex Việt Nam", "Daily signals and discussion for global traders") == "vi"
    assert detect_group_language("Cộng đồng Forex Việt Nam", "") == "vi"
    assert detect_group_language("Forex Việt Nam", "") == "vi"
    assert detect_group_language("Forex Traders", "กลุ่มเทรดทองคำ พูดคุยวิเคราะห์กราฟ") == "th"
    assert detect_group_language("Forex Traders", "外汇黄金实盘交流讨论") == "zh"
    assert detect_group_language("Forex Traders", "Grup diskusi trading forex harian") == "id"
    assert detect_group_language("Forex Traders", "Kumpulan sembang forex malaysia untuk belajar") == "ms"
    assert detect_group_language("Forex Traders", "Форекс чат и обсуждение сделок") == "ru"
    assert detect_group_language("Forex Traders", "Señales de inversión y análisis diario") == "es"
    assert detect_group_language("Forex Traders", "Análise de ações e dólar diariamente") == "pt"
    assert (
        detect_group_language(
            "กลุ่มเทรด Forex ไทย",
            "Daily forex signals and live market analysis for global traders everywhere",
        )
        == "th"
    )
    assert (
        detect_group_language(
            "外汇黄金交流群",
            "Daily forex signals and live market analysis for global traders everywhere",
        )
        == "zh"
    )
    assert detect_group_language("Forex Traders", "Daily market talk and signals") == "en"
    assert detect_group_language("Forex Traders", "") == "en"
    assert detect_group_language("Alpha Beta", "Nhóm chia sẻ kèo vàng") == "vi"
    assert detect_group_language("Alpha Beta", "Daily forex market talk") == "en"
    assert detect_group_language("Alpha", "You can view and join @kumpulan_forex_my right away.") == "unknown"
    assert detect_group_language("Alpha", "https://t.me/kumpulan_forex_my") == "unknown"
    # 生产超级群实测边界：无 ăđơư 的越南语变音词、夹杂外链的泰语/印尼语/西语及小语种脚本
    assert detect_group_language("D.C Chém Gió", "https://t.me/chemgioDC") == "vi"
    assert detect_group_language("Làm giàu không khó", "") == "vi"
    assert detect_group_language("MNG Trading - Chat", "Không sl là không thua") == "vi"
    assert detect_group_language("TrueWallet ไทย", "24/7") == "th"
    assert (
        detect_group_language(
            "Bitcoin Addict",
            "ชุมชนBitcoin, Blockchain & Cryptocurrency แจกหวย ห้องข่าว(News): t.me/news Twitter: twitter.com/foo",
        )
        == "th"
    )
    assert (
        detect_group_language(
            "Forex Trader WikiFX 2",
            "La App WikiFX sirve para consultar los brokers de divisas. Dedicada a la ayuda en prevención de las estafas",
        )
        == "es"
    )
    assert (
        detect_group_language(
            "Free Flow Forex (EA Lounge Indonesia)",
            "FreeFlowForex FREE EA - Bot Forex Berminat join cuan bersama FF? For more information contact our team",
        )
        == "id"
    )
    assert detect_group_language("RCB Forex Community", "ចែករំលែកចំណេះដឹង និងពិភាក្សាគ្នា Forex") == "km"
    assert detect_group_language("Mr.Forex Trading Discussion Group", "මෙය discussion group එකක් forex trading") == "si"
    assert detect_group_language("Forex Trader తెలుగు (Chatting)", "Trading Questions and Market Discussions") == "te"
    assert detect_group_language("Forex Trading Group", "Assalomu alaykum bu Forex Trading kanali daromad") == "uz"
    assert detect_group_language("SFP Community Chat", "Waxaa Groupka Mamnuuc Ka Ah Aflagaado") == "so"

    vi_by_about = score_group(
        title="Forex Gold Club",
        about="Cộng đồng chia sẻ tín hiệu vàng miễn phí",
        keywords=["Forex"],
    )
    assert vi_by_about.language == "vi", vi_by_about
    assert vi_by_about.country == "VN" and vi_by_about.country_source == "inferred", vi_by_about

    print("group_precision_check: ok")


if __name__ == "__main__":
    main()
