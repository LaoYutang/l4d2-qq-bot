from dataclasses import replace
from unittest.mock import patch

import pytest
from PIL import ImageDraw

from l4d2_qq_bot.cards.markdown import markdown_card, markdown_text_pages
from l4d2_qq_bot.cards.renderer import CardRenderer
from l4d2_qq_bot.cards.views import overview_card, overview_text
from l4d2_qq_bot.demo import sample_statuses


def test_compact_counts_align_without_reserving_a_voice_column():
    online, offline, _ = sample_statuses()
    first = replace(online, server_name="周末合作", voice_configured=True, voice_count=2)
    statuses = [
        first,
        replace(first, player_count=12, max_players=16, voice_count=12),
        replace(first, player_count=0, voice_count=0),
        replace(first, voice_count=None, voice_error="失败"),
        replace(online, player_count=7, max_players=12),
        replace(offline, voice_count=1234),
    ]
    card = overview_card(statuses, compact=True, show_header=False, show_server_label=False)
    lines = card.content.splitlines()
    assert lines[0:-1:2] == ["周末合作"] * 4 + ["一起打僵尸 · 合作战..."]
    assert lines[-1] == "[对抗服] 离线或无法连接"
    expected = ["3/8\u2007\u2007", "12/16", "0/8\u2007\u2007", "3/8\u2007\u2007", "7/12\u2007"]
    assert lines[1::2] == [f"👥 {counts} · 死亡中心 · 旅馆" for counts in expected]
    body = markdown_card(card)
    assert body.splitlines()[1::2] == lines[1::2]
    assert "\n\n" not in body and "- 👥" not in body and "🎧" not in body
    assert body.endswith("**&#91;对抗服&#93; 离线或无法连接**")
    original = markdown_card(overview_card(statuses))
    assert "🎧0" in original and "🎧12" in original and "- 死亡中心 · 旅馆" in original


@pytest.mark.parametrize("voice", [None, 0, 12])
@pytest.mark.parametrize("name", ["图" * 14, "A" * 28, "A图" * 9 + "B"])
def test_compact_map_width_is_28_with_or_without_voice(voice, name):
    status = replace(
        sample_statuses()[0], server_name="服" * 11, voice_count=voice, map_name=name + " | 章节"
    )
    body = overview_text([status], compact=True, show_header=False)
    assert body.splitlines()[0] == "[合作服] " + "服" * 10 + "..."
    assert body.endswith(" · " + name)
    longer = replace(status, map_name=name + "X")
    assert overview_text([longer], compact=True).endswith(" · " + name + "...")
    assert overview_text([longer]).endswith(name + "X")


@pytest.mark.parametrize(
    "name,expected",
    [
        ("死亡中心 | 旅馆", "死亡中心"),
        ("战役·终章：夜战 | 章节二", "战役·终章：夜战"),
        ("返回学校 · 新版", "返回学校 · 新版"),
        ("黎明: 终点 - 2", "黎明: 终点 - 2"),
        ("死亡中心：旅馆", "死亡中心：旅馆"),
        ("| 章节", "c1m1_hotel"),
        ("\ufffd\u200b", "c1m1_hotel"),
        ("  ", "c1m1_hotel"),
    ],
)
def test_compact_map_keeps_custom_titles_and_uses_only_the_existing_pipe_rule(name, expected):
    status = replace(sample_statuses()[0], map_name=name)
    assert overview_text([status], compact=True).endswith(f"👥 3/8 · {expected}")


def test_compact_missing_both_map_name_and_code():
    status = replace(sample_statuses()[0], map_name="", map_code="")
    assert overview_text([status], compact=True).endswith("👥 3/8 · 未知地图")


def test_no_voice_column_and_all_offline_when_header_and_labels_hidden():
    online, offline, _ = sample_statuses()
    opts = dict(compact=True, show_header=False, show_server_label=False)
    unnamed = replace(online, server_name="\ufffd" * 40, map_name="", map_code="c1m1_hotel")
    card = overview_card([unnamed, replace(online, player_count=12, max_players=16)], **opts)
    assert markdown_card(card).startswith(
        "**&#91;合作服&#93;**\n👥 3/8\u2007\u2007 · c1m1\\_hotel\n"
    )
    down = overview_card([offline, replace(offline, alias="2服")], **opts)
    assert markdown_card(down) == (
        "**&#91;对抗服&#93; 离线或无法连接**\n**&#91;2服&#93; 离线或无法连接**"
    )


def test_compact_page_starting_with_counts_keeps_plain_details_and_escaped_headings():
    status = replace(
        sample_statuses()[0], server_name="人数: [测试]*", map_name="A\u2028[B]* | 后缀"
    )
    card = overview_card([status, status], show_header=False, show_server_label=False, compact=True)
    heading = r"**人数: &#91;测试&#93;\***"
    detail = r"👥 3/8 · A &#91;B&#93;\*"
    pages = markdown_text_pages(
        card.content,
        max_bytes=max(len(heading.encode()), len(detail.encode())) + 1,
        compact_rows=card.compact_rows,
    )
    assert [body for body, _ in pages] == [heading, detail] * 2
    assert "".join(plain for _, plain in pages) == card.content


def test_compact_png_uses_one_map_column_without_space_or_emoji_font_support():
    online = sample_statuses()[0]
    card = overview_card(
        [replace(online, voice_count=0), replace(online, player_count=12, max_players=16)],
        compact=True,
    )
    renderer = CardRenderer()
    with patch.object(ImageDraw.ImageDraw, "text", autospec=True) as draw:
        renderer.render(card)
    calls = [(call.args[1][0], call.args[2]) for call in draw.call_args_list]
    map_positions = [x for x, text in calls if text == "· 死亡中心 · 旅馆"]
    assert len(map_positions) == 2 and map_positions[0] == map_positions[1]
    assert all("\u2007" not in text and text != "0" for _, text in calls)
    no_voice = overview_card(
        [replace(online, voice_count=None), replace(online, player_count=12, max_players=16)],
        compact=True,
    )
    assert renderer.render(card) == renderer.render(no_voice)
