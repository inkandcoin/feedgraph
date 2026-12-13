"""块模型 → HTML：列表的壳只能在拼的时候补。

块模型是扁平的（`p` / `h2` / `li` / `quote` 一条条排开），而 HTML 里 `<li>` 必须待在
`<ul>`/`<ol>` 里面。少了壳，阅读器里就是「一串贴在正文左边、没有缩进、没有序号」的圆点；
一篇文章十几个 li，看着就像排版坏了。
"""
from __future__ import annotations

from feedgraph.blocks import join_rendered, render, segment, wrap_stray_lists


def body_of(html: str) -> str:
    return join_rendered([(b, render(b, b.text)[0]) for b in segment(html)])


def test_consecutive_items_share_one_shell():
    out = body_of("<p>上文</p><ul><li>甲</li><li>乙</li></ul><p>下文</p>")
    assert "<ul>\n<li>甲</li>\n<li>乙</li>\n</ul>" in out
    assert out.count("<ul>") == 1 and out.endswith("<p>下文</p>")


def test_two_runs_of_items_get_two_shells():
    """中间隔着别的块：不能合并成一个大列表，顺序读起来就乱了。"""
    out = body_of("<ul><li>甲</li></ul><h2>小标题</h2><ul><li>乙</li></ul>")
    assert out.count("<ul>") == 2 and out.count("</ul>") == 2


def test_ordered_list_keeps_its_numbers():
    """`<ol>` 里的是步骤，包成 `<ul>` 就把「第一步/第二步」变成并列的圆点了。"""
    out = body_of("<ol><li>先装依赖</li><li>再跑测试</li></ol>")
    assert "<ol>" in out and "<ul>" not in out


def test_nested_items_do_not_leak_between_lists():
    out = body_of("<ul><li>甲</li></ul><ol><li>一</li></ol><ul><li>乙</li></ul>")
    assert out.count("<ul>") == 2 and out.count("<ol>") == 1


def test_stray_items_are_wrapped_once():
    """派生表里的老产物是裸 `<li>`：出口补壳，而且补过的不再补一遍。"""
    legacy = "<p>上文</p>\n<li>甲</li>\n<li>乙</li>\n<p>下文</p>"
    once = wrap_stray_lists(legacy)
    assert "<ul>\n<li>甲</li>\n<li>乙</li>\n</ul>" in once
    assert wrap_stray_lists(once) == once


def test_wrapping_leaves_html_without_items_alone():
    plain_body = "<p>甲</p><p>乙</p>"
    assert wrap_stray_lists(plain_body) == plain_body
    already = "<ul><li>甲</li></ul>"
    assert wrap_stray_lists(already) == already


def test_a_wrapped_item_is_still_an_item():
    """`<li><p>…</p></li>`：列表项里套一层 <p> 是常态（文档站、邮件模板）。

    套一层就把类型改成 p 的话，一页 200 个列表项全变成普通段落——圆点、缩进、序号一起没。
    """
    out = body_of("<ul><li><p>甲</p></li><li><p>乙</p></li></ul>")
    assert "<ul>" in out and out.count("<li>") == 2


def test_cells_and_quotes_keep_their_own_kind():
    assert "<blockquote>" in body_of("<blockquote><p>一句引用</p></blockquote>")
    assert "<ul>" in body_of("<ul><li><div>甲</div></li></ul>")


def test_code_blocks_are_kept_and_not_flattened():
    """`<pre>` 不能退化成段落：退化之后编辑器里的代码会被当正文发给翻译模型。"""
    html = "<p>上文说完了。</p><pre><code>argparse.ArgumentParser()</code></pre>"
    blocks = segment(html)
    kinds = [b.kind for b in blocks]
    assert "pre" in kinds, kinds
    out = join_rendered([(b, render(b, b.text)[0]) for b in blocks])
    assert "<pre>argparse.ArgumentParser()</pre>" in out


def test_sentinels_inside_code_are_dropped_not_leaked():
    """代码块不翻译，所以里面的链接/图片哨兵只可能变成字面的 `⟦1⟧`——直接去掉。"""
    out = body_of('<pre>see <a href="https://e.com/x">doc</a></pre>')
    assert "⟦" not in out and "see" in out


def test_code_block_keeps_its_line_breaks():
    """代码里的换行是内容：压成一行之后那段代码就没法读了。"""
    html = "<pre>$ nohup apt update\n$ cat nohup.out\n  Reading package lists...</pre>"
    out = body_of(html)
    assert "\n$ cat nohup.out\n" in out


def test_two_spans_side_by_side_do_not_glue_into_one_word():
    """站点用 span 排版（`.name` / `.line` 各占一行），拆掉外壳后两段字会粘成一个词。"""
    out = body_of('<p><span class="name">AFFiNE</span><span class="line">隐私优先的知识库</span></p>')
    assert "AFFiNE 隐私优先的知识库" in out


def test_no_space_before_punctuation_after_a_tag():
    """`</a>.` 这种不能补空格，否则中文/英文的标点都会带着一个空隙。"""
    out = body_of('<p>参见 <a href="https://e.com/x">这份报告</a>。</p>')
    assert "这份报告</a>。</p>" in out
