/* trino_project UI behaviour. Vanilla JS, no dependencies; every page still works without it. */
(function () {
  "use strict";

  var $ = function (sel, root) { return (root || document).querySelector(sel); };
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
  var NS = "http://www.w3.org/2000/svg";

  function icon(name, extra) {
    var svg = document.createElementNS(NS, "svg");
    svg.setAttribute("class", "i" + (extra ? " " + extra : ""));
    svg.setAttribute("aria-hidden", "true");
    var use = document.createElementNS(NS, "use");
    use.setAttribute("href", "#i-" + name);
    svg.appendChild(use);
    return svg;
  }

  /* ---- theme ------------------------------------------------------------------ */
  function setTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    try { localStorage.setItem("theme", theme); } catch (e) {}
    $$("[data-theme-toggle]").forEach(function (b) { b.setAttribute("aria-pressed", theme === "dark"); });
  }
  document.addEventListener("click", function (e) {
    var t = e.target.closest("[data-theme-toggle]");
    if (!t) return;
    setTheme(document.documentElement.getAttribute("data-theme") === "dark" ? "light" : "dark");
  });
  $$("[data-theme-toggle]").forEach(function (b) {
    b.setAttribute("aria-pressed", document.documentElement.getAttribute("data-theme") === "dark");
  });

  /* ---- mobile sidebar ------------------------------------------------------------- */
  function closeSidebar() { document.body.classList.remove("sidebar-open"); }
  document.addEventListener("click", function (e) {
    if (e.target.closest("[data-sidebar-toggle]")) {
      document.body.classList.toggle("sidebar-open");
    } else if (e.target.closest("[data-sidebar-close]") || e.target.closest(".sidebar .nav a")) {
      closeSidebar();
    }
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeSidebar(); });

  /* ---- toasts (Django messages) ------------------------------------------------------ */
  function dismiss(toast) {
    if (!toast || toast.classList.contains("leaving")) return;
    toast.classList.add("leaving");
    setTimeout(function () { toast.remove(); }, 230);
  }
  $$("[data-toast]").forEach(function (toast) {
    var close = document.createElement("button");
    close.type = "button";
    close.className = "toast-close";
    close.setAttribute("aria-label", "Dismiss");
    close.appendChild(icon("x"));
    close.addEventListener("click", function () { dismiss(toast); });
    toast.appendChild(close);
    var timer;
    var ms = toast.classList.contains("toast-error") ? 9000 : 5000;
    var start = function () { timer = setTimeout(function () { dismiss(toast); }, ms); };
    toast.addEventListener("mouseenter", function () { clearTimeout(timer); });
    toast.addEventListener("mouseleave", start);
    start();
  });

  /* ---- confirm dialog: <form data-confirm="Delete this?" data-confirm-label="Delete"> ---------- */
  var dialog = $("#confirm-dialog");
  var pendingForm = null;
  if (dialog && typeof dialog.showModal === "function") {
    document.addEventListener("submit", function (e) {
      var form = e.target;
      if (!form.matches || !form.matches("form[data-confirm]") || form.dataset.confirmed === "1") return;
      e.preventDefault();
      pendingForm = form;
      $("[data-confirm-title]", dialog).textContent = form.dataset.confirmTitle || "Are you sure?";
      $("[data-confirm-message]", dialog).textContent = form.dataset.confirm;
      $("[data-confirm-ok]", dialog).textContent = form.dataset.confirmLabel || "Confirm";
      dialog.showModal();
      $("[data-confirm-cancel]", dialog).focus();
    });
    dialog.addEventListener("click", function (e) {
      if (e.target === dialog || e.target.closest("[data-confirm-cancel]")) { dialog.close(); pendingForm = null; }
      else if (e.target.closest("[data-confirm-ok]") && pendingForm) {
        var form = pendingForm;
        pendingForm = null;
        dialog.close();
        form.dataset.confirmed = "1";
        form.submit();
      }
    });
  } else {
    document.addEventListener("submit", function (e) {
      var form = e.target;
      if (form.matches && form.matches("form[data-confirm]") && !window.confirm(form.dataset.confirm)) e.preventDefault();
    });
  }

  /* ---- busy state on submit (stops double clicks) ------------------------------------------ */
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (e.defaultPrevented || !form.matches || !form.matches("form[method='post' i]")) return;
    var btn = form.querySelector("button[type='submit'], button:not([type])");
    if (btn && !btn.classList.contains("toast-close")) {
      setTimeout(function () { btn.classList.add("is-loading"); btn.disabled = true; }, 0);
    }
  });
  window.addEventListener("pageshow", function (e) {
    if (e.persisted) $$(".btn.is-loading").forEach(function (b) { b.classList.remove("is-loading"); b.disabled = false; });
  });

  /* ---- filter box: <input data-filter="#container">; items [data-filter-item], groups [data-filter-group] ---- */
  function applyFilter(input) {
    var scope = $(input.dataset.filter) || document;
    var q = input.value.trim().toLowerCase();
    var groups = $$("[data-filter-group]", scope);
    groups.forEach(function (group) {
      // a group whose title matches shows all of its rows
      var title = (group.querySelector("h2") || {textContent: ""}).textContent.toLowerCase();
      var titleHit = q !== "" && title.indexOf(q) !== -1;
      var any = false;
      $$("[data-filter-item]", group).forEach(function (item) {
        var hit = q === "" || titleHit || item.textContent.toLowerCase().indexOf(q) !== -1;
        item.hidden = !hit;
        any = any || hit;
      });
      group.hidden = q !== "" && !any;
    });
    var none = $("[data-filter-none]", scope);
    if (none) none.hidden = !(q !== "" && groups.length > 0 && groups.every(function (g) { return g.hidden; }));
  }
  $$("input[data-filter]").forEach(function (input) {
    input.addEventListener("input", function () { applyFilter(input); });
  });
  document.addEventListener("keydown", function (e) {
    if (e.key === "/" && !/input|textarea|select/i.test((e.target.tagName || ""))) {
      var f = $("input[data-filter]");
      if (f) { e.preventDefault(); f.focus(); }
    }
  });

  /* ---- countdown: <strong data-until="2026-11-12T22:25:00+05:30"> ---------------------------------- */
  function fmtLeft(ms) {
    if (ms <= 0) return "any moment now";
    var s = Math.floor(ms / 1000), d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600),
        m = Math.floor(s % 3600 / 60), sec = s % 60;
    if (d) return d + "d " + h + "h";
    if (h) return h + "h " + String(m).padStart(2, "0") + "m";
    return m + "m " + String(sec).padStart(2, "0") + "s";
  }
  function fmtElapsed(ms) {
    var s = Math.max(0, Math.floor(ms / 1000)), d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600),
        m = Math.floor(s % 3600 / 60), sec = s % 60, pad = function (n) { return String(n).padStart(2, "0"); };
    if (d) return d + "d " + h + "h " + pad(m) + "m";
    if (h) return h + "h " + pad(m) + "m " + pad(sec) + "s";
    if (m) return m + "m " + pad(sec) + "s";
    return sec + "s";
  }
  function tickCountdowns() {
    $$("[data-until]").forEach(function (el) {
      var t = Date.parse(el.dataset.until);
      if (!isNaN(t)) el.textContent = fmtLeft(t - Date.now());
    });
    // elapsed timers: <span data-since="2026-11-12T22:25:00+05:30"> counts up
    $$("[data-since]").forEach(function (el) {
      var t = Date.parse(el.dataset.since);
      if (!isNaN(t)) el.textContent = fmtElapsed(Date.now() - t);
    });
  }
  tickCountdowns();
  setInterval(tickCountdowns, 1000);

  /* ---- live fragments: <section data-fragment-url data-poll=ms> <div data-fragment>...</div> ----------
     Re-fetches the fragment on a timer, keeps opened <details data-key> open, pauses while the tab is hidden
     or while the reader is selecting text inside it, and shows a "stale" state if the server stops answering. */
  $$("[data-fragment-url]").forEach(function (box) {
    var ms = parseInt(box.dataset.poll, 10), body = $("[data-fragment]", box), pill = $("[data-live-pill]", box);
    if (!ms || !body) return;
    var timer = null;
    var schedule = function () { clearTimeout(timer); timer = setTimeout(pull, ms); };
    var selecting = function () {
      var sel = window.getSelection && window.getSelection();
      return !!(sel && !sel.isCollapsed && sel.anchorNode && body.contains(sel.anchorNode));
    };
    function pull() {
      if (document.hidden || selecting()) { schedule(); return; }
      fetch(box.dataset.fragmentUrl, { credentials: "same-origin", cache: "no-store", headers: { "X-Requested-With": "fetch" } })
        .then(function (r) {
          if (r.redirected) { location.href = r.url; return Promise.reject("session ended"); }
          return r.ok ? r.text() : Promise.reject(r.status);
        })
        .then(function (html) {
          var open = $$("details[data-key][open]", body).map(function (d) { return d.dataset.key; });
          body.innerHTML = html;
          open.forEach(function (key) {
            var d = $("details[data-key='" + key + "']", body);
            if (d) d.open = true;
          });
          tickCountdowns();
          if (pill) pill.classList.remove("stale");
        })
        .catch(function () { if (pill) pill.classList.add("stale"); })
        .then(schedule);
    }
    document.addEventListener("visibilitychange", function () { if (!document.hidden) pull(); });
    schedule();
  });

  /* ---- live dashboard: #live[data-poll=ms] re-fetches itself while a run is active ----------------- */
  var pollTimer = null;
  function schedulePoll() {
    clearTimeout(pollTimer);
    var live = $("#live");
    var ms = live ? parseInt(live.dataset.poll, 10) : 0;
    if (!live || !ms) return;
    pollTimer = setTimeout(refreshLive, ms);
  }
  function refreshLive() {
    var live = $("#live");
    if (!live || document.hidden || (dialog && dialog.open)) { schedulePoll(); return; }
    fetch(live.dataset.pollUrl || location.href, { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
      .then(function (r) { return r.ok ? r.text() : Promise.reject(); })
      .then(function (html) {
        var doc = new DOMParser().parseFromString(html, "text/html");
        var fresh = $("#live", doc);
        // keep keyboard focus: skip the swap while focus is inside the list
        if (fresh && !live.contains(document.activeElement)) {
          live.innerHTML = fresh.innerHTML;
          live.dataset.poll = fresh.dataset.poll || "";
          var f = $("input[data-filter]");
          if (f) applyFilter(f);
          tickCountdowns();
        }
      })
      .catch(function () {})
      .then(schedulePoll);
  }
  schedulePoll();
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refreshLive(); });

  /* ---- table form: show merge keys only for Merge; mark wait time required when conditions is set ---- */
  var tf = $("[data-table-form]");
  if (tf) {
    var type = $("[name='update_type']", tf), keysWrap = $("[data-field='merge_keys']", tf);
    var cond = $("[name='conditions']", tf), waitWrap = $("[data-field='wait_hours']", tf);
    var wait = $("[name='wait_hours']", tf), keys = $("[name='merge_keys']", tf);
    var syncForm = function () {
      var merge = type && type.value === "merge";
      if (keysWrap) { keysWrap.hidden = !merge; if (keys) keys.required = merge; }
      var needs = cond && cond.value.trim() !== "";
      if (wait) wait.required = needs;
      if (waitWrap) {
        var label = $("label", waitWrap), star = $(".req", waitWrap);
        if (needs && !star && label) { star = document.createElement("span"); star.className = "req"; star.textContent = "*"; label.appendChild(star); }
        if (!needs && star) star.remove();
      }
    };
    [type, cond].forEach(function (el) { if (el) { el.addEventListener("input", syncForm); el.addEventListener("change", syncForm); } });
    syncForm();
  }

  /* ---- schedule form: show date for "once", weekdays for "weekly" ------------------------------------- */
  var kind = $("[data-kind-toggle]");
  if (kind) {
    var syncKind = function () {
      $$("[data-kind]").forEach(function (el) { el.hidden = el.dataset.kind !== kind.value; });
    };
    kind.addEventListener("change", syncKind);
    syncKind();
  }

  /* ---- table picker: System dropdown + Table dropdown -> removable chips (hidden inputs named "tables") ---- */
  var picker = $("[data-table-picker]");
  var pickerData = $("#picker-data");
  if (picker && pickerData) {
    var pd = JSON.parse(pickerData.textContent);
    var controls = $("[data-picker-controls]", picker);
    var sysSel = $("[data-picker-system]", picker), tblSel = $("[data-picker-table]", picker);
    var addBtn = $("[data-picker-add]", picker), chipBox = $("[data-picker-selected]", picker);
    var chosen = {}, byId = {};
    pd.systems.forEach(function (s) {
      s.tables.forEach(function (t) { byId[t.id] = { id: t.id, name: t.name, system: s.name }; });
    });
    pd.selected.forEach(function (id) { if (byId[id]) chosen[id] = byId[id]; });

    var currentSystem = function () {
      return pd.systems.filter(function (s) { return String(s.id) === sysSel.value; })[0];
    };
    var leftIn = function (s) { return s.tables.filter(function (t) { return !chosen[t.id]; }); };
    var option = function (value, label, disabled) {
      var o = document.createElement("option");
      o.value = value; o.textContent = label; o.disabled = !!disabled;
      return o;
    };
    var fillSystems = function () {
      var keep = sysSel.value;
      sysSel.textContent = "";
      pd.systems.forEach(function (s) {
        var left = leftIn(s).length;
        sysSel.appendChild(option(s.id, s.name + (left === 0 ? " (all added)" : "")));
      });
      if (keep) sysSel.value = keep;
    };
    var fillTables = function () {
      tblSel.textContent = "";
      var s = currentSystem();
      var left = s ? leftIn(s) : [];
      if (!left.length) { tblSel.appendChild(option("", "All tables added", true)); addBtn.disabled = true; return; }
      addBtn.disabled = false;
      tblSel.appendChild(option("", left.length > 1 ? "All tables in this system (" + left.length + ")" : "All tables in this system"));
      left.forEach(function (t) { tblSel.appendChild(option(t.id, t.name)); });
    };
    var renderChips = function () {
      chipBox.textContent = "";
      var ids = Object.keys(chosen).map(Number).sort(function (a, b) {
        var x = byId[a], y = byId[b];
        return (x.system + "\u0000" + x.name).localeCompare(y.system + "\u0000" + y.name);
      });
      if (!ids.length) {
        var none = document.createElement("p");
        none.className = "muted";
        none.textContent = "No tables added yet.";
        chipBox.appendChild(none);
        return;
      }
      ids.forEach(function (id) {
        var t = byId[id];
        var chip = document.createElement("span");
        chip.className = "chip removable";
        chip.appendChild(document.createTextNode(t.system + " / " + t.name));
        var remove = document.createElement("button");
        remove.type = "button";
        remove.setAttribute("aria-label", "Remove " + t.system + " / " + t.name);
        remove.appendChild(icon("x"));
        remove.addEventListener("click", function () { delete chosen[id]; refresh(); });
        var hidden = document.createElement("input");
        hidden.type = "hidden"; hidden.name = "tables"; hidden.value = id;
        chip.appendChild(remove); chip.appendChild(hidden);
        chipBox.appendChild(chip);
      });
    };
    var refresh = function (initial) {
      fillSystems();
      if (initial) {
        // open on a system that still has tables to add, not on an exhausted one
        var cur = currentSystem();
        if (cur && !leftIn(cur).length) {
          var next = pd.systems.filter(function (x) { return leftIn(x).length; })[0];
          if (next) sysSel.value = next.id;
        }
      }
      fillTables();
      renderChips();
    };

    if (pd.systems.length) {
      controls.hidden = false;
      sysSel.addEventListener("change", fillTables);
      addBtn.addEventListener("click", function () {
        var s = currentSystem();
        if (!s) return;
        var picked = tblSel.value;
        (picked === "" ? leftIn(s) : s.tables.filter(function (t) { return String(t.id) === picked; })).forEach(function (t) {
          chosen[t.id] = byId[t.id];
        });
        refresh();
        tblSel.focus();
      });
      refresh(true);
    } else {
      chipBox.innerHTML = "";
      var msg = document.createElement("p");
      msg.className = "muted";
      msg.textContent = "No tables yet — add some under Manage systems.";
      chipBox.appendChild(msg);
    }
  }

  /* ---- copy buttons -------------------------------------------------------------------------------------- */
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-copy]");
    if (!btn) return;
    var target = $(btn.dataset.copy);
    if (!target || !navigator.clipboard) return;
    navigator.clipboard.writeText(target.textContent).then(function () {
      var old = btn.textContent;
      btn.textContent = "Copied";
      setTimeout(function () { btn.textContent = old; }, 1400);
    });
  });
})();
