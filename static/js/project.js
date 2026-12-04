$(function () {
    $("#key-created-modal").modal("show");

    $("[title]").tooltip();

    $(".member-remove").click(function () {
        $("#rtm-email").text(this.dataset.email);
        $("#remove-team-member-email").val(this.dataset.email);
        $("#remove-team-member-modal").modal("show");

        return false;
    });

    $("#invite-team-member-modal").on("shown.bs.modal", function () {
        $("#itm-email").focus();
    });

    $("#set-project-name-modal").on("shown.bs.modal", function () {
        $("#project-name").focus();
    });

    $(".add-to-team").click(function () {
        $("#itm-email").val(this.dataset.email);
        $("#itm-email-display").text(this.dataset.email);
        $("#invite-team-member-modal").modal("show");
        return false;
    });

    // Enable the submit button in transfer form when user selects
    // the target owner:
    $("#new-owner").on("change", function () {
        $("#transfer-confirm").prop("disabled", !this.value);
    });

    $("a[data-revoke-key]").click(function () {
        $("#revoke-key-type").val(this.dataset.revokeKey);
        $("#revoke-key-modal .name").text(this.dataset.name);
        $("#revoke-key-modal").modal("show");
        return false;
    });

    $("a[data-create-key]").click(function () {
        $("#create-key-type").val(this.dataset.createKey);
        $("#create-key-form").submit();
        return false;
    });

    $("code[data-plaintext]").tooltip({"title": "Click to reveal"});
    $("code[data-plaintext]").click(function () {
        $(this).text(this.dataset.plaintext).tooltip("destroy");
    });

    $(".rotation-actions form button[data-rotation-confirm]").click(function (event) {
        const message = this.dataset.rotationConfirm;
        if (message && !window.confirm(message)) {
            event.preventDefault();
        }
    });

    const expiryTimes = document.querySelectorAll(".rotation-expiry[data-remaining-seconds]");
    expiryTimes.forEach(function (timeNode) {
        const countdown = document.querySelector(".rotation-countdown[data-remaining-seconds]");
        let remaining = Number(timeNode.dataset.remainingSeconds || 0);

        function renderCountdown() {
            if (!countdown) {
                return;
            }
            if (remaining <= 0) {
                countdown.textContent = " (overlap ended; refresh for final status)";
                return;
            }
            const minutes = Math.floor(remaining / 60);
            const seconds = remaining % 60;
            countdown.textContent = " (" + minutes + "m " + String(seconds).padStart(2, "0") + "s remaining)";
        }

        renderCountdown();
        window.setInterval(function () {
            remaining = Math.max(0, remaining - 1);
            renderCountdown();
            if (remaining === 0) {
                // Let the server reconcile the persisted pending record to
                // expired; the next settings read shares the same state.
                window.setTimeout(function () {
                    if (document.querySelector(".rotation-complete-form .btn-success")) {
                        window.location.reload();
                    }
                }, 1000);
            }
        }, 1000);
    });


});
