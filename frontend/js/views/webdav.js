/* WebDAV sync view: config / backup list / progress sync.

   Not part of legado's HttpServer.kt — these are web-port extensions so the
   Docker instance can share a WebDAV folder with a phone running legado and
   act as a peer for full backups + per-book reading progress.
*/
(function () {
  "use strict";
  const { el, icon, esc, toast, confirmBox, loading } = window.UI;
  const api = window.LegadoAPI;

  let st = { config: null, backups: [] };

  async function render(view) {
    view.innerHTML = "";
    view.appendChild(el("div", { class: "page-head" },
      el("div", { class: "page-title" }, icon("refresh"), "WebDAV 同步")));

    const intro = el("div", { class: "panel", style: "max-width:760px" });
    intro.appendChild(el("div", { class: "panel-body", style: "font-size:13px;color:var(--text-soft);line-height:1.6" },
      "配置与手机端 legado 相同的 WebDAV 服务器后，本服务可作为另一台设备参与同步：",
      el("ul", { style: "margin:6px 0 0;padding-left:22px" },
        el("li", {}, "「立即备份」把书架/书源/规则/进度等打包为 ",
          el("code", {}, "backup{日期}-{设备名}.zip"),
          "，与 legado App 备份格式完全一致，可互相恢复。"),
        el("li", {}, "阅读进度按 ",
          el("code", {}, "bookProgress/{书名}_{作者}.json"),
          " 单文件同步，算法与 legado 一致（远端章节靠前才覆盖本地）。"),
        el("li", {}, "未识别的备份文件（httpTTS/txtTocRule/dictRule 等）原样存档，下次备份原样回传，零丢失。"))));
    view.appendChild(intro);

    const wrap = el("div");
    view.appendChild(wrap);
    wrap.appendChild(loading("加载配置…"));
    try {
      st.config = await api.getWebDavConfig();
    } catch (e) {
      st.config = null;
      toast(e.message, "err");
    }
    wrap.innerHTML = "";
    wrap.appendChild(configPanel());
    wrap.appendChild(backupPanel());
    wrap.appendChild(progressPanel());
    // Load backup list lazily only if WebDAV is enabled.
    if (st.config && st.config.enabled === "1") reloadBackups();
  }

  // ---- config panel ----

  function configPanel() {
    const cfg = st.config || {};
    const panel = el("div", { class: "panel", style: "max-width:760px" });
    panel.appendChild(el("div", { class: "panel-head" },
      el("div", { class: "modal-title" }, "服务器配置")));

    const form = el("div", { class: "panel-body" });
    const data = {
      url: cfg.url || "", account: cfg.account || "", password: cfg.password || "",
      dir: cfg.dir || "", deviceName: cfg.deviceName || "legado-web",
      syncBookProgress: cfg.syncBookProgress !== "0",
      enabled: cfg.enabled === "1",
    };

    const inp = (label, key, ph, full) => {
      const i = el("input", { class: "input", value: esc(data[key] || ""),
        placeholder: ph || "" });
      i.oninput = () => data[key] = i.value;
      return el("div", { class: "field" + (full ? " full" : "") },
        el("label", { class: "field-label" }, label), i);
    };
    form.appendChild(inp("WebDAV URL *", "url", "https://dav.jianguoyun.com/dav/"));
    form.appendChild(inp("账号 *", "account", "user@example.com"));
    form.appendChild(inp("密码 (应用专有密码)", "password", "坚果云需用应用密码，非登录密码"));
    form.appendChild(inp("子目录", "dir", "legado (留空则用根目录)"));
    form.appendChild(inp("设备名", "deviceName", "legado-web"));

    // enabled checkbox
    const enBox = el("input", { type: "checkbox" });
    enBox.checked = !!data.enabled;
    enBox.onchange = () => data.enabled = enBox.checked;
    form.appendChild(el("div", { class: "field full" },
      el("label", { class: "field-label" }, "选项"),
      el("label", { style: "display:flex;align-items:center;gap:6px;font-size:13px" },
        enBox, " 启用 WebDAV 同步")));

    // syncBookProgress checkbox
    const spBox = el("input", { type: "checkbox" });
    spBox.checked = !!data.syncBookProgress;
    spBox.onchange = () => data.syncBookProgress = spBox.checked;
    form.appendChild(el("label", { style: "display:flex;align-items:center;gap:6px;font-size:13px;margin-top:8px" },
      spBox, " 同步阅读进度 (每次翻页自动上传到 WebDAV)"));

    const actions = el("div", { class: "row", style: "margin-top:14px;gap:8px" });
    const testBtn = el("button", { class: "btn btn-ghost" }, "测试连接");
    const saveBtn = el("button", { class: "btn btn-primary" }, "保存配置");
    actions.appendChild(testBtn);
    actions.appendChild(saveBtn);
    form.appendChild(actions);

    testBtn.onclick = async () => {
      testBtn.disabled = true;
      testBtn.textContent = "测试中…";
      try {
        const msg = await api.testWebDav(data);
        toast(msg || "连接成功", "ok");
      } catch (e) {
        toast(e.message, "err");
      } finally {
        testBtn.disabled = false;
        testBtn.textContent = "测试连接";
      }
    };
    saveBtn.onclick = async () => {
      if (!data.url || !data.account) { toast("URL 和账号不能为空", "err"); return; }
      saveBtn.disabled = true;
      try {
        await api.saveWebDavConfig(data);
        toast("配置已保存", "ok");
        st.config = await api.getWebDavConfig();
        // Refresh backup list visibility.
        render(document.getElementById("view"));
      } catch (e) {
        toast(e.message, "err");
      } finally {
        saveBtn.disabled = false;
      }
    };

    panel.appendChild(form);
    return panel;
  }

  // ---- backup panel ----

  function backupPanel() {
    const panel = el("div", { class: "panel", style: "max-width:760px" });
    panel.appendChild(el("div", { class: "panel-head" },
      el("div", { class: "modal-title" }, "全量备份")));
    const body = el("div", { class: "panel-body" });

    const btnRow = el("div", { class: "row", style: "gap:8px;margin-bottom:12px" });
    const backupBtn = el("button", { class: "btn btn-primary" },
      icon("export"), " 立即备份");
    const refreshBtn = el("button", { class: "btn btn-ghost" },
      icon("refresh"), " 刷新列表");
    btnRow.appendChild(backupBtn);
    btnRow.appendChild(refreshBtn);
    body.appendChild(btnRow);

    const listWrap = el("div");
    body.appendChild(listWrap);
    panel.appendChild(body);

    backupBtn.onclick = async () => {
      backupBtn.disabled = true;
      backupBtn.textContent = "备份中…";
      try {
        const res = await api.webDavBackup(st.config?.deviceName || "legado-web");
        toast("已上传备份: " + (res.name || ""), "ok");
        await reloadBackups();
      } catch (e) {
        toast(e.message, "err");
      } finally {
        backupBtn.disabled = false;
        backupBtn.innerHTML = "";
        backupBtn.appendChild(document.createTextNode(icon("export") + " 立即备份"));
      }
    };
    refreshBtn.onclick = () => reloadBackups();

    // Initial state.
    if (st.config && st.config.enabled === "1") {
      listWrap.appendChild(loading("加载备份列表…"));
    } else {
      listWrap.appendChild(el("p", { style: "color:var(--text-dim);font-size:13px" },
        "请先启用并保存 WebDAV 配置。"));
    }
    st._listWrap = listWrap;
    return panel;
  }

  async function reloadBackups() {
    const wrap = st._listWrap;
    if (!wrap) return;
    wrap.innerHTML = "";
    wrap.appendChild(loading("加载备份列表…"));
    try {
      st.backups = await api.getWebDavBackups();
    } catch (e) {
      st.backups = [];
      wrap.innerHTML = "";
      wrap.appendChild(el("p", { style: "color:var(--err);font-size:13px" }, esc(e.message)));
      return;
    }
    wrap.innerHTML = "";
    if (!st.backups.length) {
      wrap.appendChild(el("p", { style: "color:var(--text-dim);font-size:13px" },
        "远端暂无备份。点击「立即备份」创建第一个。"));
      return;
    }
    const tbl = el("table", { class: "table" });
    tbl.appendChild(el("thead", {}, el("tr", {},
      el("th", {}, "备份文件"), el("th", {}, "修改时间"),
      el("th", {}, "大小"), el("th", { style: "text-align:right" }, "操作"))));
    const tb = el("tbody", {});
    st.backups.forEach((b) => {
      tb.appendChild(el("tr", {},
        el("td", { class: "text-mono", style: "word-break:break-all" }, esc(b.name)),
        el("td", { class: "text-mono", style: "font-size:12px" }, esc(b.modified || "—")),
        el("td", { class: "text-mono" }, fmtSize(b.size)),
        el("td", { style: "text-align:right" },
          el("button", { class: "btn btn-sm btn-ghost", onclick: () => restore(b) },
            icon("import"), " 恢复"))));
    });
    tbl.appendChild(tb);
    wrap.appendChild(tbl);
  }

  function restore(b) {
    confirmBox(
      `恢复备份「${b.name}」？\n这将用远端数据覆盖本地的书架、书源、规则等。未识别的备份文件会原样保留以便下次回传。`,
      async () => {
        try {
          const res = await api.webDavRestore(b.name);
          const s = res.summary || {};
          const parts = Object.entries(s)
            .map(([k, v]) => `${k}:${v}`).join("， ");
          toast(`已恢复 ${res.name}（${parts || "无数据"}）`, "ok", 5000);
        } catch (e) {
          toast(e.message, "err");
        }
      },
      { danger: true, title: "恢复备份" },
    );
  }

  // ---- progress sync panel ----

  function progressPanel() {
    const panel = el("div", { class: "panel", style: "max-width:760px" });
    panel.appendChild(el("div", { class: "panel-head" },
      el("div", { class: "modal-title" }, "阅读进度同步")));
    const body = el("div", { class: "panel-body" });
    body.appendChild(el("p", { style: "color:var(--text-soft);font-size:13px;margin-bottom:12px" },
      "从 WebDAV 拉取所有书的远端进度，仅当远端章节靠前时覆盖本地。" +
      "（如需把本地进度推送到远端，正常阅读翻页即可自动上传。)"));
    const btn = el("button", { class: "btn btn-primary" },
      icon("refresh"), " 立即同步进度");
    btn.onclick = async () => {
      btn.disabled = true;
      btn.textContent = "同步中…";
      try {
        const res = await api.syncBookProgress();
        toast(`已更新 ${res.updated} 本书的进度`, "ok");
      } catch (e) {
        toast(e.message, "err");
      } finally {
        btn.disabled = false;
        btn.innerHTML = "";
        btn.appendChild(document.createTextNode(icon("refresh") + " 立即同步进度"));
      }
    };
    body.appendChild(btn);
    panel.appendChild(body);
    return panel;
  }

  function fmtSize(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " B";
    if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " KB";
    return (n / 1024 / 1024).toFixed(2) + " MB";
  }

  window.WebDavView = { render };
})();
