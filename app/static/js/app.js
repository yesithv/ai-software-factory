// AI Software Factory — progressive enhancements (the UI works without JavaScript).
(function () {
  "use strict";

  function setupMenu() {
    var toggle = document.querySelector("[data-menu-toggle]");
    var sidebar = document.querySelector("[data-sidebar]");
    var backdrop = document.querySelector("[data-menu-close]");
    if (!toggle || !sidebar) return;

    function setOpen(open) {
      sidebar.classList.toggle("is-open", open);
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      if (backdrop) backdrop.hidden = !open;
      if (open) {
        var first = sidebar.querySelector("a, button, select");
        if (first) first.focus();
      }
    }

    toggle.addEventListener("click", function () {
      setOpen(!sidebar.classList.contains("is-open"));
    });
    if (backdrop) backdrop.addEventListener("click", function () { setOpen(false); });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && sidebar.classList.contains("is-open")) {
        setOpen(false);
        toggle.focus();
      }
    });
  }

  function setupProjectSwitcher() {
    var form = document.querySelector("[data-project-switcher]");
    if (!form) return;
    var select = form.querySelector("select");
    var button = form.querySelector("[data-switch-button]");
    if (button) button.classList.add("visually-hidden");
    if (select) select.addEventListener("change", function () { form.submit(); });
  }

  // Prevent repeated clicks: disable submit buttons once a form is submitted.
  function setupSubmitGuards() {
    document.querySelectorAll("form[data-disable-on-submit]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        if (event.defaultPrevented) return;
        form.querySelectorAll("button[type=submit]").forEach(function (button) {
          if (button.dataset.busyText) button.textContent = button.dataset.busyText;
          button.disabled = true;
          button.setAttribute("aria-busy", "true");
        });
      });
    });
  }

  // Batch analysis: show how many issues are selected and keep the selection within the project limit.
  function setupBatchSelection() {
    var form = document.querySelector("[data-batch-form]");
    if (!form) return;
    var max = parseInt(form.dataset.batchMax, 10) || 1;
    var counter = form.querySelector("[data-batch-count]");
    var submit = form.querySelector("[data-batch-submit]");

    function selectedCount() {
      return form.querySelectorAll("input[name=numbers]:checked:not(:disabled)").length;
    }

    function update() {
      var count = selectedCount();
      var over = count > max;
      if (counter) {
        counter.textContent = over
          ? count + " selected. Select at most " + max + " issues per batch."
          : count + " of " + max + " selected";
        counter.classList.toggle("is-over", over);
      }
      if (submit) submit.disabled = count === 0 || over;
    }

    form.addEventListener("change", update);
    form.addEventListener("submit", function (event) {
      var count = selectedCount();
      if (count === 0 || count > max) event.preventDefault();
    }, true);
    update();
  }

  // Follow queued and running analyses with simple polling of /api/runs.
  // Pages with a [data-run-notice] element show a notice when runs finish (so a selection is not lost);
  // other pages reload to show the result.
  function setupRunPolling() {
    var api = document.body.dataset.runsApi;
    var nodes = document.querySelectorAll("[data-run-id][data-run-active]");
    if (!api || !nodes.length || !window.fetch) return;

    var ids = [];
    nodes.forEach(function (node) {
      var id = node.dataset.runId;
      if (ids.indexOf(id) === -1) ids.push(id);
    });
    var notice = document.querySelector("[data-run-notice]");
    var badgeKinds = {
      queued: "neutral", running: "info", preparing_workspace: "info", agent_running: "info", checks_running: "info",
      succeeded: "success", failed: "danger", interrupted: "warning"
    };
    var baseDelay = 3000;
    var delay = baseDelay;
    var failures = 0;
    var deadline = Date.now() + 60 * 60 * 1000;

    function setText(id, text) {
      document.querySelectorAll('[data-run-text="' + id + '"]').forEach(function (el) { el.textContent = text; });
    }

    function setBadge(run) {
      document.querySelectorAll('[data-run-badge="' + run.id + '"]').forEach(function (el) {
        el.textContent = run.state_label;
        el.className = "badge badge-" + (badgeKinds[run.state] || "neutral");
      });
    }

    function stale(message) {
      ids.forEach(function (id) { setText(id, message); });
    }

    function navigate(url) {
      if (url) {
        var link = document.createElement("a");
        link.href = url;
        if (link.href.split("#")[0] !== window.location.href.split("#")[0]) {
          window.location.assign(link.href);
          return;
        }
      }
      window.location.reload();
    }

    function schedule() {
      if (!ids.length) return;
      if (Date.now() > deadline) {
        stale("Automatic updates stopped. Reload the page to see the latest state.");
        return;
      }
      window.setTimeout(poll, delay);
    }

    function poll() {
      fetch(api + "?ids=" + ids.join(","), {
        headers: { Accept: "application/json" },
        credentials: "same-origin",
        cache: "no-store"
      })
        .then(function (response) {
          if (!response.ok) throw new Error("HTTP " + response.status);
          return response.json();
        })
        .then(function (data) {
          failures = 0;
          delay = baseDelay;
          var finished = false;
          var doneUrl = null;
          (data.runs || []).forEach(function (run) {
            var id = String(run.id);
            setText(id, run.status_text);
            setBadge(run);
            if (!run.is_active) {
              finished = true;
              ids = ids.filter(function (item) { return item !== id; });
              var target = document.querySelector('[data-run-id="' + id + '"][data-run-done-url]');
              if (target) doneUrl = target.dataset.runDoneUrl;
            }
          });
          if (finished && !notice) {
            navigate(doneUrl);
            return;
          }
          if (finished && notice) notice.hidden = false;
          schedule();
        })
        .catch(function () {
          failures += 1;
          if (failures >= 5) {
            stale("Lost contact with the Factory. Reload the page to see the latest state.");
            return;
          }
          delay = Math.min(delay * 2, 30000);
          schedule();
        });
    }

    if (notice) {
      var link = notice.querySelector("[data-reload-link]");
      if (link) link.addEventListener("click", function (event) {
        event.preventDefault();
        window.location.reload();
      });
    }
    schedule();
  }

  // Copy buttons for approval commands (shown only when the browser allows writing to the clipboard).
  function setupCopyButtons() {
    if (!navigator.clipboard || !window.isSecureContext) return;
    document.querySelectorAll("button[data-copy]").forEach(function (button) {
      var label = button.textContent;
      button.hidden = false;
      button.addEventListener("click", function () {
        navigator.clipboard.writeText(button.dataset.copy).then(function () {
          button.textContent = "Copied";
        }, function () {
          button.textContent = "Copy failed";
        }).then(function () {
          window.setTimeout(function () { button.textContent = label; }, 2000);
        });
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    setupMenu();
    setupProjectSwitcher();
    setupBatchSelection();
    setupSubmitGuards();
    setupRunPolling();
    setupCopyButtons();
  });
})();
