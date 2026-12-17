const state = {
  books: [],
  activeBookId: "",
  bookProgress: { records: {}, last_submitted_chapter: null },
  chapters: [],
  selectedNums: new Set(),
  scheduleMap: {},
  drafts: [],
  draftFetch: {},
  draftToastSeen: {},
  selectedDraftIds: new Set(),
  draftScheduleMap: {},
  lastLogSeq: 0,
  lastSyncVersion: 0,
  lastDraftSyncVersion: 0,
  wasLoggedIn: false,
  consoleCollapsed: false,
  pollTimer: null,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));
const canCreateChapter = (book) => book?.can_create_chapter === true;
const publishedLabel = (book) => Number.isInteger(book?.published_count)
  ? `已发 ${book.published_count} 章` : "已发章数未确认";

function showToast(msg, type = "info") {
  const box = $("#toast-container");
  const el = document.createElement("div");
  el.className = `toast ${type === "error" ? "toast-error" : type === "success" ? "toast-success" : ""}`;
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), 4000);
}

async function apiFetch(url, options = {}) {
  const res = await fetch(url, options);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    if (Array.isArray(data.detail)) throw new Error("请检查章号、标题和正文，标题最多 200 字。");
    throw new Error(data.detail || `请求失败 (${res.status})`);
  }
  return data;
}

// ==================== KPI 概览刷新 ====================
function updateKpiStrip(taskStatus = null) {
  const book = state.books.find((b) => b.id === state.activeBookId);
  if (book) {
    $("#kpi-book-name").textContent = book.book_name;
    $("#kpi-book-sub").textContent = `AI：${book.use_ai ? "是" : "否"} · ${publishedLabel(book)}`;
    $("#onboarding-bar").classList.add("hidden");
  } else {
    $("#kpi-book-name").textContent = "未选择书籍";
    $("#kpi-book-sub").textContent = "点击「一键获取书籍」自动同步";
  }

  $("#kpi-local-count").textContent = `${state.selectedNums.size} / ${state.chapters.length} 章`;
  $("#kpi-draft-count").textContent = draftReadLabel() || `${state.drafts.length} 篇`;

  if (taskStatus) {
    const label = STATE_LABELS[taskStatus.state] || taskStatus.state;
    $("#kpi-task-state").textContent = label;
    $("#kpi-task-sub").textContent = taskStatus.total
      ? `进度 ${taskStatus.completed}/${taskStatus.total}（${taskStatus.dry_run ? '试跑通过' : '成功'} ${taskStatus.succeeded}，失败 ${taskStatus.failed}）`
      : "试跑模式默认开启以保护账号";
  }
}

$("#btn-hide-onboarding").addEventListener("click", () => {
  $("#onboarding-bar").classList.add("hidden");
});

$("#btn-toggle-console").addEventListener("click", () => {
  state.consoleCollapsed = !state.consoleCollapsed;
  $("#log-console").classList.toggle("hidden", state.consoleCollapsed);
  $("#btn-toggle-console").textContent = state.consoleCollapsed ? "展开日志" : "收起日志";
});

$("#btn-exit-app").addEventListener("click", async () => {
  if (!confirm("确认安全退出番茄小说自动发布工具？")) return;
  try {
    await apiFetch("/api/system/shutdown", { method: "POST" });
  } catch (_) {}
  window.close();
});

// ==================== 登录状态展示与一键获取书籍 ====================
function renderLoginBadge(session, loginWaiting) {
  const badge = $("#login-status-badge");
  const loginBtn = $("#btn-open-login");
  if (loginWaiting) {
    badge.className = "login-badge login-wait";
    badge.textContent = "● 等待登录中...";
    loginBtn.textContent = "等待登录完成";
    return;
  }
  if (session && session.logged_in) {
    badge.className = "login-badge login-on";
    badge.textContent = session.author_name ? `● 已登录：${session.author_name}` : "● 已登录";
    loginBtn.textContent = "切换账号 / 重登";
  } else {
    badge.className = "login-badge login-off";
    badge.textContent = "● 未登录";
    loginBtn.textContent = "打开浏览器登录";
  }
}

async function triggerSyncBooks() {
  try {
    const data = await apiFetch("/api/books/sync", { method: "POST" });
    showToast(data.message || "正在获取番茄书籍列表...", "info");
  } catch (err) {
    showToast(err.message, "error");
  }
}

$("#btn-sync-books-top").addEventListener("click", triggerSyncBooks);
$("#btn-sync-books-side").addEventListener("click", triggerSyncBooks);
$("#btn-sync-books-tab").addEventListener("click", triggerSyncBooks);

// ==================== Windows 原生文件/文件夹选择 ====================
async function pickWindowsPath(kind, targetInputSelector, autoParse = false) {
  try {
    const data = await apiFetch("/api/system/pick-path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ kind }),
    });
    if (data.path) {
      $(targetInputSelector).value = data.path;
      if (autoParse) {
        await parseManuscriptByPath(data.path);
      }
    }
  } catch (err) {
    showToast(err.message, "error");
  }
}

$("#btn-pick-file").addEventListener("click", () =>
  pickWindowsPath("file", "#manuscript-path-input", true)
);
$("#btn-pick-folder").addEventListener("click", () =>
  pickWindowsPath("folder", "#manuscript-path-input", true)
);
$("#btn-book-pick-file").addEventListener("click", () =>
  pickWindowsPath("file", "#book-path", false)
);
$("#btn-book-pick-folder").addEventListener("click", () =>
  pickWindowsPath("folder", "#book-path", false)
);

// ==================== Tab 切换 ====================
function switchTab(tabName) {
  $$(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === tabName));
  $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
  const dock = $("#console-dock");
  const parent = $(".tab-panel.active .main-area") || $("main.container");
  if (dock.parentElement !== parent) parent.appendChild(dock);
  if (tabName === "selectors") {
    loadSelectors();
  }
  if (tabName === "drafts" && state.activeBookId) {
    loadCachedDrafts(state.activeBookId);
  }
}

$$(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => switchTab(btn.dataset.tab));
});
$("#btn-goto-books").addEventListener("click", () => switchTab("books"));

// ==================== 多书管理 ====================
async function loadBooks() {
  const data = await apiFetch("/api/books");
  state.books = data.books || [];
  const selectable = state.books.filter(canCreateChapter);
  const previousBook = state.activeBookId;

  const selects = [$("#active-book-select"), $("#draft-book-select")];
  selects.forEach((select) => {
    select.innerHTML = "";
    select.disabled = false;
    if (selectable.length === 0) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "— 暂无已确认可新建章节的作品 —";
      select.appendChild(opt);
    }
    selectable.forEach((b) => {
      const opt = document.createElement("option");
      opt.value = b.id;
      opt.textContent = b.book_name + "（" + publishedLabel(b) + "）";
      select.appendChild(opt);
    });
    state.books.filter((b) => b.can_create_chapter == null).forEach((b) => {
      const opt = document.createElement("option");
      opt.disabled = true;
      opt.textContent = b.book_name + "（待核对，可重新同步）";
      select.appendChild(opt);
    });
  });

  if (selectable.length === 0) {
    state.activeBookId = "";
  } else {
    if (!selectable.some((b) => b.id === state.activeBookId)) {
      state.activeBookId = selectable[0].id;
    }
    selects.forEach((s) => (s.value = state.activeBookId));
  }

  renderBooksList();
  if (state.activeBookId !== previousBook) {
    resetDraftSelection();
  }
  await onActiveBookChanged();
}

async function onActiveBookChanged() {
  const book = state.books.find((b) => b.id === state.activeBookId);
  const meta = $("#active-book-meta");

  if (!book) {
    meta.className = "book-meta empty-hint";
    meta.textContent = "请先登录并点击「一键获取书籍」。联机确认可新建章节后，作品才会出现在选书列表。";
    state.bookProgress = { records: {}, last_submitted_chapter: null };
    renderChapterTable();
    updateKpiStrip();
    return;
  }

  $("#active-book-select").value = book.id;
  $("#draft-book-select").value = book.id;

  state.bookProgress = await apiFetch(`/api/books/${book.id}/progress`);
  meta.className = "book-meta";
  meta.innerHTML = `
    <div class="meta-full"><strong>防发串书名：</strong>${escapeHtml(book.book_name)}</div>
    <div><strong>默认分卷：</strong>${escapeHtml(book.default_volume || "沿用默认")}</div>
    <div><strong>使用 AI：</strong>${book.use_ai ? "是" : "否"}</div>
    <div class="meta-full"><strong>本地进度：</strong>已记录 ${Object.keys(state.bookProgress.records || {}).length} 章${
      state.bookProgress.last_submitted_chapter ? `（上次提交：第 ${state.bookProgress.last_submitted_chapter} 章）` : ""
    }</div>
  `;

  if (book.default_manuscript_path) {
    $("#manuscript-path-input").value = book.default_manuscript_path;
  }

  renderChapterTable();
  updateKpiStrip();
}

$("#active-book-select").addEventListener("change", async (e) => {
  resetDraftSelection();
  state.activeBookId = e.target.value;
  await onActiveBookChanged();
});

$("#draft-book-select").addEventListener("change", async (e) => {
  resetDraftSelection();
  state.activeBookId = e.target.value;
  await onActiveBookChanged();
  await loadCachedDrafts(state.activeBookId);
});

function renderBooksList() {
  $("#books-count-badge").textContent = `${state.books.length} 本`;
  const list = $("#books-list");
  if (state.books.length === 0) {
    list.innerHTML = `<div class="empty-hint">暂无书籍，可点击上方「一键获取番茄书籍」自动导入，或在左侧手动填写。</div>`;
    return;
  }

  list.innerHTML = state.books
    .map(
      (b) => `
    <div class="book-item">
      <div>
        <h3>${escapeHtml(b.book_name)} ${
        b.id === state.activeBookId ? '<span class="badge badge-info">当前使用</span>' : ""
      }</h3>
        <p>后台链接：${escapeHtml(b.writer_url)}</p>
        <p>分卷：${escapeHtml(b.default_volume || "默认")} ｜ 使用AI：${
        b.use_ai ? "是" : "否"
        } ｜ ${publishedLabel(b)} ｜ ${canCreateChapter(b) ? "可新建章节" : b.can_create_chapter === false ? "不可新建章节" : "新建章节权限未确认"}</p>
        ${b.default_manuscript_path ? `<p>默认稿件：${escapeHtml(b.default_manuscript_path)}</p>` : ""}
      </div>
      <div class="book-item-actions">
        <button class="btn btn-light btn-sm" onclick="selectBook('${b.id}')" ${canCreateChapter(b) ? "" : "disabled"}>切换</button>
        <button class="btn btn-outline btn-sm" onclick="editBook('${b.id}')">编辑</button>
        <button class="btn btn-light btn-sm" onclick="clearBookProgress('${b.id}')">清进度</button>
        <button class="btn btn-danger btn-sm" onclick="deleteBook('${b.id}')">删除</button>
      </div>
    </div>
  `
    )
    .join("");
}

window.selectBook = async (bookId) => {
  if (!canCreateChapter(state.books.find((b) => b.id === bookId))) return;
  if (state.activeBookId !== bookId) resetDraftSelection();
  state.activeBookId = bookId;
  await onActiveBookChanged();
  renderBooksList();
  switchTab("workspace");
  showToast("已切换当前书籍", "success");
};

window.editBook = (bookId) => {
  const b = state.books.find((item) => item.id === bookId);
  if (!b) return;
  $("#book-form-title").textContent = `编辑书籍：${b.book_name}`;
  $("#book-id").value = b.id;
  $("#book-name").value = b.book_name;
  $("#book-url").value = b.writer_url;
  $("#book-volume").value = b.default_volume || "";
  $("#book-use-ai").value = b.use_ai ? "true" : "false";
  $("#book-path").value = b.default_manuscript_path || "";
  $("#book-last-ch").value = b.expected_last_chapter || "";
  $("#book-strict-last").checked = !!b.strict_last_chapter_check;
};

window.deleteBook = async (bookId) => {
  if (!confirm("确认删除该书籍配置？（不会删除本地稿件文件）")) return;
  try {
    await apiFetch(`/api/books/${bookId}`, { method: "DELETE" });
    showToast("已删除书籍配置", "success");
    await loadBooks();
  } catch (err) {
    showToast(err.message, "error");
  }
};

window.clearBookProgress = async (bookId) => {
  if (!confirm("确认清空该书的本地发布进度记录？")) return;
  try {
    await apiFetch(`/api/books/${bookId}/progress/clear`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ chapter_nums: null }),
    });
    showToast("已清空该书本地发布进度", "success");
    await loadBooks();
  } catch (err) {
    showToast(err.message, "error");
  }
};

function resetBookForm() {
  $("#book-form-title").textContent = "添加新书籍";
  $("#book-form").reset();
  $("#book-id").value = "";
}

$("#btn-reset-book-form").addEventListener("click", resetBookForm);

$("#book-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const payload = {
    id: $("#book-id").value || null,
    book_name: $("#book-name").value.trim(),
    writer_url: $("#book-url").value.trim(),
    default_volume: $("#book-volume").value.trim(),
    use_ai: $("#book-use-ai").value === "true",
    default_manuscript_path: $("#book-path").value.trim(),
    expected_last_chapter: $("#book-last-ch").value.trim(),
    strict_last_chapter_check: $("#book-strict-last").checked,
  };
  try {
    const res = await apiFetch("/api/books", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.activeBookId = res.book.id;
    resetBookForm();
    await loadBooks();
    showToast("书籍配置已保存", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

// ==================== 草稿箱定时发布 ====================
function resetDraftSelection() {
  state.drafts = [];
  state.draftScheduleMap = {};
  state.selectedDraftIds.clear();
  renderDraftTable();
}

async function loadCachedDrafts(bookId) {
  if (!bookId) return;
  try {
    const data = await apiFetch(`/api/books/${bookId}/drafts`);
    if (state.activeBookId !== bookId) return;
    state.drafts = data.drafts || [];
    $("#btn-fetch-drafts").disabled = state.draftFetch[bookId]?.state === "running";
    state.draftScheduleMap = {};
    state.selectedDraftIds.clear();
    renderDraftTable();
    updateKpiStrip();
  } catch (_) {}
}

$("#btn-fetch-drafts").addEventListener("click", async () => {
  if (!state.activeBookId) {
    showToast("请先选择一本书籍", "error");
    return;
  }
  try {
    const bookId = state.activeBookId;
    const data = await apiFetch("/api/books/" + encodeURIComponent(bookId) + "/drafts/fetch", { method: "POST" });
    state.draftFetch[bookId] = { state: "running", message: "正在读取番茄草稿箱…" };
    if (state.activeBookId === bookId) {
      $("#btn-fetch-drafts").disabled = true;
      resetDraftSelection();
    }
    showToast(data.message || "正在拉取草稿箱...", "info");
  } catch (err) {
    showToast(err.message, "error");
  }
});

const deleteModal = $("#delete-drafts");
let deleteRequest = null, deleting = false, draftBusy = false;
function updateDeleteButtons() {
  const last = state.draftFetch[state.activeBookId];
  const busy = deleting || draftBusy || last?.state === "running" ||
               (last?.source === "delete" && last.state === "error");
  $("#btn-draft-delete").disabled = busy || !state.selectedDraftIds.size;
  $$(".delete-one").forEach(b => { b.disabled = busy; });
}
function reviewDeletion(rows) {
  const book = state.books.find(b => b.id === state.activeBookId);
  if (!book || !rows.length || deleting || draftBusy) return;
  if (rows.length > 100) return showToast("一次最多删除 100 篇，请分批勾选。", "error");
  deleteRequest = {book_id:book.id, fanqie_book_id:String(book.fanqie_book_id), book_name:book.book_name,
    drafts:rows.map(({draft_id, chapter_num, title, word_count}) => ({draft_id, chapter_num, title, word_count}))};
  $("#delete-book").textContent = "《" + book.book_name + "》 · 共 " + rows.length + " 篇";
  $("#delete-list").replaceChildren(...rows.map(d => {
    const li = document.createElement("li");
    li.textContent = d.title + (d.word_count ? " · " + d.word_count + " 字" : "");
    return li;
  }));
  $("#delete-ack").checked = false;
  $("#delete-confirm").disabled = true;
  $("#delete-confirm").textContent = "确认删除 " + rows.length + " 篇";
  deleteModal.showModal();
  $("#delete-list").scrollTop = 0;
  $("#delete-cancel").focus();
}
$("#btn-draft-delete").addEventListener("click", () =>
  reviewDeletion(state.drafts.filter(d => state.selectedDraftIds.has(d.draft_id))));
$("#delete-cancel").addEventListener("click", () => deleteModal.close());
deleteModal.addEventListener("close", () => { deleteRequest = null; });
$("#delete-ack").addEventListener("change", e => { $("#delete-confirm").disabled = !e.target.checked; });
$("#delete-confirm").addEventListener("click", async () => {
  const req = deleteRequest;
  if (!req || deleting || !$("#delete-ack").checked) return;
  deleteModal.close();
  if (req.book_id !== state.activeBookId || draftBusy) return showToast("作品或任务已变化，请重新核对。","error");
  deleting = true;
  updateDeleteButtons();
  try {
    await apiFetch("/api/drafts/delete", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({...req, confirmed:true})});
    if (state.activeBookId === req.book_id) {
      state.draftFetch[req.book_id] = {state:"running", source:"delete"};
      state.selectedDraftIds.clear();
      renderDraftTable();
    }
    showToast("正在逐条核对并删除官网草稿，请查看运行日志。");
  } catch (err) { showToast(err.message, "error"); }
  finally { deleting = false; updateDeleteButtons(); }
});

function draftReadLabel() {
  const fetch = state.draftFetch[state.activeBookId];
  if (fetch?.source === "delete") return "";
  if (fetch?.state === "running") return "加载中";
  if (fetch?.state === "error") return "读取失败";
  if (!fetch && !state.drafts.length) return "未拉取";
  return "";
}

function renderDraftTable() {
  updateDeleteButtons();
  const tbody = $("#draft-tbody");
  const last = state.draftFetch[state.activeBookId];
  const note = last?.source === "delete" ? (last.state === "error" ? "缓存 · 请重新拉取 ｜ " :
               last.state === "running" ? "删除核对中 ｜ " : "") : "";
  $("#kpi-draft-count").textContent = draftReadLabel() || `${state.drafts.length} 篇`;
  $("#draft-summary").textContent = draftReadLabel() || note + `共 ${state.drafts.length} 篇草稿 · 已选 ${state.selectedDraftIds.size} 篇`;

  if (state.drafts.length === 0) {
    const status = state.draftFetch[state.activeBookId];
    const message = status?.message || "点击左侧「一键拉取该书草稿箱文章」读取当前书籍在番茄后台的草稿箱";
    tbody.innerHTML = '<tr><td colspan="7" class="empty-cell">' + escapeHtml(message) + '</td></tr>';
    $("#chk-draft-master").checked = false;
    return;
  }

  tbody.innerHTML = state.drafts
    .map((d) => {
      const checked = state.selectedDraftIds.has(d.draft_id) ? "checked" : "";
      const sched = state.draftScheduleMap[d.draft_id];
      return `
        <tr>
          <td><input type="checkbox" class="chk-draft" data-id="${escapeHtml(d.draft_id)}" ${checked} /></td>
          <td>${d.chapter_num == null ? "—" : "第 " + escapeHtml(String(d.chapter_num)) + " 章"}</td>
          <td>${escapeHtml(d.title)}</td>
          <td>${d.word_count || "—"}</td>
          <td>${sched ? escapeHtml(sched.publish_date) : "—"}</td>
          <td>${sched ? escapeHtml(sched.publish_time) : "—"}</td>
          <td><button class="btn btn-danger btn-sm delete-one">删除</button></td>
        </tr>
      `;
    })
    .join("");

  $$(".delete-one").forEach((b,i) => b.addEventListener("click", () => reviewDeletion([state.drafts[i]])));
  updateDeleteButtons();
  $$(".chk-draft").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const id = e.target.dataset.id;
      if (e.target.checked) state.selectedDraftIds.add(id);
      else state.selectedDraftIds.delete(id);
      $("#chk-draft-master").checked = state.selectedDraftIds.size === state.drafts.length;
      updateDeleteButtons();
      $("#draft-summary").textContent = `共 ${state.drafts.length} 篇草稿 · 已选 ${state.selectedDraftIds.size} 篇`;
    });
  });

  $("#chk-draft-master").checked =
    state.drafts.length > 0 && state.selectedDraftIds.size === state.drafts.length;
}

$("#chk-draft-master").addEventListener("change", (e) => {
  state.selectedDraftIds.clear();
  if (e.target.checked) {
    state.drafts.forEach((d) => state.selectedDraftIds.add(d.draft_id));
  }
  renderDraftTable();
});

$("#btn-draft-select-all").addEventListener("click", () => {
  state.drafts.forEach((d) => state.selectedDraftIds.add(d.draft_id));
  renderDraftTable();
});

$("#btn-draft-select-none").addEventListener("click", () => {
  state.selectedDraftIds.clear();
  renderDraftTable();
});

$("#btn-draft-select-first-n").addEventListener("click", () => {
  const n = Math.max(1, Number($("#draft-per-day").value || 2));
  state.selectedDraftIds.clear();
  state.drafts.slice(0, n).forEach((d) => state.selectedDraftIds.add(d.draft_id));
  renderDraftTable();
  showToast(`已勾选前 ${Math.min(n, state.drafts.length)} 篇草稿`, "success");
});

function getSelectedDraftsForRun() {
  let list = state.drafts.filter((d) => state.selectedDraftIds.has(d.draft_id));
  const limit = Number($("#draft-batch-limit").value || 0);
  if (limit > 0) {
    list = list.slice(0, limit);
  }
  return list.map((d) => {
    const sched = state.draftScheduleMap[d.draft_id];
    return sched
      ? { ...d, publish_date: sched.publish_date, publish_time: sched.publish_time, scheduled_at: sched.scheduled_at }
      : { ...d };
  });
}

$("#btn-draft-preview-schedule").addEventListener("click", async () => {
  const selected = getSelectedDraftsForRun();
  if (selected.length === 0) {
    showToast("请先拉取并勾选草稿箱文章", "error");
    return;
  }
  try {
    const data = await apiFetch("/api/schedule/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chapters: selected,
        start_date: $("#draft-start-date").value,
        chapters_per_day: Number($("#draft-per-day").value || 2),
        time_slots: $("#draft-time-slots").value,
      }),
    });
    state.draftScheduleMap = {};
    const rows = data.schedule || [];
    rows.forEach((item, idx) => {
      const target = selected[idx];
      if (target) {
        state.draftScheduleMap[target.draft_id] = item;
      }
    });
    renderDraftTable();
    showToast(`已为 ${rows.length} 篇草稿生成定时发布排期`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

$("#btn-start-draft-schedule").addEventListener("click", async () => {
  if (!state.activeBookId) {
    showToast("请先选择书籍", "error");
    return;
  }
  const selected = getSelectedDraftsForRun();
  if (selected.length === 0) {
    showToast("请至少勾选一篇草稿", "error");
    return;
  }
  if (selected.some((d) => !d.publish_date || !d.publish_time)) {
    showToast("请先点击「生成草稿箱排期预览」确认每篇草稿的定时发布时间！", "error");
    return;
  }

  const dryRun = $("#draft-dry-run-toggle").checked;
  const allowFullCheck = $("#draft-allow-full-check").checked;
  const allowTypoContinue = $("#draft-allow-typo-continue").checked;
  const typoNote = allowTypoContinue ? "\n如官网仅提示错别字未修改，将按原稿继续，不修改正文。" : "";
  const checkNote = allowFullCheck ? "\n如官网要求先检测，将选择「全面检测」，可能消耗每章的检测次数。" : "";
  const draftPrompt = dryRun ? "确认试跑首篇草稿？不会点击确认发布。" : `确认正式将这 ${selected.length} 篇草稿设置为定时发布？`;
  if ((!dryRun || allowFullCheck || allowTypoContinue) && !confirm(draftPrompt + (dryRun ? "" : "\n同书重名时将修改官网草稿标题为数字章号，官网可能自动保存。") + checkNote + typoNote)) {
    return;
  }

  try {
    await apiFetch("/api/tasks/start-draft-schedule", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        book_id: state.activeBookId,
        drafts: selected,
        dry_run: dryRun,
        min_delay: Number($("#delay-min").value || 5),
        max_delay: Number($("#delay-max").value || 15),
        teaser_keywords: $("#draft-teaser").value || "",
        allow_full_check: allowFullCheck,
        allow_typo_continue: allowTypoContinue,
      }),
    });
    $("#alarm-banner").classList.add("hidden");
    showToast("草稿箱定时发布任务已启动，可在下方实时控制台查看进度", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

$("#btn-draft-pause").addEventListener("click", () => apiFetch("/api/tasks/pause", { method: "POST" }));
$("#btn-draft-resume").addEventListener("click", () => apiFetch("/api/tasks/resume", { method: "POST" }));
$("#btn-draft-stop").addEventListener("click", () => apiFetch("/api/tasks/stop", { method: "POST" }));

// ==================== 本地稿件解析与章节选择 ====================
function setParsedChapters(chapters) {
  state.chapters = chapters || [];
  state.scheduleMap = {};
  state.selectedNums.clear();

  const records = state.bookProgress.records || {};
  state.chapters.forEach((ch) => {
    const rec = records[String(ch.chapter_num)];
    if (!rec || !["success", "in_review", "uncertain"].includes(rec.status)) {
      state.selectedNums.add(ch.chapter_num);
    }
  });

  $("#schedule-preview-card").classList.add("hidden");
  renderChapterTable();
  updateKpiStrip();
}

async function parseManuscriptByPath(path) {
  if (!path) {
    showToast("请输入本地 .txt 文件或文件夹路径", "error");
    return;
  }
  try {
    const data = await apiFetch("/api/manuscript/parse-path", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    });
    setParsedChapters(data.chapters);
    showToast(`解析成功，共识别 ${data.count} 章`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
}

$("#btn-parse-path").addEventListener("click", () => {
  parseManuscriptByPath($("#manuscript-path-input").value.trim());
});

$("#manuscript-file-input").addEventListener("change", async (e) => {
  const files = e.target.files;
  if (!files || files.length === 0) return;
  const formData = new FormData();
  for (const f of files) {
    formData.append("files", f);
  }
  try {
    const data = await apiFetch("/api/manuscript/upload", {
      method: "POST",
      body: formData,
    });
    setParsedChapters(data.chapters);
    showToast(`上传解析成功，共识别 ${data.count} 章`, "success");
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    e.target.value = "";
  }
});

let checkingChapter = false;
async function verifyChapter(num) {
  if (checkingChapter) return;
  const book = state.books.find(b => b.id === state.activeBookId);
  const ch = state.chapters.find(c => c.chapter_num === num);
  if (!book?.fanqie_book_id || !ch) {
    showToast("请先选定作品和章节。", "error");
    return;
  }
  checkingChapter = true;
  $("#btn-start-task").disabled = true;
  $$(".verify-chapter").forEach(b => {
    b.disabled = true;
    if (Number(b.dataset.num) === num) b.textContent = "核对中";
  });
  try {
    const record = state.bookProgress.records?.[String(num)];
    const title = record?.mode === "publish_now" && ["uncertain","in_review","success"].includes(record.status)
      ? record.title || ch.title : ch.title;
    const result = await apiFetch("/api/chapters/verify-published", {
      method: "POST", headers: {"Content-Type":"application/json"},
      body: JSON.stringify({book_id:book.id, fanqie_book_id:String(book.fanqie_book_id),
        book_name:book.book_name, chapter_num:num, title})
    });
    showToast(result.message, result.verified ? "success" : "info");
    if (result.verified && book.id === state.activeBookId) {
      state.selectedNums.delete(num);
      $("#alarm-banner").classList.add("hidden");
      await onActiveBookChanged();
    }
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    checkingChapter = false;
    $("#btn-start-task").disabled = ["running", "paused"].includes(prevTaskState);
    renderChapterTable();
  }
}

function renderChapterTable() {
  const tbody = $("#chapter-tbody");
  const records = state.bookProgress.records || {};
  $("#chapter-summary").textContent = `共 ${state.chapters.length} 章 · 已选 ${state.selectedNums.size} 章`;
  updateKpiStrip();

  if (state.chapters.length === 0) {
    tbody.innerHTML = `<tr><td colspan="7" class="empty-cell">点击上方「选文件」或「选文件夹」导入本地 .txt 稿件，系统将自动切分章号与标题</td></tr>`;
    $("#chk-master").checked = false;
    return;
  }

  tbody.innerHTML = state.chapters
    .map((ch) => {
      const num = ch.chapter_num;
      const checked = state.selectedNums.has(num) ? "checked" : "";
      const rec = records[String(num)];
      let statusBadge = `<span class="badge">未发布</span>`;
      if (rec) {
        if (rec.status === "success") {
          const modeLabel =
            rec.mode === "draft" ? "已存草稿" : rec.mode === "scheduled" ? "已定时" : "已发布";
          statusBadge = `<span class="badge badge-success" title="${escapeHtml(rec.updated_at || "")}">${modeLabel}</span>`;
        } else if (rec.status === "uncertain") {
          statusBadge = '<span class="badge badge-warn">待核对</span>';
        } else if (rec.status === "in_review") {
          statusBadge = '<span class="badge badge-warn">已提交 · 审核中</span>';
        } else if (rec.status === "dry_run") {
          statusBadge = `<span class="badge badge-warn">试跑通过</span>`;
        } else if (rec.status === "failed") {
          statusBadge = `<span class="badge badge-danger" title="${escapeHtml(rec.message || "")}">失败</span>`;
        }
      }
      const sched = state.scheduleMap[num];
      const schedText = sched ? sched.scheduled_at : rec && rec.scheduled_at ? rec.scheduled_at : "—";

      return `
        <tr>
          <td><input type="checkbox" class="chk-chapter" data-num="${num}" ${checked} /></td>
          <td>第 ${num} 章</td>
          <td>${escapeHtml(ch.title)}${rec?.title && rec.title !== ch.title && ["in_review","success","uncertain"].includes(rec.status) ? " · 提交标题：" + escapeHtml(rec.title) : ""}</td>
          <td>${ch.word_count}</td>
          <td>${statusBadge}</td>
          <td>${escapeHtml(schedText)}</td>
          <td style="white-space:nowrap"><button class="btn btn-light btn-sm" onclick="previewChapter(${num})">预览</button>
            <button class="btn btn-light btn-sm verify-chapter" data-num="${num}" title="只读刷新官网章节管理，不重新发布"
              ${checkingChapter ? "disabled" : ""}>核对</button></td>
        </tr>
      `;
    })
    .join("");

  $$(".verify-chapter").forEach(b => b.onclick = () => verifyChapter(Number(b.dataset.num)));
  $$(".chk-chapter").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      const n = Number(e.target.dataset.num);
      if (e.target.checked) state.selectedNums.add(n);
      else state.selectedNums.delete(n);
      $("#chapter-summary").textContent = `共 ${state.chapters.length} 章 · 已选 ${state.selectedNums.size} 章`;
      updateKpiStrip();
    });
  });

  $("#chk-master").checked =
    state.chapters.length > 0 && state.selectedNums.size === state.chapters.length;
}

$("#chk-master").addEventListener("change", (e) => {
  state.selectedNums.clear();
  if (e.target.checked) {
    state.chapters.forEach((c) => state.selectedNums.add(c.chapter_num));
  }
  renderChapterTable();
});

$("#btn-select-all").addEventListener("click", () => {
  state.chapters.forEach((c) => state.selectedNums.add(c.chapter_num));
  renderChapterTable();
});

$("#btn-select-none").addEventListener("click", () => {
  state.selectedNums.clear();
  renderChapterTable();
});

$("#btn-select-unpublished").addEventListener("click", () => {
  const records = state.bookProgress.records || {};
  state.selectedNums.clear();
  state.chapters.forEach((c) => {
    const rec = records[String(c.chapter_num)];
    if (!rec || !["success", "in_review", "uncertain"].includes(rec.status)) state.selectedNums.add(c.chapter_num);
  });
  renderChapterTable();
});

$("#btn-select-failed").addEventListener("click", () => {
  const records = state.bookProgress.records || {};
  state.selectedNums.clear();
  state.chapters.forEach((c) => {
    const rec = records[String(c.chapter_num)];
    if (rec && rec.status === "failed") state.selectedNums.add(c.chapter_num);
  });
  renderChapterTable();
  if (state.selectedNums.size === 0) {
    showToast("当前没有失败记录的章节");
  }
});

$("#btn-apply-range").addEventListener("click", async () => {
  const expr = $("#chapter-range-input").value.trim();
  if (!expr) return;
  try {
    const data = await apiFetch("/api/chapters/parse-range", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ expr }),
    });
    const allowed = new Set(data.chapter_nums);
    state.selectedNums.clear();
    state.chapters.forEach((c) => {
      if (allowed.has(c.chapter_num)) state.selectedNums.add(c.chapter_num);
    });
    renderChapterTable();
    showToast(`已按区间勾选 ${state.selectedNums.size} 章`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

window.previewChapter = (num) => {
  const ch = state.chapters.find((c) => c.chapter_num === num);
  if (!ch) return;
  $("#preview-modal-title").textContent = `第 ${ch.chapter_num} 章：${ch.title}（${ch.word_count} 字）`;
  $("#preview-modal-body").textContent = ch.content;
  $("#preview-modal").classList.remove("hidden");
};

$("#btn-close-preview").addEventListener("click", () => $("#preview-modal").classList.add("hidden"));
$(".modal-backdrop").addEventListener("click", () => $("#preview-modal").classList.add("hidden"));

// ==================== 模式切换与定时排期 ====================
function getSelectedMode() {
  const checked = document.querySelector('input[name="publish-mode"]:checked');
  return checked ? checked.value : "draft";
}

$$('input[name="publish-mode"]').forEach((r) => {
  r.addEventListener("change", () => {
    const isSched = getSelectedMode() === "scheduled";
    $("#schedule-config").classList.toggle("hidden", !isSched);
    if (!isSched) {
      $("#schedule-preview-card").classList.add("hidden");
    }
  });
});

function initDefaultDate() {
  const d = new Date();
  d.setDate(d.getDate() + 1);
  const yyyy = d.getFullYear();
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  const tomorrow = `${yyyy}-${mm}-${dd}`;
  $("#sched-start-date").value = tomorrow;
  $("#draft-start-date").value = tomorrow;
}

function getSelectedChapters() {
  return state.chapters
    .filter((c) => state.selectedNums.has(c.chapter_num))
    .map((c) => {
      const sched = state.scheduleMap[c.chapter_num];
      return sched
        ? { ...c, publish_date: sched.publish_date, publish_time: sched.publish_time, scheduled_at: sched.scheduled_at }
        : { ...c };
    });
}

$("#btn-generate-schedule").addEventListener("click", async () => {
  const selected = getSelectedChapters();
  if (selected.length === 0) {
    showToast("请先勾选需要排期的章节", "error");
    return;
  }
  try {
    const data = await apiFetch("/api/schedule/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chapters: selected,
        start_date: $("#sched-start-date").value,
        chapters_per_day: Number($("#sched-per-day").value || 2),
        time_slots: $("#sched-time-slots").value,
      }),
    });
    state.scheduleMap = {};
    const rows = data.schedule || [];
    rows.forEach((item) => {
      state.scheduleMap[item.chapter_num] = item;
    });

    $("#schedule-preview-count").textContent = `${rows.length} 章`;
    $("#schedule-preview-tbody").innerHTML = rows
      .map(
        (r) => `
      <tr>
        <td>第 ${r.chapter_num} 章</td>
        <td>${escapeHtml(r.title)}</td>
        <td>${escapeHtml(r.publish_date)}</td>
        <td>${escapeHtml(r.publish_time)}</td>
      </tr>
    `
      )
      .join("");
    $("#schedule-preview-card").classList.remove("hidden");
    renderChapterTable();
    showToast(`已生成 ${rows.length} 章定时排期预览表`, "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

// ==================== 浏览器登录与任务控制 ====================
$("#btn-open-login").addEventListener("click", async () => {
  try {
    const data = await apiFetch("/api/browser/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url: null }),
    });
    showToast(data.message || "已启动登录浏览器", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

$("#btn-start-task").addEventListener("click", async () => {
  if (!state.activeBookId) {
    showToast("请先选择或添加一本书籍", "error");
    return;
  }
  const mode = getSelectedMode();
  const selected = getSelectedChapters();
  if (selected.length === 0) {
    showToast("请至少勾选一个章节", "error");
    return;
  }
  if (mode === "scheduled") {
    const missingSched = selected.some((c) => !c.publish_date || !c.publish_time);
    if (missingSched) {
      showToast("定时发布模式下，请先点击「生成排期预览表」确认排期！", "error");
      return;
    }
  }

  const dryRun = $("#dry-run-toggle").checked;
  const allowFullCheck = mode !== "draft" && $("#allow-full-check").checked;
  const allowTypoContinue = mode !== "draft" && $("#allow-typo-continue").checked;
  const typoNote = allowTypoContinue ? "\n如官网仅提示错别字未修改，将按原稿继续，不修改正文。" : "";
  const checkNote = allowFullCheck ? "\n如官网要求先检测，将选择「全面检测」，可能消耗每章的检测次数。" : "";
  const runPrompt = dryRun ? "确认试跑首章？不会点击确认发布。" : `确认正式执行？\n模式：${mode}\n章节数：${selected.length} 章`;
  if ((!dryRun || allowFullCheck || allowTypoContinue) && !confirm(runPrompt + "\n重名标题自动改为数字章号，不改原文件。" + checkNote + typoNote)) {
    return;
  }

  try {
    await apiFetch("/api/tasks/start", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        book_id: state.activeBookId,
        chapters: selected,
        mode,
        dry_run: dryRun,
        min_delay: Number($("#delay-min").value || 5),
        max_delay: Number($("#delay-max").value || 15),
        teaser_keywords: $("#sched-teaser").value || "",
        allow_full_check: allowFullCheck,
        allow_typo_continue: allowTypoContinue,
      }),
    });
    $("#alarm-banner").classList.add("hidden");
    showToast("任务已启动", "success");
  } catch (err) {
    showToast(err.message, "error");
  }
});

$("#btn-pause-task").addEventListener("click", () => apiFetch("/api/tasks/pause", { method: "POST" }));
$("#btn-resume-task").addEventListener("click", () => apiFetch("/api/tasks/resume", { method: "POST" }));
$("#btn-stop-task").addEventListener("click", () => apiFetch("/api/tasks/stop", { method: "POST" }));
$("#btn-close-alarm").addEventListener("click", () => $("#alarm-banner").classList.add("hidden"));
$("#btn-clear-logs").addEventListener("click", () => {
  $("#log-console").innerHTML = "";
});

// ==================== 轮询状态与实时日志 ====================
const STATE_LABELS = {
  idle: "空闲",
  running: "运行中",
  paused: "已暂停",
  stopped: "已停止",
  completed: "已完成",
  error: "异常终止",
  alarm: "防发串报警",
  uncertain: "待核对，请勿重试",
};

let prevTaskState = "idle";
const LOG_LEVELS = { DEBUG: "调试", INFO: "信息", SUCCESS: "成功", WARN: "警告", ERROR: "错误" };

async function pollStatus() {
  try {
    const data = await apiFetch(`/api/tasks/status?after_seq=${state.lastLogSeq}`);
    const st = data.status;
    const logs = data.logs || [];

    renderLoginBadge(st.session, st.login_waiting);
    if (st.session && st.session.logged_in && !state.wasLoggedIn) {
      state.wasLoggedIn = true;
      const who = st.session.author_name ? `（${st.session.author_name}）` : "";
      showToast(`番茄作家专区登录成功${who}！`, "success");
    } else if (st.session && !st.session.logged_in) {
      state.wasLoggedIn = false;
    }

    if (st.books_sync_version && st.books_sync_version !== state.lastSyncVersion) {
      state.lastSyncVersion = st.books_sync_version;
      await loadBooks();
      showToast("书籍列表已同步更新！", "success");
    }

    state.draftFetch = st.draft_fetch || {};
    const activeDraftBook = state.activeBookId;
    const draftStatus = state.draftFetch[activeDraftBook];
    $("#btn-fetch-drafts").disabled = draftStatus?.state === "running";
    if (draftStatus?.version && state.draftToastSeen[activeDraftBook] !== draftStatus.version) {
      state.draftToastSeen[activeDraftBook] = draftStatus.version;
      await loadCachedDrafts(activeDraftBook);
      if (state.activeBookId === activeDraftBook) {
        showToast(draftStatus.message, draftStatus.state === "error" ? "error" : draftStatus.state === "success" ? "success" : "info");
      }
    }

    if (logs.length > 0) {
      const consoleEl = $("#log-console");
      logs.forEach((l) => {
        state.lastLogSeq = Math.max(state.lastLogSeq, Number(l.seq));
        const div = document.createElement("div");
        div.className = `log-line log-${l.level}`;
        div.textContent = `[${l.time}] [${LOG_LEVELS[l.level] || "系统"}] ${l.message}`;
        consoleEl.appendChild(div);
      });
      if (display.follow_logs) consoleEl.scrollTop = consoleEl.scrollHeight;
    }

    const pill = $("#task-state-pill");
    pill.textContent = STATE_LABELS[st.state] || st.state;
    pill.className = `status-pill status-${st.state}`;
    updateKpiStrip(st);

    $("#progress-fill").style.width = `${st.progress_percent || 0}%`;
    $("#progress-counts").textContent = `${st.completed} / ${st.total}（${st.dry_run ? '试跑通过' : '成功'} ${st.succeeded}，失败 ${st.failed}）`;
    $("#progress-text").textContent = st.current_chapter
      ? `当前处理：第 ${st.current_chapter} 章《${st.current_title}》`
      : "等待开始任务";

    const isRunning = st.state === "running";
    const isPaused = st.state === "paused";
    $("#btn-txt-import").disabled = txtPending || isRunning || isPaused || draftStatus?.state === "running";
    draftBusy = isRunning || isPaused;
    updateDeleteButtons();
    $("#btn-start-draft-schedule").disabled = draftBusy || draftStatus?.state === "running" ||
      (draftStatus?.source === "delete" && draftStatus.state === "error");
    $("#btn-start-task").disabled = checkingChapter || isRunning || isPaused;
    $("#btn-pause-task").disabled = !isRunning;
    $("#btn-resume-task").disabled = !isPaused;
    $("#btn-stop-task").disabled = !(isRunning || isPaused);

    if (["alarm", "uncertain", "error"].includes(st.state) && st.alarm_message) {
      $("#alarm-heading").textContent = st.state === "alarm" ? "防发串警报：" : st.state === "uncertain" ? "提交待核对：" : "任务提示：";
      $("#alarm-text").textContent = st.alarm_message;
      $("#alarm-banner").classList.remove("hidden");
    }

    if (["running","paused"].includes(prevTaskState) && !isRunning && !isPaused) {
      await loadBooks();
    } else if (logs.some(l => l.level === "SUCCESS" || l.level === "ERROR") || st.state === "uncertain" && prevTaskState !== st.state) {
      if (state.activeBookId) {
        state.bookProgress = await apiFetch(`/api/books/${state.activeBookId}/progress`);
        renderChapterTable();
      }
    }
    if (st.mode === "publish_now" && st.book_id === state.activeBookId && !st.dry_run &&
        (st.state !== prevTaskState || logs.some(l => l.level === "SUCCESS"))) {
      let changed = false;
      for (const n of state.selectedNums) {
        const record = state.bookProgress.records?.[String(n)];
        if (record?.mode === "publish_now" && ["success", "in_review", "uncertain"].includes(record.status)) {
          state.selectedNums.delete(n);
          changed = true;
        }
      }
      if (changed) renderChapterTable();
    }
    prevTaskState = st.state;
  } catch (_) {}
}

// ==================== 选择器配置编辑 ====================
async function loadSelectors() {
  try {
    const data = await apiFetch("/api/selectors");
    $("#selectors-editor").value = JSON.stringify(data.selectors, null, 2);
  } catch (err) {
    showToast(err.message, "error");
  }
}

$("#btn-reload-selectors").addEventListener("click", loadSelectors);

$("#btn-save-selectors").addEventListener("click", async () => {
  try {
    const parsed = JSON.parse($("#selectors-editor").value);
    await apiFetch("/api/selectors", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(parsed),
    });
    showToast("选择器配置已保存并立即生效", "success");
  } catch (err) {
    showToast(`JSON 格式或保存错误：${err.message}`, "error");
  }
});

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

const defaults = {accent:"tomato", density:"normal", start:"workspace", log_size:14, follow_logs:true};
let display = {...defaults};
const settings = $("#settings-panel");
const form = $("#settings-form");
function applyDisplay(value) {
  const root = document.documentElement;
  root.dataset.accent = value.accent;
  root.dataset.density = value.density;
  root.style.setProperty("--log-size", value.log_size + "px");
}
function showValues(value) {
  for (const [key, val] of Object.entries(value)) {
    if (key === "follow_logs") form.elements[key].checked = val;
    else form.elements[key].value = String(val);
  }
  applyDisplay(value);
}
function currentValues() {
  const f = form.elements;
  return {accent:f.accent.value, start:f.start.value, density:f.density.value,
    log_size:Number(f.log_size.value), follow_logs:f.follow_logs.checked};
}
$("#btn-settings").onclick = () => {
  $("#settings-error").textContent = "";
  showValues(display);
  settings.showModal();
};
form.onchange = () => applyDisplay(currentValues());
$("#settings-reset").onclick = () => showValues(defaults);
$("#settings-close").onclick = () => settings.close();
settings.onclose = () => applyDisplay(display);
$("#settings-selectors").onclick = () => { settings.close(); switchTab("selectors"); };
$("#back-workspace").onclick = () => switchTab("workspace");
form.onsubmit = async event => {
  event.preventDefault();
  const save = $("#settings-save");
  if (save.disabled) return;
  save.disabled = true;
  try {
    const result = await apiFetch("/api/display-settings", {
      method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(currentValues())
    });
    display = result.settings;
    applyDisplay(display);
    settings.close();
    showToast("已保存，启动页面将在下次打开时生效。", "success");
  } catch (err) {
    $("#settings-error").textContent = "设置保存失败：" + err.message;
  } finally { save.disabled = false; }
};
async function initDisplay() {
  try {
    const data = await apiFetch("/api/display-settings");
    display = data.settings;
    $("#build-version").textContent = "桌面版  " + data.version;
  } catch (_) { showToast("未能读取设置，暂用默认布局。", "error"); }
  applyDisplay(display);
  if ($(".tab-btn.active")?.dataset.tab === "workspace") switchTab(display.start);
  $("#btn-settings").disabled = false;
}

initDefaultDate();
switchTab("workspace");
initDisplay();
loadBooks();
apiFetch("/api/session")
  .then((s) => {
    state.wasLoggedIn = !!s.logged_in;
    renderLoginBadge(s, false);
  })
  .catch(() => {});
state.pollTimer = setInterval(pollStatus, 1000);

// TXT 预览只保留在当前窗口，不改动发布工作台的稿件、模式或排期。
const txtModal = $("#txt-import");
let txtTarget = null, txtRows = [], txtPending = false;
function txtBookMatches() {
  const book = state.books.find(b => b.id === state.activeBookId);
  return txtTarget && canCreateChapter(book) && book.id === txtTarget.book_id &&
    String(book.fanqie_book_id) === txtTarget.fanqie_book_id && book.book_name === txtTarget.book_name;
}
function validateTxtRows() {
  const rows = txtRows.filter(r => r.checked.checked);
  const numbers = new Set();
  let issue = !txtBookMatches() ? "目标作品已变化，请重新选择文件。" : "";
  for (const r of txtRows) {
    const n = Number(r.number.value);
    const badNum = !Number.isInteger(n) || n < 1 || n > 999999;
    const missing = !r.title.value.trim() || r.title.value.length > 200;
    const duplicate = numbers.has(n);
    r.number.setAttribute("aria-invalid", String(r.checked.checked && (badNum || duplicate)));
    r.title.setAttribute("aria-invalid", String(r.checked.checked && missing));
    if (!r.checked.checked) continue;
    numbers.add(n);
    if (badNum) issue ||= "请填写有效章号（1–999999）。";
    else if (duplicate) issue ||= "第 " + n + " 章重复，请修改或取消勾选。";
    else if (missing) issue ||= "第 " + n + " 章标题应为 1–200 字。";
  }
  const seen = new Set();
  for (const r of txtRows) r.hint.textContent = "";
  for (const r of [...rows].sort((a,b) => Number(a.number.value) - Number(b.number.value))) {
    const title = r.title.value.normalize("NFKC").trim().replace(/\s+/g," ").toLowerCase();
    if (title && seen.has(title)) r.hint.textContent = "同批重名 · 预计标题：" + Number(r.number.value);
    seen.add(title);
  }
  $("#txt-all").checked = rows.length === txtRows.length;
  $("#txt-all").indeterminate = rows.length > 0 && rows.length < txtRows.length;
  $("#txt-summary").textContent = issue || ("已选 " + rows.length + " / " + txtRows.length + " 章 · 按章号升序导入");
  $("#txt-summary").classList.toggle("invalid", !!issue);
  $("#txt-save").disabled = txtPending || !!issue || !rows.length;
  return !issue && rows.length ? rows : [];
}
function previewTxt(chapters) {
  $("#txt-book").textContent = "目标作品：《" + txtTarget.book_name + "》";
  $("#txt-list").replaceChildren();
  txtRows = chapters.map((ch, i) => {
    const item = document.createElement("div");
    item.className = "txt-item";
    item.innerHTML = '<div class="txt-fields"><input type="checkbox" checked aria-label="选择本章">' +
      '<input type="number" min="1" max="999999" placeholder="章号" aria-label="章号">' +
      '<input type="text" maxlength="200" placeholder="请输入章节标题" aria-label="标题"><span></span></div>' +
      '<details><summary></summary><pre></pre></details>';
    const [checked, number, title] = item.querySelectorAll("input");
    checked.setAttribute("aria-label", "选择第 " + (i + 1) + " 项");
    number.value = ch.chapter_num || "";
    title.value = ch.title;
    item.querySelector("span").textContent = ch.word_count + " 字";
    item.querySelector("summary").textContent = "预览正文 · " + ch.source_name;
    const details = item.querySelector("details");
    details.addEventListener("toggle", () => {
      item.querySelector("pre").textContent = details.open ? ch.content : "";
    });
    $("#txt-list").appendChild(item);
    const hint = document.createElement("small");
    hint.className = "rename-hint";
    item.insertBefore(hint, details);
    return { checked, number, title, hint, content: ch.content };
  });
  txtModal.showModal();
  $("#txt-list").scrollTop = 0;
}
$("#btn-txt-import").addEventListener("click", () => {
  const book = state.books.find(b => b.id === state.activeBookId);
  if (!canCreateChapter(book) || !book.fanqie_book_id) {
    showToast("请先同步并选择可新建章节的作品。", "error");
    return;
  }
  txtTarget = {book_id: book.id, book_name: book.book_name, fanqie_book_id: String(book.fanqie_book_id)};
  $("#draft-txt-files").click();
});
$("#draft-txt-files").addEventListener("change", async e => {
  const files = Array.from(e.target.files);
  e.target.value = "";
  if (!files.length || txtPending) return;
  if (files.some(f => !/\.txt$/i.test(f.name)) || files.length > 500 ||
      files.reduce((size, f) => size + f.size, 0) > 20 * 1024 * 1024) {
    showToast("请选择 TXT 文件，最多 500 个、合计不超过 20 MB。", "error");
    return;
  }
  txtPending = true;
  $("#btn-txt-import").disabled = true;
  try {
    const data = new FormData();
    files.forEach(f => data.append("files", f));
    const result = await apiFetch("/api/drafts/preview-txt", {method:"POST", body:data});
    if (!txtBookMatches()) throw new Error("目标作品已变化，请重新选择文件。");
    previewTxt(result.chapters);
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    txtPending = false;
    $("#btn-txt-import").disabled = false;
    if (txtModal.open) validateTxtRows();
  }
});
$("#txt-list").addEventListener("input", validateTxtRows);
$("#txt-all").addEventListener("change", e => {
  txtRows.forEach(r => { r.checked.checked = e.target.checked; });
  validateTxtRows();
});
$("#txt-close").addEventListener("click", () => txtModal.close());
txtModal.addEventListener("cancel", e => { if (txtPending) e.preventDefault(); });
txtModal.addEventListener("close", () => {
  txtRows = [];
  txtTarget = null;
  $("#txt-list").replaceChildren();
});
$("#txt-save").addEventListener("click", async () => {
  if (txtPending) return;
  const selected = validateTxtRows();
  if (!selected.length) return;
  const chapters = selected.map(r => ({
    chapter_num: Number(r.number.value), title: r.title.value.trim(), content: r.content,
  }));
  txtPending = true;
  $("#txt-save").disabled = $("#txt-close").disabled = true;
  try {
    await apiFetch("/api/drafts/import-txt", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({...txtTarget, chapters}),
    });
    txtModal.close();
    resetDraftSelection();
    $("#alarm-banner").classList.add("hidden");
    showToast("已开始核对并导入草稿，进度见下方日志。不会发布。");
  } catch (err) {
    $("#txt-summary").textContent = err.message;
    $("#txt-summary").classList.add("invalid");
    $("#txt-save").disabled = false;
  } finally {
    txtPending = false;
    $("#txt-close").disabled = false;
  }
});
