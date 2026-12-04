(function () {
    "use strict";

    $(function () {
        var table = document.getElementById("checks-table");
        var toolbar = document.getElementById("batch-toolbar");
        var results = document.getElementById("batch-results");

        // The batch UI is only rendered for users with write access.
        if (!table || !toolbar || !results || !table.classList.contains("rw")) {
            return;
        }

        var baseUrl = document.getElementById("base-url");
        var base = baseUrl ? baseUrl.getAttribute("href").replace(/\/$/, "") : "";
        var csrfToken = getCsrfToken();

        var selectAll = document.getElementById("select-all-visible");
        var countEl = document.getElementById("batch-selection-count");
        var hiddenNoteEl = document.getElementById("batch-hidden-selection-note");
        var pauseBtn = document.getElementById("batch-pause-btn");
        var resumeBtn = document.getElementById("batch-resume-btn");
        var clearBtn = document.getElementById("batch-clear-btn");

        var batches = new Map();
        var batchSequence = 0;
        var runningOperations = 0;

        function getCsrfToken() {
            var input = document.querySelector("input[name='csrfmiddlewaretoken']");
            if (input && input.value) {
                return input.value;
            }

            var match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
            return match ? decodeURIComponent(match[1]) : "";
        }

        function allRows() {
            return Array.prototype.slice.call(
                table.querySelectorAll("tr.checks-row")
            );
        }

        function rowCheckbox(row) {
            return row.querySelector(".row-check");
        }

        function isRowVisible(row) {
            if (!row || row.hidden) {
                return false;
            }
            // A server-side or client-side filter hides rows with display:none.
            // getClientRects() is zero for display:none table rows.
            if (row.getClientRects().length === 0) {
                return false;
            }
            return window.getComputedStyle(row).display !== "none";
        }

        function visibleRows() {
            return allRows().filter(isRowVisible);
        }

        function visibleSelectedRows() {
            return visibleRows().filter(function (row) {
                var checkbox = rowCheckbox(row);
                return checkbox && checkbox.checked && !checkbox.disabled;
            });
        }

        function hiddenSelectedCount() {
            return allRows().filter(function (row) {
                var checkbox = rowCheckbox(row);
                return checkbox && checkbox.checked && !isRowVisible(row);
            }).length;
        }

        function updateSelectionUI() {
            var visibleBoxes = visibleRows()
                .map(rowCheckbox)
                .filter(function (checkbox) {
                    return Boolean(checkbox);
                });
            var checkedVisible = visibleBoxes.filter(function (checkbox) {
                return checkbox.checked;
            });
            var selectedCount = checkedVisible.length;
            var hiddenCount = hiddenSelectedCount();
            var busy = runningOperations > 0;

            countEl.textContent =
                selectedCount +
                (selectedCount === 1
                    ? " visible check selected"
                    : " visible checks selected");

            if (hiddenCount > 0) {
                hiddenNoteEl.textContent =
                    hiddenCount +
                    " checked hidden " +
                    (hiddenCount === 1 ? "check is" : "checks are") +
                    " excluded from this batch";
                hiddenNoteEl.hidden = false;
            } else {
                hiddenNoteEl.textContent = "";
                hiddenNoteEl.hidden = true;
            }

            pauseBtn.disabled = selectedCount === 0 || busy;
            resumeBtn.disabled = selectedCount === 0 || busy;
            clearBtn.disabled = selectedCount === 0 && hiddenCount === 0;

            if (selectAll) {
                selectAll.checked =
                    visibleBoxes.length > 0 &&
                    checkedVisible.length === visibleBoxes.length;
                selectAll.indeterminate =
                    checkedVisible.length > 0 &&
                    checkedVisible.length < visibleBoxes.length;
                selectAll.disabled = visibleBoxes.length === 0;
            }
        }

        function createElement(tagName, className, textContent) {
            var element = document.createElement(tagName);
            if (className) {
                element.className = className;
            }
            if (textContent !== undefined && textContent !== null) {
                element.textContent = textContent;
            }
            return element;
        }

        function httpErrorMessage(status) {
            if (status === 403) {
                return "Permission denied. The current account may no longer have write access to this project.";
            }
            if (status === 404) {
                return "The check no longer exists or access to it was removed.";
            }
            if (status === 400) {
                return "The check is not in a state that allows this action.";
            }
            if (status === 405) {
                return "The server did not allow this action.";
            }
            if (status >= 500) {
                return "The server returned an error (HTTP " + status + ").";
            }
            return "The request failed (HTTP " + status + ").";
        }

        function normalizeError(error) {
            if (error && error.message && error.message !== "Failed to fetch") {
                return error.message;
            }
            return "The network request failed or was interrupted; the item was not completed.";
        }

        function postAction(action, code) {
            var url =
                base +
                "/checks/" +
                encodeURIComponent(code) +
                "/" +
                action +
                "/";

            return fetch(url, {
                method: "POST",
                credentials: "same-origin",
                redirect: "follow",
                headers: {
                    Accept: "application/json",
                    "X-Requested-With": "XMLHttpRequest",
                    "X-CSRFToken": csrfToken,
                },
            }).then(function (response) {
                if (response.ok) {
                    return response;
                }

                return response
                    .text()
                    .catch(function () {
                        return "";
                    })
                    .then(function () {
                        var error = new Error(httpErrorMessage(response.status));
                        error.status = response.status;
                        throw error;
                    });
            });
        }

        function applyOptimisticStatus(action, code) {
            var row = document.getElementById(code);
            if (!row) {
                return;
            }

            var statusIcon = row.querySelector("span.status");
            if (statusIcon) {
                statusIcon.className =
                    "status ic-" + (action === "pause" ? "paused" : "new");
            }

            var spinner = row.querySelector(".spinner");
            if (spinner) {
                spinner.classList.remove("started");
            }
        }

        function reconcileStatus() {
            // checks.js owns the periodic status JSON refresh. Ask it to
            // reconcile immediately after a batch instead of waiting 3 seconds.
            if (typeof window.hcRefreshCheckStatus === "function") {
                try {
                    window.hcRefreshCheckStatus();
                } catch (error) {
                    // The periodic refresh will still reconcile the list.
                }
            }
        }

        function updateItem(batch, item) {
            var itemEl = item.el;
            itemEl.className = "batch-item " + item.status;
            itemEl.dataset.status = item.status;
            itemEl.innerHTML = "";

            var state = createElement("span", "batch-item-state");
            var name = createElement("span", "batch-item-name", item.name);
            name.title = item.code;
            var code = createElement("span", "batch-item-code", item.code);
            var message = createElement("span", "batch-item-message");
            var retryButton = createElement(
                "button",
                "btn btn-xs btn-default batch-item-retry",
                "Retry"
            );
            retryButton.type = "button";
            retryButton.dataset.testid = "batch-item-retry";
            retryButton.setAttribute(
                "aria-label",
                "Retry " + batch.action + " for " + item.name
            );

            if (item.status === "success") {
                state.textContent = "✓";
                message.textContent =
                    batch.action === "pause" ? "Paused" : "Resumed";
                retryButton.style.display = "none";
            } else if (item.status === "failed") {
                state.textContent = "!";
                message.textContent = item.error || "Request failed.";
                retryButton.style.display = "";
                retryButton.disabled = batch.running || item.busy;
            } else {
                state.textContent = "…";
                message.textContent = item.busy ? "Working…" : "Waiting…";
                retryButton.style.display = "none";
            }

            itemEl.appendChild(state);
            itemEl.appendChild(name);
            itemEl.appendChild(code);
            itemEl.appendChild(message);
            itemEl.appendChild(retryButton);
        }

        function updateCard(batch) {
            var total = batch.items.length;
            var succeeded = batch.items.filter(function (item) {
                return item.status === "success";
            }).length;
            var failed = batch.items.filter(function (item) {
                return item.status === "failed";
            }).length;
            var pending = total - succeeded - failed;

            batch.card.classList.toggle("is-running", batch.running);
            batch.card.classList.toggle(
                "all-success",
                !batch.running && failed === 0
            );
            batch.card.classList.toggle("has-fail", failed > 0);

            if (batch.running) {
                batch.summary.textContent =
                    "Processing " + (succeeded + failed) + " of " + total + "…";
            } else {
                var summary = succeeded + " succeeded";
                if (failed > 0) {
                    summary += ", " + failed + " failed";
                }
                if (pending > 0) {
                    summary += ", " + pending + " pending";
                }
                batch.summary.textContent = summary;
            }

            batch.retryFailedButton.disabled = batch.running || failed === 0;
            batch.retryFailedButton.textContent = failed
                ? "Retry " + failed + " failed"
                : "Retry failed";
        }

        function renderBatchCard(batch) {
            var card = createElement("section", "batch-card");
            card.dataset.batchId = batch.id;
            card.dataset.batchAction = batch.action;
            card.dataset.testid = "batch-card";

            var header = createElement("header", "batch-card-header");
            var title = createElement(
                "span",
                "batch-card-title",
                batch.actionLabel + " batch"
            );
            var summary = createElement("span", "batch-card-summary", "Preparing…");
            var actions = createElement("span", "batch-card-actions");

            var retryFailedButton = createElement(
                "button",
                "btn btn-xs btn-default batch-retry-failed",
                "Retry failed"
            );
            retryFailedButton.type = "button";
            retryFailedButton.dataset.testid = "batch-retry-failed";
            retryFailedButton.disabled = true;

            var dismissButton = createElement(
                "button",
                "btn btn-xs btn-link batch-dismiss",
                "Dismiss"
            );
            dismissButton.type = "button";
            dismissButton.dataset.testid = "batch-dismiss";

            actions.appendChild(retryFailedButton);
            actions.appendChild(dismissButton);
            header.appendChild(title);
            header.appendChild(summary);
            header.appendChild(actions);

            var list = createElement("ul", "batch-item-list");
            list.dataset.testid = "batch-item-list";

            batch.card = card;
            batch.summary = summary;
            batch.retryFailedButton = retryFailedButton;
            batch.list = list;

            batch.items.forEach(function (item) {
                var itemEl = createElement("li", "batch-item pending");
                itemEl.dataset.code = item.code;
                itemEl.dataset.testid = "batch-item";
                item.el = itemEl;
                list.appendChild(itemEl);
                updateItem(batch, item);
            });

            card.appendChild(header);
            card.appendChild(list);

            card.addEventListener("click", function (event) {
                var retryItemButton = event.target.closest(".batch-item-retry");
                if (retryItemButton) {
                    var itemEl = retryItemButton.closest(".batch-item");
                    var item = batch.items.find(function (candidate) {
                        return candidate.code === itemEl.dataset.code;
                    });
                    if (item && item.status === "failed" && !batch.running) {
                        runBatch(batch, [item]);
                    }
                    return;
                }

                if (event.target.closest(".batch-retry-failed")) {
                    if (!batch.running) {
                        var failedItems = batch.items.filter(function (item) {
                            return item.status === "failed";
                        });
                        runBatch(batch, failedItems);
                    }
                    return;
                }

                if (event.target.closest(".batch-dismiss")) {
                    card.remove();
                    batches.delete(batch.id);
                }
            });

            results.insertBefore(card, results.firstChild);
            updateCard(batch);
        }

        function createBatch(action, targets) {
            var actionLabel = action === "pause" ? "Pause" : "Resume";
            var batch = {
                id:
                    "hc-batch-" +
                    (++batchSequence) +
                    "-" +
                    Date.now().toString(36),
                action: action,
                actionLabel: actionLabel,
                items: targets.map(function (row) {
                    var nameNode = row.querySelector(".my-checks-name > div");
                    var name = nameNode
                        ? nameNode.textContent.replace(/\s+/g, " ").trim()
                        : row.id;
                    return {
                        code: row.id,
                        name: name || row.id,
                        status: "pending",
                        error: "",
                        busy: false,
                        el: null,
                    };
                }),
                running: false,
                card: null,
                summary: null,
                retryFailedButton: null,
                list: null,
            };

            batches.set(batch.id, batch);
            renderBatchCard(batch);
            return batch;
        }

        async function runBatch(batch, items) {
            if (batch.running || items.length === 0) {
                return;
            }

            batch.running = true;
            runningOperations += 1;
            updateSelectionUI();
            updateCard(batch);

            try {
                for (const item of items) {
                    if (item.status === "success") {
                        continue;
                    }

                    item.busy = true;
                    item.status = "pending";
                    item.error = "";
                    updateItem(batch, item);
                    updateCard(batch);

                    try {
                        await postAction(batch.action, item.code);
                        item.status = "success";
                        item.error = "";
                        applyOptimisticStatus(batch.action, item.code);
                    } catch (error) {
                        item.status = "failed";
                        item.error = normalizeError(error);
                    } finally {
                        item.busy = false;
                    }

                    updateItem(batch, item);
                    updateCard(batch);
                }
            } finally {
                batch.running = false;
                runningOperations = Math.max(0, runningOperations - 1);

                // Re-render item actions so per-item Retry buttons are enabled
                // after the queue finishes (they are disabled while a batch runs).
                batch.items.forEach(function (item) {
                    updateItem(batch, item);
                });
                updateCard(batch);
                updateSelectionUI();
                reconcileStatus();
            }
        }

        function startBatch(action) {
            // Capture the exact currently visible selected rows at click time.
            // The snapshot is immutable; later filters, refreshes, permission
            // changes, or a new selection cannot add hidden checks to it.
            var targets = visibleSelectedRows();
            if (targets.length === 0) {
                updateSelectionUI();
                return;
            }

            var batch = createBatch(action, targets);

            // The batch card owns the retry identity. Clear the checkboxes that
            // belonged to this snapshot so the next selection starts cleanly.
            targets.forEach(function (row) {
                var checkbox = rowCheckbox(row);
                if (checkbox) {
                    checkbox.checked = false;
                }
            });
            updateSelectionUI();

            runBatch(batch, batch.items.slice());
        }

        table.addEventListener("change", function (event) {
            if (event.target.classList.contains("row-check")) {
                updateSelectionUI();
            }
        });

        if (selectAll) {
            selectAll.addEventListener("change", function () {
                var checked = selectAll.checked;
                visibleRows().forEach(function (row) {
                    var checkbox = rowCheckbox(row);
                    if (checkbox && !checkbox.disabled) {
                        checkbox.checked = checked;
                    }
                });
                updateSelectionUI();
            });
        }

        clearBtn.addEventListener("click", function () {
            allRows().forEach(function (row) {
                var checkbox = rowCheckbox(row);
                if (checkbox) {
                    checkbox.checked = false;
                }
            });
            updateSelectionUI();
        });

        pauseBtn.addEventListener("click", function () {
            startBatch("pause");
        });

        resumeBtn.addEventListener("click", function () {
            startBatch("resume");
        });

        document.addEventListener("hc:checks-filtered", updateSelectionUI);

        // Expose a small inspection hook for browser verification and debugging.
        window.HCBatchChecks = {
            batches: function () {
                return Array.from(batches.values()).map(function (batch) {
                    return {
                        id: batch.id,
                        action: batch.action,
                        running: batch.running,
                        items: batch.items.map(function (item) {
                            return {
                                code: item.code,
                                name: item.name,
                                status: item.status,
                                error: item.error,
                            };
                        }),
                    };
                });
            },
        };

        updateSelectionUI();
    });
}());
