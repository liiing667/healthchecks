(function () {
    "use strict";

    var widget = document.getElementById("maintenance-widget");
    var dataNode = document.getElementById("maintenance-summary-data");
    if (!widget || !dataNode) {
        return;
    }

    var summary = JSON.parse(dataNode.textContent || "{}");
    var statusUrl = widget.getAttribute("data-status-url");
    var activeCard = document.getElementById("maintenance-active-card");
    var emptyCard = document.getElementById("maintenance-empty-card");
    var title = document.getElementById("maintenance-title");
    var ends = document.getElementById("maintenance-ends");
    var countdown = document.getElementById("maintenance-countdown");

    function pad(value) {
        return String(value).padStart(2, "0");
    }

    function formatRemaining(seconds) {
        seconds = Math.max(0, Number(seconds) || 0);
        var hours = Math.floor(seconds / 3600);
        var minutes = Math.floor((seconds % 3600) / 60);
        var secs = seconds % 60;
        if (hours > 0) {
            return hours + ":" + pad(minutes) + ":" + pad(secs);
        }
        return pad(minutes) + ":" + pad(secs);
    }

    function formatUtc(iso) {
        if (!iso) {
            return "";
        }
        return String(iso).replace("T", " ").slice(0, 19);
    }

    function render(data) {
        summary = data || summary;
        var isActive = !!summary.active;
        widget.setAttribute("data-active", isActive ? "true" : "false");

        if (activeCard) {
            activeCard.hidden = !isActive;
        }
        if (emptyCard) {
            emptyCard.hidden = isActive;
        }
        if (title && summary.name) {
            title.textContent = summary.name;
        }
        if (ends && summary.ends_at) {
            ends.textContent = formatUtc(summary.ends_at);
        }
        if (countdown && summary.ends_at) {
            countdown.setAttribute("data-ends-at", summary.ends_at);
            var remaining = summary.remaining_seconds;
            if (remaining === undefined || remaining === null) {
                remaining = Math.floor(
                    (new Date(summary.ends_at).getTime() - Date.now()) / 1000
                );
            }
            countdown.textContent = formatRemaining(remaining);
        }
    }

    function tick() {
        if (!countdown || !countdown.getAttribute("data-ends-at")) {
            return;
        }
        var endsAt = new Date(countdown.getAttribute("data-ends-at")).getTime();
        if (!isNaN(endsAt)) {
            countdown.textContent = formatRemaining(Math.floor((endsAt - Date.now()) / 1000));
        }
    }

    function refresh() {
        if (!statusUrl) {
            return;
        }
        fetch(statusUrl, {
            method: "GET",
            headers: { Accept: "application/json" },
            credentials: "same-origin",
            cache: "no-store",
        })
            .then(function (response) {
                if (!response.ok) {
                    throw new Error("status " + response.status);
                }
                return response.json();
            })
            .then(function (data) {
                if (!data.maintenance) {
                    return;
                }
                var previousActive = !!summary.active;
                var nextActive = !!data.maintenance.active;
                render(data.maintenance);
                // The management table and action forms are server-rendered.
                // Reload once when the window state transitions so the second
                // open window shows the same start/end/ recovery result.
                if (previousActive !== nextActive) {
                    window.setTimeout(function () {
                        window.location.reload();
                    }, 400);
                }
            })
            .catch(function () {
                // Polling is best-effort; the one-second local countdown keeps
                // the visible remaining time accurate between responses.
            });
    }

    render(summary);
    tick();
    window.setInterval(tick, 1000);
    window.setInterval(refresh, 3000);
    document.addEventListener("visibilitychange", function () {
        if (document.visibilityState === "visible") {
            refresh();
            tick();
        }
    });
})();
