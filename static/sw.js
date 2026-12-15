// Indian Physios service worker: shows phone notifications for new messages.
self.addEventListener("install", function () { self.skipWaiting(); });
self.addEventListener("activate", function (event) { event.waitUntil(self.clients.claim()); });

self.addEventListener("push", function (event) {
    var data = {};
    try { data = event.data ? event.data.json() : {}; } catch (e) { data = {}; }
    var title = data.title || "Indian Physios";
    event.waitUntil(self.registration.showNotification(title, {
        body: data.body || "You have a new message.",
        icon: "/static/images/icon-192.png",
        badge: "/static/images/icon-192.png",
        tag: data.tag || "indian-physios",
        renotify: true,
        data: { url: data.url || "/messages" }
    }));
});

self.addEventListener("notificationclick", function (event) {
    event.notification.close();
    var target = new URL((event.notification.data && event.notification.data.url) || "/messages", self.location.origin).href;
    event.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (list) {
        for (var i = 0; i < list.length; i++) {
            if (list[i].url.indexOf(self.location.origin) === 0 && "focus" in list[i]) {
                return list[i].navigate(target).then(function (c) { return (c || list[i]).focus(); });
            }
        }
        return self.clients.openWindow(target);
    }));
});
