import pytest
from base_sync.mapping import MappingError, parse_mapping

HEADER = "s3_key,base_item_id,upload_name\n"


def test_comments_and_defaults():
    rows = parse_mapping("# コメント\n" + HEADER + "csv/a.csv,123,\ncsv/b.csv,456,out.csv\n")
    assert rows[0].upload_name == "a.csv"  # 省略時は S3 キーのファイル名
    assert rows[1].upload_name == "out.csv"


def test_wildcard_needs_upload_name():
    with pytest.raises(MappingError):
        parse_mapping(HEADER + "csv/a-*.csv,123,\n")


def test_prefix_and_pattern():
    r = parse_mapping(HEADER + "csv/a-*.csv,123,a.csv\ncsv/b.csv,456,\n")
    assert r[0].is_pattern and r[0].list_prefix == "csv/a-"
    assert not r[1].is_pattern and r[1].upload_name == "b.csv"


@pytest.mark.parametrize("body", [
    HEADER + "csv/a.csv,abc,\n",            # IDが数字でない
    HEADER + "csv/a.csv,1,\ncsv/b.csv,1,\n",  # 商品ID重複
    HEADER + "csv/a.csv,1,../x.csv\n",      # パス区切り
    "foo,bar\n1,2\n",                        # ヘッダー不正
])
def test_invalid(body):
    with pytest.raises(MappingError):
        parse_mapping(body)


def test_empty_is_ok():
    assert parse_mapping("# only comments\n") == []
