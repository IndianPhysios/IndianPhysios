// "Phone notifications" card: lets a signed-in physio turn on web push for this device.
(function () {
    var card = document.querySelector("[data-push-card]");
    if (!card) return;
    var key = card.getAttribute("data-key");
    var csrf = card.getAttribute("data-csrf");
    var status = card.querySelector("[data-push-status]");

    function show(state, message) {
        card.querySelectorAll("[data-push-when]").forEach(function (el) {
            el.hidden = el.getAttribute("data-push-when").split(" ").indexOf(state) === -1;
        });
        card.setAttribute("data-state", state);
        status.textContent = message || "";
    }

    function keyBytes(base64) {
        var padded = (base64 + "===".slice((base64.length + 3) % 4)).replace(/-/g, "+").replace(/_/g, "/");
        var raw = atob(padded), out = new Uint8Array(raw.length);
        for (var i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
        return out;
    }

    function post(url, body) {
        return fetch(url, {
            method: "POST",
            credentials: "same-origin",
            headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
            body: JSON.stringify(body || {})
        }).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (data) {
                if (!r.ok) throw new Error(data.error || "Something went wrong. Please try again.");
                return data;
            });
        });
    }

    var isIOS = /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
    var standalone = window.matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
    var supported = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;

    if (!supported) {
        show(isIOS && !standalone ? "ios-install" : "unsupported");
        return;
    }

    var registration = navigator.serviceWorker.register("/sw.js");

    function refresh() {
        if (Notification.permission === "denied") { show("blocked"); return; }
        registration.then(function (reg) { return reg.pushManager.getSubscription(); }).then(function (sub) {
            show(sub ? "on" : "off");
        }).catch(function () { show("off"); });
    }

    card.querySelector("[data-push-on]").addEventListener("click", function () {
        show("working", "Turning on…");
        Notification.requestPermission().then(function (permission) {
            if (permission !== "granted") { refresh(); return; }
            return navigator.serviceWorker.ready.then(function (reg) {
                return reg.pushManager.getSubscription().then(function (existing) {
                    return existing || reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(key) });
                });
            }).then(function (sub) {
                return post("/push/subscribe", sub.toJSON());
            }).then(function () {
                show("on", "Done. You'll get an alert on this device for new messages.");
            });
        }).catch(function (err) { show("off", err.message || "Couldn't turn on notifications."); });
    });

    card.querySelector("[data-push-test]").addEventListener("click", function () {
        status.textContent = "Sending a test…";
        post("/push/test").then(function () {
            status.textContent = "Test sent. It should arrive in a few seconds.";
        }).catch(function (err) { status.textContent = err.message; });
    });

    card.querySelector("[data-push-off]").addEventListener("click", function () {
        show("working", "Turning off…");
        registration.then(function (reg) { return reg.pushManager.getSubscription(); }).then(function (sub) {
            if (!sub) return;
            return post("/push/unsubscribe", { endpoint: sub.endpoint }).then(function () { return sub.unsubscribe(); });
        }).then(function () { show("off", "Notifications are off for this device."); })
          .catch(function (err) { refresh(); status.textContent = err.message; });
    });

    refresh();
})();
