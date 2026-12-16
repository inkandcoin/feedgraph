"""前端结构检查：没有 JS 测试框架，但有三件事一旦退回去就会静默出问题。

1. **交互只认鼠标** → 手机上编辑不了图（这轮才有 touch-action / pointer events）。
2. **render() 到处散着调** → 加功能时漏调一处就是「数据变了界面没变」。
3. **页面文件缺失** → 服务端只在请求那一刻才发现，直接 500。

这些用文本断言就够了，跑得比开浏览器快两个数量级。
"""
from __future__ import annotations

import pathlib
import re

WEB = pathlib.Path(__file__).resolve().parents[1] / "web"
APP = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "app.css").read_text(encoding="utf-8")


def test_no_mouse_only_listeners_left():
    """触摸设备上 mouse 事件不可靠：拖拽/平移/连线必须走 pointer events。"""
    for ev in ("mousedown", "mousemove", "mouseup"):
        assert f"addEventListener('{ev}'" not in APP, f"{ev} 漏了，改用 pointer events"
        assert f'addEventListener("{ev}"' not in APP


def test_pointer_events_are_used():
    for ev in ("pointerdown", "pointermove", "pointerup"):
        assert ev in APP
    assert "setPointerCapture" in APP       # 手指移出元素也要继续收到事件


def test_touch_action_is_disabled_on_the_canvas():
    """不写这个，浏览器会把拖节点当成滚动页面。"""
    assert re.search(r"#stage[^{]*\{[^}]*touch-action:\s*none", CSS)
    assert "touch-action: none" in CSS


def test_render_has_a_single_entry_point():
    """状态改动统一走 commit()，否则加功能时漏调 render 就是「改了没生效」。"""
    assert "function commit(" in APP
    assert APP.count(" render();") == 1, "只在 commit() 里调 render()；别处请调 commit()"


def test_all_pages_exist():
    for name in ("index.html", "login.html", "settings.html", "graphs.html",
                 "feeds.html", "app.js", "app.css"):
        assert (WEB / name).exists(), f"缺 {name}（serve 到那里会 500）"


def test_multi_select_has_no_button_but_still_works():
    """include（提取片段）不进概念模型，工具栏上不再有「多选 / 提取」按钮；
    但 Shift/⌘ 点节点的多选逻辑还在，以后要有批量动作时直接接上。"""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="mmode"' not in html and 'id="extract"' not in html
    assert "multi.has(n.id)" in APP


def test_pan_does_not_steal_clicks_from_the_toolbar():
    """工具栏/侧栏在 #stage 里面，所以 stage 的 pointerdown 会顺路抓到它们。

    一旦对按钮调了 setPointerCapture，pointerup 就被重定向到 stage，
    click 落在 stage 上 —— 整排按钮全变死的。必须先判断「是不是画布空白」。
    """
    assert "function isCanvasBlank" in APP
    guard = APP.index("if (!isCanvasBlank(e.target)) return;")
    capture = APP.index("stage.setPointerCapture(e.pointerId)")
    assert guard < capture, "先判断，再 capture"
    # 这几类控件必须被排除
    for sel in ("#toolbar", "#side", ".node", ".glabel", "wire"):
        assert sel in APP[APP.index("function isCanvasBlank"):capture]


def test_toolbar_wraps_instead_of_squeezing():
    """窄屏下按钮被挤成竖排文字就是「用不了」的观感。"""
    css = (WEB / "app.css").read_text(encoding="utf-8")
    assert "flex-wrap: wrap" in css
    assert "white-space: nowrap" in css
    assert "@media (max-width: 780px)" in css, "手机上侧栏要变成底部抽屉"


def test_fit_can_zoom_out_enough_for_a_phone():
    """MIN_SCALE 太高的话「适应窗口」会把图挤到屏幕外。"""
    m = re.search(r"const MIN_SCALE = ([0-9.]+)", APP)
    assert m and float(m.group(1)) <= 0.4


def test_home_button_uses_an_svg_icon():
    """字体字符 ⌂ 在不同系统上长得不一样；工具栏图标要跟主题按钮一样用 SVG。"""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    tag = re.search(r'<button id="home"[^>]*>(.*?)</button>', html, re.S)
    assert tag and "<svg" in tag.group(1) and "⌂" not in tag.group(1)
    assert 'aria-label="回首页"' in html      # `/` 就是首页
    assert "#home svg" in (WEB / "app.css").read_text(encoding="utf-8")


def test_settings_has_no_revoked_tokens_section():
    """作废 = 删除：设置页不再有「已作废」那一层。"""
    html = (WEB / "settings.html").read_text(encoding="utf-8")
    assert "dead-tokens" not in html and "已作废" not in html
    assert "data-rm=" in html          # 每条令牌只有一个「删除」


def test_graph_switcher_is_gone_and_graph_management_lives_on_the_canvas():
    """切换图下拉已撤；回首页只有那颗 icon，复制/删除/改名都在工具栏。

    画布不再放站级入口（订阅 / 端点 / 设置）：那些跟「这张图」无关。
    """
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="graphsel"' not in html
    assert 'id="home"' in html
    # 「订阅」是这张图自己的，留下；端点/设置是站级的，不在画布上
    assert 'id="subs"' in html
    for gone in ("id=\"cfg\"", "id=\"cfgpage\"", 'href="/"'):
        assert gone not in html
    for ident in ("rename-graph", "duplicate", "drop"):
        assert f'id="{ident}"' in html
    assert "gsel" not in APP


def test_wire_endpoints_use_measured_node_size():
    """连线必须落在连接点上——用常量算高度会让线一直偏在圆点上方（踩过）。

    卡片高度取决于内容（参数行、计量行、名字换行），所以几何只能实测：
    `size[...]` ← `offsetWidth/offsetHeight`，`geo()` 读它，`edgePath()` 用 `geo()`。
    """
    assert "offsetHeight" in APP and "offsetWidth" in APP
    assert "function geo(" in APP
    edge = APP[APP.index("function edgePath("):APP.index("function links(")]
    assert "geo(a)" in edge and "geo(b)" in edge
    # 画线必须在节点挂上去、量完尺寸之后
    render = APP[APP.index("function render() {"):]
    assert render.index("offsetHeight") < render.index("drawWires()")


# ---------------------------------------------------------------- 前端调后端的路径
def _api_paths() -> list[str]:
    """`api(METHOD, '<path>')` / 反引号模板里，路径的静态前缀（到 `${` 或结尾）。"""
    out = []
    for _m, raw in re.findall(r"""api\(\s*['"]([A-Z]+)['"]\s*,\s*['"`]([^'"`]*)""", APP):
        out.append(raw.split("${")[0])
    return out


def test_api_paths_use_slashes_not_dots():
    """`api(...)` 的路径必须是 `api/xxx`。

    写成一个点（`api.edge`）时请求会落到 `/graph/<图>/api.edge`，服务端 404，界面上只闪一句
    「响应不是 JSON」——连线功能就这么坏了一年没人发现。
    """
    bad = [p for p in _api_paths() if not p.startswith("api/")]
    assert not bad, f"这些路径不像接口：{bad}"


def test_every_api_call_has_a_route_on_the_server():
    """前端调的每个路径，服务端都得真有对应路由（静态的按前缀比，模板的比到 `${` 之前）。"""
    serve_src = (pathlib.Path(__file__).resolve().parents[1] / "feedgraph" / "serve.py").read_text()
    routes = set(re.findall(r'p == "(/api/[^"]*)"', serve_src))
    routes |= {r.rstrip("/") for r in routes}
    for path in _api_paths():
        full = "/" + path
        ok = any(full == r or full.startswith(r + "/") or r.startswith(full.rstrip("/"))
                 for r in routes)
        assert ok, f"{path} 在 serve.py 里没有对应路由（如 {sorted(routes)[:8]}…）"


def test_graph_actions_use_styled_dialog_not_native_prompt():
    """改名（含节点改名） / 复制 / 部署 / 发布 / 删图都走统一样式弹窗，不再有原生 prompt。"""
    assert "window.prompt" not in APP
    assert not re.search(r"(?<![\w.])prompt\s*\(", APP)
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert 'id="ask"' in html and 'id="ask-input"' in html
    for fn in ("promptAs", "confirmAs"):
        assert f"function {fn}(" in APP
    node_rename = APP[APP.index("async function renameNode("):APP.index("/* ---------- 节点面板")]
    assert "await promptAs(" in node_rename


def test_canvas_toolbar_is_grouped_by_workflow():
    """编辑（加节点/适应/运行）→ 管理（改名/复制/删除）。"""
    html = (WEB / "index.html").read_text(encoding="utf-8")
    order = [html.index(f'id="{i}"') for i in
             ("add", "fit", "run", "rename-graph", "duplicate", "drop")]
    assert order == sorted(order)
