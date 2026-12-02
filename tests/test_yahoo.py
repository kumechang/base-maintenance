from pathlib import Path

from base_sync.yahoo import group_stats, load_groups


def test_load_groups_and_stats(tmp_path):
    g = tmp_path / "g.csv"
    g.write_text("# c\nname,group,check\nメンズファッション,ファッション,\n腕時計、アクセサリー,ファッション,\n米、雑穀、粉類,食品,\n", encoding="utf-8-sig")
    groups = load_groups(str(g))
    f = tmp_path / "y.csv"
    f.write_text("URL,会社名（商号）,カテゴリー\nhttps://a,A,メンズファッション/その他\nhttps://a,A,腕時計、アクセサリー/腕時計\n"
                 "https://b,B,米、雑穀、粉類/雑穀\nhttps://c,C,未知/x\n", encoding="utf-8")
    st = group_stats(f, groups)
    assert st["total"] == 4 and st["rows"] == {"ファッション": 2, "食品": 1}
    assert st["stores"] == {"ファッション": 1, "食品": 1} and st["unmapped"] == {"未知": 1}


def test_repo_groups_file_is_valid_and_has_22_groups():
    groups = load_groups(str(Path(__file__).parent.parent / "config" / "yahoo_groups.csv"))
    assert len(set(groups.values())) == 22 and len(groups) >= 340
