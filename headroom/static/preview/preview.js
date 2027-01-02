/* Headroom library UI: progressive enhancement only, no dependencies. */
(function () {
  "use strict";

  var STORE_KEY = "headroom.preview.v4";
  var PAGE_SIZE = 20;
  var GiB = Math.pow(1024, 3);
  var page = document.body.getAttribute("data-page");
  var params = new URLSearchParams(location.search);

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }
  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }
  function breakableName(value) {
    return escapeHtml(value).replace(/([/._-])/g, "$1<wbr>");
  }
  function svgEl(name, attrs, parent) {
    var e = document.createElementNS("http://www.w3.org/2000/svg", name);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(e);
    return e;
  }
  function icon(name, cls) {
    var svg = svgEl("svg", { "class": "icon " + (cls || ""), "aria-hidden": "true" });
    svgEl("use", { href: "#i-" + name }, svg);
    return svg;
  }
  function visibleDock() {
    var docks = $$(".dock").filter(function (dock) { return !dock.hidden; });
    return docks[0] || null;
  }
  function syncDockSpace() {
    var dock = visibleDock();
    if (!dock || window.innerWidth > 859) {
      document.body.style.removeProperty("--dock-space");
      document.body.classList.remove("has-dock");
      return;
    }
    var space = Math.ceil(window.innerHeight - dock.getBoundingClientRect().top + 16);
    document.body.style.setProperty("--dock-space", space + "px");
    document.body.classList.add("has-dock");
  }
  function keepClearOfDock(dock) {
    syncDockSpace();
    if (!dock || dock.hidden || window.innerWidth > 859) return;
    var settle = function () {
      syncDockSpace();
      if (dock.hidden) return;
      var rows = $$(".item.is-selected, .look-item:has([data-partial]:checked), .look-item:has([data-swap]:checked)");
      var limit = dock.getBoundingClientRect().top - 12;
      var target = null;
      rows.forEach(function (row) {
        var box = row.getBoundingClientRect();
        if (box.bottom > limit && box.top < window.innerHeight) target = row;
      });
      if (!target) return;
      var box = target.getBoundingClientRect();
      if (box.bottom > limit) window.scrollBy(0, box.bottom - limit);
    };
    requestAnimationFrame(settle);
    dock.addEventListener("animationend", settle, { once: true });
    window.setTimeout(settle, 360);
  }
  function plural(n, one, many) {
    var count = Number(n) || 0;
    return count.toLocaleString("en-NZ") + " " + (count === 1 ? one : many || one + "s");
  }
  function showname(name) {
    var text = String(name || "");
    return text.indexOf("@") >= 0 ? text.split("@")[0] : text;
  }
  function sum(list, key) { return list.reduce(function (a, x) { return a + x[key]; }, 0); }
  function readJson(id, dflt) {
    var node = document.getElementById(id);
    return node ? JSON.parse(node.textContent) : dflt;
  }
  function setText(sel, text) { $$(sel).forEach(function (e) { e.textContent = text; }); }
  function csrf() { return document.body.getAttribute("data-csrf") || ""; }
  function canDelete() { return document.body.getAttribute("data-can-delete") === "1"; }
  function setButtonBusy(btn, on, busyLabel) {
    if (!btn) return;
    if (on) {
      if (!btn.hasAttribute("data-idle-label")) {
        btn.setAttribute("data-idle-label", btn.textContent);
      }
      btn.disabled = true;
      btn.setAttribute("aria-busy", "true");
      btn.textContent = "";
      btn.appendChild(el("span", "spinner"));
      btn.appendChild(document.createTextNode(busyLabel || "Working…"));
    } else {
      btn.disabled = false;
      btn.removeAttribute("aria-busy");
      if (btn.hasAttribute("data-idle-label")) {
        btn.textContent = btn.getAttribute("data-idle-label");
        btn.removeAttribute("data-idle-label");
      }
    }
  }
  function postJson(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
      body: JSON.stringify(body || {})
    }).then(function (resp) {
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) {
          var fallback = resp.status === 504
            ? "The server took too long to respond. Refresh to check if the deletion finished."
            : "Request failed (HTTP " + resp.status + ")";
          var err = new Error(data.error || fallback);
          err.status = resp.status;
          throw err;
        }
        return data;
      });
    });
  }

  // Same rules as the `size` template filter.
  function fmtSize(b) {
    var n = Math.abs(Number(b) || 0);
    var sign = Number(b) < 0 ? "-" : "";
    if (!n) return "0\u00a0B";
    if (n < 1024) return sign + "< 0.1\u00a0MB";
    if (n < 1024 * 1024) return sign + Math.max(1, Math.round(n / 1024)) + "\u00a0KB";
    var mb = n / (1024 * 1024);
    if (mb < 1000) return sign + Math.round(mb) + "\u00a0MB";
    var gb = n / GiB;
    if (gb < 100) {
      var one = gb.toFixed(1);
      if (Number(one) < 100) return sign + one + "\u00a0GB";
    }
    if (gb < 1024) return sign + Math.round(gb) + "\u00a0GB";
    var tb = n / (1024 * GiB);
    if (tb < 1000) return sign + tb.toFixed(2) + "\u00a0TB";
    return sign + (tb / 1024).toFixed(2) + "\u00a0PB";
  }
  // "Season 1", "Seasons 1–3", "Seasons 1, 3 and 4".
  function seasonLabel(numbers) {
    var n = numbers.slice().sort(function (a, b) { return a - b; });
    var specials = n.length > 0 && n[0] <= 0;
    if (specials) n = n.filter(function (x) { return x > 0; });
    var runs = [];
    n.forEach(function (x) {
      var last = runs[runs.length - 1];
      if (last && x === last[1] + 1) last[1] = x; else runs.push([x, x]);
    });
    var parts = [];
    runs.forEach(function (r) {
      if (r[1] - r[0] >= 2) parts.push(r[0] + "–" + r[1]);
      else { parts.push(String(r[0])); if (r[1] !== r[0]) parts.push(String(r[1])); }
    });
    var text = parts.length > 1 ? parts.slice(0, -1).join(", ") + " and " + parts[parts.length - 1] : (parts[0] || "");
    var seasons = n.length ? (n.length === 1 ? "Season " : "Seasons ") + text : "";
    if (specials && seasons) return "Specials and " + seasons;
    if (specials) return "Specials";
    return seasons;
  }

  /* ---------- remembered choices ---------- */

  var isFixtureMode = document.body.getAttribute("data-source") === "fixture";
  var store = load();
  function load() {
    if (!isFixtureMode) return { kept: {}, removed: {} };
    try {
      var s = JSON.parse(localStorage.getItem(STORE_KEY));
      if (s && s.kept && s.removed) return s;
    } catch (e) { /* private mode or bad data: start fresh */ }
    return { kept: {}, removed: {} };
  }
  function save() {
    if (!isFixtureMode) return;
    try { localStorage.setItem(STORE_KEY, JSON.stringify(store)); } catch (e) { /* not persisted */ }
  }
  function keepId(e) { return e.show_id || e.id; }
  function isKept(e) {
    if (isFixtureMode) {
      var id = keepId(e);
      if (id in store.kept) return store.kept[id];
      if (e.id in store.kept) return store.kept[e.id];
    }
    return !!e.kept;
  }
  function removedBytes(kind) {
    if (!isFixtureMode) return 0;
    return Object.keys(store.removed).reduce(function (a, id) {
      var it = store.removed[id];
      return a + (!kind || it.kind === kind ? it.bytes : 0);
    }, 0);
  }

  /* ---------- tooltips ---------- */

  var tipCount = 0;

  // The bubble is only visual. Screen readers get the same text as each trigger's description.
  function setTip(node, text) {
    node.setAttribute("data-tip", text);
    if (!node.matches("a, button, summary, input, [tabindex]")) return;
    var id = node.getAttribute("aria-describedby");
    var desc = id && document.getElementById(id);
    if (!desc) {
      var host = node.closest("dialog") || document.body;
      var store = $(":scope > [data-tip-text]", host);
      if (!store) {
        store = el("div");
        store.setAttribute("data-tip-text", "");
        store.hidden = true;
        host.appendChild(store);
      }
      desc = el("span");
      desc.id = "tip-" + (++tipCount);
      store.appendChild(desc);
      node.setAttribute("aria-describedby", desc.id);
    }
    desc.textContent = text;
  }

  var hideTip = function () {};

  function initTips() {
    var bubble = el("div", "bubble");
    bubble.setAttribute("aria-hidden", "true");
    bubble.hidden = true;
    var layered = typeof bubble.showPopover === "function";
    if (layered) bubble.setAttribute("popover", "manual");

    var current = null, pinned = false, held = false, showTimer, hideTimer, holdTimer, start;

    function place() {
      var r = current.getBoundingClientRect();
      var w = bubble.offsetWidth, h = bubble.offsetHeight;
      var x = Math.max(8, Math.min(r.left + r.width / 2 - w / 2, document.documentElement.clientWidth - w - 8));
      var y = r.top - h - 8;
      if (y < 8) y = Math.min(r.bottom + 8, window.innerHeight - h - 8);
      bubble.style.left = x + "px";
      bubble.style.top = y + "px";
    }
    function show(trigger) {
      clearTimeout(hideTimer);
      var text = trigger.getAttribute("data-tip");
      if (!text) return;
      hide();
      current = trigger;
      // Anything outside an open modal dialog is inert, so the bubble moves in with its trigger.
      var host = trigger.closest("dialog") || document.body;
      if (bubble.parentNode !== host) host.appendChild(bubble);
      bubble.textContent = text;
      bubble.hidden = false;
      if (layered) bubble.showPopover();
      place();
    }
    function hide() {
      clearTimeout(showTimer);
      if (!current) return;
      current = null;
      pinned = false;
      if (layered && bubble.matches(":popover-open")) bubble.hidePopover();
      bubble.hidden = true;
    }
    hideTip = hide;

    function trigger(node) { return node && node.closest ? node.closest("[data-tip]") : null; }
    function hasOwnAction(node) {
      if (node.matches("a, button[data-keep], button[data-unkeep], button[data-refresh]")) return true;
      return node.matches("button:not(.tip-btn)");
    }

    document.addEventListener("pointerover", function (ev) {
      if (ev.pointerType !== "mouse") return;
      if (bubble.contains(ev.target)) { clearTimeout(hideTimer); return; }
      var t = trigger(ev.target);
      if (!t) return;
      clearTimeout(hideTimer);
      if (t === current) return;
      clearTimeout(showTimer);
      showTimer = setTimeout(function () { show(t); }, 150);
    });
    document.addEventListener("pointerout", function (ev) {
      if (ev.pointerType !== "mouse") return;
      var from = bubble.contains(ev.target) ? bubble : trigger(ev.target);
      var to = ev.relatedTarget;
      if (!from || (to && (from.contains(to) || bubble.contains(to) || (current && current.contains(to))))) return;
      clearTimeout(showTimer);
      if (!pinned) hideTimer = setTimeout(hide, 180);
    });
    document.addEventListener("focusin", function (ev) {
      var t = trigger(ev.target);
      if (t && ev.target.matches(":focus-visible")) show(t);
    });
    document.addEventListener("focusout", function (ev) {
      if (current && current === trigger(ev.target) && !pinned) hide();
    });

    // Touch: a tap opens the bubble, except on controls that do something else, which use a long press.
    document.addEventListener("pointerdown", function (ev) {
      var t = trigger(ev.target);
      held = false;
      if (current && t !== current && !bubble.contains(ev.target)) hide();
      if (ev.pointerType !== "mouse" && t && hasOwnAction(t)) {
        start = { x: ev.clientX, y: ev.clientY };
        holdTimer = setTimeout(function () { held = true; show(t); pinned = true; }, 450);
      }
    });
    ["pointerup", "pointercancel"].forEach(function (name) {
      document.addEventListener(name, function () { clearTimeout(holdTimer); });
    });
    document.addEventListener("pointermove", function (ev) {
      if (start && Math.abs(ev.clientX - start.x) + Math.abs(ev.clientY - start.y) > 10) clearTimeout(holdTimer);
    });
    document.addEventListener("contextmenu", function (ev) {
      if (held && trigger(ev.target)) ev.preventDefault();
    });
    document.addEventListener("click", function (ev) {
      if (held) {
        held = false;
        ev.preventDefault();
        ev.stopPropagation();
        return;
      }
      var t = trigger(ev.target);
      if (!t || hasOwnAction(t)) return;
      ev.preventDefault();
      ev.stopPropagation();
      if (current === t && pinned) { hide(); return; }
      if (current !== t) show(t);
      pinned = true;
    }, true);
    window.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape" || !current) return;
      hide();
      ev.preventDefault();
      ev.stopImmediatePropagation();
    }, true);
    function follow() {
      if (!current) return;
      var r = current.getBoundingClientRect();
      if (r.bottom < 0 || r.top > window.innerHeight) hide(); else place();
    }
    document.addEventListener("scroll", follow, { capture: true, passive: true });
    window.addEventListener("resize", follow);

    $$("[data-tip]").forEach(function (node) { setTip(node, node.getAttribute("data-tip")); });
  }

  /* ---------- shell ---------- */

  var toast = $("[data-toast]"), toastTimer;
  function showToast(text) {
    toast.textContent = text;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toast.hidden = true; }, 4000);
  }
  function showKeepToast(row, kept) {
    toast.textContent = kept ? "“" + row.e.title + "” will be kept." : row.e.title + " is back on the list.";
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toast.hidden = true; }, 6000);
  }


  function initNavigationFeedback() {
    var bar = $("[data-nav-progress]");
    var timer = null;
    var prevCurrent = null;
    var prevSection = null;
    var activeController = null;
    var navSeq = 0;
    var lastUrlKey = location.pathname + location.search;

    function appRoot() {
      return (document.body.getAttribute("data-sw-scope") || "/").replace(/\/$/, "");
    }
    function relPath(url) {
      var root = appRoot();
      var p = url.pathname;
      if (root && p.indexOf(root) === 0) p = p.slice(root.length);
      return p || "/";
    }
    function canSoftNavigate(url) {
      if (!window.fetch || !window.DOMParser || !window.history || !window.history.pushState) return false;
      if (url.origin !== location.origin) return false;
      var p = relPath(url);
      if (/^\/(api|art|static|avatar|login|logout|export)(\/|$)/.test(p)) return false;
      if (p === "/manifest.webmanifest" || p === "/sw.js") return false;
      if (url.searchParams.get("_full") === "1") return false;
      return true;
    }
    function targetNavLink(url) {
      var p = relPath(url);
      var key = "/";
      if (p === "/" || p === "") key = "/";
      else if (p.indexOf("/reclaim") === 0 || p.indexOf("/oversized") === 0) key = "/reclaim";
      else if (p.indexOf("/fixes") === 0) key = "/fixes";
      else if (p.indexOf("/activity") === 0) key = "/activity";
      else if (p.indexOf("/storage") === 0) key = window.matchMedia && window.matchMedia("(max-width: 859px)").matches ? "/settings" : "/storage";
      else if (p.indexOf("/settings") === 0 || p.indexOf("/more") === 0) key = "/settings";
      var root = appRoot();
      var links = $$(".nav-list a[href]");
      for (var i = 0; i < links.length; i++) {
        var lp = relPath(new URL(links[i].href, location.href));
        if (lp === key) return links[i];
      }
      return links.filter(function (el) {
        return el.getAttribute("href") === (root + key);
      })[0] || null;
    }
    function setOptimisticNav(link) {
      if (!prevCurrent && !prevSection) {
        prevCurrent = $(".nav-list a[aria-current='page']");
        prevSection = $(".nav-list a.is-section-active");
      }
      $$(".nav-list a[aria-current]").forEach(function (el) { el.removeAttribute("aria-current"); });
      $$(".nav-list a.is-section-active").forEach(function (el) { el.classList.remove("is-section-active"); });
      if (link) {
        link.setAttribute("aria-current", "page");
        link.classList.add("is-section-active");
      }
    }
    function restoreNav() {
      if (prevCurrent || prevSection) {
        $$(".nav-list a[aria-current]").forEach(function (el) { el.removeAttribute("aria-current"); });
        $$(".nav-list a.is-section-active").forEach(function (el) { el.classList.remove("is-section-active"); });
        if (prevCurrent) prevCurrent.setAttribute("aria-current", "page");
        if (prevSection) prevSection.classList.add("is-section-active");
        prevCurrent = null;
        prevSection = null;
      }
    }
    function showBar(url) {
      if (!bar) return;
      bar.hidden = false;
      bar.classList.remove("is-done");
      document.documentElement.classList.add("is-navigating");
      var sk = $("[data-skeleton]");
      if (sk) {
        if (url) {
          var path = relPath(url);
          var charts = path === "/" || path === "/storage";
          $$("[data-sk-charts]", sk).forEach(function (node) { node.hidden = !charts; });
        }
        sk.hidden = false;
      }
      clearTimeout(timer);
      timer = setTimeout(hideBar, 60000);
    }
    function hideBar() {
      clearTimeout(timer);
      if (activeController) {
        activeController.abort();
        activeController = null;
      }
      if (!bar) return;
      bar.hidden = true;
      document.documentElement.classList.remove("is-navigating");
      var sk = $("[data-skeleton]");
      if (sk) sk.hidden = true;
      restoreNav();
      $$("a.is-pressed").forEach(function (a) { a.classList.remove("is-pressed"); });
    }
    function softNavigate(targetHref, push) {
      var seq = ++navSeq;
      if (activeController) activeController.abort();
      var controller = window.AbortController ? new AbortController() : null;
      activeController = controller;
      var targetUrl;
      try { targetUrl = new URL(targetHref, location.href); } catch (err) { location.assign(targetHref); return; }
      fetch(targetUrl.href, {
        credentials: "same-origin",
        headers: { "X-Headroom-Page": "1", "Accept": "text/html" },
        signal: controller ? controller.signal : undefined
      }).then(function (response) {
        if (seq !== navSeq) return null;
        if (response.redirected) {
          var rUrl = new URL(response.url, location.href);
          if (!canSoftNavigate(rUrl)) {
            location.replace(response.url);
            return null;
          }
          targetUrl = rUrl;
        }
        if (response.status === 401 || response.status === 403) {
          location.reload();
          return null;
        }
        if (!response.ok) {
          location.assign(targetUrl.href);
          return null;
        }
        return response.text();
      }).then(function (html) {
        if (html === null || seq !== navSeq) return;
        var parsed = new DOMParser().parseFromString(html, "text/html");
        var external = Array.prototype.slice.call(parsed.querySelectorAll("script[src]"));
        var links = Array.prototype.slice.call(parsed.querySelectorAll('link[rel="stylesheet"]'));
        var waits = links.map(function (link) {
          return fetch(link.getAttribute("href"), { credentials: "same-origin" }).then(function () { return null; }).catch(function () { return null; });
        }).concat(external.map(function (script) {
          return fetch(script.getAttribute("src"), { credentials: "same-origin" }).then(function (r) {
            if (!r.ok) throw new Error("Couldn’t load the page script.");
            return r.text();
          });
        }));
        return Promise.all(waits).then(function (results) {
          if (seq !== navSeq) return;
          external.forEach(function (script, index) {
            var code = results[links.length + index];
            script.removeAttribute("src");
            script.removeAttribute("defer");
            script.removeAttribute("async");
            script.textContent = code.replace(/<\/script/gi, "<\\/script");
          });
          swapPollStopped = true;
          clearTimeout(swapPollTimer);
          clearTimeout(activityPollTimer);
          activeController = null;
          prevCurrent = null;
          prevSection = null;
          if (push && (targetUrl.pathname + targetUrl.search + targetUrl.hash) !== (location.pathname + location.search + location.hash)) {
            history.pushState(null, "", targetUrl.href);
          }
          lastUrlKey = location.pathname + location.search;
          document.open();
          document.write("<!doctype html>" + parsed.documentElement.outerHTML);
          document.close();
          if (location.hash) {
            try {
              var target = document.getElementById(decodeURIComponent(location.hash.slice(1)));
              if (target) target.scrollIntoView();
            } catch (err) {}
          } else {
            window.scrollTo(0, 0);
          }
        });
      }).catch(function (err) {
        if (seq !== navSeq || (err && err.name === "AbortError")) return;
        location.assign(targetHref);
      });
    }
    document.addEventListener("click", function (ev) {
      if (ev.defaultPrevented || ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) return;
      var a = ev.target.closest && ev.target.closest("a[href]");
      if (!a || a.target === "_blank" || a.hasAttribute("download")) return;
      var url;
      try { url = new URL(a.href, location.href); } catch (err) { return; }
      if (url.origin !== location.origin) return;
      if (a.hasAttribute("data-no-progress")) return;
      if (/\/(api|art|static|avatar)\//.test(url.pathname)) return;
      if (url.pathname === location.pathname && url.search === location.search) return;
      a.classList.add("is-pressed");
      if (a.closest && a.closest(".nav-list")) {
        setOptimisticNav(a);
      } else {
        setOptimisticNav(targetNavLink(url));
      }
      if (canSoftNavigate(url)) {
        ev.preventDefault();
        showBar(url);
        softNavigate(url.href, true);
        return;
      }
      showBar(url);
    }, false);
    window.addEventListener("popstate", function () {
      var nextKey = location.pathname + location.search;
      if (nextKey === lastUrlKey) return;
      lastUrlKey = nextKey;
      var url;
      try { url = new URL(location.href); } catch (err) { return; }
      if (!canSoftNavigate(url)) {
        location.reload();
        return;
      }
      setOptimisticNav(targetNavLink(url));
      showBar(url);
      softNavigate(location.href, false);
    });
    window.addEventListener("pageshow", hideBar);
    document.addEventListener("submit", function (ev) {
      if (!ev.defaultPrevented && ev.target.tagName === "FORM") showBar(null);
    });
  }
  function initKeyUsersSummary() {
    var box = $("[data-key-users-disclose]");
    var summary = $("[data-key-users-summary]");
    if (!box || !summary) return;
    function update() {
      var names = $$('input[name="key_user"]:checked', box)
        .map(function (el) { return el.value; })
        .sort(function (a, b) { return a.localeCompare(b); });
      summary.textContent = names.length ? names.join(", ") : "None selected";
    }
    box.addEventListener("change", function (ev) {
      if (ev.target && ev.target.name === "key_user") update();
    });
  }
  function initShell() {
    initNavigationFeedback();
    initKeyUsersSummary();
    initTips();
    var title = $(".page-head h1"), bar = $("[data-topbar]"), barTitle = $("[data-topbar-title]");
    if (title && bar && barTitle && "IntersectionObserver" in window) {
      barTitle.textContent = title.textContent;
      var barOffset = Math.round(bar.getBoundingClientRect().height) || 48;
      new IntersectionObserver(function (entries) {
        bar.classList.toggle("is-on", !entries[0].isIntersecting && entries[0].boundingClientRect.top < barOffset);
      }, { rootMargin: "-" + barOffset + "px 0px 0px 0px" }).observe(title);
    }
    if ("serviceWorker" in navigator) {
      var sw = document.body.getAttribute("data-sw");
      var scope = document.body.getAttribute("data-sw-scope") || "/";
      if (sw) navigator.serviceWorker.register(sw, { scope: scope, updateViaCache: "none" }).then(function (reg) {
        reg.update().catch(function () {});
        document.addEventListener("visibilitychange", function () {
          if (document.visibilityState === "visible") reg.update().catch(function () {});
        });
      }).catch(function () {});
    }

    // Broken art falls back to the icon underneath.
    document.addEventListener("error", function (ev) {
      if (ev.target.tagName === "IMG" && ev.target.closest(".poster")) ev.target.remove();
    }, true);
    $$(".poster img").forEach(function (img) { if (img.complete && !img.naturalWidth) img.remove(); });

    function closeMenus(except) {
      $$("[data-menu][open]").forEach(function (m) { if (m !== except) m.open = false; });
    }
    document.addEventListener("toggle", function (ev) {
      var menu = ev.target;
      if (!menu.matches || !menu.matches("[data-menu]") || !menu.open) return;
      closeMenus(menu);
      menu.classList.remove("opens-up");
      var panel = $(".menu-panel", menu);
      if (panel.getBoundingClientRect().bottom > window.innerHeight - 90) menu.classList.add("opens-up");
    }, true);
    document.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") return;
      var open = $("[data-menu][open]");
      if (open) { open.open = false; $("summary", open).focus(); }
    });

    document.addEventListener("pointerover", function (ev) {
      var row = ev.target.closest && ev.target.closest(".item-main[aria-controls]");
      if (!row) return;
      var list = row.closest("[data-history-url]");
      var item = row.closest(".item");
      if (!list || !item) return;
      prefetchHistory(item.getAttribute("data-id"), list.getAttribute("data-history-url"));
    });

    document.addEventListener("click", function (ev) {
      if (!ev.target.closest("[data-menu]")) closeMenus();

      var link = ev.target.closest("a[data-ext]");
      if (link && /\.example$/.test(link.hostname)) {
        ev.preventDefault();
        showToast("Sample link: " + link.href);
        return;
      }
      var row = ev.target.closest(".item-main[aria-controls]");
      if (row) {
        if (ev.target.closest(".tip-btn")) return;
        var open = row.getAttribute("aria-expanded") === "true";
        row.setAttribute("aria-expanded", String(!open));
        var detail = document.getElementById(row.getAttribute("aria-controls"));
        detail.hidden = open;
        if (!open && detail.getAttribute("data-detail-url")) {
          if (detail.dataset.ready !== "1") {
            detail.innerHTML = '<div class="row-spinner" role="status"><span class="spinner" aria-hidden="true"></span><span class="sr-only">Loading details</span></div>';
          }
          ensureDetail(detail).then(function () {
            loadItemHistory(detail);
            detail.scrollIntoView({ block: "nearest", behavior: "smooth" });
          });
        } else if (!open) {
          loadItemHistory(detail);
          detail.scrollIntoView({ block: "nearest", behavior: "smooth" });
        }
        return;
      }
      var preset = ev.target.closest("[data-preset]");
      if (preset) {
        var form = preset.closest("form");
        form.elements.target.value = preset.getAttribute("data-preset");
        $$("[data-preset]", form).forEach(function (btn) {
          btn.classList.toggle("is-on", btn === preset);
          btn.setAttribute("aria-pressed", btn === preset ? "true" : "false");
        });
        if (page === "reclaim") form.requestSubmit();
        else form.elements.target.dispatchEvent(new Event("input", { bubbles: true }));
        return;
      }
      var fileBtn = ev.target.closest("[data-file-sheet]");
      if (fileBtn) {
        var menu = fileBtn.closest("[data-menu]");
        if (menu) menu.open = false;
        openFileSheet(fileBtn);
        return;
      }
      if (ev.target.closest("[data-file-close]")) {
        var fileDialog = $("[data-file-dialog]");
        if (fileDialog && fileDialog.close) fileDialog.close();
        return;
      }
      var copy = ev.target.closest("[data-copy]");
      if (copy) {
        var path = copy.getAttribute("data-copy") || "";
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(path).then(function () {
            showToast("Path copied");
          }).catch(function () {
            showToast("Couldn’t copy path");
          });
        } else {
          showToast("Couldn’t copy path");
        }
        return;
      }
      if (ev.target.closest("[data-reset-preview]")) {
        try { localStorage.removeItem(STORE_KEY); } catch (e) { /* nothing stored */ }
        location.href = location.pathname;
      }
    });
  }

  function ensureDetail(detail) {
    if (!detail || !detail.dataset.detailUrl || detail.dataset.ready === "1") {
      return Promise.resolve();
    }
    if (detail._loading) return detail._loading;
    detail._loading = fetch(detail.dataset.detailUrl, {
      credentials: "same-origin",
      headers: { "Accept": "text/html" }
    }).then(function (resp) {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.text();
    }).then(function (html) {
      detail.innerHTML = html;
      detail.dataset.ready = "1";
      var li = detail.closest(".item");
      if (li && window.headroomPaint) window.headroomPaint(li.getAttribute("data-id"));
    }).catch(function () {
      detail._loading = null;
      detail.innerHTML = '<p class="card-sub">Couldn’t load details. Tap the row to try again.</p>';
    });
    return detail._loading;
  }

  var historyCache = {};

  function historyUrl(box) {
    return box.dataset.url + "?id=" + encodeURIComponent(box.dataset.id);
  }

  function prefetchHistory(id, url) {
    if (!id || !url || historyCache[id]) return;
    historyCache[id] = fetch(url + "?id=" + encodeURIComponent(id), {
      headers: { "Accept": "application/json" },
      credentials: "same-origin"
    }).then(function (resp) {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    }).catch(function () {
      delete historyCache[id];
      return null;
    });
  }

  function loadItemHistory(detail) {
    var box = detail && $("[data-item-history]", detail);
    if (!box || box.dataset.pending !== "1" || box.dataset.loaded === "1") return;
    box.dataset.loaded = "1";
    var pending = historyCache[box.dataset.id] || fetch(historyUrl(box), {
      headers: { "Accept": "application/json" },
      credentials: "same-origin"
    }).then(function (resp) {
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      return resp.json();
    });
    pending.then(function (data) {
      if (!data) throw new Error("history");
      var watchers = data.watchers || [];
      if (!watchers.length) {
        var item = box.closest(".item");
        var watched = item && item.getAttribute("data-last");
        box.innerHTML = watched
          ? '<p class="card-sub">Unknown user · Watched · last ' + escapeHtml(dayLabel(watched)) + "</p>"
          : '<p class="card-sub">No one in the household has played this.</p>';
        box.dataset.pending = "0";
        return;
      }
      var html = '<ul class="watchers">';
      watchers.forEach(function (w) {
        var rows = w.history || [];
        var episode = rows.some(function (h) { return h.episode; });
        var plays = Number(w.count || 0);
        var when = plays ? (plays + (plays === 1 ? " play" : " plays")) : escapeHtml(w.progress || "Watched");
        if (w.last_watched_ts) when += " · last " + escapeHtml(dayLabel(w.last_watched_ts));
        var singleDated = rows.length === 1 && !!w.last_watched_ts;
        var note = w.before_history
          ? " <button type=\"button\" class=\"tip-btn history-note\" data-tip=\"" + escapeHtml(w.history_note || "From Plex: the last time this person watched it, before detailed history began") + "\" aria-label=\"About this watch\">" +
            "<svg class=\"icon\" aria-hidden=\"true\" focusable=\"false\"><use href=\"#i-info\"/></svg></button>"
          : "";
        var face = w.avatar
          ? "<img src=\"" + escapeHtml(w.avatar) + "\" alt=\"\">"
          : escapeHtml((w.name || "?").slice(0, 1).toUpperCase());
        html += "<li><details class=\"watcher\"><summary><span class=\"avatar\" style=\"--hue:" +
          escapeHtml(String(w.hue || 0)) + "\" aria-hidden=\"true\">" + face +
          "</span><span class=\"watcher-name\">" + escapeHtml(w.name) + note +
          "</span><span class=\"watcher-when\">" + when +
          "</span></summary><div class=\"history\"><ul class=\"history-plays\">";
        rows.forEach(function (h) {
          html += "<li>" + (singleDated ? "" : "<span>" + escapeHtml(dayLabel(h.ts)) + "</span>") +
            (episode ? "<span>" + escapeHtml(h.episode || "") + "</span>" : "") +
            "<span>" + escapeHtml(h.label || (h.complete ? "Watched" : (h.percent ? "Stopped at " + h.percent + "%" : "Started"))) + "</span></li>";
        });
        html += "</ul></div></details></li>";
      });
      html += "</ul>";
      box.innerHTML = html;
      box.dataset.pending = "0";
    }).catch(function () {
      box.dataset.loaded = "0";
      box.innerHTML = '<p class="card-sub">Couldn’t load watch history.</p>';
    });
  }

  function agoLabel(ts) {
    if (!ts) return "";
    var days = Math.max(0, Math.floor((Date.now() / 1000 - Number(ts)) / 86400));
    if (days <= 0) return "today";
    if (days === 1) return "yesterday";
    if (days < 7) return days + " days ago";
    if (days < 60) {
      var weeks = Math.max(1, Math.floor(days / 7));
      return weeks === 1 ? "1 week ago" : weeks + " weeks ago";
    }
    var months = Math.max(1, Math.round(days / 30.44));
    if (months < 24) return months === 1 ? "1 month ago" : months + " months ago";
    var years = Math.floor(months / 12);
    return years === 1 ? "1 year ago" : years + " years ago";
  }

  function dayLabel(ts) {
    if (!ts) return "–";
    var d = new Date(Number(ts) * 1000);
    var months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    return d.getUTCDate() + " " + months[d.getUTCMonth()] + " " + d.getUTCFullYear();
  }

  function escapeHtml(value) {
    return String(value || "").replace(/[&<>"']/g, function (ch) {
      return ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[ch];
    });
  }

  /* ---------- what an entry can delete ---------- */

  function seasonsLeft(e) { return (e.seasons || []).filter(function (s) { return !store.removed[s.id]; }); }
  function gone(e) {
    if (store.removed[e.id]) return true;
    if (e.kind === "movie") return false;
    // A protected show with no Sonarr files is still on the page.
    if (!(e.seasons || []).length) return false;
    return !seasonsLeft(e).length;
  }
  function defaultSeasons(e) { return seasonsLeft(e).filter(function (s) { return s["default"]; }); }
  function isRanked(e) {
    return e.status === "ranked" && !gone(e) && (e.kind === "movie" || e.kind === "season" || !!defaultSeasons(e).length);
  }
  // The server ranks the untouched library, so tell it what has been kept or deleted here.
  function planUrl(base, gb, entries) {
    var ids = function (test) {
      return encodeURIComponent(entries.filter(test).map(function (e) { return e.id; }).join(","));
    };
    return base + "?target_gb=" + encodeURIComponent(gb) + "&keep=" + ids(isKept) + "&exclude=" + ids(function (e) {
      return gone(e) || (e.kind === "show" && seasonsLeft(e).length < e.seasons.length);
    });
  }
  function fetchJson(url) {
    return fetch(url, { credentials: "same-origin" }).then(function (res) {
      if (!res.ok) throw new Error("HTTP " + res.status);
      return res.json();
    });
  }

  /* ---------- reclaim ---------- */

  function iconUse(name) {
    return '<svg class="icon" aria-hidden="true" focusable="false"><use href="#i-' + name + '"/></svg>';
  }

  function buildReclaimRow(e, detailBase) {
    var li = document.createElement("li");
    li.className = "item";
    li.setAttribute("data-id", e.id);
    li.setAttribute("data-quality", e.quality || "");
    li.setAttribute("data-codec", e.codec || "");
    li.setAttribute("data-added", e.added_ts ? dayLabel(e.added_ts) : "");
    li.setAttribute("data-manager", e.manager || "");
    li.setAttribute("data-path", e.path || "");
    li.setAttribute("data-year", e.year || "");
    if (e.last_watched_ts) li.setAttribute("data-last", e.last_watched_ts);
    var kind = e.kind === "movie" ? "Movie" : "TV Show";
    var status = (e.kind === "show" || e.kind === "season") && e.show_status
      ? '<span class="show-status tip-btn" data-tip="' + (e.show_status === "continuing" ? "Continuing" : "Ended") +
        '" aria-label="' + (e.show_status === "continuing" ? "Continuing" : "Ended") + '">' +
        iconUse(e.show_status === "continuing" ? "continuing" : "ended") + "</span>"
      : "";
    var meta = '<span class="type-icon" title="' + kind + '">' + iconUse(e.kind === "movie" ? "movie" : "season") +
      '<span class="sr-only">' + kind + "</span></span>" + status +
          (e.kind === "season" && e.air_label ? " " + escapeHtml(e.air_label) : "") +
          (e.kind === "show" && e.reclaim_label ? " " + escapeHtml(e.reclaim_label) : "");
    var watch = e.never ? "Never watched" : (e.last_watched_ts ? "Last watched · " + agoLabel(e.last_watched_ts) : "Watched");
    var tip = escapeHtml(e.status_tip || "");
    if (e.notes && e.notes.length) tip += "&#10;" + e.notes.map(escapeHtml).join("&#10;");
    var links = (e.links || []).map(function (link) {
      return '<a href="' + escapeHtml(link.url) + '" target="_blank" rel="noopener noreferrer" data-ext>' +
        escapeHtml(link.label) + iconUse("open") + "</a>";
    }).join("");
    var poster = '<span class="poster poster-' + (e.kind === "movie" ? "movie" : "show") + '" aria-hidden="true">' +
      iconUse(e.kind === "movie" ? "movie" : "season") +
      (e.poster_url ? '<img src="' + escapeHtml(e.poster_url) + '" alt="" loading="lazy" width="40" height="60">' : "") +
      "</span>";
    var size = e.size_label && !(e.reclaim_bytes || e.bytes) ? e.size_label : fmtSize(e.reclaim_bytes || e.bytes);
    var note = e.status === "ranked" ? "Deletability " + Number(e.index || 0).toLocaleString()
      : (e.status === "new" ? "protected" : "not ranked");
    li.innerHTML =
      '<div class="item-row">' +
        '<label class="check"><input type="checkbox" data-select><span class="sr-only">Select ' + escapeHtml(e.title) + "</span></label>" +
        '<button type="button" class="item-main" aria-expanded="false" aria-controls="detail-' + escapeHtml(e.id) + '">' +
          '<span class="row-chevron-wrap">' + iconUse("chevron").replace('class="icon"', 'class="icon row-chevron"') + "</span>" +
          '<span class="art">' + poster + "</span>" +
          '<span class="item-text"><span class="item-title">' + escapeHtml(e.title) + "</span>" +
          '<span class="item-meta">' + meta + "</span>" +
          '<span class="watch-line">' + escapeHtml(watch) + "</span>" +
          '<span class="watch-line added-line">Added ' + escapeHtml(agoLabel(e.added_ts)) + "</span></span>" +
        "</button>" +
        '<span class="item-trail">' +
          '<button type="button" class="tip-btn item-size" data-score data-tip="' + tip + '">' +
            '<span data-size>' + escapeHtml(size) + '</span><small data-size-note>' + escapeHtml(note) + "</small></button>" +
          '<span class="item-actions">' +
            '<button type="button" class="keep tip-btn" data-keep data-keep-id="' + escapeHtml(keepId(e)) + '" data-tip="Keep" aria-pressed="' + (e.kept ? "true" : "false") +
              '" aria-label="Keep ' + escapeHtml(e.title) + '"><span class="keep-off">' + iconUse("shield") +
              '</span><span class="keep-on">' + iconUse("shield-on") + "</span></button>" +
            '<details class="menu row-menu" data-menu><summary class="icon-btn" aria-label="More for ' + escapeHtml(e.title) + '">' +
              iconUse("more") + '</summary><div class="menu-panel"><button type="button" class="menu-item" data-file-sheet>File details</button>' +
              links + "</div></details>" +
          "</span>" +
        "</span>" +
      "</div>" +
      '<div class="item-detail" id="detail-' + escapeHtml(e.id) + '" hidden data-detail-url="' +
        escapeHtml(detailBase) + "?id=" + encodeURIComponent(e.id) + '"></div>';
    return li;
  }

  function initSelectAll() {
    var partialAll = $("[data-select-all-partials]");
    if (partialAll) partialAll.addEventListener("change", function () {
      var boxes = $$("[data-partial]");
      boxes.forEach(function (input) { input.checked = partialAll.checked; });
      if (boxes.length) boxes[boxes.length - 1].dispatchEvent(new Event("change", { bubbles: true }));
    });
    var swapAll = $("[data-select-all-swaps]");
    if (swapAll) swapAll.addEventListener("change", function () {
      var boxes = $$("[data-swap]").filter(function (input) { return !input.disabled; });
      boxes.forEach(function (input) { input.checked = swapAll.checked; });
      if (boxes.length) boxes[boxes.length - 1].dispatchEvent(new Event("change", { bubbles: true }));
    });
  }

  function openFileSheet(source) {
    var dialog = $("[data-file-dialog]");
    if (!dialog) return;
    var host = source.closest(".item, .look-item, .big-item") || source;
    var text = source.getAttribute("data-file-text") || "";
    var body = $("[data-file-body]", dialog);
    if (text) {
      body.innerHTML = "<p class=\"file-path\">" + escapeHtml(text) + "</p>";
    } else {
      var rows = [
        ["Year", host.getAttribute("data-year")],
        ["Quality", host.getAttribute("data-quality")],
        ["Format", host.getAttribute("data-codec")],
        ["Added", host.getAttribute("data-added")],
        ["Managed by", host.getAttribute("data-manager")],
        ["Location", host.getAttribute("data-path")]
      ].filter(function (row) { return row[1]; });
      body.innerHTML = '<dl class="file-sheet-list">' + rows.map(function (row) {
        return "<div><dt>" + escapeHtml(row[0]) + "</dt><dd>" + escapeHtml(row[1]) + "</dd></div>";
      }).join("") + "</dl>";
      if (host.getAttribute("data-path")) {
        body.innerHTML += '<button type="button" class="btn btn-small" data-copy="' +
          escapeHtml(host.getAttribute("data-path")) + '">Copy path</button>';
      }
    }
    if (dialog.showModal) dialog.showModal();
    else dialog.setAttribute("open", "");
  }

  function initReclaim() {
    var list = $("[data-items]");
    if (!list) return;

    var entries = readJson("entries-data", []);
    var lists = { "": list, unranked: $("[data-unranked-list]"), kept: $("[data-kept-list]") };
    var filters = $("[data-filters]"), dock = $("[data-dock]"), sheet = $("[data-sheet]");
    var targetForm = $("[data-target-form]"), targetResult = $("[data-target-result]");
    var selectAll = $("[data-select-all]"), more = $("[data-more]");
    var failNext = params.get("fail") === "1";
    var now = +list.getAttribute("data-now");
    var total = +list.getAttribute("data-total");
    var used = +list.getAttribute("data-used") - removedBytes();
    var selected = {}, chosen = {}, preset = {}, visible = [], limit = PAGE_SIZE, busy = false, shownAt = 0;

    var rows = entries.map(function (e, order) {
      var li = $('.item[data-id="' + e.id + '"]');
      if (!li) {
        li = buildReclaimRow(e, list.getAttribute("data-detail-base") || "");
        list.appendChild(li);
      }
      $$("[data-season]", li).forEach(function (s) { if (store.removed[s.getAttribute("data-season")]) s.remove(); });
      var score = $("[data-score]", li);
      return { e: e, id: e.id, li: li, order: order, check: $("[data-select]", li), keep: $("[data-keep]", li),
        score: score, tip: score ? score.getAttribute("data-tip") : "" };
    });
    var byId = {};
    rows.forEach(function (r) { byId[r.id] = r; });
    window.headroomPaint = function (id) {
      var row = byId[id];
      if (!row) return;
      $$("[data-season]", row.li).forEach(function (s) {
        if (store.removed[s.getAttribute("data-season")]) s.remove();
      });
      paintRow(row);
    };

    function picks(e) {
      if (chosen[e.id]) return chosen[e.id];
      var set = {};
      defaultSeasons(e).forEach(function (s) { set[s.id] = true; });
      return set;
    }
    function units(e) {
      if (e.kind === "movie" || e.kind === "season") {
        return store.removed[e.id] ? [] : [{ id: e.id, bytes: e.bytes, kind: e.kind === "season" ? "tv" : "movies", torrent: e.torrent, last: e.last_watched_ts }];
      }
      var set = picks(e);
      return seasonsLeft(e).filter(function (s) { return set[s.id]; }).map(function (s) {
        return { id: s.id, bytes: s.bytes, kind: "tv", number: s.number, role: s.role, torrent: s.torrent, last: s.last_watched_ts };
      });
    }
    function bytesOf(e) { return sum(units(e), "bytes"); }
    function onDisk(e) { return e.kind === "movie" ? e.bytes : sum(seasonsLeft(e), "bytes"); }
    function wholeShow(e) {
      return e.kind === "show" && preset[e.id] === "all" && units(e).length === seasonsLeft(e).length;
    }
    function scopeLabel(e) {
      if (e.kind === "movie") return "";
      if (wholeShow(e)) return "Whole show";
      return seasonLabel(units(e).map(function (u) { return u.number; }));
    }

    function paintRow(r) {
      var e = r.e, u = units(e), bytes = sum(u, "bytes"), disk = onDisk(e), ranked = isRanked(e), kept = isKept(e);
      var usual = e.kind === "movie" ? e.bytes : sum(defaultSeasons(e), "bytes");
      var shown = bytes || usual || disk;
      var sizeNode = $("[data-size]", r.li);
      if (sizeNode) sizeNode.textContent = (!shown && e.size_label) ? e.size_label : fmtSize(shown);
      var noteNode = $("[data-size-note]", r.li);
      if (noteNode) noteNode.textContent = ranked ? "Deletability " + e.index.toLocaleString() : (e.status === "new" ? "protected" : "not ranked");
      var tip = e.status_tip || r.tip;
      if (!ranked && e.status === "ranked") tip = "Not ranked: only the airing and latest seasons are left";
      if (e.kind === "show" && bytes && bytes !== usual) {
        tip += "\nYour choice: " + fmtSize(bytes) + " of " + fmtSize(disk) + " on disk";
      }
      if (r.score) setTip(r.score, tip);
      r.check.disabled = !u.length || kept;
      if (r.keep) {
        r.keep.setAttribute("aria-pressed", String(kept));
        setTip(r.keep, kept ? "Kept. Press to put it back on the list." : "Keep: leave it off the list");
      }
      if (e.kind === "show") paintSeasons(r, u);
    }

    function paintSeasons(r, u) {
      var e = r.e, inUse = {};
      u.forEach(function (x) { inUse[x.id] = true; });
      var left = seasonsLeft(e), usual = defaultSeasons(e);
      left.forEach(function (s) {
        var box = $('[data-season="' + s.id + '"] [data-season-check]', r.li);
        if (box) box.checked = !!inUse[s.id];
      });

      var isUsual = usual.length && u.length === usual.length && usual.every(function (s) { return inUse[s.id]; });
      var isAll = left.length && u.length === left.length;
      var which = isAll && preset[e.id] === "all" ? "all" : isUsual ? "past" : isAll ? "all" : "";
      $$("[data-action] input", r.li).forEach(function (radio) {
        radio.checked = radio.value === which;
        radio.disabled = radio.value === "past" && !usual.length;
      });

      var numbers = u.map(function (x) { return x.number; });
      var inPlay = u.some(function (x) { return x.role !== "past"; });
      var stays = left.some(function (s) { return !inUse[s.id] && s.role !== "past"; });
      var text = !u.length ? "Tick the seasons to delete." :
        wholeShow(e) ? "Deletes every season and stops Sonarr downloading more." :
        "Deletes " + seasonLabel(numbers) + "." +
          (inPlay ? " Includes an airing or latest season." :
            stays ? " Airing and latest seasons stay." : "");
      var note = $("[data-action-note]", r.li);
      if (note && note.textContent !== text) note.textContent = text;
    }

    function render() {
      var type = filters.elements.type.value, neverOnly = filters.elements.never.checked;
      var query = (filters.elements.q && filters.elements.q.value || "").trim().toLowerCase();
      var sort = filters.elements.sort ? filters.elements.sort.value : "recommended";
      var counts = { unranked: 0, kept: 0 }, position = 0, matched = 0, extra = 0;
      visible = [];
      var ordered = rows.slice();
      if (sort === "largest") ordered.sort(function (a, b) { return bytesOf(b.e) - bytesOf(a.e); });
      else if (sort === "watched") ordered.sort(function (a, b) { return (a.e.last_watched_ts || 0) - (b.e.last_watched_ts || 0); });
      else if (sort === "title") ordered.sort(function (a, b) { return a.e.title.localeCompare(b.e.title); });
      else ordered.sort(function (a, b) { return (b.e.index || 0) - (a.e.index || 0) || a.e.title.localeCompare(b.e.title); });
      ordered.forEach(function (r) {
        var e = r.e;
        if (gone(e)) { r.li.remove(); delete selected[r.id]; return; }
        var group = isKept(e) ? "kept" : isRanked(e) ? "" : "unranked";
        lists[group].appendChild(r.li);
        if (!group) position++;
        paintRow(r);
        var rankedShow = e.kind === "show" && isRanked(e) && !isKept(e);
        var typeOk = type === "movie" ? e.kind === "movie"
          : type === "show" ? (e.kind === "season" || (e.kind === "show" && !rankedShow))
          : (e.kind !== "show" || !rankedShow);
        var show = !rankedShow && typeOk && (!neverOnly || e.never) &&
          (!query || e.title.toLowerCase().indexOf(query) >= 0);
        if (show && !group) {
          matched++;
          if (matched > limit && !selected[r.id]) { show = false; extra++; }
        }
        r.li.hidden = !show;
        if (show && group) counts[group]++;
        if (show && !group && units(e).length) visible.push(r);
        if (isKept(e) || !units(e).length) delete selected[r.id];
      });

      ["unranked", "kept"].forEach(function (name) {
        var fold = $('[data-fold="' + name + '"]');
        fold.hidden = !counts[name];
        $("[data-fold-count]", fold).textContent = counts[name];
        if (query && counts[name]) fold.open = true;
      });
      list.hidden = !matched;
      more.hidden = !extra;
      more.textContent = "Show " + Math.min(extra, PAGE_SIZE) + " more (" + extra + " remaining)";
      $(".list-head").hidden = !visible.length;
      $("[data-filter-empty]").hidden = !!(matched || counts.unranked || counts.kept);
      renderSelection();
    }

    function selection() { return rows.filter(function (r) { return selected[r.id]; }); }
    function selectionBytes() { return selection().reduce(function (a, r) { return a + bytesOf(r.e); }, 0); }

    function renderSelection() {
      var sel = selection();
      rows.forEach(function (r) {
        r.check.checked = !!selected[r.id];
        r.li.classList.toggle("is-selected", !!selected[r.id]);
      });
      var picked = visible.filter(function (r) { return selected[r.id]; }).length;
      selectAll.checked = !!visible.length && picked === visible.length;
      selectAll.indeterminate = !!picked && picked < visible.length;
      selectAll.nextElementSibling.textContent = picked && picked === visible.length
        ? "Clear selection" : "Select " + visible.length + " displayed items";
      dock.hidden = !sel.length;
      $("[data-dock-count]").textContent = sel.length + " selected";
      $("[data-dock-bytes]").textContent = fmtSize(selectionBytes());
      var hidden = sel.filter(function (r) { return r.li.hidden; }).length;
      var note = $("[data-dock-note]");
      if (note) {
        note.hidden = !hidden;
        note.textContent = hidden ? hidden + " selected items are hidden by this filter" : "";
      }
      var targetBtn = $(".target-form button[type='submit']");
      if (targetBtn) targetBtn.classList.toggle("btn-primary", !sel.length);
      keepClearOfDock(dock);
    }

    function syncUrl() {
      var q = new URLSearchParams(location.search);
      q.set("type", filters.elements.type.value);
      if (filters.elements.never.checked) q.set("view", "never"); else q.delete("view");
      q.delete("target");
      q.delete("open");
      history.replaceState(null, "", "?" + q.toString());
    }

    /* space target */

    var planTicket = 0;
    var entriesReady = null;
    function loadAllEntries() {
      var entriesUrl = list.getAttribute("data-entries-url");
      if (!entriesUrl || entries.length >= (+list.getAttribute("data-entry-total") || 0)) {
        return Promise.resolve();
      }
      if (!entriesReady) {
        entriesReady = fetchJson(entriesUrl).then(function (data) {
          ingest(data.entries || []);
          render();
        }).catch(function () {
          entriesReady = null;
        });
      }
      return entriesReady;
    }

    function pickForTarget(gb) {
      var ticket = ++planTicket;
      targetResult.textContent = "Picking…";
      loadAllEntries()
        .then(function () { return fetchJson(planUrl(list.getAttribute("data-plan"), gb, entries)); })
        .then(function (plan) {
          if (ticket !== planTicket) return;
          selected = {};
          (plan.picked || []).forEach(function (id) {
            if (id.indexOf("show-") === 0) {
              var expanded = false;
              Object.keys(byId).forEach(function (rid) {
                var r = byId[rid];
                if (r && r.e && r.e.show_id === id && r.e.kind === "season" && isRanked(r.e) && !isKept(r.e) && !gone(r.e)) {
                  selected[rid] = true;
                  expanded = true;
                }
              });
              if (!expanded && byId[id]) selected[id] = true;
            } else if (byId[id]) {
              selected[id] = true;
            }
          });
          limit = PAGE_SIZE;
          render();
          var n = selection().length;
          targetResult.textContent = "";
          if (!n) { targetResult.textContent = "Nothing on the list right now."; return; }
          targetResult.appendChild(el("strong", "", plan.met ?
            "Selected the top " + n + ": " + fmtSize(selectionBytes()) + "." :
            "The whole list is only " + fmtSize(selectionBytes()) + ", so all of it is selected."));
          targetResult.appendChild(document.createTextNode(" Nothing is deleted until you confirm."));
        })
        .catch(function () {
          if (ticket !== planTicket) return;
          targetResult.textContent = "Couldn’t pick items. Try again.";
        });
    }
    targetForm.addEventListener("submit", function (ev) {
      ev.preventDefault();
      pickForTarget(targetForm.elements.target.value);
    });

    /* list events */

    var type = params.get("type");
    var input = type && filters.querySelector('input[name="type"][value="' + CSS.escape(type) + '"]');
    if (input) input.checked = true;
    filters.elements.never.checked = params.get("view") === "never" || document.body.getAttribute("data-start-never") === "1";
    if (document.body.getAttribute("data-start-type") === "season") filters.elements.type.value = "season";

    var filterInputTimer = null;
    filters.addEventListener("change", function () {
      clearTimeout(filterInputTimer);
      limit = PAGE_SIZE;
      targetResult.textContent = "";
      syncUrl();
      render();
    });
    filters.addEventListener("input", function () {
      clearTimeout(filterInputTimer);
      filterInputTimer = setTimeout(function () {
        limit = PAGE_SIZE;
        render();
      }, 120);
    });
    filters.addEventListener("submit", function (ev) { ev.preventDefault(); });
    more.addEventListener("click", function () {
      var before = visible.length;
      limit += PAGE_SIZE;
      render();
      if (visible[before]) $(".item-main", visible[before].li).focus();
    });
    selectAll.addEventListener("change", function () {
      var on = selectAll.checked;
      visible.forEach(function (r) {
        if (on) selected[r.id] = true; else delete selected[r.id];
      });
      renderSelection();
    });

    $(".main").addEventListener("change", function (ev) {
      var li = ev.target.closest(".item");
      if (!li) return;
      var r = byId[li.getAttribute("data-id")];
      if (ev.target.matches("[data-select]")) {
        if (ev.target.checked) selected[r.id] = true; else delete selected[r.id];
      } else if (ev.target.closest("[data-action]")) {
        preset[r.id] = ev.target.value;
        chosen[r.id] = {};
        (ev.target.value === "all" ? seasonsLeft(r.e) : defaultSeasons(r.e)).forEach(function (s) { chosen[r.id][s.id] = true; });
        paintRow(r);
      } else if (ev.target.matches("[data-season-check]")) {
        var id = ev.target.closest("[data-season]").getAttribute("data-season");
        chosen[r.id] = picks(r.e);
        delete preset[r.id];
        if (ev.target.checked) chosen[r.id][id] = true; else delete chosen[r.id][id];
        paintRow(r);
      }
      if (!units(r.e).length) delete selected[r.id];
      renderSelection();
    });
    $("[data-clear]").addEventListener("click", function () {
      selected = {};
      targetResult.textContent = "";
      render();
    });
    $(".main").addEventListener("click", function (ev) {
      var button = ev.target.closest("button[data-keep]");
      if (!button) return;
      var r = byId[button.closest(".item").getAttribute("data-id")];
      var value = !isKept(r.e);
      var index = visible.indexOf(r);
      store.kept[keepId(r.e)] = value;
      save();
      hideTip();
      render();
      postJson(list.getAttribute("data-keep-url") || "api/keep", { id: keepId(r.e), kept: value }).then(function () {
        showKeepToast(r, value);
      }).catch(function () {
        if (value) delete store.kept[keepId(r.e)]; else store.kept[keepId(r.e)] = true;
        save();
        render();
        showToast("Couldn’t save this change. Try again.");
      });
      if (r.li.offsetParent) button.focus();
      else if (visible.length) visible[Math.min(Math.max(index, 0), visible.length - 1)].keep.focus();
      else $('[data-fold="' + (value ? "kept" : "unranked") + '"] summary').focus();
    });

    /* review, confirm, delete */

    var confirmBtn = $("[data-confirm]", sheet), backBtn = $("[data-back]", sheet);

    function selectionPayload(sel) {
      return sel.map(function (r) {
        var seasons = [];
        if (r.e.kind === "show") {
          var picked = chosen[r.id] || picks(r.e);
          seasons = Object.keys(picked);
        }
        if (r.e.kind === "season") return { id: r.e.show_id, seasons: [r.id] };
        return { id: r.id, seasons: seasons };
      });
    }

    function step(name) {
      $$("[data-step]", sheet).forEach(function (s) {
        var on = s.getAttribute("data-step") === name;
        s.hidden = !on;
        if (on) sheet.setAttribute("aria-labelledby", s.getAttribute("data-label"));
      });
      shownAt = Date.now();
      hideTip();
    }
    function allUnits(sel) { return sel.reduce(function (a, r) { return a.concat(units(r.e)); }, []); }
    function torrents(sel) { return allUnits(sel).filter(function (u) { return u.torrent; }).length; }
    function managersOf(sel) {
      return ["Radarr", "Sonarr"].filter(function (m) {
        return sel.some(function (r) { return r.e.manager === m; });
      });
    }
    function named(r) {
      var scope = scopeLabel(r.e);
      return scope ? r.e.title + " (" + scope + ")" : r.e.title;
    }

    var plannedReview = null;

    function renderSheet() {
      var sel = selection(), bytes = selectionBytes();
      if (!sel.length) { sheet.close(); return; }
      $("[data-sheet-title]").textContent = "Review deletion";
      $("[data-sheet-bytes]").textContent = fmtSize(bytes);
      $("[data-sheet-after]").textContent = total
        ? "Free space: " + fmtSize(Math.max(0, total - used)) + " → " + fmtSize(Math.max(0, total - used + bytes))
        : "Quota is unknown, so free space cannot be shown.";

      var ul = $("[data-sheet-list]");
      ul.textContent = "";
      sel.forEach(function (r) {
        var li = el("li");
        var name = el("span", "name", r.e.title + (r.e.year ? " (" + r.e.year + ")" : ""));
        var meta = (r.e.kind === "movie" ? "Movie" : "TV Show") +
          (r.e.kind === "show" && scopeLabel(r.e) ? " · " + scopeLabel(r.e) : "") +
          (r.e.last_watched_ts ? " · Last watched " + agoText(r.e.last_watched_ts) : r.e.never ? " · Never watched" : "");
        name.appendChild(el("span", "tag", meta));
        li.appendChild(name);
        li.appendChild(el("span", "size", fmtSize(bytesOf(r.e))));
        var x = el("button", "icon-btn");
        x.type = "button";
        x.setAttribute("aria-label", "Remove “" + r.e.title + "” from selection");
        x.appendChild(icon("close"));
        x.addEventListener("click", function () {
          delete selected[r.id];
          render();
          renderSheet();
          if (sheet.open) $("[data-continue]", sheet).focus();
        });
        li.appendChild(x);
        ul.appendChild(li);
      });

      var actions = $("[data-sheet-actions]");
      actions.textContent = "";
      ((plannedReview && plannedReview.actions) || []).forEach(function (action) {
        var li = el("li");
        li.appendChild(icon(action.service === "Transmission" ? "other" : "reclaim"));
        var text = action.detail + (action.title ? " " + action.title : "");
        li.appendChild(el("span", "", text));
        actions.appendChild(li);
      });

      var recent = sel.filter(function (r) {
        return units(r.e).some(function (u) { return u.last && now - u.last < 182 * 86400; });
      });
      var recentNote = $("[data-sheet-recent]");
      recentNote.hidden = !recent.length;
      recentNote.textContent = recent.length ? "Watched in the last 6 months: " +
        recent.map(function (r) { return r.e.title; }).join(", ") + "." : "";
      var current = sel.filter(function (r) {
        return units(r.e).some(function (u) { return u.role === "current" || u.role === "future"; });
      });
      var currentNote = $("[data-sheet-current]");
      currentNote.hidden = !current.length;
      currentNote.textContent = current.length ? "Includes seasons of " +
        current.map(function (r) { return r.e.title; }).join(", ") +
        " that someone is still watching or hasn’t reached." : "";
    }

    function agoText(ts) {
      var days = Math.max(0, now - ts) / 86400;
      if (days < 1) return "today";
      if (days < 60) return Math.round(days / 7) + " weeks ago";
      if (days < 365) return Math.round(days / 30) + " months ago";
      var years = Math.round(days / 365);
      return years === 1 ? "1 year ago" : years + " years ago";
    }

    function renderConfirm(planned) {
      var sel = selection(), one = sel.length === 1;
      var first = sel[0];
      var title = !one ? "Permanently delete " + sel.length + " items?" :
        first.e.kind === "movie" ? "Permanently delete “" + first.e.title + "”?" :
        "Permanently delete " + (wholeShow(first.e) ? "all of" : scopeLabel(first.e) + " of") +
          " “" + first.e.title + "”?";
      $("[data-confirm-title]").textContent = title;
      var count = torrents(sel), single = allUnits(sel).length === 1;
      var text = $("[data-confirm-text]");
      text.textContent = "";
      text.appendChild(document.createTextNode("This frees "));
      text.appendChild(el("strong", "", fmtSize(selectionBytes())));
      text.appendChild(document.createTextNode(". This can’t be undone."));
      if ($("[data-sheet-recent]") && !$("[data-sheet-recent]").hidden) {
        text.appendChild(document.createTextNode(" " + $("[data-sheet-recent]").textContent));
      }
      var inUse = sel.filter(function (r) {
        return units(r.e).some(function (u) { return u.role === "current" || u.role === "future"; });
      });
      var warn = $("[data-confirm-warn]");
      warn.hidden = !inUse.length;
      warn.textContent = "Includes seasons of " + inUse.map(function (r) { return r.e.title; }).join(", ") +
        " that someone is still watching or hasn’t reached.";
      var names = $("[data-confirm-names]");
      names.textContent = "";
      names.hidden = one;
      sel.slice(0, 4).forEach(function (r) { names.appendChild(el("li", "", named(r))); });
      if (sel.length > 4) names.appendChild(el("li", "more", "and " + (sel.length - 4) + " more"));
      $("[data-sheet-error]").hidden = true;
      confirmBtn.textContent = !one ? "Delete " + sel.length + " items" :
        first.e.kind === "movie" ? "Delete movie" : wholeShow(first.e) ? "Delete show" : "Delete season";
    }

    function setBusy(on) {
      busy = on;
      confirmBtn.disabled = on;
      backBtn.disabled = on;
    }

    var removePlanUrl = list.getAttribute("data-remove-plan-url") || "api/remove/plan";
    var removeUrl = list.getAttribute("data-remove-url") || "api/remove";
    $("[data-review]").addEventListener("click", function () {
      if (!canDelete()) return;
      var button = $("[data-review]");
      button.disabled = true;
      postJson(removePlanUrl, { items: selectionPayload(selection()) }).then(function (planned) {
        button.disabled = false;
        plannedReview = planned;
        step("review");
        setBusy(false);
        renderSheet();
        sheet.showModal();
        $("[data-step=review] .sheet-scroll", sheet).scrollTop = 0;
        $("[data-step=review] [data-sheet-close]", sheet).focus();
      }).catch(function (err) {
        button.disabled = false;
        showToast(err.message || "Couldn’t prepare the deletion. Try again.");
      });
    });
    $("[data-continue]", sheet).addEventListener("click", function () {
      var button = $("[data-continue]", sheet);
      button.disabled = true;
      postJson(removePlanUrl, { items: selectionPayload(selection()) }).then(function (planned) {
        button.disabled = false;
        renderConfirm(planned);
        step("confirm");
        backBtn.focus();
      }).catch(function (err) {
        button.disabled = false;
        showToast(err.message || "Couldn’t prepare the removal");
      });
    });
    backBtn.addEventListener("click", function () {
      step("review");
      $("[data-continue]", sheet).focus();
    });

    sheet.addEventListener("click", function (ev) {
      // Steps differ in height, so a second click can land on the backdrop. The
      // confirmation never closes that way.
      var outside = ev.target === sheet && $("[data-step=confirm]", sheet).hidden && Date.now() - shownAt > 500;
      if (!busy && (outside || ev.target.closest("[data-sheet-close]"))) sheet.close();
    });
    // Once deleting has started it can't be called off, so Esc must not suggest it can.
    sheet.addEventListener("cancel", function (ev) { if (busy) ev.preventDefault(); });
    sheet.addEventListener("keydown", function (ev) { if (busy && ev.key === "Escape") ev.preventDefault(); });
    sheet.addEventListener("close", function () {
      hideTip();
      if (!dock.hidden) $("[data-review]").focus();
      else if (visible.length) selectAll.focus();
    });

    confirmBtn.addEventListener("click", function () {
      // A double-click on Continue must not fall through onto Delete.
      if (Date.now() - shownAt < 500) { backBtn.focus(); return; }
      var sel = selection(), doomed = allUnits(sel);
      setBusy(true);
      $("[data-sheet-error]").hidden = true;
      confirmBtn.textContent = "";
      confirmBtn.appendChild(el("span", "spinner"));
      confirmBtn.appendChild(document.createTextNode("Deleting…"));
      function finish(freed) {
        doomed.forEach(function (u) { store.removed[u.id] = { bytes: u.bytes, kind: u.kind }; });
        used -= freed;
        save();
        sel.forEach(function (r) {
          delete chosen[r.id];
          delete preset[r.id];
          doomed.forEach(function (u) {
            var season = $('[data-season="' + CSS.escape(u.id) + '"]', r.li);
            if (season) season.remove();
          });
        });
        selected = {};
        targetResult.textContent = "";
        render();
        $("[data-done-bytes]").textContent = fmtSize(freed);
        $("[data-done-text]").textContent = plural(sel.length, "item") + " deleted." +
          (total ? " Your disk is now " + Math.round(used / total * 100) + "% full." : "");
        step("done");
        $("#done-title").focus();
      }
      if (failNext) {
        setTimeout(function () {
          setBusy(false);
          failNext = false;
          $("[data-sheet-error]").hidden = false;
          confirmBtn.textContent = "Try again";
          confirmBtn.focus();
        }, 400);
        return;
      }
      postJson(removeUrl, { items: selectionPayload(sel) }).then(function (result) {
        setBusy(false);
        var results = result.results || [];
        var failed = results.filter(function (row) { return !row.ok; });
        if (failed.length) {
          var deletedIds = {};
          results.forEach(function (row) { if (row.ok) deletedIds[row.id] = true; });
          sel.forEach(function (r) {
            var rUnits = units(r.e);
            if (deletedIds[r.id]) {
              rUnits.forEach(function (u) { store.removed[u.id] = { bytes: u.bytes, kind: u.kind }; });
              delete selected[r.id];
              return;
            }
            var removedAny = false;
            var remaining = 0;
            rUnits.forEach(function (u) {
              if (deletedIds[u.id]) {
                store.removed[u.id] = { bytes: u.bytes, kind: u.kind };
                if (chosen[r.id]) delete chosen[r.id][u.id];
                var sEl = $('[data-season="' + CSS.escape(u.id) + '"]', r.li);
                if (sEl) sEl.remove();
                removedAny = true;
              } else {
                remaining++;
              }
            });
            if (removedAny && remaining === 0) delete selected[r.id];
          });
          save();
          render();
          var box = $("[data-sheet-error]");
          box.hidden = false;
          var errText = $("[data-sheet-error-text]", box);
          if (errText) errText.textContent = (results.length - failed.length) + " items deleted. " +
            failed.length + " couldn’t be deleted. " + failed.map(function (row) {
              return row.title + ": " + (row.error || "the service didn’t respond");
            }).join(" ");
          confirmBtn.textContent = "Retry failed items";
          return;
        }
        finish(result.bytes || sum(doomed, "bytes"));
      }).catch(function (err) {
        setBusy(false);
        var box = $("[data-sheet-error]");
        box.hidden = false;
        var text = $("[data-sheet-error-text]", box);
        if (text) text.textContent = err.message || "Couldn’t finish the removal.";
        confirmBtn.textContent = "Try again";
        confirmBtn.focus();
      });
    });

    var sortMenu = $(".sort-menu");
    if (sortMenu) sortMenu.addEventListener("click", function (ev) {
      var button = ev.target.closest("[data-sort]");
      if (!button) return;
      filters.elements.sort.value = button.getAttribute("data-sort");
      var sortLabel = $(".sort-label", sortMenu);
      if (sortLabel) sortLabel.textContent = button.textContent;
      sortMenu.open = false;
      filters.dispatchEvent(new Event("change", { bubbles: true }));
    });

    var entriesUrl = list.getAttribute("data-entries-url");
    var detailBase = list.getAttribute("data-detail-base") || "";
    function ingest(incoming) {
      entries = incoming;
      incoming.forEach(function (e, order) {
        if (byId[e.id]) {
          byId[e.id].e = e;
          return;
        }
        var li = buildReclaimRow(e, detailBase);
        list.appendChild(li);
        var score = $("[data-score]", li);
        var row = { e: e, id: e.id, li: li, order: order, check: $("[data-select]", li), keep: $("[data-keep]", li),
          score: score, tip: score.getAttribute("data-tip") };
        rows.push(row);
        byId[e.id] = row;
      });
    }
    if (entriesUrl) {
      loadAllEntries();
    }

    render();
    var wanted = parseInt(params.get("target"), 10);
    if (wanted > 0) {
      targetForm.elements.target.value = wanted;
      pickForTarget(wanted);
    }
    var openId = params.get("open");
    function openTargetRow() {
      var openRow = byId[openId];
      if (openRow && !gone(openRow.e)) {
        limit = Math.max(limit, openRow.order + 1);
        render();
        var fold = openRow.li.closest("details.fold");
        if (fold) fold.open = true;
        $(".item-main", openRow.li).click();
        openRow.li.scrollIntoView({ block: "center" });
      }
    }
    if (openId) {
      if (byId[openId]) openTargetRow();
      else loadAllEntries().then(openTargetRow);
    }
  }

  /* ---------- overview ---------- */

  function initCapacity() {
    var box = $("[data-capacity]");
    if (!box || !removedBytes()) return;
    var d = box.dataset, total = +d.total, used = +d.used - removedBytes();
    if (!total) return;
    var percent = used / total * 100;
    setText("[data-free-text]", fmtSize(total - used) + " free");
    setText("[data-used-text]", fmtSize(used) + " of " + fmtSize(total) + " used · " + Math.round(percent) + "%");
    ["movies", "tv"].forEach(function (kind) {
      var seg = $('[data-cat-seg="' + kind + '"]', box);
      if (!seg) return;
      var bytes = +seg.dataset.bytes - removedBytes(kind);
      seg.style.flexBasis = (bytes / total * 100).toFixed(2) + "%";
      setTip(seg, seg.getAttribute("data-tip").replace(/:.*/, ": " + fmtSize(bytes)));
    });
    var level = ["critical", "high", "warning"].filter(function (l) { return percent >= +d[l]; })[0];
    var chip = $(".chip", box);
    if (chip && !level) chip.remove();
    else if (chip) {
      chip.className = "tip-btn chip chip-" + level;
      $("span", chip).textContent = { warning: "Getting full", high: "Almost full", critical: "Critically full" }[level];
      setTip(chip, "More than " + Math.round(+d[level]) + "% of the disk is used.");
    }
  }

  function initTop() {
    var box = $("[data-top]");
    if (!box) return;
    var entries = readJson("entries-data", []);
    var byId = {};
    entries.forEach(function (e) { byId[e.id] = e; });
    var position = 0;
    $$("li", box).forEach(function (li) {
      var e = byId[li.getAttribute("data-id")];
      if (!e) return;
      var on = isRanked(e) && !isKept(e);
      if (on) position++;
      li.hidden = !on || position > 5;
    });

    var wrap = $(".next-target");
    if (!wrap) return;
    var form = $("[data-target-form]", wrap), out = $("[data-target-result]", wrap), timer, latest = 0;
    function preview() {
      var gb = parseFloat(form.elements.target.value), ticket = ++latest;
      if (!(gb > 0 && gb <= 2000)) { out.textContent = ""; return; }
      fetchJson(planUrl(wrap.getAttribute("data-plan"), gb, entries))
        .then(function (plan) {
          if (ticket !== latest) return;
          out.textContent = "";
          out.appendChild(el("strong", "", !plan.picked.length ? "Nothing on the list." :
            plan.met ? "The top " + plan.picked.length + " free " + fmtSize(plan.bytes) + "." :
            "The whole list frees " + fmtSize(plan.bytes) + "."));
        })
        .catch(function () { if (ticket === latest) out.textContent = ""; });
    }
    form.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(preview, 200);
    });
    preview();
  }

  function initOverview() {
    initCapacity();
    initTop();
    initSunburst();
    initChart();
  }

  function initOversized() {
    var rows = $$(".big-item");
    var goneRows = rows.filter(function (li) { return store.removed[li.dataset.id]; });
    if (!goneRows.length) return;
    goneRows.forEach(function (li) { li.remove(); });
    var left = $$(".big-item");
    setText("[data-oversized-count]", left.length);
    setText("[data-oversized-bytes]", fmtSize(left.reduce(function (a, li) { return a + +li.dataset.savings; }, 0)));
  }

  /* ---------- sunburst ---------- */

  var CAT_VAR = { movies: "--cat-movies", tv: "--cat-tv", music: "--cat-music", other: "--cat-other", downloads: "--cat-downloads", junk: "--cat-junk" };

  function initSunburst() {
    var box = $("[data-sunburst]"), source = readJson("tree-data", null);
    if (!box || !source) return;
    var svg = $("svg", box), center = $("[data-up]", box);
    var listEl = $("[data-space-list]"), crumbs = $("[data-space-crumbs]");
    var legend = $("[data-space-legend]");
    var chartSrc = ($("[data-chart-src]") || {}).getAttribute ? $("[data-chart-src]").getAttribute("data-chart-src") : "";
    var trail = [], arcs = {}, rowsById = {};
    var tree = source;

    function prune(node, keepBytes) {
      if (!node.children) return store.removed[node.id] ? null : node;
      var before = sum(node.children, "bytes");
      node.children = node.children.map(function (child) { return prune(child, false); }).filter(Boolean);
      var after = sum(node.children, "bytes");
      // Keep the stored Reclaim size. Only shrink it when a child was removed.
      if (after < before) node.bytes = Math.max(0, (node.bytes || 0) - (before - after));
      else if (!keepBytes && !(node.bytes > 0)) node.bytes = after;
      return node.bytes ? node : null;
    }
    function prepare(node) {
      var freed = removedBytes();
      var used = node.bytes, free = node.free, total = node.total;
      node.children = (node.children || []).map(function (child) {
        child.keepBytes = true;
        return prune(child, true);
      }).filter(Boolean);
      node.bytes = freed ? Math.max(0, used - freed) : used;
      node.total = total;
      node.free = freed ? Math.max((total || 0) - node.bytes, 0) : free;
      node.name = "All storage";
      return node;
    }
    prepare(source);

    function idOf(n) { return n.id || n.key; }
    function kidsOf(n) { return n.children || []; }
    function canZoom(n) { return !!(n && (n.more || (n.children && n.children.length))); }
    function ordered(n) {
      var kids = kidsOf(n).filter(function (child) { return child.bytes > 0; });
      if (/^show-/.test(n.id || "") || /^season-/.test(n.id || "")) return kids;
      return kids.sort(function (a, b) { return b.bytes - a.bytes; });
    }
    function current() { return trail.length ? trail[trail.length - 1] : tree; }
    function color(category, depth, i) {
      var strength = depth === 1 ? 100 : 78 - (i % 3) * 12;
      var token = CAT_VAR[category] || "--cat-other";
      return "color-mix(in srgb, var(" + token + ") " + strength + "%, var(--surface))";
    }
    function drawLegend() {}

    function sector(a0, a1, r0, r1) {
      function p(r, a) { return (r * Math.sin(a)).toFixed(2) + " " + (-r * Math.cos(a)).toFixed(2); }
      if (a1 - a0 > Math.PI * 1.999) a1 = a0 + Math.PI * 1.999;
      var large = a1 - a0 > Math.PI ? 1 : 0;
      return "M" + p(r1, a0) + "A" + r1 + " " + r1 + " 0 " + large + " 1 " + p(r1, a1) +
        "L" + p(r0, a1) + "A" + r0 + " " + r0 + " 0 " + large + " 0 " + p(r0, a0) + "Z";
    }

    var RINGS = [[40, 60], [62, 82], [84, 99]];

    function show(node, note) {
      center.textContent = "";
      center.appendChild(el("b", "", fmtSize(node === tree ? tree.bytes : node.bytes)));
      center.appendChild(el("span", "", node === tree
        ? (tree.total ? "of " + fmtSize(tree.total) : "quota unknown")
        : node.name));
      if (note) center.appendChild(el("small", "", note));
    }
    function rest() { show(current(), ""); }
    function hot(id, node) {
      box.classList.toggle("is-hovering", !!id);
      Object.keys(arcs).forEach(function (k) { arcs[k].classList.toggle("is-hot", k === id); });
      Object.keys(rowsById).forEach(function (k) { rowsById[k].classList.toggle("is-hot", k === id); });
      if (node) show(node, ""); else rest();
    }

    function zoom() {
      if (window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
      box.classList.remove("is-zooming");
      void box.offsetWidth;
      box.classList.add("is-zooming");
    }

    function ensure(node, done) {
      if (!node || !node.more || node.children || !chartSrc) { done(); return; }
      fetch(chartSrc + "?id=" + encodeURIComponent(idOf(node)), { credentials: "same-origin" })
        .then(function (r) { if (!r.ok) throw new Error("chart"); return r.json(); })
        .then(function (payload) {
          node.children = payload.children || [];
          node.more = false;
          done();
        })
        .catch(function () { done(); });
    }

    function go(path, moveFocus) {
      var target = path.length ? path[path.length - 1] : tree;
      ensure(target, function () {
        trail = path;
        zoom();
        draw();
        if (moveFocus) {
          var focus = $("button.space-row", listEl) || $("button", crumbs);
          if (focus) focus.focus({ preventScroll: true });
        }
      });
    }

    function ring(node, a0, a1, depth, category, path) {
      if (depth > RINGS.length || !kidsOf(node).length) return;
      var denom = depth === 1 && node === tree ? (tree.total || tree.bytes) : node.bytes;
      var scale = denom ? (a1 - a0) / denom : 0;
      var angle = a0, small = 0, smallStart = 0;
      ordered(node).forEach(function (child, i) {
        var span = child.bytes * scale;
        var cat = category || child.key;
        if (span < 0.022) {
          if (!small) smallStart = angle;
          small += child.bytes;
          angle += span;
          return;
        }
        var radii = RINGS[depth - 1];
        var p = svgEl("path", { d: sector(angle, angle + span, radii[0], radii[1]) }, svg);
        p.style.fill = color(cat, depth, i);
        p.setAttribute("data-tip", (child.tip ? child.name + " · " + child.tip : child.name) + " · " + fmtSize(child.bytes));
        var id = idOf(child), childPath = path.concat(child);
        arcs[id] = p;
        p.addEventListener("pointerenter", function () { hot(id, child); });
        p.addEventListener("click", function () {
          if (canZoom(child)) go(childPath); else hot(id, child);
        });
        ring(child, angle, angle + span, depth + 1, cat, childPath);
        angle += span;
      });
      if (small && angle - smallStart > 0.008) {
        var rr = RINGS[depth - 1];
        var q = svgEl("path", { d: sector(smallStart, angle, rr[0], rr[1]) }, svg);
        q.style.fill = "color-mix(in srgb, var(--cat-other) 40%, var(--surface))";
        var bytes = small;
        q.addEventListener("pointerenter", function () { hot("", { name: "Smaller items", bytes: bytes }); });
      }
    }

    function draw() {
      var node = current();
      svg.textContent = "";
      arcs = {};
      rowsById = {};
      box.classList.remove("is-hovering");
      if (node === tree) {
        var used = tree.total ? tree.bytes / tree.total * Math.PI * 2 : Math.PI * 2;
        if (tree.free > 0) svgEl("path", { d: sector(used, Math.PI * 2, RINGS[0][0], RINGS[0][1]), "class": "free-arc" }, svg);
      }
      ring(node, 0, Math.PI * 2, 1, trail.length ? (trail[0].key || "") : "", trail);
      center.disabled = !trail.length;
      rest();
      drawLegend();

      crumbs.textContent = "";
      [tree].concat(trail).forEach(function (n, i) {
        if (i) crumbs.appendChild(el("span", "sep", "/"));
        if (i === trail.length) {
          var here = el("span", "here", n.name);
          here.setAttribute("aria-current", "location");
          crumbs.appendChild(here);
        } else {
          var b = el("button", "", n.name);
          b.type = "button";
          b.addEventListener("click", function () { go(trail.slice(0, i), true); });
          crumbs.appendChild(b);
        }
      });

      listEl.textContent = "";
      var kids = ordered(node);
      if (node === tree && tree.free > 0) kids.push({ key: "free", name: "Free space", bytes: tree.free });
      kids.forEach(function (child, i) {
        var li = el("li"), id = idOf(child);
        var row = el(canZoom(child) ? "button" : "div", "space-row");
        var sw = el("i", "swatch");
        sw.setAttribute("aria-hidden", "true");
        sw.style.background = child.key === "free" ? "var(--track)" :
          color(trail.length ? (trail[0].key || child.key) : (child.key || "other"), 1, i);
        row.appendChild(sw);
        row.appendChild(el("span", "name", child.name));
        if (child.tip) row.setAttribute("data-tip", child.tip);
        row.appendChild(el("span", "size", fmtSize(child.bytes)));
        if (canZoom(child)) {
          row.type = "button";
          row.appendChild(icon("chevron", "row-chevron"));
          row.addEventListener("click", function () { go(trail.concat(child), true); });
        } else row.appendChild(el("span", "spacer"));
        row.addEventListener("pointerenter", function () { hot(id, child); });
        row.addEventListener("pointerleave", function () { hot(""); });
        rowsById[id] = row;
        li.appendChild(row);
        listEl.appendChild(li);
      });
    }

    svg.addEventListener("pointerleave", function () { hot(""); });
    center.addEventListener("click", function () { go(trail.slice(0, -1), false); });
    draw();
  }

  function initDuplicates() {
    var button = $("[data-duplicate-review]");
    var dock = $("[data-duplicate-dock]");
    var sheet = $("[data-duplicate-sheet]");
    if (!button || !dock || !sheet) return;
    var status = $("[data-duplicate-status]");
    var errorBox = $("[data-duplicate-error]", sheet);
    var errorText = $("[data-duplicate-error-text]", sheet);
    var closeBtns = $$("[data-duplicate-close]", sheet);
    var pending = [];
    var busy = false;

    function setDupError(msg) {
      if (errorText) errorText.textContent = msg || "";
      if (errorBox) errorBox.hidden = !msg;
    }
    function setDupBusy(on) {
      busy = on;
      closeBtns.forEach(function (btn) { btn.disabled = on; });
    }
    function picked() { return $$("[data-duplicate]:checked"); }
    function paint() {
      var rows = picked();
      dock.hidden = !rows.length;
      var bytes = rows.reduce(function (sum, input) {
        var row = input.closest("[data-bytes]");
        return sum + (row ? +row.getAttribute("data-bytes") || 0 : 0);
      }, 0);
      $("[data-duplicate-count]").textContent = rows.length + " selected · " + fmtSize(bytes);
      keepClearOfDock(dock);
    }
    $$("[data-duplicate]").forEach(function (input) {
      input.addEventListener("change", paint);
    });
    var all = $("[data-select-all-duplicates]");
    if (all) all.addEventListener("change", function () {
      $$("[data-duplicate]").forEach(function (input) { input.checked = all.checked; });
      paint();
    });
    var clear = $("[data-duplicate-clear]");
    if (clear) clear.addEventListener("click", function () {
      $$("[data-duplicate]").forEach(function (input) { input.checked = false; });
      if (all) all.checked = false;
      paint();
    });
    closeBtns.forEach(function (btn) {
      btn.addEventListener("click", function () { if (!busy) sheet.close(); });
    });
    sheet.addEventListener("cancel", function (ev) { if (busy) ev.preventDefault(); });
    sheet.addEventListener("keydown", function (ev) { if (busy && ev.key === "Escape") ev.preventDefault(); });
    button.addEventListener("click", function () {
      var ids = picked().map(function (input) { return input.value; });
      if (!ids.length) {
        if (status) status.textContent = "Select at least one copy.";
        return;
      }
      if (!canDelete()) {
        if (status) status.textContent = document.body.getAttribute("data-delete-tip") || "Deletion is off until an admin password is set.";
        return;
      }
      pending = ids.map(function (id) { return { id: id }; });
      if (clear) clear.disabled = true;
      setButtonBusy(button, true, "Preparing…");
      postJson(button.getAttribute("data-plan"), { items: pending })
        .then(function (plan) {
          setButtonBusy(button, false);
          if (clear) clear.disabled = false;
          setDupError("");
          setDupBusy(false);
          $("[data-duplicate-heading]").textContent = "Permanently delete " + plural(plan.count, "copy", "copies") + "?";
          $("[data-duplicate-sheet-text]").textContent = "This deletes only the selected copy and frees " + fmtSize(plan.bytes) + ". The copy Plex, Sonarr, or Radarr already uses stays.";
          var names = $("[data-duplicate-names]");
          names.textContent = "";
          (plan.items || []).forEach(function (item) {
            var li = el("li");
            var kept = item.kept_label || item.kept_path || "";
            li.textContent = kept
              ? ("Delete " + (item.title || "this copy") + ". Keep " + kept + ".")
              : ("Delete " + (item.title || "this copy") + ". The other copy stays.");
            names.appendChild(li);
          });
          var confirmBtn = $("[data-duplicate-confirm]");
          confirmBtn.removeAttribute("data-idle-label");
          confirmBtn.textContent = "Delete " + plural(plan.count, "copy", "copies");
          confirmBtn.disabled = false;
          sheet.showModal();
        })
        .catch(function (err) {
          setButtonBusy(button, false);
          if (clear) clear.disabled = false;
          if (status) status.textContent = err.message || "Couldn’t prepare the deletion. Try again.";
        });
    });
    $("[data-duplicate-confirm]").addEventListener("click", function () {
      if (busy) return;
      var confirmBtn = $("[data-duplicate-confirm]");
      setDupError("");
      setDupBusy(true);
      setButtonBusy(confirmBtn, true, "Deleting…");
      postJson(button.getAttribute("data-delete"), { items: pending })
        .then(function (result) {
          setButtonBusy(confirmBtn, false);
          setDupBusy(false);
          sheet.close();
          pending.forEach(function (item) {
            var input = document.querySelector('[data-duplicate][value="' + CSS.escape(item.id) + '"]');
            if (input) input.closest("li").remove();
          });
          if (all) all.checked = false;
          paint();
          if (status) status.textContent = "Deleted " + plural(result.count || pending.length, "copy", "copies") +
            ". Freed " + fmtSize(result.bytes || 0) + ".";
        })
        .catch(function (err) {
          setButtonBusy(confirmBtn, false);
          setDupBusy(false);
          confirmBtn.textContent = "Try again";
          var msg = err.message || "Couldn’t delete those copies. Try again.";
          setDupError(msg);
          if (status) status.textContent = msg;
        });
    });
  }

  function initLook() {
    initDuplicates();
    var button = $("[data-partial-review]");
    var dock = $("[data-partial-dock]");
    var sheet = $("[data-partial-sheet]");
    if (!button || !dock || !sheet) return;
    var status = $("[data-partial-status]");
    var errorBox = $("[data-partial-error]", sheet);
    var errorText = $("[data-partial-error-text]", sheet);
    var closeBtns = $$("[data-partial-close]", sheet);
    var pendingIds = [];
    var busy = false;

    function setPartialError(msg) {
      if (errorText) errorText.textContent = msg || "";
      if (errorBox) errorBox.hidden = !msg;
    }
    function setPartialBusy(on) {
      busy = on;
      closeBtns.forEach(function (btn) { btn.disabled = on; });
    }
    function selectedPartials() {
      return $$("[data-partial]:checked");
    }
    function paintDock() {
      var picked = selectedPartials();
      dock.hidden = !picked.length;
      var bytes = picked.reduce(function (sum, input) {
        var row = input.closest("[data-bytes]");
        return sum + (row ? +row.getAttribute("data-bytes") || 0 : 0);
      }, 0);
      $("[data-partial-count]").textContent = picked.length + " selected · " + fmtSize(bytes);
      $("[data-partial-bytes]").textContent = "";
      keepClearOfDock(dock);
    }
    $$("[data-partial]").forEach(function (input) {
      input.addEventListener("change", paintDock);
    });
    var clear = $("[data-partial-clear]");
    if (clear) clear.addEventListener("click", function () {
      $$("[data-partial]").forEach(function (input) { input.checked = false; });
      paintDock();
    });
    closeBtns.forEach(function (btn) {
      btn.addEventListener("click", function () { if (!busy) sheet.close(); });
    });
    sheet.addEventListener("cancel", function (ev) { if (busy) ev.preventDefault(); });
    sheet.addEventListener("keydown", function (ev) { if (busy && ev.key === "Escape") ev.preventDefault(); });

    button.addEventListener("click", function () {
      var ids = selectedPartials().map(function (input) { return input.value; });
      if (!ids.length) {
        if (status) status.textContent = "Select at least one file.";
        return;
      }
      if (!canDelete()) {
        if (status) status.textContent = document.body.getAttribute("data-delete-tip") || "Deletion is off until an admin password is set.";
        return;
      }
      if (clear) clear.disabled = true;
      setButtonBusy(button, true, "Preparing…");
      postJson(button.getAttribute("data-plan"), { ids: ids })
        .then(function (plan) {
          setButtonBusy(button, false);
          if (clear) clear.disabled = false;
          setPartialError("");
          setPartialBusy(false);
          pendingIds = ids;
          $("[data-partial-heading]").textContent = "Permanently delete " + plural(plan.count, "file") + "?";
          $("[data-partial-sheet-text]").textContent = "This frees " + fmtSize(plan.bytes) + ". This can’t be undone.";
          var names = $("[data-partial-names]");
          names.textContent = "";
          (plan.items || []).forEach(function (item) {
            var li = el("li");
            li.title = item.name;
            li.innerHTML = breakableName(item.name);
            names.appendChild(li);
          });
          var confirmBtn = $("[data-partial-confirm]");
          confirmBtn.removeAttribute("data-idle-label");
          confirmBtn.textContent = "Delete " + plural(plan.count, "file");
          confirmBtn.disabled = false;
          sheet.showModal();
        })
        .catch(function (err) {
          setButtonBusy(button, false);
          if (clear) clear.disabled = false;
          if (status) status.textContent = err.message || "Couldn’t prepare the deletion. Try again.";
        });
    });
    $("[data-partial-confirm]").addEventListener("click", function () {
      if (busy) return;
      var confirmBtn = $("[data-partial-confirm]");
      setPartialError("");
      setPartialBusy(true);
      setButtonBusy(confirmBtn, true, "Deleting…");
      postJson(button.getAttribute("data-delete"), { ids: pendingIds })
        .then(function (result) {
          setButtonBusy(confirmBtn, false);
          setPartialBusy(false);
          sheet.close();
          pendingIds.forEach(function (id) {
            var input = document.querySelector('[data-partial][value="' + CSS.escape(id) + '"]');
            if (input) input.closest("li").remove();
          });
          paintDock();
          if (status) status.textContent = "Deleted " + plural(result.count || pendingIds.length, "file") +
            ". Freed " + fmtSize(result.bytes || 0) + ".";
        })
        .catch(function (err) {
          setButtonBusy(confirmBtn, false);
          setPartialBusy(false);
          confirmBtn.textContent = "Try again";
          var msg = err.message || "Couldn’t delete those files. Try again.";
          setPartialError(msg);
          if (status) status.textContent = msg;
        });
    });
  }

  /* ---------- usage over time ---------- */

  function initChart() {
    var box = $("[data-chart]");
    if (!box) return;
    var points = [];
    var currentRange = "7d";
    var currentGrain = "hourly";
    var SERIES = [["movies", "Movies", 1], ["tv", "TV Shows", 2], ["music", "Music", 3], ["other", "Other", 4], ["downloads", "Downloads", 5], ["junk", "Junk & caches", 6]];

    function day(ts, long) {
      var d = new Date(ts * 1000);
      return d.toLocaleDateString([], long ? { day: "numeric", month: "short", year: "numeric" } : { day: "numeric", month: "short" });
    }
    function fmtAxisTime(ts, span) {
      var d = new Date(ts * 1000);
      if (span <= 36 * 3600) {
        return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
      }
      if (span > 200 * 86400) {
        return d.toLocaleDateString([], { month: "short", year: "numeric" });
      }
      return day(ts);
    }
    function fmtPointStamp(ts) {
      var d = new Date(ts * 1000);
      if (currentGrain === "hourly" || currentRange === "24h") {
        return d.toLocaleString([], { day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
      }
      return day(ts, true);
    }
    function used(p) {
      var total = 0;
      for (var i = 1; i < p.length - 1; i++) total += p[i];
      return total;
    }

    function draw() {
      box.textContent = "";
      var W = box.clientWidth || 600, H = box.clientHeight || 220;
      var svg = svgEl("svg", { viewBox: "0 0 " + W + " " + H, role: "img" }, box);
      if (points.length < 2) {
        svgEl("text", { x: W / 2, y: H / 2, "text-anchor": "middle" }, svg).textContent =
          points.length === 1 ? "Not enough history yet" : "No readings yet";
        return;
      }
      var first = points[0], last = points[points.length - 1];
      svg.setAttribute("aria-label", "Used space went from " + fmtSize(used(first)) + " on " + fmtPointStamp(first[0]) + " to " +
        fmtSize(used(last)) + " of " + fmtSize(last[last.length - 1]) + " on " + fmtPointStamp(last[0]));

      var TB = 1024 * GiB;
      var max = Math.max.apply(null, points.map(function (p) { return Math.max(used(p), p[p.length - 1]); }));
      var stepY = max > 2 * TB ? TB : TB / 2;
      var top = Math.ceil(max / stepY) * stepY || stepY;
      var m = { l: 0, r: 52, t: 8, b: 22 };
      var pw = W - m.l - m.r, ph = H - m.t - m.b;
      var t0 = first[0], span = (last[0] - t0) || 1;
      function x(t) { return m.l + (t - t0) / span * pw; }
      function y(v) { return m.t + ph - v / top * ph; }

      for (var v = 0; v <= top; v += stepY) {
        svgEl("line", { x1: m.l, x2: m.l + pw, y1: y(v), y2: y(v), "class": "gridline" }, svg);
        svgEl("text", { x: W, y: y(v) + 4, "text-anchor": "end" }, svg).textContent = v ? fmtSize(v) : "0";
      }
      function bandPath(rows, index) {
        var running = rows.map(function () { return 0; });
        SERIES.forEach(function (s) {
          if (s[2] < index) {
            running = running.map(function (v, i) { return v + rows[i][s[2]]; });
          }
        });
        var topLine = running.map(function (v, i) { return v + rows[i][index]; });
        var d = "";
        rows.forEach(function (p, i) { d += (i ? "L" : "M") + x(p[0]).toFixed(1) + "," + y(topLine[i]).toFixed(1); });
        for (var i = rows.length - 1; i >= 0; i--) d += "L" + x(rows[i][0]).toFixed(1) + "," + y(running[i]).toFixed(1);
        return d + "Z";
      }
      SERIES.forEach(function (s) {
        svgEl("path", { d: bandPath(points, s[2]), "class": "band band-" + s[0] }, svg);
      });
      var capPts = points.filter(function (p) { return p[p.length - 1] > 0; });
      if (capPts.length > 1) {
        var cap = "";
        capPts.forEach(function (p, i) { cap += (i ? "L" : "M") + x(p[0]).toFixed(1) + "," + y(p[p.length - 1]).toFixed(1); });
        svgEl("path", { d: cap, "class": "capacity-line" }, svg);
      }
      [0, 0.5, 1].forEach(function (f) {
        var anchor = f === 0 ? "start" : f === 1 ? "end" : "middle";
        var ts = t0 + span * f;
        svgEl("text", { x: m.l + pw * f, y: H - 4, "text-anchor": anchor }, svg).textContent = fmtAxisTime(ts, span);
      });

      var cross = svgEl("line", { y1: m.t, y2: m.t + ph, "class": "cross", visibility: "hidden" }, svg);
      var hit = svgEl("rect", { x: m.l, y: m.t, width: pw, height: ph, fill: "transparent" }, svg);
      var tip = el("div", "tip");
      tip.hidden = true;
      box.appendChild(tip);

      function move(ev) {
        var rect = svg.getBoundingClientRect();
        var t = t0 + (ev.clientX - rect.left - m.l) / pw * span;
        var bestIndex = 0;
        points.forEach(function (p, i) {
          if (Math.abs(p[0] - t) < Math.abs(points[bestIndex][0] - t)) bestIndex = i;
        });
        var best = points[bestIndex];
        cross.setAttribute("x1", x(best[0]));
        cross.setAttribute("x2", x(best[0]));
        cross.setAttribute("visibility", "visible");
        tip.textContent = "";
        tip.appendChild(el("b", "", fmtPointStamp(best[0])));
        SERIES.concat([["", "Used", 0]]).forEach(function (s) {
          var line = el("p");
          line.appendChild(el("span", "", s[1]));
          line.appendChild(el("span", "", fmtSize(s[2] ? best[s[2]] : used(best))));
          tip.appendChild(line);
        });
        tip.hidden = false;
        var left = x(best[0]) + 12;
        if (left + tip.offsetWidth > W) left = x(best[0]) - tip.offsetWidth - 12;
        tip.style.left = Math.max(0, left) + "px";
        tip.style.top = "8px";
      }
      hit.addEventListener("pointermove", move);
      hit.addEventListener("pointerdown", move);
      hit.addEventListener("pointerleave", function () {
        tip.hidden = true;
        cross.setAttribute("visibility", "hidden");
      });
    }

    function table() {
      var body = $("[data-chart-table] tbody");
      body.textContent = "";
      var n = Math.min(8, points.length);
      for (var i = 0; i < n; i++) {
        var idx = Math.round(i * (points.length - 1) / Math.max(n - 1, 1));
        var p = points[idx];
        var tr = el("tr");
        tr.appendChild(el("td", "", fmtPointStamp(p[0])));
        var cols = [1, 2, 3, 4, 5, 6];
        cols.forEach(function (k) { tr.appendChild(el("td", "", fmtSize(p[k]))); });
        body.appendChild(tr);
      }
    }

    function loadRange() {
      var range = $('[data-range] input:checked').value;
      fetch(box.getAttribute("data-src") + "?range=" + encodeURIComponent(range), { credentials: "same-origin" })
        .then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.json();
        })
        .then(function (d) {
          points = d.points || [];
          currentRange = d.range || range;
          currentGrain = d.grain || ((range === "24h" || range === "7d" || range === "30d") ? "hourly" : "daily");
          var sub = $("[data-usage-sub]");
          if (sub) {
            if (points.length > 1) {
              var delta = used(points[points.length - 1]) - used(points[0]);
              var rangeLabel = {
                "24h": "in the last 24 hours",
                "7d": "this week",
                "30d": "this month",
                "90d": "over 3 months",
                "1y": "this year"
              }[range] || "in this range";
              sub.textContent = (delta >= 0 ? "Up " : "Down ") + fmtSize(Math.abs(delta)) + " " + rangeLabel;
            } else {
              sub.textContent = "Not enough history yet";
            }
          }
          $$(".chart-key li").forEach(function (li, i) {
            if (i > 5 || !points.length) return;
            var total = points.reduce(function (a, p) { return a + (p[i + 1] || 0); }, 0);
            li.hidden = !total;
          });
          draw();
          table();
        })
        .catch(function () { box.textContent = "Couldn’t load usage history."; });
    }
    $("[data-range]").addEventListener("change", loadRange);
    var timer;
    window.addEventListener("resize", function () {
      clearTimeout(timer);
      timer = setTimeout(draw, 150);
    });
    loadRange();
  }

  /* ---------- files: folders ---------- */

  function initFolders() {
    var box = $("[data-folders]");
    if (!box) return;
    var list = $("[data-dirs]"), crumbs = $("[data-crumbs]");

    // The folder being viewed lives in the hash, so Back steps up a level.
    function current() {
      var m = /^#dir=(.*)$/.exec(location.hash);
      if (!m) return "";
      try { return decodeURIComponent(m[1]); } catch (e) { return ""; }
    }
    function open(path) {
      history.pushState(null, "", path ? "#dir=" + encodeURIComponent(path) : location.pathname + location.search);
      loadDirs(true);
    }

    function row(item, max) {
      var li = el("li");
      var node = el(item.path !== undefined ? "button" : "div", "dir" + (item.extra ? " extra" : ""));
      if (item.path !== undefined) {
        node.type = "button";
        node.addEventListener("click", function () { open(item.path); });
      }
      var name = el("span", "dir-name", item.name);
      name.title = item.name;
      node.appendChild(name);
      node.appendChild(el("span", "dir-size", fmtSize(item.bytes)));
      node.appendChild(item.path !== undefined ? icon("chevron", "row-chevron") : el("span"));
      if (item.bytes / max >= 0.01) {
        var bar = el("span", "dir-bar"), fill = el("i");
        fill.style.width = (item.bytes / max * 100).toFixed(1) + "%";
        bar.appendChild(fill);
        node.appendChild(bar);
      }
      li.appendChild(node);
      if (item.freeable !== null && item.freeable !== undefined && item.freeable < item.bytes * 0.98) {
        node.classList.add("shares");
        setTip(node, item.freeable < item.bytes * 0.02 ? "Hard-linked elsewhere: deleting it frees nothing." :
          "Deleting it frees " + fmtSize(item.freeable) + "; the rest is hard-linked elsewhere.");
      }
      return li;
    }

    function renderCrumbs(path) {
      crumbs.textContent = "";
      crumbs.hidden = !path;
      if (!path) return;
      var parts = path.split("/");
      [""].concat(parts).forEach(function (part, i) {
        if (i) crumbs.appendChild(el("span", "sep", "/"));
        if (i === parts.length) {
          var here = el("span", "here", part);
          here.setAttribute("aria-current", "location");
          here.tabIndex = -1;
          crumbs.appendChild(here);
        } else {
          var b = el("button", "", i ? part : "Server");
          b.type = "button";
          b.addEventListener("click", function () { open(parts.slice(0, i).join("/")); });
          crumbs.appendChild(b);
        }
      });
    }

    function loadDirs(moveFocus) {
      fetch(box.getAttribute("data-src") + "?path=" + encodeURIComponent(current()), { credentials: "same-origin" })
        .then(function (r) {
          if (!r.ok) throw new Error("HTTP " + r.status);
          return r.json();
        })
        .then(function (d) {
          var listing = d.scan && d.scan.listing;
          list.textContent = "";
          if (!listing) {
            list.appendChild(el("li", "dirs-empty", "No scan yet."));
            return;
          }
          renderCrumbs(listing.path);
          var all = listing.directories.map(function (x) {
            return { name: x.name, bytes: x.bytes, freeable: x.freeable, path: x.expandable ? x.path : undefined, hidden: /^\./.test(x.name) };
          });
          var visibleDirs = all.filter(function (x) { return !x.hidden; });
          var hiddenDirs = all.filter(function (x) { return x.hidden; });
          var items = visibleDirs.slice(0, 8);
          var extraDirs = visibleDirs.slice(8);
          if (listing.loose > 0) items.push({ name: "Files directly in this folder", bytes: listing.loose, extra: true });
          if (listing.rest.count > 0) {
            extraDirs.push({ name: plural(listing.rest.count, "smaller folder"), bytes: listing.rest.bytes, extra: true });
          }
          if (!items.length && !hiddenDirs.length) list.appendChild(el("li", "dirs-empty", "This folder is empty."));
          var max = Math.max.apply(null, all.map(function (x) { return x.bytes; }).concat(1));
          hideTip();
          items.forEach(function (x) { list.appendChild(row(x, max)); });
          function fold(label, rows) {
            if (!rows.length) return;
            var li = el("li");
            var details = el("details", "disclose");
            var summary = el("summary", "", label);
            details.appendChild(summary);
            var inner = el("ol", "dirs");
            rows.forEach(function (x) { inner.appendChild(row(x, max)); });
            details.appendChild(inner);
            li.appendChild(details);
            list.appendChild(li);
          }
          fold("Show " + extraDirs.length + " smaller folders", extraDirs);
          fold("System and hidden folders", hiddenDirs);
          if (moveFocus) {
            var target = $(".here", crumbs) || $("button.dir", list);
            if (target) target.focus({ preventScroll: true });
          }
        })
        .catch(function () {
          list.textContent = "";
          list.appendChild(el("li", "dirs-empty", "Couldn’t load folders."));
        });
    }
    window.addEventListener("popstate", function () { loadDirs(false); });
    loadDirs(false);
  }

  function initRescan() {
    var button = $("[data-rescan]");
    if (!button) return;
    button.addEventListener("click", function () {
      var label = $("[data-scan-text]");
      var url = button.getAttribute("data-rescan-url") || "api/rescan";
      button.disabled = true;
      button.textContent = "";
      button.appendChild(el("span", "spinner"));
      button.appendChild(document.createTextNode("Scanning…"));
      if (label) label.textContent = "Scanning at low priority…";
      fetch(url, { method: "POST", credentials: "same-origin", headers: { "X-Headroom": "1" } })
        .then(function (resp) {
          if (!resp.ok) throw new Error("HTTP " + resp.status);
          button.disabled = false;
          button.textContent = "Rescan";
          if (label) label.textContent = "Scan started";
        })
        .catch(function () {
          button.disabled = false;
          button.textContent = "Rescan";
          if (label) label.textContent = "Couldn’t start a scan";
        });
    });
  }

  function themeChoice() {
    try {
      var saved = localStorage.getItem("headroom.theme");
      if (saved === "light" || saved === "dark" || saved === "system") return saved;
    } catch (err) {}
    return "system";
  }

  function resolvedTheme(choice) {
    if (choice === "light" || choice === "dark") return choice;
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  function applyTheme(choice) {
    if (choice === "light" || choice === "dark") document.documentElement.setAttribute("data-theme", choice);
    else document.documentElement.removeAttribute("data-theme");
    var resolved = resolvedTheme(choice);
    var meta = document.querySelector('meta[name="theme-color"]:not([media])');
    if (!meta) {
      meta = document.createElement("meta");
      meta.setAttribute("name", "theme-color");
      document.head.appendChild(meta);
    }
    meta.setAttribute("content", resolved === "dark" ? "#000000" : "#f2f2f7");
    $$("[data-theme-choice]").forEach(function (button) {
      button.setAttribute("aria-checked", button.getAttribute("data-theme-choice") === choice ? "true" : "false");
    });
  }

  function initTheme() {
    applyTheme(themeChoice());
    $$("[data-theme-choice]").forEach(function (button) {
      button.addEventListener("click", function () {
        var next = button.getAttribute("data-theme-choice");
        try { localStorage.setItem("headroom.theme", next); } catch (err) {}
        applyTheme(next);
      });
    });
    if (window.matchMedia) {
      var media = window.matchMedia("(prefers-color-scheme: dark)");
      var onChange = function () {
        if (themeChoice() === "system") applyTheme("system");
      };
      if (media.addEventListener) media.addEventListener("change", onChange);
      else if (media.addListener) media.addListener(onChange);
    }
  }

  function initRefresh() {
    $$("[data-refresh-sample]").forEach(function (button) {
      button.addEventListener("click", function () { location.reload(); });
    });
    $$("[data-refresh]").forEach(function (button) {
      button.addEventListener("click", function () {
        var label = $(".nav-refresh-label", button);
        var previous = label ? label.textContent : "";
        $$("[data-refresh]").forEach(function (other) {
          other.disabled = true;
          other.setAttribute("aria-busy", "true");
        });
        if (label) label.textContent = "Refreshing…";
        postJson(button.getAttribute("data-url"), {})
          .then(function () { window.setTimeout(function () { location.reload(); }, 1500); })
          .catch(function (err) {
            $$("[data-refresh]").forEach(function (other) {
              other.disabled = false;
              other.removeAttribute("aria-busy");
            });
            if (label) label.textContent = previous || "Refresh";
            showToast(err.message || "Couldn’t refresh. Try again.");
          });
      });
    });
  }


  var swapStatusSeen = {};
  var MAX_SWAP_ATTEMPTS = 3;
  var swapBusy = ["queued", "searching", "swapping", "grabbing", "downloading", "pending", "waiting"];
  try {
    swapStatusSeen = JSON.parse(sessionStorage.getItem("headroom.swaps.seen") || "{}") || {};
  } catch (err) { swapStatusSeen = {}; }

  function swapRowsFor(id) {
    return $$('li[data-id="' + CSS.escape(id) + '"]');
  }
  function swapDone(job) {
    if (!job) return false;
    var message = String(job.message || "");
    if (message.indexOf("The sample keeps the current file") !== -1) return false;
    var completedMessage = message.indexOf("Swapped") === 0 ||
      message === "Grabbed. The smaller file is in the library." ||
      message === "Grabbed. The smaller file replaced the old one.";
    if (job.state === "grabbed") {
      var current = Number(job.current_bytes || 0), next = Number(job.new_bytes || 0);
      return !!job.done || completedMessage || !!(current && next && next < current) ||
        !!(!message && job.background);
    }
    return ["downloading", "grabbing", "pending", "waiting", "swapping"].indexOf(job.state) !== -1 &&
      completedMessage && !job.import_pending;
  }

  function swappedLabel(job) {
    var current = Number(job.current_bytes || 0), next = Number(job.new_bytes || 0);
    var saved = Number(job.saved_bytes || 0), release = Number(job.release_bytes || 0);
    if (current && next && next < current) saved = current - next;
    else if (!saved && current && release && release < current) saved = current - release;
    var message = String(job.message || "");
    if (message.indexOf("Swapped") === 0 && message.indexOf("(sample data)") !== -1) return message;
    if (saved > 0) return "Swapped · saved " + fmtSize(saved).split(String.fromCharCode(160)).join(" ");
    return message.indexOf("Swapped · saved ") === 0 ? message : "Swapped";
  }

  function completedCandidate(job, size) {
    if (!swapDone(job)) return false;
    var current = Number(job.current_bytes || 0);
    return !(current && size > current * 1.02);
  }

  function renderSwapMark(mark, id, job) {
    var done = swapDone(job);
    var state = done ? "grabbed" : job.state;
    var busy = swapBusy.indexOf(state) !== -1;
    mark.hidden = false;
    mark.className = "swap-inline swap-row-status";
    mark.setAttribute("data-swap-state", state);
    mark.textContent = "";
    if (busy) {
      var spin = el("span", "spinner");
      spin.setAttribute("aria-hidden", "true");
      mark.appendChild(spin);
    }
    var label = state === "queued" ? "Queued" :
      state === "searching" ? "Searching…" :
      (state === "swapping" || state === "grabbing") ? "Swapping…" :
      busy ? "Swapping… waiting for the download" :
      done ? swappedLabel(job) :
      state === "grabbed" ? (job.message || "Swapped") :
      state === "no_release" ? ((job.message || "No smaller release found") + " — current file kept") :
      (job.message || "Swap failed");
    if (busy && state !== "queued" && state !== "searching" && state !== "swapping") {
      var dl = job.download_status;
      var attempt = Number((dl && dl.attempt) || job.attempt || 1);
      if (job.stall_pending && job.stall_pending.length) {
        var next = Number(job.stall_pending[0].next_attempt || (Number(job.stall_pending[0].attempt || 1) + 1));
        label = next > 3 ? "Removing the stalled download…" :
          "Trying release " + next + " of " + MAX_SWAP_ATTEMPTS + " · searching…";
      } else if (dl) {
        var parts = [];
        if (attempt > 1) parts.push("Trying release " + attempt + " of " + (dl.max_attempts || 3));
        parts.push("Downloading");
        var pct = dl.episodes && dl.first_progress != null ? dl.first_progress : dl.progress;
        parts.push(Math.floor(Number(pct) || 0) + "%");
        if (dl.deadline) {
          var remaining = Math.max(0, Number(dl.deadline) * 1000 - Date.now());
          var mins = Math.ceil(remaining / 60000);
          var when = mins >= 60 ? Math.ceil(mins / 60) + "h" : Math.max(1, mins) + "m";
          parts.push((attempt >= 3 ? "giving up in " : "trying another release in ") + when);
        }
        label = parts.join(" · ");
      }
    }
    mark.appendChild(document.createTextNode(label));
    mark.classList.toggle("is-busy", busy);
    if (job.can_add && state === "no_release") {
      var add = el("button", "btn btn-small", "Add to Radarr");
      add.type = "button";
      add.addEventListener("click", function () {
        if (!canDelete()) return;
        var config = $("[data-replace-config]");
        if (!config) return;
        add.disabled = true;
        postJson(config.getAttribute("data-add"), { id: id }).then(function (result) {
          job.can_add = false;
          job.message = result.message || "Added to Radarr.";
          mark.textContent = job.message;
          showToast(job.message);
        }).catch(function (err) {
          add.disabled = false;
          showToast((err && err.message) || "Couldn’t add that film to Radarr.");
        });
      });
      mark.appendChild(add);
    }
  }

  function placeSwapMark(row, create) {
    var mark = row.querySelector("[data-replace-pending]");
    if (!mark) {
      if (!create) return null;
      mark = el("div", "swap-row-status");
      mark.setAttribute("data-replace-pending", "");
      mark.hidden = true;
    }
    if (mark.parentElement === row) return mark;
    var anchor = null;
    Array.prototype.some.call(row.children, function (child) {
      if (child.matches(".item-row, .row, .item-main")) { anchor = child; return true; }
      return false;
    });
    if (anchor) anchor.insertAdjacentElement("afterend", mark);
    else row.appendChild(mark);
    return mark;
  }

  function syncCompletedSwap(row, job) {
    var shown = Number(row.getAttribute("data-bytes") || 0);
    if (row.hasAttribute("data-swap-candidate")) {
      var nrCur = Number((job && job.current_bytes) || 0);
      var isNoRel = !!(job && job.state === "no_release" && !job.can_add
        && (!nrCur || !shown || Math.abs(shown - nrCur) <= Math.max(nrCur * 0.02, 1024 * 1024)));
      if (isNoRel) row.setAttribute("data-swap-no-release", "");
      else if (row.removeAttribute) row.removeAttribute("data-swap-no-release");
    }
    if (!swapDone(job)) return;
    var current = Number(job.current_bytes || 0);
    var next = Number(job.new_bytes || 0);
    if (!next && current && job.saved_bytes) next = current - Number(job.saved_bytes);
    if (!next) next = Number(job.release_bytes || 0);
    if (row.hasAttribute("data-swap-candidate")) {
      if (!completedCandidate(job, shown)) return;
      row.hidden = true;
      row.setAttribute("data-swap-completed", "");
      $$("input[data-swap]", row).forEach(function (input) {
        if (input.checked) {
          input.checked = false;
          input.dispatchEvent(new Event("change", { bubbles: true }));
        }
        input.disabled = true;
      });
      return;
    }
    if (!current || !next || next >= current || shown === next || shown > current * 1.02) return;
    if (row.classList.contains("fix-item") || row.querySelector("[data-duplicate]")) return;
    $$("[data-size]", row).forEach(function (node) {
      if (node.closest("li") === row) node.textContent = fmtSize(next);
    });
    row.setAttribute("data-bytes", String(next));
  }

  function compactSwapSize(n) {
    if (n < 1024 * 1024 * 1024) return fmtSize(n).split(String.fromCharCode(160)).join(" ");
    if (n < Math.pow(1024, 4)) {
      var gb = Math.round(n / Math.pow(1024, 3));
      if (gb < 1024) return gb + " GB";
    }
    return (n / Math.pow(1024, 4)).toFixed(2) + " TB";
  }

  function syncSwapCounts(jobs) {
    var oversized = $$(".big-item[data-swap-candidate]");
    if (oversized.some(function (row) { return row.hasAttribute("data-swap-completed") || row.hasAttribute("data-swap-no-release"); })) {
      var left = oversized.filter(function (row) { return !row.hidden && !row.hasAttribute("data-swap-no-release"); });
      setText("[data-oversized-count]", left.length);
      setText("[data-oversized-bytes]", fmtSize(left.reduce(function (sum, row) {
        return sum + Number(row.getAttribute("data-savings") || 0);
      }, 0)));
    }
    var older = $("[data-older-savings]");
    if (older && ($$("[data-swap-completed]").length || $$("[data-swap-no-release]").length)) {
      older.textContent = fmtSize($$("[data-swap-candidate]").filter(function (row) {
        return !row.hidden && !row.hasAttribute("data-swap-no-release");
      }).reduce(function (sum, row) { return sum + Number(row.getAttribute("data-savings") || 0); }, 0));
    }
    $$("[data-swap-summary]").forEach(function (link) {
      var candidates;
      try { candidates = JSON.parse(link.getAttribute("data-swap-summary")); } catch (err) { return; }
      var removed = candidates.filter(function (c) {
        var j = jobs[c[0]];
        var shown = Number(c[1]);
        var nrCur = Number((j && j.current_bytes) || 0);
        var isNoRel = !!(j && j.state === "no_release" && !j.can_add
          && (!nrCur || !shown || Math.abs(shown - nrCur) <= Math.max(nrCur * 0.02, 1024 * 1024)));
        return completedCandidate(j, shown) || isNoRel;
      });
      if (!removed.length && !link._swapSummaryChanged) return;
      link._swapSummaryChanged = true;
      var left = candidates.filter(function (c) { return removed.indexOf(c) === -1; });
      var count = $(".row-sub", link);
      if (count && link.getAttribute("data-swap-summary-kind") === "older")
        count.textContent = left.length + " titles · estimate";
      var value = $(".row-value", link);
      if (value) value.textContent = compactSwapSize(left.reduce(function (sum, c) { return sum + Number(c[2] || 0); }, 0));
      if (link.parentElement && link.parentElement.tagName === "LI") link.parentElement.hidden = !left.length;
    });
  }

  var swapAdded = {};
  function paintSwapJobs(jobs) {
    var active = 0, queued = 0, notices = [];
    Object.keys(jobs || {}).forEach(function (id) {
      var job = jobs[id] || {};
      var done = swapDone(job);
      if (!job.background && !done && ["downloading", "grabbing"].indexOf(job.state) === -1) return;
      if (swapAdded[id] && job.state === "no_release") {
        job = Object.assign({}, job, { can_add: false, message: swapAdded[id] });
      }
      var state = done ? "grabbed" : job.state;
      var busy = !done && swapBusy.indexOf(state) !== -1;
      if (busy) active++;
      if (state === "queued") queued++;
      swapRowsFor(id).forEach(function (row) {
        var dismissed = (!!job.dismissed && (state === "failed" || state === "no_release"))
          || ((row.classList.contains("checked-swap-item") || row.classList.contains("attempted-swap-item")) && (state === "no_release" || state === "failed"));
        if (dismissed) {
          var oldMark = row.querySelector("[data-replace-pending]");
          if (oldMark) {
            oldMark.hidden = true;
            oldMark.textContent = "";
            oldMark.removeAttribute("data-swap-state");
            oldMark._swapSignature = null;
          }
        } else {
          var mark = placeSwapMark(row, true);
          var signature = [state, job.message || "", !!job.can_add, !!done, job.current_bytes || 0, job.new_bytes || 0, job.saved_bytes || 0,
                          JSON.stringify(job.download_status || null),
                          JSON.stringify((job.stall_pending || []).map(function (p) { return [p.stage, p.attempt, p.next_attempt]; })),
                          job.download_status ? Math.floor(Date.now() / 60000) : 0].join("|");
          if (mark._swapSignature !== signature) {
            renderSwapMark(mark, id, job);
            mark._swapSignature = signature;
          }
        }
        syncCompletedSwap(row, job);
        $$("[data-replace]", row).forEach(function (btn) { btn.disabled = busy || (job.background && state === "grabbed"); });
        if (state === "failed" || state === "no_release") {
          $$("input[data-swap]", row).forEach(function (input) { input.disabled = false; });
        }
      });
      var key = String(job.at || "") + "|" + state;
      var previous = swapStatusSeen[id];
      if (!busy && ((previous && previous.busy) ||
          (job.gave_up && !job.dismissed && previous && !previous.gaveUp))) {
        var title = job.title || id;
        if (state === "grabbed") {
          var saved = done ? swappedLabel(job) : (job.message || "");
          notices.push("Swapped " + title + (saved.indexOf(" · ") !== -1 ? saved.slice(saved.indexOf(" · ")) : ""));
        } else if (state === "no_release") {
          notices.push(title + " · " + (job.message || "No smaller release found"));
        } else if (state === "failed") {
          notices.push(title + " · " + (job.message || "Swap failed"));
        }
      }
      swapStatusSeen[id] = { key: key, busy: busy, gaveUp: !!job.gave_up };
    });
    try { sessionStorage.setItem("headroom.swaps.seen", JSON.stringify(swapStatusSeen)); } catch (err) {}
    if (notices.length) {
      showToast(notices.length === 1 ? notices[0] :
        notices.slice(0, 2).join("\n") + (notices.length > 2 ? "\n" + (notices.length - 2) + " more swaps finished" : ""));
      clearTimeout(toastTimer);
      toastTimer = setTimeout(function () { toast.hidden = true; }, 7000);
    }
    syncSwapCounts(jobs || {});
    return active;
  }

  var swapPollTimer = null;
  var swapPollInFlight = false;
  var swapPollAgain = false;
  var swapPollStopped = false;
  var swapLastJobs = {};
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && !swapPollStopped && !swapPollInFlight) {
      pollSwapJobs();
    }
  });
  function pollSwapJobs() {
    clearTimeout(swapPollTimer);
    if (swapPollStopped) return;
    if (document.hidden) return;
    if (swapPollInFlight) { swapPollAgain = true; return; }
    swapPollInFlight = true;
    fetch(swapStatusUrl(), { credentials: "same-origin", cache: "no-store" })
      .then(function (resp) {
        if (resp.status === 401 || resp.status === 403) {
          swapPollStopped = true;
          throw new Error("Auth required");
        }
        if (!resp.ok) throw new Error("Status unavailable");
        return resp.json().catch(function () { return {}; });
      })
      .then(function (data) {
        swapLastJobs = (data && data.jobs) || {};
        var active = paintSwapJobs(swapLastJobs);
        swapPollInFlight = false;
        if (swapPollAgain) { swapPollAgain = false; pollSwapJobs(); return; }
        if (!document.hidden) swapPollTimer = setTimeout(pollSwapJobs, active ? 1000 : 15000);
      })
      .catch(function () {
        swapPollInFlight = false;
        swapPollAgain = false;
        if (!swapPollStopped && !document.hidden) swapPollTimer = setTimeout(pollSwapJobs, 15000);
      });
  }
  function swapStatusUrl() {
    var config = $("[data-replace-config]");
    if (config) return config.getAttribute("data-status");
    var root = document.body.getAttribute("data-sw-scope") || "/";
    return root.replace(/\/$/, "") + "/api/replace/status";
  }
  function startBackgroundSwaps(ids, opts) {
    opts = opts || {};
    if (!ids.length) return;
    if (opts.button && opts.button.disabled) return;
    if (opts.button) opts.button.disabled = true;
    var config = $("[data-replace-config]");
    var url = config ? config.getAttribute("data-start") : ((document.body.getAttribute("data-sw-scope") || "/").replace(/\/$/, "") + "/api/replace/start");
    $$("dialog[open]").forEach(function (dialog) { dialog.close(); });
    ids.forEach(function (id) {
      var existing = swapLastJobs[id];
      if (existing && !swapDone(existing) && swapBusy.indexOf(existing.state) !== -1) return;
      swapRowsFor(id).forEach(function (row) {
        var mark = placeSwapMark(row, true);
        if (mark) {
          renderSwapMark(mark, id, { state: "queued" });
          mark._swapSignature = null;
        }
      });
    });
    postJson(url, { ids: ids, swap: !!opts.swap, efficient: !!opts.efficient }).then(function (data) {
      if (opts.button) opts.button.disabled = false;
      if (data.error) { showToast(data.error); pollSwapJobs(); return; }
      var submitted = {};
      ids.forEach(function (id) { submitted[id] = true; delete swapAdded[id]; });
      $$("[data-swap]:checked").forEach(function (input) {
        if (submitted[input.value]) { input.checked = false; input.dispatchEvent(new Event("change", { bubbles: true })); }
      });
      var n = (data.queued || []).length;
      showToast(n ? (n === 1 ? "Swap started in the background" : n + " swaps started in the background") : "Already swapping");
      swapLastJobs = data.jobs || {};
      paintSwapJobs(swapLastJobs);
      pollSwapJobs();
      if ($("[data-activity-detail-root]") && n > 0) {
        setTimeout(function () { window.location.reload(); }, 450);
      }
    }).catch(function (err) {
      if (opts.button) opts.button.disabled = false;
      ids.forEach(function (id) {
        var existing = swapLastJobs[id];
        swapRowsFor(id).forEach(function (row) {
          var mark = row.querySelector("[data-replace-pending]");
          if (!mark) return;
          mark._swapSignature = null;
          if (existing) renderSwapMark(mark, id, existing);
          else { mark.hidden = true; mark.textContent = ""; }
        });
      });
      showToast((err && err.message) || "Couldn’t start the swap. Try again.");
    });
  }

  function initReplace() {
    var sheet = $("[data-replace-config]");
    if (!sheet) return;

    document.addEventListener("click", function (ev) {
      var button = ev.target.closest("[data-replace]");
      if (!button) return;
      ev.preventDefault();
      if (!canDelete()) {
        showToast(document.body.getAttribute("data-delete-tip") || "Deletion is off until an admin password is set.");
        return;
      }
      startBackgroundSwaps([button.getAttribute("data-id")], {
        swap: button.getAttribute("data-swap-one") === "1",
        efficient: button.getAttribute("data-efficient") === "1",
        button: button
      });
    });

    var bulk = $("[data-swap-bulk]");
    var swapDock = $("[data-swap-dock]");
    function paintSwapDock() {
      if (!swapDock) return;
      var picked = $$("[data-swap]:checked");
      swapDock.hidden = !picked.length;
      var saving = picked.reduce(function (sum, input) { return sum + (+input.getAttribute("data-save") || 0); }, 0);
      $("[data-swap-count]").textContent = picked.length + " selected";
      $("[data-swap-bytes]").textContent = "Save about " + fmtSize(saving);
      keepClearOfDock(swapDock);
    }
    $$("[data-swap]").forEach(function (input) { input.addEventListener("change", paintSwapDock); });
    var swapClear = $("[data-swap-clear]");
    if (swapClear) swapClear.addEventListener("click", function () {
      $$("[data-swap]").forEach(function (input) { input.checked = false; });
      paintSwapDock();
    });
    if (bulk) {
      bulk.addEventListener("click", function () {
        var picked = $$("[data-swap]:checked");
        if (!picked.length) return;
        if (!canDelete()) {
          var statusLine = $("[data-swap-status]");
          if (statusLine) statusLine.textContent = document.body.getAttribute("data-delete-tip") || "Deletion is off until an admin password is set.";
          return;
        }
        var oversized = bulk.getAttribute("data-swap-oversized") === "1";
        startBackgroundSwaps(picked.map(function (input) { return input.value; }), {
          swap: oversized, efficient: !oversized, button: bulk
        });
      });
    }

  }

  var activityPollTimer = null;
  var activityPollInFlight = false;
  function renderActivityRunning(list, emptyEl, countEl, items) {
    if (countEl) countEl.textContent = items.length ? (items.length + " running") : "Idle";
    if (!list || !emptyEl) return;
    if (!items.length) {
      list.hidden = true;
      list.textContent = "";
      emptyEl.hidden = false;
      return;
    }
    emptyEl.hidden = true;
    list.hidden = false;
    list.textContent = "";
    items.forEach(function (item) {
      var li = document.createElement("li");
      li.className = "activity-row-wrap";
      var a = document.createElement("a");
      a.className = "row activity-row";
      a.href = item.href || "#";
      var tile = document.createElement("span");
      tile.className = "tile tile-live";
      tile.setAttribute("aria-hidden", "true");
      var sp = document.createElement("span");
      sp.className = "spinner";
      tile.appendChild(sp);
      var text = document.createElement("span");
      text.className = "row-text";
      var head = document.createElement("span");
      head.className = "row-title activity-row-head";
      var titleSpan = document.createElement("span");
      titleSpan.textContent = item.title || "";
      var chip = document.createElement("span");
      chip.className = "activity-chip";
      chip.textContent = item.state || "Running";
      head.appendChild(titleSpan);
      head.appendChild(chip);
      text.appendChild(head);
      var sub = document.createElement("span");
      sub.className = "row-sub";
      sub.textContent = item.detail || "";
      text.appendChild(sub);
      if (typeof item.progress_pct === "number") {
        var barWrap = document.createElement("span");
        barWrap.className = "activity-progress";
        barWrap.setAttribute("role", "progressbar");
        barWrap.setAttribute("aria-valuemin", "0");
        barWrap.setAttribute("aria-valuemax", "100");
        barWrap.setAttribute("aria-valuenow", String(item.progress_pct));
        var bar = document.createElement("span");
        bar.className = "activity-progress-bar";
        bar.style.width = Math.max(0, Math.min(100, item.progress_pct)) + "%";
        barWrap.appendChild(bar);
        text.appendChild(barWrap);
      }
      a.appendChild(tile);
      a.appendChild(text);
      if (item.saving_bytes > 0) {
        var val = document.createElement("span");
        val.className = "row-value";
        val.textContent = "~" + compactSwapSize(item.saving_bytes);
        a.appendChild(val);
      }
      a.appendChild(icon("chevron", "row-chevron"));
      li.appendChild(a);
      if (item.cancellable) {
        var cBtn = document.createElement("button");
        cBtn.type = "button";
        cBtn.className = "btn btn-quiet btn-small activity-cancel-btn";
        cBtn.setAttribute("data-activity-cancel", "");
        cBtn.setAttribute("data-cancel-kind", item.kind || "");
        cBtn.setAttribute("data-cancel-id", item.id || "");
        cBtn.setAttribute("data-cancel-title", item.title || "");
        if (item.cancel_confirm) cBtn.setAttribute("data-cancel-confirm", item.cancel_confirm);
        cBtn.textContent = "Cancel";
        li.appendChild(cBtn);
      }
      list.appendChild(li);
    });
  }

  function applyActivitySnapshot(data) {
    if (!data || typeof data !== "object") return;
    var count = Number(data.in_progress_count || 0);
    var navBadge = $("[data-activity-nav-count]");
    if (navBadge) {
      navBadge.hidden = !count;
      navBadge.textContent = String(count);
    }
    var ovTile = $("[data-overview-activity]");
    if (ovTile) {
      ovTile.hidden = !count;
      setText("[data-overview-activity-title]", data.overview_headline || "");
      setText("[data-overview-activity-sub]", data.overview_sub || "");
      setText("[data-overview-activity-count]", String(count));
    }
    if ($("[data-activity-root]")) {
      renderActivityRunning(
        $("[data-activity-running-list]"),
        $("[data-activity-running-empty]"),
        $("[data-activity-running-count]"),
        Array.isArray(data.in_progress) ? data.in_progress : []
      );
      var sum = data.summary || {};
      var saved = Number(sum.space_saved_bytes || 0);
      var swapSaved = Number(sum.swap_saved_bytes || 0);
      var delSaved = Number(sum.deleted_bytes || 0);
      var recCount = Number(sum.reclaimed_count || 0);
      var histCount = sum.history_count !== undefined ? Number(sum.history_count || 0) : recCount;
      var fixedCount = Number(sum.fixed_count || 0);
      setText("[data-stat-saved]", fmtSize(saved));
      setText("[data-stat-saved-sub]", saved > 0 ? (fmtSize(swapSaved) + " swapped · " + fmtSize(delSaved) + " deleted") : "From swaps and deletions");
      setText("[data-stat-reclaimed]", String(recCount));
      setText("[data-stat-reclaimed-sub]", Number(sum.swapped_count || 0) + " swapped · " + Number(sum.deleted_count || 0) + " removed");
      setText("[data-stat-fixed]", String(fixedCount));
      setText("[data-reclaimed-meta]", histCount ? (histCount + " entries · " + fmtSize(saved) + " saved") : "None yet");
      setText("[data-fixed-meta]", fixedCount ? (fixedCount + " fixed") : "None yet");
      setText('[data-filter-count="all"]', String(histCount));
      setText('[data-filter-count="swapped"]', String(Number(sum.swapped_count || 0)));
      setText('[data-filter-count="deleted"]', String(Number(sum.deleted_count || 0)));
      setText('[data-filter-count="not_swapped"]', String(Number(sum.not_swapped_count || 0)));
    }
  }

  function pollActivity() {
    clearTimeout(activityPollTimer);
    if (swapPollStopped || document.hidden || activityPollInFlight) return;
    var url = document.body.getAttribute("data-activity-url") || ($("[data-activity-root]") && $("[data-activity-root]").getAttribute("data-url"));
    if (!url) return;
    activityPollInFlight = true;
    fetch(url, { credentials: "same-origin", cache: "no-store" })
      .then(function (resp) {
        if (resp.status === 401 || resp.status === 403) {
          swapPollStopped = true;
          throw new Error("Auth required");
        }
        if (!resp.ok) throw new Error("Activity unavailable");
        return resp.json().catch(function () { return null; });
      })
      .then(function (data) {
        activityPollInFlight = false;
        if (data) applyActivitySnapshot(data);
        var active = Number((data && data.in_progress_count) || 0) > 0;
        if (!swapPollStopped && !document.hidden) activityPollTimer = setTimeout(pollActivity, active ? 3000 : 15000);
      })
      .catch(function () {
        activityPollInFlight = false;
        if (!swapPollStopped && !document.hidden) activityPollTimer = setTimeout(pollActivity, 15000);
      });
  }

  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && !swapPollStopped && (page === "overview" || page === "activity")) {
      pollActivity();
    }
  });

  function initActivityPolling() {
    if (page !== "overview" && page !== "activity") return;
    pollActivity();
  }

  function initActivityLogFilter() {
    var seg = $("[data-activity-filter]");
    var list = $("[data-activity-reclaimed-list]");
    var emptyMsg = $("[data-activity-filter-empty]");
    if (!seg || !list) return;
    function applyFilter(filterKey) {
      $$(".act-seg-btn", seg).forEach(function (btn) {
        var on = btn.getAttribute("data-filter") === filterKey;
        btn.classList.toggle("is-active", on);
        btn.setAttribute("aria-selected", on ? "true" : "false");
      });
      var shown = 0;
      $$("li[data-log-bucket]", list).forEach(function (row) {
        var match = filterKey === "all" || row.getAttribute("data-log-bucket") === filterKey;
        row.hidden = !match;
        if (match) shown += 1;
      });
      if (emptyMsg) emptyMsg.hidden = shown > 0;
    }
    seg.addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-filter]");
      if (!btn) return;
      applyFilter(btn.getAttribute("data-filter") || "all");
    });
  }

  function initActivityDetail() {
    var root = $("[data-activity-detail-root]");
    if (!root) return;
    var addBtn = $("[data-detail-add-radarr]", root);
    if (addBtn) {
      addBtn.addEventListener("click", function () {
        if (!canDelete()) {
          showToast(document.body.getAttribute("data-delete-tip") || "Deletion is off until an admin password is set.");
          return;
        }
        var config = $("[data-replace-config]");
        var addUrl = config ? config.getAttribute("data-add") : ((document.body.getAttribute("data-sw-scope") || "/").replace(/\/$/, "") + "/api/replace/add");
        var id = addBtn.getAttribute("data-id") || "";
        setButtonBusy(addBtn, true, "Adding…");
        postJson(addUrl, { id: id }).then(function (result) {
          if (result && result.error) {
            setButtonBusy(addBtn, false);
            showToast(result.error);
            return;
          }
          showToast((result && result.message) || "Added to Radarr.");
          setTimeout(function () { window.location.reload(); }, 500);
        }).catch(function (err) {
          setButtonBusy(addBtn, false);
          showToast((err && err.message) || "Could not add to Radarr.");
        });
      });
    }
    if (root.getAttribute("data-activity-detail-live") !== "1") return;
    var apiUrl = root.getAttribute("data-detail-api") || "";
    if (!apiUrl) return;
    var timer = null;
    function pollDetail() {
      clearTimeout(timer);
      if (swapPollStopped || document.hidden) return;
      fetch(apiUrl, { credentials: "same-origin", cache: "no-store" })
        .then(function (resp) {
          if (resp.status === 401 || resp.status === 403 || resp.status === 404) return null;
          if (!resp.ok) throw new Error("unavailable");
          return resp.json().catch(function () { return null; });
        })
        .then(function (data) {
          if (!data) return;
          if (data.outcome !== "in_progress") {
            window.location.reload();
            return;
          }
          var bar = $(".act-live-progress [role='progressbar']", root);
          var pctText = $(".act-live-progress-head strong", root);
          if (typeof data.progress_pct === "number") {
            if (bar) {
              bar.setAttribute("aria-valuenow", String(data.progress_pct));
              var fill = $(".activity-progress-bar", bar);
              if (fill) fill.style.width = Math.max(0, Math.min(100, data.progress_pct)) + "%";
            }
            if (pctText) pctText.textContent = data.progress_pct + "%";
          }
          var headline = $(".act-hero-headline", root);
          if (headline && data.headline) headline.textContent = data.headline;
          if (!swapPollStopped && !document.hidden) timer = setTimeout(pollDetail, 4000);
        })
        .catch(function () {
          if (!swapPollStopped && !document.hidden) timer = setTimeout(pollDetail, 8000);
        });
    }
    timer = setTimeout(pollDetail, 4000);
  }

  function initActivityCancel() {
    document.addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-activity-cancel]");
      if (!btn) return;
      ev.preventDefault();
      if (btn.disabled) return;
      var kind = btn.getAttribute("data-cancel-kind") || "";
      var id = btn.getAttribute("data-cancel-id") || "";
      var title = btn.getAttribute("data-cancel-title") || "this task";
      var confirmMsg = btn.getAttribute("data-cancel-confirm") || "";
      if (confirmMsg && !window.confirm(confirmMsg)) return;
      var rootEl = $("[data-activity-root]");
      var url = btn.getAttribute("data-cancel-url")
        || (rootEl && rootEl.getAttribute("data-cancel-url"))
        || ((document.body.getAttribute("data-sw-scope") || "/").replace(/\/$/, "") + "/api/activity/cancel");
      setButtonBusy(btn, true, "Cancelling…");
      postJson(url, { kind: kind, id: id }).then(function (data) {
        if (data && data.error) {
          setButtonBusy(btn, false);
          showToast(data.error);
          return;
        }
        showToast((data && data.message) || ("Cancelled " + title));
        if ($("[data-activity-detail-root]")) {
          setTimeout(function () { window.location.reload(); }, 450);
          return;
        }
        if (data && data.activity) applyActivitySnapshot(data.activity);
        if (kind === "swap") {
          setTimeout(function () { pollActivity(); }, 300);
        }
      }).catch(function (err) {
        setButtonBusy(btn, false);
        showToast((err && err.message) || "Couldn’t cancel that task.");
      });
    });
  }

  function initSwapSubtabs() {
    var tabs = $("[data-swap-tabs]");
    if (!tabs) return;
    function activate(key) {
      $$("[data-swap-tab]", tabs).forEach(function (btn) {
        var on = btn.getAttribute("data-swap-tab") === key;
        btn.classList.toggle("is-active", on);
        btn.setAttribute("aria-selected", on ? "true" : "false");
      });
      $$("[data-swap-panel]").forEach(function (panel) {
        panel.hidden = panel.getAttribute("data-swap-panel") !== key;
      });
      var dock = $("[data-swap-dock]");
      if (dock) {
        dock.hidden = key !== "active" || !$$("input[data-swap]:checked").length;
      }
      syncDockSpace();
    }
    tabs.addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-swap-tab]");
      if (!btn) return;
      activate(btn.getAttribute("data-swap-tab") || "active");
    });
  }

  function initSwapIgnore() {
    var config = $("[data-replace-config]");
    var keepUrl = (config && config.getAttribute("data-keep")) || "";
    var addUrl = (config && config.getAttribute("data-add")) || "";
    document.addEventListener("click", function (ev) {
      var addBtn = ev.target.closest("[data-swap-add-radarr]");
      if (addBtn && addUrl) {
        ev.preventDefault();
        if (!canDelete()) {
          showToast(document.body.getAttribute("data-delete-tip") || "Deletion is off until an admin password is set.");
          return;
        }
        var addId = addBtn.getAttribute("data-id") || "";
        setButtonBusy(addBtn, true, "Adding…");
        postJson(addUrl, { id: addId }).then(function (res) {
          if (res && res.error) { setButtonBusy(addBtn, false); showToast(res.error); return; }
          showToast((res && res.message) || "Added to Radarr.");
          setTimeout(function () { window.location.reload(); }, 450);
        }).catch(function (err) {
          setButtonBusy(addBtn, false);
          showToast((err && err.message) || "Couldn’t add to Radarr.");
        });
        return;
      }
      var keepBtn = ev.target.closest("[data-keep-direct]");
      if (keepBtn && keepUrl) {
        ev.preventDefault();
        ev.stopPropagation();
        if (keepBtn.disabled) return;
        var payload = {
          id: keepBtn.getAttribute("data-id") || "",
          kept: true,
          title: keepBtn.getAttribute("data-title") || "",
          subtitle: keepBtn.getAttribute("data-subtitle") || "",
          kind: keepBtn.getAttribute("data-kind") || "",
          bytes: Number(keepBtn.getAttribute("data-bytes") || 0),
          path: keepBtn.getAttribute("data-path") || "",
        };
        if (!payload.id) return;
        keepBtn.disabled = true;
        keepBtn.setAttribute("aria-pressed", "true");
        postJson(keepUrl, payload).then(function (res) {
          if (res && res.error) {
            keepBtn.disabled = false;
            keepBtn.setAttribute("aria-pressed", "false");
            showToast(res.error);
            return;
          }
          showToast("Kept " + (payload.title || "item"));
          var row = keepBtn.closest("li");
          if (row) {
            var list = row.parentElement;
            var panel = row.closest("[data-swap-panel]");
            var panelKey = panel ? panel.getAttribute("data-swap-panel") : "";
            row.classList.add("is-leaving");
            setTimeout(function () {
              row.remove();
              if (panelKey) {
                var remaining = panel ? $$("li", panel).length : 0;
                var cntEl = $('[data-swap-tab-count="' + CSS.escape(panelKey) + '"]');
                if (cntEl) cntEl.textContent = String(remaining);
                if (remaining === 0) {
                  window.location.reload();
                  return;
                }
              } else if (list && !$$("li", list).length) {
                window.location.reload();
                return;
              }
              if (typeof updateSwapSummary === "function") {
                try { updateSwapSummary(); } catch (e) {}
              }
            }, 190);
          } else {
            setTimeout(function () { window.location.reload(); }, 250);
          }
        }).catch(function (err) {
          keepBtn.disabled = false;
          keepBtn.setAttribute("aria-pressed", "false");
          showToast((err && err.message) || "Couldn’t keep item.");
        });
        return;
      }
    });
  }

  function initManualSwapSheet() {
    var dialog = $("[data-manual-swap-dialog]");
    var config = $("[data-replace-config]");
    if (!dialog || !config) return;
    var titleEl = $("[data-manual-swap-title]", dialog);
    var subEl = $("[data-manual-swap-sub]", dialog);
    var bodyEl = $("[data-manual-swap-body]", dialog);
    var statusEl = $("[data-manual-swap-status]", dialog);
    var closeBtn = $("[data-manual-swap-close]", dialog);
    var searchUrl = config.getAttribute("data-search") || "";
    var grabUrl = config.getAttribute("data-grab") || "";
    var seq = 0;

    if (closeBtn) closeBtn.addEventListener("click", function () { dialog.close(); });
    dialog.addEventListener("click", function (ev) {
      if (ev.target === dialog) dialog.close();
    });

    function showStatus(text) {
      if (!statusEl) return;
      if (!text) { statusEl.hidden = true; statusEl.textContent = ""; return; }
      statusEl.textContent = text;
      statusEl.hidden = false;
    }

    function openFor(btn) {
      var mySeq = ++seq;
      var id = btn.getAttribute("data-id") || "";
      var title = btn.getAttribute("data-title") || id;
      var bytes = Number(btn.getAttribute("data-bytes") || 0);
      var quality = btn.getAttribute("data-quality") || "";
      var efficient = btn.getAttribute("data-efficient") === "1";
      var swapOne = btn.getAttribute("data-swap-one") === "1";
      var links = [];
      try { links = JSON.parse(btn.getAttribute("data-links-json") || "[]") || []; } catch (e) { links = []; }

      if (titleEl) titleEl.textContent = "Manual swap · " + title;
      if (subEl) subEl.textContent = [bytes ? fmtSize(bytes) : "", quality].filter(Boolean).join(" · ");
      showStatus("");
      bodyEl.textContent = "";
      var loading = el("div", "manual-swap-loading");
      loading.appendChild(el("span", "spinner"));
      loading.appendChild(document.createTextNode("Searching indexers for releases…"));
      bodyEl.appendChild(loading);
      if (typeof dialog.showModal === "function") dialog.showModal(); else dialog.setAttribute("open", "");

      var qs = "id=" + encodeURIComponent(id) + "&efficient=" + (efficient ? "1" : "0") + "&swap=" + (swapOne ? "1" : "0") + "&manual=1";
      fetch(searchUrl + (searchUrl.indexOf("?") >= 0 ? "&" : "?") + qs, { credentials: "same-origin", cache: "no-store" })
        .then(function (resp) {
          return resp.json().catch(function () { return {}; }).then(function (data) {
            if (!resp.ok) {
              var fallbackMsg = resp.status === 504
                ? "Search timed out after 55s waiting for indexers. Try again."
                : ("Search failed (HTTP " + resp.status + ")");
              throw new Error(data.error || fallbackMsg);
            }
            return data;
          });
        })
        .then(function (data) {
          if (mySeq !== seq) return;
          bodyEl.textContent = "";
          var releases = Array.isArray(data.releases) ? data.releases : [];
          if (data.message) {
            bodyEl.appendChild(el("p", "manual-swap-note", data.message));
          }
          if (!releases.length) {
            bodyEl.appendChild(el("p", "card-sub", "No smaller releases were returned right now. You can open this title directly in Radarr/Sonarr or keep it."));
            var actions = el("div", "manual-empty-actions");
            links.forEach(function (lnk) {
              if (!lnk || !lnk.url) return;
              var a = document.createElement("a");
              a.className = "btn btn-small";
              a.href = lnk.url;
              a.target = "_blank";
              a.rel = "noopener noreferrer";
              a.textContent = lnk.label || "Open";
              actions.appendChild(a);
            });
            var kp = el("button", "btn btn-quiet btn-small", "Keep title");
            kp.type = "button";
            kp.addEventListener("click", function () {
              dialog.close();
              var rowBtn = document.querySelector('[data-keep-direct][data-id="' + CSS.escape(id) + '"]');
              if (rowBtn) rowBtn.click();
            });
            actions.appendChild(kp);
            bodyEl.appendChild(actions);
            return;
          }
          var list = el("div", "manual-release-list");
          releases.forEach(function (rel) {
            var card = el("div", "manual-release-card");
            var info = el("div", "manual-release-info");
            var rTitle = el("div", "manual-release-title");
            rTitle.innerHTML = breakableName(rel.title || "Release");
            info.appendChild(rTitle);

            var meta = el("div", "manual-release-meta");
            if (rel.bytes) meta.appendChild(el("span", "act-spec-pill", fmtSize(rel.bytes)));
            if (rel.saved_bytes > 0) meta.appendChild(el("span", "manual-release-save", "Save " + fmtSize(rel.saved_bytes)));
            [rel.resolution, rel.codec, rel.quality, rel.indexer].forEach(function (tok) {
              if (tok) meta.appendChild(el("span", "act-spec-pill", String(tok)));
            });
            if (typeof rel.seeders === "number") meta.appendChild(el("span", "act-spec-pill", rel.seeders + " seed"));
            info.appendChild(meta);

            if (rel.warning) {
              info.appendChild(el("span", "manual-warn-pill", String(rel.warning)));
            }

            var grabBtn = el("button", "btn btn-small " + (rel.warning ? "" : "btn-primary"), "Grab");
            grabBtn.type = "button";
            // Keep raw guid purely in JS closure memory — never put it in the DOM.
            grabBtn.addEventListener("click", function () {
              if (!canDelete()) {
                showStatus(document.body.getAttribute("data-delete-tip") || "Deletion is off until an admin password is set.");
                return;
              }
              setButtonBusy(grabBtn, true, "Grabbing…");
              showStatus("");
              postJson(grabUrl, {
                id: id,
                guid: String(rel.guid || ""),
                indexer_id: Number(rel.indexer_id || 0),
                episodes: Array.isArray(rel.episodes) ? rel.episodes : null,
                release: {
                  title: String(rel.title || ""),
                  bytes: Number(rel.bytes || 0),
                  saved_bytes: Number(rel.saved_bytes || 0),
                  quality: String(rel.quality || ""),
                  codec: String(rel.codec || ""),
                  resolution: String(rel.resolution || ""),
                  indexer: String(rel.indexer || ""),
                  seeders: Number(rel.seeders || 0),
                  custom_format_score: Number(rel.custom_format_score || 0),
                  swap_mode: swapOne ? "oversized" : "older",
                }
              }).then(function (res) {
                if (res && res.error) { setButtonBusy(grabBtn, false); showStatus(res.error); return; }
                dialog.close();
                showToast((res && res.message) || ("Grabbed release for " + title));
                pollSwapJobs();
              }).catch(function (err) {
                setButtonBusy(grabBtn, false);
                showStatus((err && err.message) || "Couldn’t grab this release.");
              });
            });
            card.appendChild(info);
            card.appendChild(grabBtn);
            list.appendChild(card);
          });
          bodyEl.appendChild(list);
        })
        .catch(function (err) {
          if (mySeq !== seq) return;
          bodyEl.textContent = "";
          bodyEl.appendChild(el("p", "manual-swap-note", (err && err.message) || "Search failed."));
        });
    }

    document.addEventListener("click", function (ev) {
      var btn = ev.target.closest("[data-manual-swap]");
      if (!btn) return;
      ev.preventDefault();
      openFor(btn);
    });
  }

  initShell();
  pollSwapJobs();
  initActivityPolling();
  initActivityLogFilter();
  initActivityDetail();
  initActivityCancel();
  initSwapSubtabs();
  initSwapIgnore();
  initManualSwapSheet();
  initTheme();
  initRefresh();
  initReplace();
  initSelectAll();
  if (page === "overview") {
    initOverview();
    initLook();
  }
  var currentTab = $(".reclaim-tabs a[aria-current='page']");
  if (currentTab && currentTab.scrollIntoView) currentTab.scrollIntoView({ inline: "center", block: "nearest" });
  if (page === "reclaim") {
    initReclaim();
    initLook();
  }
  if (page === "fixes") initFixes();

  function initFixes() {
    var root = $("[data-fixes-root]") || document;
    var run = $("[data-fix-run]");
    var dock = $("[data-fix-dock]");
    if (!run || !dock) return;
    var sheet = $("[data-fix-sheet]");
    var banner = $("[data-fix-banner]");
    var bannerText = $("[data-fix-banner-text]");
    var bannerSpin = $("[data-fix-banner-spinner]");
    var bannerDismiss = $("[data-fix-banner-dismiss]");
    var chosen = [];
    var chosenGroup = "";
    var handledResults = {};

    function apiUrl(attr) {
      return (root.getAttribute && root.getAttribute(attr)) || dock.getAttribute(attr) || "";
    }
    function activeGroup() {
      return $("[data-fix-group]:not([hidden])") || document;
    }
    function activeKey() {
      var group = activeGroup();
      return group && group.getAttribute ? (group.getAttribute("data-fix-group") || "") : "";
    }
    function selected() {
      return $$("[data-fix-item]:checked", activeGroup()).map(function (box) { return box.value; });
    }
    function clearSelection() {
      $$("[data-fix-item]").forEach(function (box) { box.checked = false; });
      $$("[data-fix-all]").forEach(function (box) { box.checked = false; });
    }
    function updateNavBadge(count) {
      $$('a[href$="/fixes"]').forEach(function (link) {
        var badge = $(".nav-count", link);
        if (count > 0) {
          if (!badge) {
            badge = document.createElement("span");
            badge.className = "nav-count";
            link.appendChild(badge);
          }
          badge.textContent = String(count);
        } else if (badge) {
          badge.remove();
        }
      });
    }
    var pollTimer = null;
    var pollActive = false;
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && pollActive && !pollTimer) poll();
    });

    function recalcGroupCounts(groupKey) {
      var escKey = CSS.escape(groupKey);
      var sec = $('[data-fix-group="' + escKey + '"]');
      if (!sec) return;
      var activeRows = $$('[data-fix-list="' + escKey + '"] > .fix-item:not(.is-removed)', sec);
      var decisionRows = $$('[data-fix-decision-list="' + escKey + '"] > .fix-item:not(.is-removed)', sec);
      var total = activeRows.length + decisionRows.length;
      var bytes = 0;
      activeRows.concat(decisionRows).forEach(function (li) {
        bytes += +li.getAttribute("data-bytes") || 0;
      });
      sec.setAttribute("data-group-count", String(total));
      sec.setAttribute("data-group-bytes", String(bytes));
      var meta = $("[data-fix-group-meta]", sec);
      if (meta) meta.textContent = total + " · " + fmtSize(bytes);
      var tabBadge = $('[data-fix-tab-count="' + escKey + '"]');
      if (tabBadge) {
        if (total > 0) tabBadge.textContent = String(total);
        else tabBadge.remove();
      }
      var decBadge = $('[data-decision-count="' + escKey + '"]');
      if (decBadge) decBadge.textContent = String(decisionRows.length);
      var decBox = $('[data-fix-decision="' + escKey + '"]');
      if (decBox && decisionRows.length === 0) decBox.hidden = true;
      var fixable = $$('.fix-item[data-selectable="1"]:not(.is-removed)').length;
      updateNavBadge(fixable);
    }
    function refresh() {
      var ids = selected();
      var bytes = 0;
      $$("[data-fix-item]:checked", activeGroup()).forEach(function (box) {
        var row = box.closest("[data-bytes]");
        bytes += row ? +row.getAttribute("data-bytes") || 0 : 0;
      });
      dock.hidden = !ids.length;
      $("[data-fix-dock-label]").textContent = ids.length
        ? ("Fix " + ids.length + " item" + (ids.length === 1 ? "" : "s") + " · " + fmtSize(bytes))
        : "";
      keepClearOfDock(dock);
    }
    if (bannerDismiss) {
      bannerDismiss.addEventListener("click", function () { if (banner) banner.hidden = true; });
    }
    function setBanner(text, spinning) {
      if (!banner || !bannerText) return;
      banner.hidden = false;
      bannerText.textContent = text;
      if (bannerSpin) bannerSpin.hidden = !spinning;
      if (bannerDismiss) bannerDismiss.hidden = !!spinning;
    }
    function setRowState(id, kind, text, detail) {
      var row = $('.fix-item[data-id="' + CSS.escape(id) + '"]');
      if (!row) return;
      var statusEl = $("[data-fix-row-status]", row);
      var errEl = $("[data-fix-row-error]", row);
      var cb = $("[data-fix-item]", row);
      if (kind === "fixing") {
        row.classList.add("is-fixing");
        if (cb) { cb.disabled = true; cb.checked = false; }
        if (errEl) { errEl.hidden = true; errEl.textContent = ""; }
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "fix-row-status is-fixing";
          statusEl.innerHTML = '<span class="spinner" aria-hidden="true"></span> ' + escapeHtml(text || "Fixing…");
        }
      } else if (kind === "fixed") {
        row.classList.remove("is-fixing");
        row.classList.add("is-resolved");
        if (cb) cb.disabled = true;
        if (errEl) errEl.hidden = true;
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "fix-row-status is-done";
          statusEl.textContent = "Fixed";
        }
        var gKey = row.getAttribute("data-group") || "";
        row.classList.add("is-removed");
        setTimeout(function () {
          row.remove();
          if (gKey) recalcGroupCounts(gKey);
          refresh();
        }, 700);
      } else if (kind === "pending") {
        row.classList.remove("is-fixing");
        if (cb) cb.disabled = false;
        if (errEl) errEl.hidden = true;
        if (statusEl) {
          statusEl.hidden = false;
          statusEl.className = "fix-row-status is-pending";
          statusEl.textContent = detail || "Plex is rescanning; this will clear after the next refresh.";
        }
      } else if (kind === "failed") {
        row.classList.remove("is-fixing");
        if (cb) cb.disabled = false;
        if (statusEl) { statusEl.hidden = true; statusEl.textContent = ""; }
        if (errEl) {
          errEl.hidden = false;
          errEl.textContent = (text ? text + ": " : "") + (detail || "Fix failed.");
        }
      }
    }

    $$("[data-fix-tab]").forEach(function (tab) {
      tab.addEventListener("click", function () {
        var key = tab.getAttribute("data-fix-tab");
        $$("[data-fix-tab]").forEach(function (other) {
          other.setAttribute("aria-selected", other === tab ? "true" : "false");
        });
        $$("[data-fix-group]").forEach(function (group) {
          group.hidden = group.getAttribute("data-fix-group") !== key;
        });
        clearSelection();
        refresh();
      });
    });
    document.addEventListener("change", function (ev) {
      if (ev.target && ev.target.matches("[data-fix-item]")) refresh();
    });
    $$("[data-fix-all]").forEach(function (box) {
      box.addEventListener("change", function () {
        var group = box.closest("[data-fix-group]");
        $$("[data-fix-item]", group).forEach(function (item) {
          if (item.hasAttribute("data-ambiguous") || item.disabled) return;
          item.checked = box.checked;
        });
        refresh();
      });
    });
    function send(url, body) {
      body = body || {};
      body.csrf = document.body.getAttribute("data-csrf");
      return fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": body.csrf, "X-Headroom": "1" },
        credentials: "same-origin",
        body: JSON.stringify(body)
      }).then(function (resp) {
        return resp.json().catch(function () { return {}; }).then(function (data) {
          data._ok = resp.ok;
          data._status = resp.status;
          return data;
        });
      });
    }
    run.addEventListener("click", function () {
      chosen = selected();
      chosenGroup = activeKey();
      run.disabled = true;
      send(apiUrl("data-plan"), { ids: chosen, group: chosenGroup }).then(function (data) {
        run.disabled = false;
        if (!data._ok) {
          showToast(data.error || "Couldn’t prepare those fixes. Try again.");
          return;
        }
        $("[data-fix-summary]").textContent = "Fix " + data.count + " item" + (data.count === 1 ? "" : "s") + ".";
        var list = $("[data-fix-actions]");
        list.textContent = "";
        (data.actions || []).forEach(function (action) {
          var li = document.createElement("li");
          li.textContent = action;
          list.appendChild(li);
        });
        sheet.showModal();
      }).catch(function () {
        run.disabled = false;
        showToast("Couldn’t prepare those fixes. Try again.");
      });
    });
    $$("[data-fix-close]").forEach(function (btn) {
      btn.addEventListener("click", function () { sheet.close(); });
    });
    $("[data-fix-confirm]").addEventListener("click", function () {
      sheet.close();
      handledResults = {};
      var ids = chosen.slice();
      clearSelection();
      refresh();
      ids.forEach(function (id) { setRowState(id, "fixing", "Fixing…"); });
      var previousResults = $("[data-fix-progress]");
      if (previousResults) previousResults.hidden = true;
      setBanner("Fixing " + ids.length + " item" + (ids.length === 1 ? "" : "s") + "…", true);
      showToast("Fixing " + ids.length + " item" + (ids.length === 1 ? "" : "s") + "…");
      send(apiUrl("data-run"), { ids: ids, group: chosenGroup }).then(function (data) {
        if (!data._ok) {
          ids.forEach(function (id) { setRowState(id, "failed", "Error", data.error || "Couldn’t start fix."); });
          setBanner(data.error || "Couldn’t start those fixes.", false);
          showToast(data.error || "Couldn’t start those fixes. Try again.");
          return;
        }
        pollActive = true;
        poll();
      }).catch(function () {
        ids.forEach(function (id) { setRowState(id, "failed", "Error", "Couldn’t reach Headroom."); });
        setBanner("Couldn’t start those fixes.", false);
        showToast("Couldn’t start those fixes. Try again.");
      });
    });
    function schedulePoll(ms) {
      clearTimeout(pollTimer);
      pollTimer = null;
      if (!pollActive || document.hidden) return;
      pollTimer = setTimeout(poll, ms);
    }
    function poll() {
      clearTimeout(pollTimer);
      pollTimer = null;
      if (document.hidden) return;
      fetch(apiUrl("data-status"), { credentials: "same-origin" }).then(function (resp) {
        if (resp.status === 401 || resp.status === 403) {
          pollActive = false;
          throw new Error("Auth required");
        }
        if (!resp.ok) throw new Error("Status unavailable");
        return resp.json().catch(function () { return {}; });
      }).then(function (data) {
        var job = data.job || {};
        (job.item_ids || []).forEach(function (id) {
          if (!handledResults[id] && job.running) {
            setRowState(id, "fixing", job.current_id === id ? "Fixing…" : "Queued…");
          }
        });
        var fixedCount = 0;
        var pendingCount = 0;
        var failCount = 0;
        (job.results || []).forEach(function (row) {
          var id = row.id || "";
          if (row.status === "Fixed") fixedCount++;
          else if (row.pending) pendingCount++;
          else failCount++;
          if (id && !handledResults[id]) {
            handledResults[id] = true;
            if (row.status === "Fixed") setRowState(id, "fixed", "Fixed", row.detail);
            else if (row.pending) setRowState(id, "pending", "Pending", row.detail);
            else setRowState(id, "failed", row.status || "Failed", row.detail);
          }
        });
        if (typeof data.fixable === "number") updateNavBadge(data.fixable);
        if (job.running) {
          pollActive = true;
          setBanner("Fixing " + (job.current || "items") + " (" + (job.done || 0) + " of " + (job.total || 0) + ")…", true);
          schedulePoll(500);
        } else {
          pollActive = false;
          var parts = [];
          if (fixedCount) parts.push("Fixed " + fixedCount);
          if (pendingCount) parts.push(pendingCount + " rescanning");
          if (failCount) parts.push(failCount + " failed");
          var summary = parts.length ? parts.join(" · ") : "Finished";
          setBanner(summary, false);
          showToast(summary);
          var panel = $("[data-fix-progress]");
          if (panel && (job.results || []).length) {
            panel.hidden = false;
            var list = $("[data-fix-results]");
            list.textContent = "";
            (job.results || []).forEach(function (row) {
              var li = document.createElement("li");
              li.className = "row";
              li.textContent = (row.title || "") + " · " + (row.status || "") + (row.detail ? " · " + row.detail : "");
              list.appendChild(li);
            });
          }
        }
      }).catch(function () {
        if (pollActive) schedulePoll(3000);
      });
    }

    function formatTitleYear(title, year) {
      var t = String(title || "").trim();
      var y = year ? String(year).trim() : "";
      if (!y || y === "0") return t;
      var suffix = "(" + y + ")";
      if (t.endsWith(suffix)) return t;
      return t + " " + suffix;
    }

    // Candidate picker & match confirmation
    function renderCandidates(picker, data) {
      var itemId = picker.getAttribute("data-id");
      var kind = picker.getAttribute("data-kind") || "";
      var isTv = data.media === "tv";
      var cands = data.candidates || [];
      if (data.auto_applied && data.confident) {
        applyRowMatched(itemId, data.confident.title, data.confident.year);
        return;
      }
      if (kind === "confirm_show" && cands.length && !picker.getAttribute("data-choosing")) {
        var best = cands[0];
        picker.innerHTML =
          '<div class="fix-show-card" data-show-confirm>' +
          (best.poster ? '<img class="fix-cand-poster" width="40" height="60" src="' + escapeHtml(best.poster) + '" alt="" loading="lazy">' : '') +
          '<div class="fix-cand-info"><strong class="fix-cand-title">' + escapeHtml(formatTitleYear(best.title, best.year)) + '</strong>' +
          (best.network ? '<span class="fix-cand-meta">' + escapeHtml(best.network) + '</span>' : '') + '</div>' +
          '<div class="fix-show-actions">' +
          '<button type="button" class="btn btn-small btn-primary" data-pick-match data-id="' + escapeHtml(itemId) + '" data-tvdb="' + escapeHtml(String(best.tvdb_id || "")) + '" data-title="' + escapeHtml(best.title) + '" data-year="' + escapeHtml(String(best.year || 0)) + '">This is right</button>' +
          '<button type="button" class="btn btn-small btn-quiet" data-choose-another data-id="' + escapeHtml(itemId) + '">Choose another</button>' +
          '</div></div><div class="fix-picker-alt" data-picker-alt hidden></div>';
        return;
      }
      var listHtml = cands.length
        ? '<ul class="fix-cand-list" data-cand-list>' + cands.map(function (c) {
            var idAttr = isTv ? ('data-tvdb="' + escapeHtml(String(c.tvdb_id || "")) + '"') : ('data-tmdb="' + escapeHtml(String(c.tmdb_id || "")) + '"');
            return '<li class="fix-cand">' +
              (c.poster ? '<img class="fix-cand-poster" width="40" height="60" src="' + escapeHtml(c.poster) + '" alt="" loading="lazy">' : '') +
              '<div class="fix-cand-info"><strong class="fix-cand-title">' + escapeHtml(formatTitleYear(c.title, c.year)) + '</strong>' +
              (c.network ? '<span class="fix-cand-meta">' + escapeHtml(c.network) + '</span>' : (c.overview ? '<span class="fix-cand-meta">' + escapeHtml(c.overview) + '</span>' : '')) +
              '</div><button type="button" class="btn btn-small" data-pick-match data-id="' + escapeHtml(itemId) + '" ' + idAttr + ' data-title="' + escapeHtml(c.title) + '" data-year="' + escapeHtml(String(c.year || 0)) + '">Choose</button></li>';
          }).join("") + '</ul>'
        : '<p class="card-sub">No matching titles found.</p>';
      var target = $("[data-picker-alt]", picker);
      var searchHtml = '<div class="fix-search-row">' +
        '<input type="search" class="fix-search-input" data-picker-query placeholder="Search ' + (isTv ? 'Sonarr' : 'Radarr') + '…" value="' + escapeHtml(data.query || "") + '">' +
        '<button type="button" class="btn btn-small" data-picker-search data-id="' + escapeHtml(itemId) + '">Search</button>' +
        '</div>';
      if (target) {
        target.hidden = false;
        target.innerHTML = listHtml + searchHtml;
      } else {
        picker.innerHTML = '<p class="fix-picker-head">Choose the right ' + (isTv ? 'show in Sonarr' : 'film in Radarr') + ':</p>' + listHtml + searchHtml;
      }
    }

    function loadCandidates(picker, query) {
      var itemId = picker.getAttribute("data-id");
      if (!itemId) return;
      var ticket = (picker._candTicket || 0) + 1;
      picker._candTicket = ticket;
      var url = apiUrl("data-candidates") + "?id=" + encodeURIComponent(itemId) + (query ? "&q=" + encodeURIComponent(query) : "");
      fetch(url, { credentials: "same-origin" })
        .then(function (resp) { return resp.json().catch(function () { return { error: "Couldn’t look up matches." }; }); })
        .then(function (data) {
          if (picker._candTicket !== ticket) return;
          picker.setAttribute("data-loaded", "1");
          if (data.error) {
            picker.innerHTML = '<p class="fix-row-error">' + escapeHtml(data.error) + '</p>';
            return;
          }
          renderCandidates(picker, data);
        }).catch(function () {
          if (picker._candTicket !== ticket) return;
          picker.innerHTML = '<p class="fix-row-error">Couldn’t look up matches.</p>';
        });
    }

    function applyRowMatched(itemId, title, year) {
      var row = $('.fix-item[data-id="' + CSS.escape(itemId) + '"]');
      if (!row) return;
      var gKey = row.getAttribute("data-group") || "";
      row.setAttribute("data-selectable", "1");
      row.setAttribute("data-warning-kind", "");
      row.classList.remove("fix-decision-item");
      var pill = $("[data-fix-pill]", row);
      if (pill) pill.remove();
      var warn = $(".fix-warn-btn", row);
      if (warn) warn.remove();
      var cb = $("[data-fix-item]", row);
      if (!cb) {
        var rowMain = $(".item-row", row) || $(".item-head", row) || $(".row", row) || row;
        var label = document.createElement("label");
        label.className = "check";
        cb = document.createElement("input");
        cb.type = "checkbox";
        cb.setAttribute("data-fix-item", "");
        cb.value = itemId;
        var sr = el("span", "sr-only", "Select " + (title || itemId));
        label.appendChild(cb);
        label.appendChild(sr);
        rowMain.insertBefore(label, rowMain.firstChild);
      }
      cb.removeAttribute("data-ambiguous");
      cb.disabled = false;
      cb.checked = true;
      if (gKey && row.closest("[data-fix-decision-list]")) {
        var activeList = $('[data-fix-list="' + CSS.escape(gKey) + '"]');
        if (activeList) {
          activeList.hidden = false;
          activeList.appendChild(row);
        }
      }
      var picker = $("[data-fix-picker]", row);
      if (picker) {
        picker.innerHTML = '<p class="fix-matched-note">Matched to <strong>' + escapeHtml(formatTitleYear(title, year)) + '</strong>. Ready to fix.</p>';
      }
      if (gKey) recalcGroupCounts(gKey);
      refresh();
      showToast("Matched to " + (title || "title") + (year ? " (" + year + ")" : ""));
    }

    document.addEventListener("keydown", function (ev) {
      if (ev.key !== "Enter") return;
      var input = ev.target && ev.target.closest ? ev.target.closest("[data-picker-query]") : null;
      if (!input) return;
      ev.preventDefault();
      var picker = input.closest("[data-fix-picker]");
      var searchBtn = picker && $("[data-picker-search]", picker);
      if (searchBtn) searchBtn.click();
    });

    document.addEventListener("click", function (ev) {
      var rowBtn = ev.target.closest(".fix-item .item-main[aria-controls]");
      if (rowBtn) {
        var detail = document.getElementById(rowBtn.getAttribute("aria-controls"));
        var picker = detail && $("[data-fix-picker]", detail);
        if (picker && picker.getAttribute("data-loaded") !== "1") {
          loadCandidates(picker, "");
        }
        return;
      }
      var pickBtn = ev.target.closest("[data-pick-match]");
      if (pickBtn) {
        var id = pickBtn.getAttribute("data-id");
        var payload = {
          id: id,
          tmdb_id: pickBtn.getAttribute("data-tmdb") || "",
          tvdb_id: pickBtn.getAttribute("data-tvdb") || "",
          title: pickBtn.getAttribute("data-title") || "",
          year: +(pickBtn.getAttribute("data-year") || 0)
        };
        pickBtn.disabled = true;
        send(apiUrl("data-match"), payload).then(function (data) {
          if (!data._ok) {
            pickBtn.disabled = false;
            showToast(data.error || "Couldn’t save match.");
            return;
          }
          applyRowMatched(id, payload.title, payload.year);
          if (typeof data.fixable === "number") updateNavBadge(data.fixable);
        }).catch(function () {
          pickBtn.disabled = false;
          showToast("Couldn’t save match.");
        });
        return;
      }
      var anotherBtn = ev.target.closest("[data-choose-another]");
      if (anotherBtn) {
        var picker = anotherBtn.closest("[data-fix-picker]");
        if (picker) {
          picker.setAttribute("data-choosing", "1");
          loadCandidates(picker, "");
        }
        return;
      }
      var searchBtn = ev.target.closest("[data-picker-search]");
      if (searchBtn) {
        var picker = searchBtn.closest("[data-fix-picker]");
        var input = picker && $("[data-picker-query]", picker);
        if (picker) {
          picker.setAttribute("data-choosing", "1");
          loadCandidates(picker, input ? input.value.trim() : "");
        }
        return;
      }
      function appendIgnoredRow(id, title, path, groupLabel) {
        var ignBox = $("[data-fix-ignored]");
        var ignList = $("[data-fix-ignored-list]");
        if (!ignBox || !ignList) return;
        if ($('.fix-ignored-row[data-ignored-id="' + CSS.escape(id) + '"]', ignList)) return;
        ignBox.hidden = false;
        var li = document.createElement("li");
        li.className = "row fix-ignored-row";
        li.setAttribute("data-ignored-id", id);
        var subText = (groupLabel && path) ? (groupLabel + " · " + path) : (groupLabel || path || "");
        li.innerHTML = '<span class="row-text"><span class="row-title">' + escapeHtml(title) + '</span>' +
          (subText ? '<span class="row-sub">' + escapeHtml(subText) + '</span>' : '') + '</span>' +
          '<button type="button" class="btn btn-small btn-quiet" data-fix-unignore="' + escapeHtml(id) + '">Un-ignore</button>';
        ignList.appendChild(li);
        var cnt = $("[data-ignored-count]");
        if (cnt) cnt.textContent = String($$(".fix-ignored-row", ignList).length);
      }
      var dockIgnoreBtn = ev.target.closest("[data-fix-dock-ignore]");
      if (dockIgnoreBtn) {
        var ids = selected().filter(Boolean);
        if (!ids.length) return;
        dockIgnoreBtn.disabled = true;
        send(apiUrl("data-ignore"), { ids: ids, ignored: true }).then(function (data) {
          dockIgnoreBtn.disabled = false;
          if (!data._ok) {
            showToast(data.error || "Couldn’t keep selected items.");
            return;
          }
          var metaById = {};
          (data.items || []).forEach(function (it) { if (it && it.id) metaById[it.id] = it; });
          var touchedGroups = {};
          ids.forEach(function (id) {
            var row = $('.fix-item[data-id="' + CSS.escape(id) + '"]');
            var title = (metaById[id] && metaById[id].title) || (row ? (row.getAttribute("data-title") || id) : id);
            var gKey = row ? (row.getAttribute("data-group") || "") : "";
            var path = (metaById[id] && metaById[id].path) || (row ? (row.getAttribute("data-path") || "") : "");
            var gLabel = (metaById[id] && metaById[id].group_label) || "";
            if (row) {
              row.classList.add("is-removed");
              row.remove();
              if (gKey) touchedGroups[gKey] = true;
            }
            appendIgnoredRow(id, title, path, gLabel);
          });
          Object.keys(touchedGroups).forEach(function (gk) { recalcGroupCounts(gk); });
          if (typeof data.fixable === "number") updateNavBadge(data.fixable);
          refresh();
          showToast("Kept " + ids.length + " item" + (ids.length === 1 ? "" : "s"));
        }).catch(function () {
          dockIgnoreBtn.disabled = false;
          showToast("Couldn’t keep selected items.");
        });
        return;
      }
      var ignoreBtn = ev.target.closest("[data-fix-ignore]");
      if (ignoreBtn) {
        var id = ignoreBtn.getAttribute("data-fix-ignore");
        var row = $('.fix-item[data-id="' + CSS.escape(id) + '"]');
        var title = row ? (row.getAttribute("data-title") || id) : id;
        var gKey = row ? (row.getAttribute("data-group") || "") : "";
        var path = row ? (row.getAttribute("data-path") || "") : "";
        ignoreBtn.disabled = true;
        ignoreBtn.setAttribute("aria-pressed", "true");
        send(apiUrl("data-ignore"), { id: id, ignored: true }).then(function (data) {
          if (!data._ok) {
            ignoreBtn.disabled = false;
            ignoreBtn.setAttribute("aria-pressed", "false");
            showToast(data.error || "Couldn’t keep item.");
            return;
          }
          var meta = (data.items && data.items[0]) || {};
          if (row) {
            row.classList.add("is-removed");
            row.remove();
            if (gKey) recalcGroupCounts(gKey);
          }
          appendIgnoredRow(id, meta.title || title, meta.path || path, meta.group_label || "");
          if (typeof data.fixable === "number") updateNavBadge(data.fixable);
          refresh();
          showToast("Kept " + title);
        }).catch(function () {
          ignoreBtn.disabled = false;
          ignoreBtn.setAttribute("aria-pressed", "false");
          showToast("Couldn’t keep item.");
        });
        return;
      }
      var unignoreBtn = ev.target.closest("[data-fix-unignore]");
      if (unignoreBtn) {
        var id = unignoreBtn.getAttribute("data-fix-unignore");
        unignoreBtn.disabled = true;
        send(apiUrl("data-ignore"), { id: id, ignored: false }).then(function (data) {
          if (!data._ok) {
            unignoreBtn.disabled = false;
            showToast(data.error || "Couldn’t restore item.");
            return;
          }
          showToast("Restored item. Reloading…");
          window.location.reload();
        }).catch(function () {
          unignoreBtn.disabled = false;
          showToast("Couldn’t restore item.");
        });
        return;
      }
    });

    if (root.getAttribute && root.getAttribute("data-job-running") === "1") {
      pollActive = true;
      poll();
    }
    refresh();
  }
  if (page === "oversized") initOversized();
  if (document.body.getAttribute("data-reclaim-sub") === "kept") initKept();

  function initKept() {
    var list = $("[data-kept-list]");
    if (!list) return;
    var dock = $("[data-kept-dock]");
    function picked() {
      return $$("[data-kept-pick]:checked", list).filter(function (input) {
        var row = input.closest("[data-id]");
        return !row || !row.classList.contains("is-leaving");
      });
    }
    function paint() {
      var rows = picked();
      if (dock) dock.hidden = !rows.length;
      var count = $("[data-kept-count]");
      if (count) count.textContent = rows.length + " selected";
    }
    $$("[data-kept-pick]", list).forEach(function (input) { input.addEventListener("change", paint); });
    var all = $("[data-select-all-kept]");
    if (all) all.addEventListener("change", function () {
      $$("[data-kept-pick]", list).forEach(function (input) { input.checked = all.checked; });
      paint();
    });
    var clear = $("[data-kept-clear]");
    if (clear) clear.addEventListener("click", function () {
      $$("[data-kept-pick]", list).forEach(function (input) { input.checked = false; });
      if (all) all.checked = false;
      paint();
    });
    function unkeep(ids, triggerBtn) {
      if (!ids.length) return;
      if (triggerBtn) triggerBtn.disabled = true;
      postJson(list.getAttribute("data-unkeep-url"), { ids: ids }).then(function () {
        if (isFixtureMode) {
          ids.forEach(function (id) { delete store.kept[id]; });
          save();
        }
        ids.forEach(function (id) {
          var row = list.querySelector('[data-id="' + CSS.escape(id) + '"]');
          if (!row) return;
          row.classList.add("is-leaving");
          var cb = row.querySelector("[data-kept-pick]");
          if (cb) cb.checked = false;
          setTimeout(function () { row.remove(); paint(); }, 180);
        });
        if (all) all.checked = false;
        paint();
        if (triggerBtn) triggerBtn.disabled = false;
        var status = $("[data-kept-status]");
        if (status) status.textContent = ids.length === 1 ? "Unkept." : ids.length + " titles unkept.";
        setTimeout(function () {
          if (!list.querySelector("[data-id]")) location.reload();
        }, 200);
      }).catch(function (err) {
        if (triggerBtn) triggerBtn.disabled = false;
        var status = $("[data-kept-status]");
        if (status) status.textContent = err.message || "Couldn’t unkeep.";
      });
    }
    list.addEventListener("click", function (ev) {
      var button = ev.target.closest("[data-unkeep]");
      if (!button) return;
      unkeep([button.getAttribute("data-id")], button);
    });
    var bulk = $("[data-kept-unkeep]");
    if (bulk) bulk.addEventListener("click", function () {
      unkeep(picked().map(function (input) { return input.value; }), bulk);
    });
  }
  if (page === "storage") {
    initFolders();
    initRescan();
  }
  if (page === "settings") initNotifications();

  function initNotifications() {
    var root = $("[data-notify]");
    if (!root) return;
    var hint = $("[data-notify-hint]", root);
    var state = $("[data-notify-state]", root);
    var enable = $("[data-notify-enable]", root);
    var test = $("[data-notify-test]", root);
    var list = $("[data-notify-devices]", root);
    var standalone = window.navigator.standalone === true || window.matchMedia("(display-mode: standalone)").matches;
    var ios = /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    if (ios && !standalone && hint) hint.hidden = false;

    function csrf() { return document.body.getAttribute("data-csrf") || ""; }
    function safeJson(resp) { return resp.json().catch(function () { return {}; }); }
    function post(url, body) {
      body = body || {};
      body.csrf = csrf();
      return fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf(), "X-Headroom": "1" },
        credentials: "same-origin",
        body: JSON.stringify(body)
      }).then(function (resp) { return safeJson(resp).then(function (data) { data._ok = resp.ok; return data; }); });
    }
    function label() {
      var ua = navigator.userAgent || "";
      if (ua.indexOf("iPhone") !== -1) return "iPhone";
      if (ua.indexOf("iPad") !== -1) return "iPad";
      if (ua.indexOf("Android") !== -1) return "Android";
      return "This device";
    }
    function renderDevices(devices, currentId) {
      if (!list) return;
      list.innerHTML = "";
      (devices || []).forEach(function (device) {
        var item = el("li", "row");
        var text = el("span", "row-text");
        text.appendChild(el("span", "row-title", device.label || "This device"));
        text.appendChild(el("span", "row-sub", device.current || device.id === currentId ? "On · this device" : "On"));
        var remove = el("button", "btn btn-quiet", "Remove");
        remove.type = "button";
        remove.setAttribute("data-notify-remove", String(device.id));
        item.appendChild(text);
        item.appendChild(remove);
        list.appendChild(item);
      });
    }
    function setEnabled(on) {
      if (state) state.textContent = on ? "Notifications are on for this device." : "Notifications are off on this device.";
      if (enable) enable.hidden = !!on;
      if (test) test.hidden = !on;
    }
    function subscription() {
      if (!("serviceWorker" in navigator) || !("PushManager" in window)) return Promise.resolve(null);
      return navigator.serviceWorker.ready.then(function (reg) { return reg.pushManager.getSubscription(); });
    }
    function refresh() {
      subscription().then(function (sub) {
        var endpoint = sub ? sub.endpoint : "";
        return fetch(root.getAttribute("data-push") + (endpoint ? "?endpoint=" + encodeURIComponent(endpoint) : ""), { credentials: "same-origin" })
          .then(safeJson)
          .then(function (data) {
            var current = (data.devices || []).filter(function (device) { return device.current; })[0];
            setEnabled(!!(sub && current));
            renderDevices(data.devices || []);
          });
      }).catch(function () {});
    }
    function urlBase64(value) {
      var padded = (value + "===".slice((value.length + 3) % 4)).replace(/-/g, "+").replace(/_/g, "/");
      var raw = atob(padded);
      var out = new Uint8Array(raw.length);
      for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
      return out;
    }
    if (enable) enable.addEventListener("click", function () {
      if (ios && !standalone) {
        if (hint) hint.hidden = false;
        if (state) state.textContent = "Add Headroom to the Home Screen first.";
        return;
      }
      if (!("Notification" in window) || !("serviceWorker" in navigator) || !("PushManager" in window)) {
        if (state) state.textContent = "This browser cannot receive notifications.";
        return;
      }
      enable.disabled = true;
      Notification.requestPermission().then(function (permission) {
        if (permission !== "granted") {
          enable.disabled = false;
          if (state) state.textContent = "Notifications are blocked for this device.";
          return;
        }
        return fetch(root.getAttribute("data-push"), { credentials: "same-origin" }).then(safeJson).then(function (info) {
          if (!info.public_key) throw new Error("Missing push key.");
          return navigator.serviceWorker.ready.then(function (reg) {
            return reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: urlBase64(info.public_key) });
          });
        }).then(function (sub) {
          var json = sub.toJSON();
          return post(root.getAttribute("data-subscribe"), { endpoint: json.endpoint, keys: json.keys, label: label() });
        }).then(function (data) {
          enable.disabled = false;
          if (!data._ok) throw new Error(data.error || "Could not save this device.");
          setEnabled(true);
          renderDevices(data.devices || []);
        });
      }).catch(function () {
        enable.disabled = false;
        if (state) state.textContent = "Could not turn on notifications.";
      });
    });
    if (test) test.addEventListener("click", function () {
      test.disabled = true;
      post(root.getAttribute("data-test"), {}).then(function (data) {
        test.disabled = false;
        if (state) state.textContent = data._ok ? "Test notification sent." : (data.error || "The test notification could not be sent.");
      }).catch(function () {
        test.disabled = false;
        if (state) state.textContent = "The test notification could not be sent.";
      });
    });
    if (list) list.addEventListener("click", function (event) {
      var button = event.target.closest("[data-notify-remove]");
      if (!button) return;
      var id = button.getAttribute("data-notify-remove");
      button.disabled = true;
      subscription().then(function (sub) {
        return post(root.getAttribute("data-unsubscribe"), { id: Number(id), endpoint: sub ? sub.endpoint : "" });
      }).then(function () {
        return subscription();
      }).then(function (sub) {
        if (!sub) return null;
        return fetch(root.getAttribute("data-push") + "?endpoint=" + encodeURIComponent(sub.endpoint), { credentials: "same-origin" })
          .then(safeJson)
          .then(function (data) {
            var still = (data.devices || []).some(function (device) { return device.current; });
            if (!still) return sub.unsubscribe();
          });
      }).then(refresh).catch(function () {
        button.disabled = false;
      });
    });
    refresh();
  }

  /* ---- Sign-in settings & Sign out ---- */
  function _b64uToBytes(str) {
    var pad = "=".repeat((4 - (str.length % 4)) % 4);
    var b64 = (str + pad).replace(/-/g, "+").replace(/_/g, "/");
    var raw = atob(b64);
    var out = new Uint8Array(raw.length);
    for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  }

  function _bytesToB64u(buf) {
    var bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    var bin = "";
    for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function _csrfHeader() {
    var csrf = document.body.getAttribute("data-csrf") || "";
    return { "Content-Type": "application/json", "X-CSRF-Token": csrf };
  }

  function _safeJsonResp(r) {
    return r.json().catch(function () { return {}; }).then(function (d) { return { ok: r.ok, data: d }; });
  }

  document.addEventListener("click", function (event) {
    var btn = event.target.closest("[data-sign-out]");
    if (!btn) return;
    var url = btn.getAttribute("data-logout-url");
    if (!url) return;
    btn.disabled = true;
    swapPollStopped = true;
    clearTimeout(swapPollTimer);
    clearTimeout(activityPollTimer);
    fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: _csrfHeader(),
      body: "{}"
    }).then(_safeJsonResp).then(function (res) {
      window.location.replace((res.data && res.data.redirect) || (document.body.getAttribute("data-sw-scope") || "/") + "login");
    }).catch(function () {
      swapPollStopped = false;
      btn.disabled = false;
    });
  });

  function initAuthSettings() {
    var root = document.querySelector("[data-auth-settings]");
    if (!root) return;
    var status = root.querySelector("[data-auth-status]");
    var addBtn = root.querySelector("[data-passkey-add]");
    var pkList = root.querySelector("[data-passkey-list]");
    var pkEmpty = root.querySelector("[data-passkey-empty]");
    var devList = root.querySelector("[data-device-list]");
    var devEmpty = root.querySelector("[data-device-empty]");
    var revokeOthersBtn = root.querySelector("[data-devices-revoke-others]");
    var pkBase = root.getAttribute("data-passkeys-base") || "";
    var devBase = root.getAttribute("data-devices-base") || "";
    var defaultName = root.getAttribute("data-default-passkey-name") || "Passkey";

    function showStatus(msg) {
      if (!status) return;
      if (!msg) { status.hidden = true; status.textContent = ""; return; }
      status.textContent = msg;
      status.hidden = false;
    }

    var esc = escapeHtml;

    function renderPasskeys(rows) {
      if (!pkList) return;
      if (!rows || !rows.length) {
        pkList.innerHTML = "";
        pkList.hidden = true;
        if (pkEmpty) pkEmpty.hidden = false;
        return;
      }
      if (pkEmpty) pkEmpty.hidden = true;
      pkList.hidden = false;
      pkList.innerHTML = rows.map(function (pk) {
        return '<li class="row auth-row" data-passkey-row="' + esc(pk.id) + '">' +
          '<span class="row-text">' +
            '<span class="row-title" data-passkey-name>' + esc(pk.name) + '</span>' +
            '<span class="row-sub">Added ' + esc(pk.created_label) + ' · ' + esc(pk.last_used_label) + '</span>' +
          '</span>' +
          '<span class="auth-actions">' +
            '<button type="button" class="btn btn-quiet btn-small" data-passkey-rename="' + esc(pk.id) + '">Rename</button>' +
            '<button type="button" class="btn btn-quiet btn-small auth-remove" data-passkey-delete="' + esc(pk.id) + '">Remove</button>' +
          '</span>' +
        '</li>';
      }).join("");
    }

    function renderDevices(rows) {
      if (!devList) return;
      var others = 0;
      (rows || []).forEach(function (d) { if (!d.current) others += 1; });
      if (revokeOthersBtn) revokeOthersBtn.hidden = others === 0;
      if (!rows || !rows.length) {
        devList.innerHTML = "";
        devList.hidden = true;
        if (devEmpty) devEmpty.hidden = false;
        return;
      }
      if (devEmpty) devEmpty.hidden = true;
      devList.hidden = false;
      devList.innerHTML = rows.map(function (dev) {
        var badge = dev.current ? ' <span class="auth-badge">This device</span>' : '';
        var ip = dev.ip ? ' · ' + esc(dev.ip) : '';
        return '<li class="row auth-row" data-device-row="' + esc(dev.id) + '">' +
          '<span class="row-text">' +
            '<span class="row-title">' + esc(dev.name) + badge + '</span>' +
            '<span class="row-sub">Last seen ' + esc(dev.last_seen_label) + ip + '</span>' +
          '</span>' +
          '<span class="auth-actions">' +
            '<button type="button" class="btn btn-quiet btn-small auth-remove" data-device-revoke="' + esc(dev.id) + '">Sign out</button>' +
          '</span>' +
        '</li>';
      }).join("");
    }

    if (addBtn) {
      if (typeof window.PublicKeyCredential === "undefined" || !navigator.credentials || !window.isSecureContext) {
        addBtn.disabled = true;
        addBtn.title = "Passkeys require HTTPS on a supported browser.";
      }
      addBtn.addEventListener("click", function () {
        showStatus("");
        addBtn.disabled = true;
        fetch(root.getAttribute("data-register-options"), {
          method: "POST",
          credentials: "same-origin",
          headers: _csrfHeader(),
          body: "{}"
        }).then(function (r) {
          if (!r.ok) throw new Error("Could not start passkey registration.");
          return r.json().catch(function () { throw new Error("Could not start passkey registration."); });
        }).then(function (opts) {
          var pub = Object.assign({}, opts);
          pub.challenge = _b64uToBytes(opts.challenge);
          pub.user = Object.assign({}, opts.user, { id: _b64uToBytes(opts.user.id) });
          if (Array.isArray(opts.excludeCredentials)) {
            pub.excludeCredentials = opts.excludeCredentials.map(function (c) {
              return Object.assign({}, c, { id: _b64uToBytes(c.id) });
            });
          }
          return navigator.credentials.create({ publicKey: pub });
        }).then(function (cred) {
          if (!cred) throw new Error("Passkey setup cancelled.");
          var resp = cred.response;
          var serialized = {
            id: cred.id,
            rawId: _bytesToB64u(cred.rawId),
            type: cred.type,
            response: {
              clientDataJSON: _bytesToB64u(resp.clientDataJSON),
              attestationObject: _bytesToB64u(resp.attestationObject)
            }
          };
          if (typeof resp.getTransports === "function") serialized.response.transports = resp.getTransports();
          if (cred.authenticatorAttachment) serialized.authenticatorAttachment = cred.authenticatorAttachment;
          return fetch(root.getAttribute("data-register-verify"), {
            method: "POST",
            credentials: "same-origin",
            headers: _csrfHeader(),
            body: JSON.stringify({ credential: serialized, name: defaultName })
          }).then(_safeJsonResp);
        }).then(function (res) {
          addBtn.disabled = false;
          if (!res.ok || !res.data.ok) throw new Error((res.data && res.data.error) || "Could not save passkey.");
          renderPasskeys(res.data.passkeys || []);
          showStatus("Passkey added.");
        }).catch(function (err) {
          addBtn.disabled = false;
          if (err && (err.name === "AbortError" || err.name === "NotAllowedError")) return;
          showStatus((err && err.message) || "Could not add passkey.");
        });
      });
    }

    if (pkList) {
      pkList.addEventListener("click", function (event) {
        var ren = event.target.closest("[data-passkey-rename]");
        if (ren) {
          var id = ren.getAttribute("data-passkey-rename");
          var row = pkList.querySelector('[data-passkey-row="' + CSS.escape(id) + '"]');
          var current = row && row.querySelector("[data-passkey-name]") ? row.querySelector("[data-passkey-name]").textContent : "";
          var next = window.prompt("Rename passkey", current || "");
          if (next === null) return;
          next = next.trim();
          if (!next) return;
          ren.disabled = true;
          fetch(pkBase.replace("__ID__", encodeURIComponent(id)), {
            method: "PATCH",
            credentials: "same-origin",
            headers: _csrfHeader(),
            body: JSON.stringify({ name: next })
          }).then(_safeJsonResp).then(function (res) {
            ren.disabled = false;
            if (res.ok && res.data.ok) {
              renderPasskeys(res.data.passkeys || []);
              showStatus("Passkey renamed.");
            } else {
              showStatus((res.data && res.data.error) || "Could not rename passkey.");
            }
          }).catch(function () {
            ren.disabled = false;
            showStatus("Could not rename passkey.");
          });
          return;
        }
        var del = event.target.closest("[data-passkey-delete]");
        if (del) {
          var delId = del.getAttribute("data-passkey-delete");
          if (!window.confirm("Remove this passkey? You can still sign in with your password or another passkey.")) return;
          del.disabled = true;
          fetch(pkBase.replace("__ID__", encodeURIComponent(delId)), {
            method: "DELETE",
            credentials: "same-origin",
            headers: _csrfHeader()
          }).then(_safeJsonResp).then(function (res) {
            del.disabled = false;
            if (res.ok && res.data.ok) {
              renderPasskeys(res.data.passkeys || []);
              showStatus("Passkey removed.");
            } else {
              showStatus((res.data && res.data.error) || "Could not remove passkey.");
            }
          }).catch(function () {
            del.disabled = false;
            showStatus("Could not remove passkey.");
          });
        }
      });
    }

    if (devList) {
      devList.addEventListener("click", function (event) {
        var rev = event.target.closest("[data-device-revoke]");
        if (!rev) return;
        var devId = rev.getAttribute("data-device-revoke");
        rev.disabled = true;
        fetch(devBase.replace("__ID__", encodeURIComponent(devId)), {
          method: "DELETE",
          credentials: "same-origin",
          headers: _csrfHeader()
        }).then(_safeJsonResp).then(function (res) {
          if (res.ok && res.data.ok) {
            if (res.data.signed_out_self && res.data.redirect) {
              window.location.replace(res.data.redirect);
              return;
            }
            renderDevices(res.data.devices || []);
            showStatus("Device signed out.");
          } else {
            rev.disabled = false;
            showStatus((res.data && res.data.error) || "Could not sign out device.");
          }
        }).catch(function () {
          rev.disabled = false;
          showStatus("Could not sign out device.");
        });
      });
    }

    if (revokeOthersBtn) {
      revokeOthersBtn.addEventListener("click", function () {
        if (!window.confirm("Sign out all other devices? This device will stay signed in.")) return;
        revokeOthersBtn.disabled = true;
        fetch(root.getAttribute("data-revoke-others"), {
          method: "POST",
          credentials: "same-origin",
          headers: _csrfHeader(),
          body: "{}"
        }).then(_safeJsonResp).then(function (res) {
          revokeOthersBtn.disabled = false;
          if (res.ok && res.data.ok) {
            renderDevices(res.data.devices || []);
            showStatus("Signed out other devices.");
          } else {
            showStatus((res.data && res.data.error) || "Could not sign out other devices.");
          }
        }).catch(function () {
          revokeOthersBtn.disabled = false;
          showStatus("Could not sign out other devices.");
        });
      });
    }
  }
  initAuthSettings();

})();
