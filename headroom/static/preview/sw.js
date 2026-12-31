/* App shell only. Pages, login and library data stay network-only and are never cached. */
var VERSION = "__HEADROOM_ASSET_VERSION__";
var CACHE = "headroom-shell-" + VERSION;
var SHELL = [
  "static/preview/preview.css",
  "static/preview/preview.js",
  "static/preview/auth.js",
  "static/preview/icons/icon-180.png",
  "static/preview/icons/icon-192.png",
  "static/preview/icons/icon-512.png",
  "static/preview/icons/icon-maskable-192.png",
  "static/preview/icons/icon-maskable-512.png",
  "static/preview/icons/apple-touch-icon.png"
];

function scopeUrl(path) {
  return new URL(path, self.registration.scope).href;
}

self.addEventListener("install", function (event) {
  event.waitUntil(caches.open(CACHE).then(function (cache) {
    return cache.addAll(SHELL.map(function (path) {
      return new Request(scopeUrl(path) + "?v=" + encodeURIComponent(VERSION), { cache: "reload", credentials: "same-origin" });
    }));
  }).then(function () { return self.skipWaiting(); }));
});

self.addEventListener("activate", function (event) {
  event.waitUntil(caches.keys().then(function (keys) {
    return Promise.all(keys.filter(function (key) { return key !== CACHE; }).map(function (key) {
      return caches.delete(key);
    }));
  }).then(function () { return self.clients.claim(); }));
});

function isApi(url) {
  return url.pathname.indexOf("/api/") !== -1 || url.pathname.indexOf("/art/") !== -1;
}

function isLogin(url) {
  return url.pathname === "/login" || url.pathname.slice(-6) === "/login";
}

function isShell(url) {
  return SHELL.some(function (path) {
    return url.pathname.indexOf("/" + path) !== -1 || url.pathname.slice(-path.length) === path;
  });
}

self.addEventListener("fetch", function (event) {
  var request = event.request;
  if (request.method !== "GET") return;
  var url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (isApi(url)) return;

  var page = request.mode === "navigate" || isLogin(url) || (request.headers.get("accept") || "").indexOf("text/html") !== -1;
  if (page) {
    event.respondWith(fetch(request));
    return;
  }
  if (!isShell(url)) return;
  event.respondWith(fetch(request).then(function (response) {
    var contentType = (response && response.headers && response.headers.get("content-type")) || "";
    if (response && response.ok && !response.redirected && contentType.indexOf("text/html") === -1) {
      var copy = response.clone();
      event.waitUntil(caches.open(CACHE).then(function (cache) { return cache.put(request, copy); }));
    }
    return response;
  }).catch(function () {
    return caches.match(request, { ignoreSearch: true }).then(function (hit) {
      return hit || new Response("Offline", { status: 503, statusText: "Offline" });
    });
  }));
});

self.addEventListener("push", function (event) {
  var data = {};
  try { data = event.data ? event.data.json() : {}; } catch (err) { data = {}; }
  var title = data.title || "Headroom";
  var icon = data.icon || scopeUrl("static/preview/icons/icon-192.png");
  event.waitUntil(self.registration.showNotification(title, {
    body: data.body || "",
    icon: icon,
    badge: icon,
    data: { url: data.url || self.registration.scope }
  }));
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var target = (event.notification.data && event.notification.data.url) || self.registration.scope;
  var absolute;
  try {
    var parsed = new URL(target, self.registration.scope);
    absolute = parsed.origin === self.location.origin ? parsed.href : self.registration.scope;
  } catch (err) {
    absolute = self.registration.scope;
  }
  event.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (windows) {
    for (var i = 0; i < windows.length; i++) {
      var client = windows[i];
      if (client.url.indexOf(self.registration.scope) === 0 && "focus" in client) {
        if ("navigate" in client) {
          return client.navigate(absolute).then(function (navigated) {
            return (navigated || client).focus();
          });
        }
        return client.focus();
      }
    }
    if (self.clients.openWindow) return self.clients.openWindow(absolute);
  }));
});
