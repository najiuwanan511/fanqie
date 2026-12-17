import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from app import storage
from app.automator import FanqieAutomator
from app.version import VERSION
from test_release_163 import BOOK, CONFIG, URL

def item(n):
    return dict(draft_id=str(7100000000000000000+n), chapter_num=n, title=f"第{n}章 样稿{n}",
                word_count=2100+n, edit_url="")

@unittest.skipUnless(os.getenv("PLAYWRIGHT_BROWSERS_PATH"), "needs fixture browser")
class OfficialDraftLayout(unittest.TestCase):
    def simulate(self, total=22, selected=19, case="transition"):
        book = dict(BOOK, id="fixture")
        bot=FanqieAutomator()
        rows=[item(n) for n in reversed(range(1,total+1))]
        targets=[{k:v for k,v in d.items() if k!="edit_url"} for d in rows[-selected:]]
        original=rows.copy()
        bot._draft_cache["fixture"]=original
        calls=[]
        def launch(p,headless):
            ctx=p.firefox.launch(headless=True).new_context(locale="zh-CN")
            def delete(key):
                calls.append(key)
                if case == "stale":
                    return
                rows[:] = [d for d in rows if d["draft_id"]!=key]
            ctx.expose_function("removeDraft",delete)
            def visit(route):
                if route.request.url!=URL:
                    return route.abort()
                body=[]
                for d in rows:
                    k=d["draft_id"]
                    preview=k if case!="wrong" else "7000000000000000099"
                    body.append(f"""<tr class="arco-table-tr"><td><div class="table-title"><a class="font-1"
                    href="/main/writer/preview/123456&amp;{preview}">{d['title']}</a></div></td>
                    <td>{d['word_count']}</td><td>24小时前</td><td><span class="arco-table-cell-wrap-value">
                    <a class="link" href="/main/writer/123456/publish/{k}/?enter_from=modifydraft">
                    <span class="icon-edit tomato-edit font-1 auto-editor-draft-edit">编</span></a>
                    <span class="icon-delete tomato-delete" onclick="window.key='{k}';box.hidden=false">删</span>
                    </span></td></tr>""")
                if case=="duplicate":body[1]=body[0]
                import json
                caption="确定删除该草稿内容？" if case!="unsafe" else "确定删除全部草稿？"
                html=f"""<style>[hidden]{{display:none!important}}.icon-delete::before{{content:'×'}}</style>
                <button role=tab aria-controls=panel aria-selected=false
                onclick="this.setAttribute('aria-selected','true');panel.hidden=false">草稿箱</button>
                <section role=tabpanel aria-label=草稿箱 id=panel hidden><div>共{len(rows)}篇草稿</div>
                <table><thead><tr><th>名称</th><th>字数</th><th>修改时间</th><th>操作</th></tr></thead>
                <tbody id=grid></tbody></table><ul class=arco-pagination-list>
                <li id=active class=arco-pagination-item-active>1</li>
                <li id=more aria-label=下一页 class=arco-pagination-item-next onclick="flip()">下一页</li></ul></section>
                <div role=dialog hidden id=box><div class=arco-modal>
                <div>{caption}</div><p>删除后该草稿不可恢复，确认删除该草稿？</p>
                <button>取消</button><button onclick="removeDraft(window.key).then(()=>box.hidden=true)"><span>删除</span></button>
                </div></div><script>
                const data={json.dumps(body)};
                grid.innerHTML=data.slice(0,15).join('');
                if(data.length<=15)more.classList.add('arco-pagination-item-disabled');
                function flip() {{
                  active.textContent='2';more.classList.add('arco-pagination-item-disabled');
                  grid.innerHTML=data.slice(14,16).join('');
                  setTimeout(()=>grid.innerHTML=data.slice(15).join(''),{550 if case=="transition" else 0});
                }}</script>"""
                route.fulfill(content_type="text/html; charset=utf-8",body=html.replace(">删</span>","></span>"))
            ctx.route("**/*",visit)
            return ctx
        with tempfile.TemporaryDirectory() as tmp,patch.object(storage,"PROGRESS_DIR",Path(tmp)), \
                patch.object(storage,"get_book",return_value=book),patch.object(storage,"get_selectors",return_value=CONFIG), \
                patch.object(bot,"_launch_persistent_context",side_effect=launch):
            bot.start_draft_delete("fixture","123456",book["book_name"],targets)
            bot._worker_thread.join(200)
            self.assertFalse(bot._worker_thread.is_alive())
            st=bot.get_status()
            print(VERSION,case,st["state"],"confirmed",st["succeeded"],"clicks",len(calls),"remaining",len(rows),st["alarm_message"],flush=True)
            if case == "stale":
                self.assertEqual(calls, [targets[0]["draft_id"]])
                self.assertEqual(st["state"], "error")
                self.assertEqual(st["succeeded"], 0)
                self.assertEqual(bot.get_cached_drafts("fixture"), original)
                with self.assertRaisesRegex(ValueError, "重新拉取"):
                    bot.start_draft_delete("fixture","123456",book["book_name"],targets)
                with self.assertRaisesRegex(ValueError, "重新拉取"):
                    bot.start_draft_schedule_batch("fixture", targets)
            elif case in ("wrong","duplicate","unsafe"):
                self.assertEqual(calls,[])
                self.assertEqual(st["state"],"error")
            else:
                self.assertEqual(st["state"],"completed",bot.get_logs()[-4:])
                self.assertEqual(calls,[t["draft_id"] for t in targets])
                self.assertEqual(rows,original[:-selected])
                self.assertEqual(bot.get_cached_drafts("fixture"),list(reversed(rows)))

    def test_22_choose_19(self):
        self.simulate()

    def test_icon_and_nested_modal(self):
        self.simulate(2,1,"icon")

    def test_mismatched_preview(self):
        self.simulate(2,1,"wrong")

    def test_ambiguous_id(self):
        self.simulate(2,1,"duplicate")

    def test_wrong_prompt(self):
        self.simulate(2,1,"unsafe")

    def test_last_row(self):
        self.simulate(1,1,"empty")

    def test_no_repeat_when_server_has_not_removed_row(self):
        self.simulate(2,2,"stale")
