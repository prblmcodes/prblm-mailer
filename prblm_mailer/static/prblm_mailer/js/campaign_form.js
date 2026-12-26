/* Campaign settings: show only the fields the current choices use.
 *
 * Hidden fields are also disabled, so the browser doesn't submit or validate them.
 * `CampaignForm` applies the same rules on the server and keeps their saved values.
 */
(function () {
  function init() {
    var kind = document.querySelector('input[name="kind"]');
    var late = document.querySelector('input[name="late_joiners"]');
    if (!kind || !late) return;
    var form = kind.form;
    var ALERTS = ["alert_not_ready", "alert_paused", "alert_failed", "alert_finished"];

    function chosen(name) {
      var input = form.querySelector('input[name="' + name + '"]:checked');
      return input ? input.value : "";
    }

    function toggle(name, show) {
      form.querySelectorAll('[name="' + name + '"]').forEach(function (input) {
        input.disabled = !show;
        var cell = input.closest(".w-panel__wrapper");
        // Not the `hidden` attribute: Wagtail's own display rules would win over it.
        if (cell) cell.style.display = show ? "" : "none";
      });
    }

    function update() {
      var repeating = chosen("kind") === "repeat";
      toggle("start_date", repeating);
      toggle("interval_days", repeating);
      toggle("catch_up_days", chosen("late_joiners") === "catch_up");
      toggle("keep_open", chosen("late_joiners") !== "remaining");
      toggle("alert_emails", ALERTS.some(function (name) {
        return form.querySelector('input[type="checkbox"][name="' + name + '"]').checked;
      }));
    }

    form.addEventListener("change", update);
    update();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
