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
      form.addEventListener("submit", function () {
        form.querySelectorAll("button[type=submit]").forEach(function (button) {
          if (button.dataset.busyText) button.textContent = button.dataset.busyText;
          button.disabled = true;
          button.setAttribute("aria-busy", "true");
        });
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    setupMenu();
    setupProjectSwitcher();
    setupSubmitGuards();
  });
})();
