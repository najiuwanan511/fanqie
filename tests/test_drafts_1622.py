"""Offline Firefox regressions for the draft reader, including the real async entry point."""
import json
import os
import unittest
from unittest.mock import patch

from app import storage
from app.automator import FanqieAutomator
from app.version import VERSION
from test_release_163 import BOOK, CONFIG, URL


def fixture(delay=0, total=22, limit=22, initial="共0篇草稿", busy=False, final=None):
    rows = []
    for n in range(limit):
        key = str(7100000000000000000 + n)
        rows.append(f"""<tr class="arco-table-tr"><td><div class="table-title">
        <a href="/main/writer/preview/123456&amp;{key}">第{96-n}章 样本{n}</a></div></td>
        <td>2214</td><td>昨天</td><td><a href="/main/writer/123456/publish/{key}/?enter_from=modifydraft">
        <span class="icon-edit">编辑</span></a></td></tr>""")
    final = final if final is not None else f"共{total}篇草稿"
    return f"""<button role=tab aria-controls=panel aria-selected=false onclick="openTab(this)">草稿箱</button>
    <section role=tabpanel aria-label=草稿箱 id=panel hidden>
    <div id=counter>{initial}</div><div hidden>共999篇草稿</div>
    <table><thead><tr><th>名称</th><th>字数</th><th>修改时间</th><th>操作</th></tr></thead>
    <tbody id=grid></tbody></table>
    <button id=more disabled aria-label=下一页
      onclick="grid.innerHTML=data.slice(15).join('');this.disabled=true">下一页</button></section>
    <script>const data={json.dumps(rows)};
    function openTab(t){{
        t.setAttribute("aria-selected","true");panel.hidden=false;
        function done(){{counter.innerText={json.dumps(final)};grid.innerHTML=data.slice(0,15).join('');
            more.disabled=data.length<=15;panel.setAttribute("aria-busy","{str(busy).lower()}");}}
        if({delay})setTimeout(done,{delay});else done();
    }}</script>"""


@unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "requires offline browser")
class DraftRead(unittest.TestCase):
    def read(self, *responses):
        bot = FanqieAutomator()
        visits = []
        def launch(p, headless):
            ctx = p.firefox.launch(headless=True).new_context(locale="zh-CN")
            def visit(route):
                if route.request.url != URL or route.request.method != "GET":
                    return route.abort()
                visits.append(1)
                route.fulfill(content_type="text/html; charset=utf-8",
                              body=responses[min(len(visits), len(responses))-1])
            ctx.route("**/*", visit)
            return ctx
        with (patch.object(storage, "get_book", return_value=dict(BOOK, id="fixture")),
              patch.object(storage, "get_selectors", return_value=CONFIG),
              patch.object(bot, "_launch_persistent_context", side_effect=launch)):
            bot.fetch_drafts_async("fixture")
            bot._draft_thread.join(55)
            self.assertFalse(bot._draft_thread.is_alive())
        result = bot.get_status()["draft_fetch"]["fixture"]
        rows = bot.get_cached_drafts("fixture")
        print(VERSION, self._testMethodName, result["state"], "rows", len(rows),
              "visits", len(visits), result["message"], flush=True)
        if result["state"] == "success":
            self.assertEqual(len(rows), len({row["draft_id"] for row in rows}))
        return result["state"], len(rows), len(visits)

    def test_delayed_22(self):
        self.assertEqual(self.read(fixture(delay=1200)), ("success", 22, 1))

    def test_retry_partial(self):
        self.assertEqual(self.read(fixture(limit=15), fixture()), ("success", 22, 2))

    def test_slow_first_paint(self):
        self.assertEqual(self.read(fixture(delay=4500)), ("success", 22, 1))

    def test_reject_persistent_partial(self):
        self.assertEqual(self.read(fixture(limit=15)), ("error", 0, 2))

    def test_delayed_after_empty_label(self):
        self.assertEqual(self.read(fixture(delay=1400, initial="暂无草稿")), ("success", 22, 1))

    def test_disappearing_total_cannot_hide_partial(self):
        self.assertEqual(self.read(fixture(limit=15), fixture(limit=15, final="")), ("error", 0, 2))

    def test_stuck_busy(self):
        self.assertEqual(self.read(fixture(total=0, limit=0, busy=True)), ("error", 0, 2))

    def test_real_empty(self):
        self.assertEqual(self.read(fixture(total=0, limit=0, final="草稿箱为空")), ("empty", 0, 1))

    def test_stale_zero_only(self):
        self.assertEqual(self.read(fixture(total=0, limit=0), fixture()), ("success", 22, 2))

    def test_positive_then_zero(self):
        self.assertEqual(self.read(fixture(limit=15), fixture(total=0, limit=0, final="草稿箱为空")),
                         ("error", 0, 2))
