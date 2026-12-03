$(function () {
    var base = document.getElementById("base-url").getAttribute("href").slice(0, -1);
    var profileTz = $("#checks-table").data("profile-tz");
    var dateFormatter = new DateFormatter(profileTz);

    function formatDates(container) {
        container.querySelectorAll("tr[data-dt]").forEach(function (row) {
            var dt = new Date(row.dataset.dt * 1000);
            // Reuse the same column layout as log_row.html: n, date, time, ...
            if (row.children[1]) {
                row.children[1].textContent = dateFormatter.formatDate(dt);
            }
            if (row.children[2]) {
                row.children[2].textContent = dateFormatter.formatTime(dt);
            }
        });

        // The global #log rule starts the table hidden to avoid flickering
        // while raw timestamps are converted; reveal it once formatted.
        container.querySelectorAll("table#log").forEach(function (table) {
            table.style.visibility = "visible";
        });
    }

    function setState(panel, state) {
        panel.dataset.state = state;
        $(".check-events-loading", panel).prop("hidden", state != "loading");
        $(".check-events-error", panel).prop("hidden", state != "error");
        $(".check-events-pager", panel).prop("hidden", true);
    }

    // Load one page of events. `append` keeps previously loaded pages and
    // appends older events below them; otherwise the panel is reset.
    function loadEvents(panel, url, cursor, append) {
        setState(panel, "loading");

        // Cancel any in-flight request for this panel so a late response
        // cannot overwrite a newer state.
        if (panel[0]._activeRequest) {
            panel[0]._activeRequest.abort();
        }

        var fullUrl = url + (cursor ? "?cursor=" + encodeURIComponent(cursor) : "");
        var jqXHR = $.ajax({
            url: fullUrl,
            dataType: "json",
            timeout: 2000,
            success: function (data) {
                // A successful response always carries an explicit result:
                // either event rows or an empty-list message. We never turn
                // a failed/aborted request into "no events".
                setState(panel, "ready");

                var body = $(".check-events-body", panel);
                if (!append) {
                    body.empty();
                }

                var wrapper = document.createElement("div");
                wrapper.innerHTML = data.events;
                formatDates(wrapper);

                // The rendered fragment may carry its own "Show More" link
                // pointing at the full event log page. The panel has its own
                // pager, so hide the in-fragment one and reuse its URL.
                var embeddedLink = wrapper.querySelector('p.text-center a');
                var fullLogUrl = embeddedLink
                    ? embeddedLink.getAttribute("href")
                    : null;
                if (embeddedLink) {
                    embeddedLink.closest("p").hidden = true;
                }

                body.append(wrapper);

                // `cursor` is the cursor to use for the *next* page request.
                panel.dataset.cursor = data.next_cursor || "";
                var pager = $(".check-events-pager", panel);
                if (data.has_more && data.next_cursor) {
                    // More pages are available: enable cursor paging
                    pager.prop("hidden", false);
                    $(".show-earlier-events", pager).prop("hidden", false);
                    $(".open-full-log", pager).prop("hidden", true);
                } else {
                    // No further pages: link to the full log page instead
                    $(".show-earlier-events", pager).prop("hidden", true);
                    if (fullLogUrl) {
                        $(".open-full-log", pager)
                            .attr("href", fullLogUrl)
                            .prop("hidden", false);
                        pager.prop("hidden", false);
                    } else {
                        pager.prop("hidden", true);
                    }
                }
            },
            error: function (xhr) {
                if (xhr.readyState === 0 || xhr.statusText === "abort") {
                    // The request was aborted or never sent: this is not a
                    // server result, so do not overwrite data or claim the
                    // event list is empty.
                    return;
                }
                // Preserve any events already shown; only surface the error.
                panel.dataset.state = "error";
                $(".check-events-loading", panel).prop("hidden", true);
                $(".check-events-error", panel).prop("hidden", false);
                $(".check-events-pager", panel).prop("hidden", true);
            },
        });
        panel[0]._activeRequest = jqXHR;
        jqXHR.always(function () {
            if (panel[0]._activeRequest === jqXHR) {
                panel[0]._activeRequest = null;
            }
        });
        return jqXHR;
    }

    // Expand/collapse a check's recent-events panel. Events are fetched from
    // the server every time the panel is opened, so re-login, another tab
    // and revisiting the page all resolve to the same current data.
    $("#checks-table").on("click", ".expand-events", function () {
        var button = $(this);
        var row = button.closest("tr.checks-row");
        var panelRow = row.next(".check-events-row");
        var panel = $(".check-events", panelRow);
        var expanded = button.attr("aria-expanded") === "true";

        button.attr("aria-expanded", expanded ? "false" : "true");
        button.toggleClass("expanded", !expanded);
        panelRow.prop("hidden", expanded);

        if (!expanded) {
            // Always resolve against the current event log when opening:
            // a re-login, a second tab or collapsing/re-opening the panel
            // must show the same up-to-date events.
            panel.dataset.cursor = "";
            loadEvents(panel, panelRow.data("events-url"), null, false);
        }
    });

    // Retry after a failed load
    $("#checks-table").on("click", ".retry-events", function (e) {
        e.preventDefault();
        var panelEl = $(this).closest(".check-events")[0];
        var url = $(panelEl).closest(".check-events-row").data("events-url");
        var hasEvents = panelEl.querySelector(".check-events-body table");
        // If earlier pages are already shown, keep them and retry the
        // failed page in append mode; otherwise restart from the top.
        var append = Boolean(hasEvents && panelEl.dataset.cursor);
        loadEvents($(panelEl), url, panelEl.dataset.cursor || null, append);
    });

    // Cursor-based paging into older events
    $("#checks-table").on("click", ".show-earlier-events", function (e) {
        e.preventDefault();
        var panelEl = $(this).closest(".check-events")[0];
        if (!panelEl.dataset.cursor || panelEl.dataset.state === "loading") {
            return;
        }
        var url = $(panelEl).closest(".check-events-row").data("events-url");
        loadEvents($(panelEl), url, panelEl.dataset.cursor, true);
    });

    // Event rows link to the same ping details dialog as the rest of the page
    $("#checks-table").on("click", ".check-events tr.ok", function () {
        var n = $("td", this).first().text();
        var code = $(this).closest(".check-events-row").attr("data-check");
        loadPingDetails(base + "/checks/" + code + "/pings/" + n + "/");
        return false;
    });
});
