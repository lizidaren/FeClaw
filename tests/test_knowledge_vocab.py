from services.knowledge_vocab import SUBJECT_VOCAB, build_knowledge_hint, match_subjects


def test_vocab_is_large_and_covers_nine_subjects():
    assert len(SUBJECT_VOCAB) == 9
    assert sum(len(v) for v in SUBJECT_VOCAB.values()) >= 500


def test_matches_common_high_school_terms():
    cases = {
        "求函数导数单调区间": "数学",
        "氧化还原反应配平": "化学",
        "牛顿第二定律": "物理",
        "酵母菌实验怎么做": "生物",
        "英语作文怎么写": "英语",
        "工业革命的影响": "历史",
        "文言文翻译": "语文",
        "农业区位因素": "地理",
        "依法治国和宪法": "政治",
    }
    for text, subject in cases.items():
        labels = [m["label"] for m in match_subjects(text)]
        assert subject in labels, (text, labels)


def test_generic_chat_has_no_hint():
    assert match_subjects("你好呀") == []
    assert build_knowledge_hint("你好呀") is None
    assert build_knowledge_hint("") is None
